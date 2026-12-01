"""FastAPI backend for the mzxstock 龙头首阴 screener, chart inspector, and backtester."""

from __future__ import annotations

import base64
from collections import defaultdict, deque
from concurrent.futures import ThreadPoolExecutor, as_completed
import os
from pathlib import Path
import re
import secrets
import time
from typing import Literal, Optional

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from mzxstock.backtest.engine import run_backtest, run_param_grid
from mzxstock.config import BacktestParams, StrategyParams
from mzxstock.data.akshare_provider import AKShareProvider
from mzxstock.data.sample_data import SampleDataProvider
from mzxstock.data.tencent_provider import TencentProvider
from mzxstock.strategy.first_yin import analyze_stock

STATIC_DIR = Path(__file__).parent / "static"
SYMBOL_RE = re.compile(r"^\d{6}$")

_enable_docs = os.getenv("MZXSTOCK_ENABLE_DOCS", "0") == "1"
app = FastAPI(
    title="mzxstock · 龙头首阴量化看板",
    version="0.1.0",
    docs_url="/docs" if _enable_docs else None,
    redoc_url="/redoc" if _enable_docs else None,
    openapi_url="/openapi.json" if _enable_docs else None,
)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

_sample_provider = SampleDataProvider()
_tencent_provider = TencentProvider()
_akshare_provider = AKShareProvider()

# In-memory sliding-window rate limiter per client IP
_rate_buckets: dict[str, deque[float]] = defaultdict(deque)


def _client_ip(request: Request) -> str:
    xff = request.headers.get("x-forwarded-for")
    if xff:
        return xff.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


@app.middleware("http")
async def security_middleware(request: Request, call_next):
    path = request.url.path

    # 1. Optional HTTP Basic Auth (enabled whenever MZXSTOCK_PASSWORD is set)
    expected_pw = os.getenv("MZXSTOCK_PASSWORD", "")
    if expected_pw and path != "/api/health":
        expected_user = os.getenv("MZXSTOCK_USER", "admin")
        auth_header = request.headers.get("authorization", "")
        authorized = False
        if auth_header.startswith("Basic "):
            try:
                decoded = base64.b64decode(auth_header[6:].strip()).decode("utf-8")
                user, sep, pw = decoded.partition(":")
                if sep and secrets.compare_digest(user, expected_user) and secrets.compare_digest(pw, expected_pw):
                    authorized = True
            except Exception:
                authorized = False
        if not authorized:
            return Response(
                content="Authentication required",
                status_code=401,
                headers={"WWW-Authenticate": 'Basic realm="mzxstock"'},
            )

    # 2. Per-IP sliding-window rate limit on compute/upstream API endpoints
    if path.startswith("/api/") and path != "/api/health":
        limit = int(os.getenv("MZXSTOCK_RATE_LIMIT_PER_MIN", "30"))
        if limit > 0:
            now = time.monotonic()
            ip = _client_ip(request)
            bucket = _rate_buckets[ip]
            while bucket and now - bucket[0] > 60.0:
                bucket.popleft()
            if len(bucket) >= limit:
                return JSONResponse(
                    status_code=429,
                    content={"detail": "请求过于频繁，请稍后再试"},
                    headers={"Retry-After": "60"},
                )
            bucket.append(now)

    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


class ScanRequest(BaseModel):
    source: Literal["sample", "live"] = "sample"
    strategy: StrategyParams = Field(default_factory=StrategyParams)


class StockDetailRequest(BaseModel):
    source: Literal["sample", "live"] = "sample"
    strategy: StrategyParams = Field(default_factory=StrategyParams)
    name: str = ""
    sector: str = ""
    hot_rank: Optional[int] = None


class BacktestRequest(BaseModel):
    source: Literal["sample", "live"] = "sample"
    strategy: StrategyParams = Field(default_factory=StrategyParams)
    backtest: BacktestParams = Field(default_factory=BacktestParams)
    include_grid: bool = False


def _load_dataset_pool(source: Literal["sample", "live"], top_n: int):
    """Load (symbol, name, sector, hot_rank, df) list with graceful fallback info."""
    notice: Optional[str] = None
    actual_source = source

    if source == "live":
        errors: list[str] = []
        for label, provider in (("腾讯财经", _tencent_provider), ("AKShare", _akshare_provider)):
            try:
                hot = provider.get_hot_stocks(top_n=top_n)
                pool = []
                kline_err: Optional[str] = None
                with ThreadPoolExecutor(max_workers=3) as ex:
                    fut_map = {ex.submit(provider.get_kline, s.symbol, 90): s for s in hot}
                    for fut in as_completed(fut_map):
                        s = fut_map[fut]
                        try:
                            df = fut.result()
                            if not df.empty:
                                pool.append((s.symbol, s.name, s.sector, s.hot_rank, df))
                        except Exception as exc:
                            if kline_err is None:
                                kline_err = f"{s.symbol}: {exc}"
                            continue
                if pool:
                    pool.sort(key=lambda x: x[3] or 999)
                    return pool, actual_source, notice
                errors.append(f"{label} K线为空({kline_err or '无数据'})")
            except Exception as exc:
                errors.append(f"{label}: {exc}")
        notice = f"实时行情拉取失败（{' | '.join(errors)}）"
        return [], actual_source, notice

    hot_sample = _sample_provider.get_hot_stocks(top_n=top_n)
    pool = [
        (s.symbol, s.name, s.sector, s.hot_rank, _sample_provider.get_kline(s.symbol))
        for s in hot_sample
    ]
    return pool, actual_source, notice


@app.get("/")
def index():
    return FileResponse(str(STATIC_DIR / "index.html"))


@app.get("/api/health")
def health():
    return {"status": "ok", "version": "0.1.0"}


@app.post("/api/scan")
def api_scan(req: ScanRequest):
    pool, actual_source, notice = _load_dataset_pool(req.source, req.strategy.hot_rank_top_n)
    items = []
    counts = {
        "BUY_SIGNAL": 0,
        "STRONG_CANDIDATE": 0,
        "CANDIDATE": 0,
        "FILTERED": 0,
        "WATCH": 0,
    }
    for symbol, name, sector, hot_rank, df in pool:
        res, _ = analyze_stock(
            df,
            symbol=symbol,
            name=name,
            params=req.strategy,
            sector=sector,
            hot_rank=hot_rank,
        )
        counts[res.status] = counts.get(res.status, 0) + 1
        items.append(res.model_dump())

    order = {"BUY_SIGNAL": 0, "STRONG_CANDIDATE": 1, "CANDIDATE": 2, "WATCH": 3, "FILTERED": 4}
    items.sort(
        key=lambda x: (
            order.get(x["status"], 9),
            -(x["signal"]["score"] if x.get("signal") else 0),
            x.get("hot_rank") or 999,
        )
    )
    return {
        "source": actual_source,
        "requested_source": req.source,
        "notice": notice,
        "total": len(items),
        "counts": counts,
        "items": items,
    }


@app.post("/api/stock/{symbol}")
def api_stock_detail(symbol: str, req: StockDetailRequest):
    code = symbol.strip()
    if not SYMBOL_RE.fullmatch(code):
        raise HTTPException(status_code=400, detail="股票代码格式无效，请输入6位数字A股代码")
    actual_source = req.source
    notice: Optional[str] = None
    name = req.name
    sector = req.sector
    hot_rank = req.hot_rank

    if req.source == "sample":
        sample_meta = {s.symbol: s for s in _sample_provider.get_hot_stocks(100)}
        if code not in sample_meta:
            raise HTTPException(status_code=404, detail=f"样本库中未找到股票 {code}")
        meta = sample_meta[code]
        name = name or meta.name
        sector = sector or meta.sector
        hot_rank = hot_rank or meta.hot_rank
        df = _sample_provider.get_kline(code)
    else:
        df = None
        errs: list[str] = []
        for label, provider in (("腾讯财经", _tencent_provider), ("AKShare", _akshare_provider)):
            try:
                cand = provider.get_kline(code, days=90)
                if not cand.empty:
                    df = cand
                    break
                errs.append(f"{label}: 返回空K线")
            except Exception as exc:
                errs.append(f"{label}: {exc}")
        if df is not None:
            if not name or name == code:
                name = _tencent_provider.get_stock_name(code)
            sector = sector or "A股实时"
        else:
            raise HTTPException(status_code=502, detail=f"拉取 {code} 实时K线失败: {' | '.join(errs)}")

    analysis, enriched = analyze_stock(
        df,
        symbol=code,
        name=name,
        params=req.strategy,
        sector=sector,
        hot_rank=hot_rank,
    )

    # Intraday ticks: for sample data, show B-point day's intraday if present!
    intraday: dict = {"symbol": code, "date": "", "prev_close": 0.0, "ticks": []}
    if actual_source == "sample":
        b_idx = analysis.signal.buy_idx if (analysis.signal and analysis.signal.buy_idx is not None) else None
        intraday = _sample_provider.get_intraday(code, bar_idx=b_idx)
    else:
        for provider in (_tencent_provider, _akshare_provider):
            try:
                intra = provider.get_intraday(code)
                if intra.get("ticks"):
                    intraday = intra
                    break
            except Exception:
                continue

    # F10 profile (industry, sub-industry, region, concepts, float market cap)
    if actual_source == "sample":
        profile = _sample_provider.get_stock_profile(code)
    else:
        try:
            profile = _tencent_provider.get_stock_profile(code)
        except Exception:
            profile = {"symbol": code, "industry": "", "sub_industry": "", "region": "", "concepts": [], "float_mcap": 0.0, "total_mcap": 0.0, "turnover_rate": 0.0}

    bars = []
    for idx, row in enriched.iterrows():
        tr = float(row["turnover_rate"]) if "turnover_rate" in enriched.columns and row["turnover_rate"] == row["turnover_rate"] else 0.0
        bars.append(
            {
                "idx": int(idx),
                "date": str(row["date"]),
                "open": round(float(row["open"]), 2),
                "high": round(float(row["high"]), 2),
                "low": round(float(row["low"]), 2),
                "close": round(float(row["close"]), 2),
                "volume": int(row["volume"]),
                "pct_chg": round(float(row["pct_chg"]), 2),
                "amplitude_pct": round(float(row["amplitude_pct"]), 2),
                "vol_ratio": round(float(row["vol_ratio"]), 2),
                "turnover_rate": round(tr, 2),
                "ma5": round(float(row["ma5"]), 2),
                "ma10": round(float(row["ma10"]), 2),
                "ma20": round(float(row["ma20"]), 2),
                "vol_ma5": round(float(row["vol_ma5"]), 1),
                "vol_ma10": round(float(row["vol_ma10"]), 1),
                "is_limit_up": bool(row["is_limit_up"]),
                "is_t_board": bool(row["is_t_board"]),
                "is_one_word": bool(row["is_one_word"]),
            }
        )

    return {
        "source": actual_source,
        "notice": notice,
        "analysis": analysis.model_dump(),
        "profile": profile,
        "bars": bars,
        "intraday": intraday,
    }


@app.post("/api/backtest")
def api_backtest(req: BacktestRequest):
    pool, actual_source, notice = _load_dataset_pool(req.source, req.strategy.hot_rank_top_n)
    report = run_backtest(pool, req.strategy, req.backtest)
    grid = (
        [g.model_dump() for g in run_param_grid(pool, req.strategy, req.backtest)]
        if req.include_grid
        else []
    )
    return {
        "source": actual_source,
        "notice": notice,
        "report": report.model_dump(),
        "grid": grid,
    }
