"""FastAPI backend for the mzxstock 龙头首阴 screener, chart inspector, and backtester."""

from __future__ import annotations

import base64
from collections import defaultdict, deque
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import asynccontextmanager
import json
import os
from pathlib import Path
import re
import secrets
import threading
import time
from typing import Literal, Optional

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from mzxstock.accumulator import (
    AccumulatorStore,
    build_winrate_analytics,
    compute_market_regime,
    evaluate_position_exit,
    settle_pending_signals,
)
from mzxstock.accumulator.review import build_daily_review
from mzxstock.backtest.engine import run_backtest, run_param_grid
from mzxstock.config import BacktestParams, StrategyParams
from mzxstock.data.akshare_provider import AKShareProvider
from mzxstock.data.sample_data import SampleDataProvider
from mzxstock.data.tencent_provider import TencentProvider
from mzxstock.intraday import (
    IntradayMonitor,
    WebhookConfig,
    WebhookNotifier,
    detect_surges_from_intraday_ticks,
)
from mzxstock.news import NewsEngine, NewsPrefs
from mzxstock.strategies import PriceBands, get_active_plugins, list_strategy_slots
from mzxstock.strategy.anomaly import (
    detect_recent_multi_board,
    evaluate_stock_anomaly,
    get_board_and_benchmark,
)
from mzxstock.strategy.first_yin import analyze_stock
from mzxstock.web.trainer import TRAINER_DAY_RE, TRAINER_SYM_RE, TrainerDataService

STATIC_DIR = Path(__file__).parent / "static"
SYMBOL_RE = re.compile(r"^\d{6}$")
BOARD_CODE_RE = re.compile(r"^[A-Za-z]{1,6}\d{4,16}$")

_sample_provider = SampleDataProvider()
_tencent_provider = TencentProvider()
_akshare_provider = AKShareProvider()
_accumulator_store = AccumulatorStore(_tencent_provider.cache_dir / "v2_accumulator.db")
_webhook_notifier = WebhookNotifier(_tencent_provider.cache_dir / "v2_webhook_config.json")
_news_engine = NewsEngine(_tencent_provider.cache_dir)
_trainer_service = TrainerDataService(
    Path(__file__).resolve().parents[1] / "data" / "trainer_universe.json"
)


def _build_default_v2_hub() -> dict:
    return api_v2_hub(V2HubRequest(source="live"))


def _run_default_v2_settlement() -> dict:
    return settle_pending_signals(
        _accumulator_store,
        lambda sym: _tencent_provider.get_kline(sym, days=60),
    )


_v2_monitor = IntradayMonitor(
    provider=_tencent_provider,
    store=_accumulator_store,
    notifier=_webhook_notifier,
    pool_builder=_build_default_v2_hub,
    settler_cb=_run_default_v2_settlement,
    poll_interval_sec=5.0,
)

_prewarm_stop = threading.Event()


def _prewarm_loop() -> None:
    """Background daemon: pre-warms hot pool & permanently archives B-points every 10 min in trading hours."""
    # Give uvicorn 2 seconds to finish binding before first gentle warm
    if _prewarm_stop.wait(2.0):
        return
    while not _prewarm_stop.is_set():
        try:
            _tencent_provider.warm_hot_pool(top_n=30)
            api_scan(ScanRequest(source="live"))
        except Exception:
            pass
        wait_sec = 600.0 if _tencent_provider._is_market_hours() else 1800.0
        if _prewarm_stop.wait(wait_sec):
            break


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    is_test = bool(os.getenv("PYTEST_CURRENT_TEST"))
    enable_prewarm = os.getenv("MZXSTOCK_ENABLE_PREWARM", "1") == "1" and not is_test
    enable_v2_mon = os.getenv("MZXSTOCK_ENABLE_V2_MONITOR", "1") == "1" and not is_test
    worker: Optional[threading.Thread] = None
    if enable_prewarm:
        _prewarm_stop.clear()
        worker = threading.Thread(target=_prewarm_loop, name="mzxstock-prewarm", daemon=True)
        worker.start()
    if enable_v2_mon:
        _v2_monitor.start()
    try:
        yield
    finally:
        _prewarm_stop.set()
        _v2_monitor.stop()
        if worker and worker.is_alive():
            worker.join(timeout=1.0)


_enable_docs = os.getenv("MZXSTOCK_ENABLE_DOCS", "0") == "1"
app = FastAPI(
    title="mzxstock · 龙头首阴量化看板",
    version="0.3.0",
    docs_url="/docs" if _enable_docs else None,
    redoc_url="/redoc" if _enable_docs else None,
    openapi_url="/openapi.json" if _enable_docs else None,
    lifespan=_lifespan,
)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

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
    # Zero-upstream local-state polling paths are exempt so 5s intraday polling never self-throttles
    _rate_exempt = {
        "/api/health",
        "/api/cache/status",
        "/api/v2/intraday/state",
        "/api/trainer/universe.js",
        "/api/news/feed",
        "/api/quotes/tick",
    }
    if path.startswith("/api/") and path not in _rate_exempt and not path.endswith("/mini"):
        base_limit = int(os.getenv("MZXSTOCK_RATE_LIMIT_PER_MIN", "240"))
        is_trainer = path.startswith("/api/trainer/")
        limit = max(base_limit, 360) if is_trainer else base_limit
        if limit > 0:
            now = time.monotonic()
            ip = _client_ip(request)
            bucket_key = f"{ip}:trainer" if is_trainer else f"{ip}:main"
            bucket = _rate_buckets[bucket_key]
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
    response.headers["X-Frame-Options"] = "SAMEORIGIN" if path == "/trainer" else "DENY"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


class ScanRequest(BaseModel):
    source: Literal["sample", "live"] = "sample"
    strategy: StrategyParams = Field(default_factory=StrategyParams)
    force_live: bool = False


class QuoteTickItem(BaseModel):
    symbol: str
    name: str = ""
    sector: str = ""
    hot_rank: Optional[int] = None


class QuoteTickRequest(BaseModel):
    source: Literal["sample", "live"] = "live"
    items: list[QuoteTickItem] = Field(default_factory=list)
    selected_symbol: Optional[str] = None
    selected_name: str = ""
    selected_sector: str = ""
    selected_hot_rank: Optional[int] = None
    include_intraday: bool = False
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


def _load_dataset_pool(source: Literal["sample", "live"], top_n: int, force_live: bool = False):
    """Load (symbol, name, sector, hot_rank, df) list merging THS Hot Top N + recent >=2-board leaders."""
    notice: Optional[str] = None
    actual_source = source

    if source == "live":
        errors: list[str] = []
        for label, provider in (("腾讯财经", _tencent_provider), ("AKShare", _akshare_provider)):
            try:
                hot = list(provider.get_hot_stocks(top_n=top_n))
                if provider is _tencent_provider:
                    seen_syms = {s.symbol for s in hot}
                    try:
                        consec_leaders = _tencent_provider.get_recent_consecutive_leaders(
                            window_days=10, min_consec=2, limit=25
                        )
                        for ld in consec_leaders:
                            if ld.symbol not in seen_syms:
                                seen_syms.add(ld.symbol)
                                hot.append(ld)
                    except Exception:
                        pass
                    try:
                        _tencent_provider.get_realtime_quotes_batch(
                            [s.symbol for s in hot], bypass_cache=force_live
                        )
                    except Exception:
                        pass
                pool = []
                kline_err: Optional[str] = None
                with ThreadPoolExecutor(max_workers=4) as ex:
                    fut_map = {ex.submit(provider.get_kline, s.symbol, 90): s for s in hot}
                    for fut in as_completed(fut_map):
                        s = fut_map[fut]
                        try:
                            df = fut.result()
                            if not df.empty:
                                eff_rank = s.hot_rank if (s.hot_rank and s.hot_rank > 0) else None
                                pool.append((s.symbol, s.name, s.sector, eff_rank, df))
                        except Exception as exc:
                            if kline_err is None:
                                kline_err = f"{s.symbol}: {exc}"
                            continue
                if pool:
                    pool.sort(key=lambda x: x[3] if x[3] is not None else 999)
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
    return {"status": "ok", "version": "0.3.0"}


@app.get("/api/cache/status")
def api_cache_status():
    return _tencent_provider.get_cache_status()


@app.post("/api/scan")
def api_scan(req: ScanRequest):
    pool, actual_source, notice = _load_dataset_pool(
        req.source, req.strategy.hot_rank_top_n, force_live=req.force_live
    )
    ths_meta = _tencent_provider.get_ths_hot_meta_map() if actual_source == "live" else {}
    consec_reasons = _tencent_provider.get_consec_leader_reason_map() if actual_source == "live" else {}
    items = []
    counts = {
        "BUY_SIGNAL": 0,
        "STRONG_CANDIDATE": 0,
        "CANDIDATE": 0,
        "EXPIRED_BUY": 0,
        "FILTERED": 0,
        "WATCH": 0,
    }
    to_archive: list[dict] = []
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
        if res.all_b_points:
            to_archive.extend(res.all_b_points)
        row_dict = res.model_dump()
        t_info = ths_meta.get(symbol)
        if t_info:
            row_dict["ths_popularity_tag"] = t_info.get("popularity_tag") or ""
            row_dict["ths_reason"] = t_info.get("analyse_title") or consec_reasons.get(symbol, "")
            row_dict["ths_concepts"] = t_info.get("concept_tags") or []
        else:
            row_dict["ths_popularity_tag"] = ""
            row_dict["ths_reason"] = consec_reasons.get(symbol, "")
            row_dict["ths_concepts"] = []
        items.append(row_dict)

    if to_archive:
        try:
            _accumulator_store.upsert_b_points(to_archive, source=actual_source)
        except Exception:
            pass

    archive_summary = _accumulator_store.get_b_point_history_summary(source=actual_source)

    order = {
        "BUY_SIGNAL": 0,
        "STRONG_CANDIDATE": 1,
        "CANDIDATE": 2,
        "EXPIRED_BUY": 3,
        "WATCH": 4,
        "FILTERED": 5,
    }
    items.sort(
        key=lambda x: (
            order.get(x["status"], 9),
            -(x["signal"]["score"] if x.get("signal") else 0),
            x.get("hot_rank") or 999,
        )
    )
    has_ths_hot = any(str(it.get("sector", "")).startswith("同花顺") for it in items)
    has_consec_pool = any(str(it.get("sector", "")).startswith("连板龙池") for it in items)
    if has_ths_hot and has_consec_pool:
        hot_source = "同花顺热榜 + 全市场连板池"
    elif has_ths_hot:
        hot_source = "同花顺实时热榜"
    else:
        hot_source = "内置样本" if actual_source == "sample" else "腾讯资金热榜(兜底)"

    return {
        "source": actual_source,
        "hot_source": hot_source,
        "requested_source": req.source,
        "notice": notice,
        "updated_at": time.strftime("%H:%M:%S"),
        "market_active": _tencent_provider._is_active_trading_session(),
        "total": len(items),
        "counts": counts,
        "b_point_archive_count": archive_summary["total"],
        "b_point_archive_summary": archive_summary,
        "items": items,
    }


@app.get("/api/b-points/history")
def api_b_point_history(
    source: Literal["live", "sample"] = "live",
    symbol: str = "",
    limit: int = 200,
):
    sym = symbol.strip()
    if sym and not SYMBOL_RE.fullmatch(sym):
        raise HTTPException(status_code=400, detail="股票代码格式无效")
    items = _accumulator_store.list_b_point_history(
        source=source,
        symbol=sym or None,
        limit=max(1, min(500, limit)),
    )
    summary = _accumulator_store.get_b_point_history_summary(source=source)
    return {
        "source": source,
        "symbol": sym,
        "summary": summary,
        "total": len(items),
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
                cand = provider.get_kline(code, days=120)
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

    if analysis.all_b_points:
        try:
            _accumulator_store.upsert_b_points(analysis.all_b_points, source=actual_source)
        except Exception:
            pass

    # Intraday ticks, F10 profile, and benchmark index (parallelized for cold cache; <30ms when pre-warmed)
    intraday: dict = {"symbol": code, "date": "", "prev_close": 0.0, "ticks": []}
    profile: dict = {
        "symbol": code,
        "industry": "",
        "sub_industry": "",
        "region": "",
        "concepts": [],
        "float_mcap": 0.0,
        "total_mcap": 0.0,
        "turnover_rate": 0.0,
    }
    bench_df = None

    if actual_source == "sample":
        b_idx = analysis.signal.buy_idx if (analysis.signal and analysis.signal.buy_idx is not None) else None
        intraday = _sample_provider.get_intraday(code, bar_idx=b_idx)
        profile = _sample_provider.get_stock_profile(code)
    else:
        def _fetch_intra() -> dict:
            for provider in (_tencent_provider, _akshare_provider):
                try:
                    intra = provider.get_intraday(code)
                    if intra.get("ticks"):
                        return intra
                except Exception:
                    continue
            return intraday

        def _fetch_profile() -> dict:
            try:
                return _tencent_provider.get_stock_profile(code)
            except Exception:
                return profile

        def _fetch_bench():
            try:
                _, bench_code = get_board_and_benchmark(code, name)
                return _tencent_provider.get_index_kline(bench_code, days=45)
            except Exception:
                return None

        with ThreadPoolExecutor(max_workers=3) as ex:
            f_intra = ex.submit(_fetch_intra)
            f_prof = ex.submit(_fetch_profile)
            f_bench = ex.submit(_fetch_bench)
            intraday = f_intra.result()
            profile = f_prof.result()
            bench_df = f_bench.result()

        # Enrich profile with 同花顺实时热榜 rank, popularity tag, and surge reason (0 extra requests when cached)
        ths_info = _tencent_provider.get_ths_hot_meta_map().get(code)
        consec_reason = _tencent_provider.get_consec_leader_reason_map().get(code, "")
        if ths_info:
            profile = dict(profile)
            profile["ths_rank"] = ths_info.get("order")
            profile["ths_popularity_tag"] = ths_info.get("popularity_tag") or ""
            profile["ths_reason"] = ths_info.get("analyse_title") or consec_reason
            profile["ths_analyse"] = ths_info.get("analyse") or ""
            if not profile.get("concepts") and ths_info.get("concept_tags"):
                profile["concepts"] = list(ths_info["concept_tags"])
        elif consec_reason:
            profile = dict(profile)
            profile["ths_reason"] = consec_reason

    bars = []
    date_to_idx: dict[str, int] = {}
    has_tr = "turnover_rate" in enriched.columns
    for idx, row in enriched.iterrows():
        d_str = str(row["date"])[:10]
        date_to_idx[d_str] = int(idx)
        bars.append(_serialize_enriched_bar(int(idx), row, has_tr))

    # Merge live-computed all_b_points with SQLite permanent archive (so older >120d B-points never disappear!)
    merged_bp: dict[str, dict] = {}
    for archived in _accumulator_store.list_b_point_history(source=actual_source, symbol=code, limit=100):
        bd = archived["buy_date"]
        merged_bp[bd] = {
            **archived,
            "origin_idx": date_to_idx.get(archived.get("origin_date") or ""),
            "launch_start_idx": date_to_idx.get(archived.get("launch_start_date") or ""),
            "launch_end_idx": date_to_idx.get(archived.get("launch_end_date") or ""),
            "buy_idx": date_to_idx.get(bd),
        }
    for cur_bp in analysis.all_b_points:
        merged_bp[cur_bp["buy_date"]] = cur_bp
    b_point_history = sorted(merged_bp.values(), key=lambda x: x["buy_date"], reverse=True)

    # 3-tier abnormal fluctuation evaluation (1.1.2 单股分级异动提醒)
    anomaly = evaluate_stock_anomaly(df, bench_df, symbol=code, name=name)

    return {
        "source": actual_source,
        "notice": notice,
        "updated_at": time.strftime("%H:%M:%S"),
        "market_active": _tencent_provider._is_active_trading_session(),
        "analysis": analysis.model_dump(),
        "b_point_history": b_point_history,
        "profile": profile,
        "anomaly": anomaly.model_dump(),
        "bars": bars,
        "intraday": intraday,
    }


def _serialize_enriched_bar(idx: int, row, has_tr: bool = True) -> dict:
    tr = float(row["turnover_rate"]) if has_tr and row["turnover_rate"] == row["turnover_rate"] else 0.0
    return {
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


@app.post("/api/quotes/tick")
def api_quotes_tick(req: QuoteTickRequest):
    """
    Broker-style lightweight intraday tick:
    - Fetches 5s-shared batch quotes via qt.gtimg.cn (1 HTTP req per 40 stocks, 0 THS history requests)
    - Overlays live quote onto local cached/SQLite historical bars to recompute today's daily K-line bar & B-point status
    - Optionally refreshes 30s-cached 1-minute intraday curve for selected_symbol
    """
    import pandas as pd

    capped_items = req.items[:120]
    sel_code = (req.selected_symbol or "").strip()
    if sel_code and not SYMBOL_RE.fullmatch(sel_code):
        sel_code = ""

    all_syms: list[str] = []
    seen_syms: set[str] = set()
    for it in capped_items:
        c = it.symbol.strip()
        if SYMBOL_RE.fullmatch(c) and c not in seen_syms:
            seen_syms.add(c)
            all_syms.append(c)
    if sel_code and sel_code not in seen_syms:
        seen_syms.add(sel_code)
        all_syms.append(sel_code)

    quotes_map: dict[str, dict] = {}
    if req.source == "live" and all_syms:
        try:
            quotes_map = _tencent_provider.get_realtime_quotes_batch(all_syms)
        except Exception:
            quotes_map = {}

    counts = {
        "BUY_SIGNAL": 0,
        "STRONG_CANDIDATE": 0,
        "CANDIDATE": 0,
        "EXPIRED_BUY": 0,
        "FILTERED": 0,
        "WATCH": 0,
    }
    tick_rows: list[dict] = []
    to_archive: list[dict] = []
    item_meta_map: dict[str, QuoteTickItem] = {}

    for it in capped_items:
        code = it.symbol.strip()
        if not SYMBOL_RE.fullmatch(code):
            continue
        item_meta_map[code] = it
        snap = quotes_map.get(code)
        if req.source == "sample":
            try:
                df = _sample_provider.get_kline(code)
            except Exception:
                df = pd.DataFrame()
        else:
            df = _tencent_provider.get_local_kline_with_quote(code, days=90, snap=snap)

        if not df.empty and len(df) >= 3:
            name = it.name or (snap.get("name") if snap else "") or code
            res, _ = analyze_stock(
                df,
                symbol=code,
                name=name,
                params=req.strategy,
                sector=it.sector,
                hot_rank=it.hot_rank,
            )
            counts[res.status] = counts.get(res.status, 0) + 1
            if res.all_b_points:
                to_archive.extend(res.all_b_points)
            tick_rows.append(
                {
                    "symbol": code,
                    "latest_date": res.latest_date,
                    "latest_close": res.latest_close,
                    "latest_pct_chg": res.latest_pct_chg,
                    "status": res.status,
                    "status_label": res.status_label,
                    "summary": res.summary,
                    "signal": res.signal.model_dump() if res.signal else None,
                    "all_b_points": res.all_b_points,
                }
            )
        elif snap:
            tick_rows.append(
                {
                    "symbol": code,
                    "latest_date": snap.get("date", ""),
                    "latest_close": snap.get("close", 0.0),
                    "latest_pct_chg": snap.get("pct_chg", 0.0),
                }
            )

    selected_payload: Optional[dict] = None
    if sel_code:
        sel_snap = quotes_map.get(sel_code)
        sel_meta = item_meta_map.get(sel_code)
        sel_name = (
            req.selected_name
            or (sel_meta.name if sel_meta else "")
            or (sel_snap.get("name") if sel_snap else "")
            or sel_code
        )
        sel_sector = req.selected_sector or (sel_meta.sector if sel_meta else "") or "A股实时"
        sel_rank = req.selected_hot_rank if req.selected_hot_rank is not None else (sel_meta.hot_rank if sel_meta else None)

        if req.source == "sample":
            try:
                sel_df = _sample_provider.get_kline(sel_code)
            except Exception:
                sel_df = pd.DataFrame()
        else:
            sel_df = _tencent_provider.get_local_kline_with_quote(sel_code, days=120, snap=sel_snap)
            if sel_df.empty:
                try:
                    sel_df = _tencent_provider.get_kline(sel_code, days=120)
                except Exception:
                    sel_df = pd.DataFrame()

        if not sel_df.empty and len(sel_df) >= 3:
            sel_analysis, sel_enriched = analyze_stock(
                sel_df,
                symbol=sel_code,
                name=sel_name,
                params=req.strategy,
                sector=sel_sector,
                hot_rank=sel_rank,
            )
            if sel_analysis.all_b_points:
                to_archive.extend(sel_analysis.all_b_points)

            has_tr = "turnover_rate" in sel_enriched.columns
            last_idx = int(sel_enriched.index[-1])
            last_bar = _serialize_enriched_bar(last_idx, sel_enriched.iloc[-1], has_tr)

            date_to_idx = {str(r["date"])[:10]: int(i) for i, r in sel_enriched.iterrows()}
            merged_bp: dict[str, dict] = {}
            for archived in _accumulator_store.list_b_point_history(source=req.source, symbol=sel_code, limit=100):
                bd = archived["buy_date"]
                merged_bp[bd] = {
                    **archived,
                    "origin_idx": date_to_idx.get(archived.get("origin_date") or ""),
                    "launch_start_idx": date_to_idx.get(archived.get("launch_start_date") or ""),
                    "launch_end_idx": date_to_idx.get(archived.get("launch_end_date") or ""),
                    "buy_idx": date_to_idx.get(bd),
                }
            for cur_bp in sel_analysis.all_b_points:
                merged_bp[cur_bp["buy_date"]] = cur_bp
            b_point_history = sorted(merged_bp.values(), key=lambda x: x["buy_date"], reverse=True)

            bench_df = None
            if req.source == "live":
                try:
                    _, bench_code = get_board_and_benchmark(sel_code, sel_name)
                    cached_bench = _tencent_provider._read_cache(f"idx_{bench_code.lower()}_45")
                    if isinstance(cached_bench, list) and cached_bench:
                        bench_df = pd.DataFrame(cached_bench)
                except Exception:
                    bench_df = None
            anomaly = evaluate_stock_anomaly(sel_df, bench_df, symbol=sel_code, name=sel_name)

            sel_intraday = None
            if req.include_intraday:
                if req.source == "sample":
                    b_idx = sel_analysis.signal.buy_idx if (sel_analysis.signal and sel_analysis.signal.buy_idx is not None) else None
                    sel_intraday = _sample_provider.get_intraday(sel_code, bar_idx=b_idx)
                else:
                    try:
                        intra_cand = _tencent_provider.get_intraday(sel_code)
                        if intra_cand.get("ticks"):
                            sel_intraday = intra_cand
                    except Exception:
                        sel_intraday = None

            selected_payload = {
                "symbol": sel_code,
                "quote": sel_snap or {},
                "last_bar": last_bar,
                "bar_count": len(sel_enriched),
                "analysis": sel_analysis.model_dump(),
                "b_point_history": b_point_history,
                "anomaly": anomaly.model_dump(),
                "intraday": sel_intraday,
            }

    if to_archive:
        try:
            _accumulator_store.upsert_b_points(to_archive, source=req.source)
        except Exception:
            pass

    archive_summary = _accumulator_store.get_b_point_history_summary(source=req.source)

    return {
        "source": req.source,
        "updated_at": time.strftime("%H:%M:%S"),
        "market_active": _tencent_provider._is_active_trading_session(),
        "counts": counts if capped_items else None,
        "b_point_archive_count": archive_summary["total"],
        "items": tick_rows,
        "selected": selected_payload,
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


def _load_benchmarks() -> dict[str, object]:
    out = {}
    for bcode in ("sh000001", "sz399001", "sz399006", "sh000688"):
        try:
            out[bcode] = _tencent_provider.get_index_kline(bcode, days=45)
        except Exception:
            out[bcode] = None
    return out


# ============================================================
# 1.1.2 异动监控（龙虎榜异动 / 监管异动 / 严重异动）
# ============================================================
@app.get("/api/anomalies")
def api_anomalies(limit: int = 36):
    limit = max(10, min(60, limit))
    try:
        snapshot = _tencent_provider.get_market_snapshot()
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"拉取全市场快照失败: {exc}")

    # Pick high-intensity candidates across 1d gainers, 5d/10d surges, high amplitude, high turnover
    cands_map: dict[str, dict] = {}
    for group in (
        sorted(snapshot, key=lambda x: abs(x["pct_chg"]), reverse=True)[:18],
        sorted(snapshot, key=lambda x: abs(x["pct_5d"]), reverse=True)[:16],
        sorted(snapshot, key=lambda x: abs(x["pct_10d"]), reverse=True)[:14],
        sorted(snapshot, key=lambda x: x["amplitude_pct"], reverse=True)[:10],
        sorted(snapshot, key=lambda x: x["turnover_rate"], reverse=True)[:10],
    ):
        for item in group:
            if item["symbol"] not in cands_map and len(cands_map) < limit:
                cands_map[item["symbol"]] = item

    benchmarks = _load_benchmarks()
    ths_meta = _tencent_provider.get_ths_hot_meta_map()
    evaluated: list[dict] = []

    def _eval_one(item: dict) -> Optional[dict]:
        sym = item["symbol"]
        try:
            kdf = _tencent_provider.get_kline(sym, days=45)
            if kdf.empty or len(kdf) < 3:
                return None
            _, bcode = get_board_and_benchmark(sym, item["name"])
            rep = evaluate_stock_anomaly(kdf, benchmarks.get(bcode), symbol=sym, name=item["name"])
            spark = [round(float(x), 2) for x in kdf["close"].tail(15).tolist()]
            t_info = ths_meta.get(sym) or {}
            ths_reason = (
                t_info.get("analyse_title")
                or ("+".join(t_info.get("concept_tags") or []) if t_info.get("concept_tags") else "")
                or "待接入归因"
            )
            return {
                "symbol": sym,
                "name": item["name"],
                "board_type": rep.board_type,
                "close": item["close"],
                "pct_chg": item["pct_chg"],
                "speed": item["speed"],
                "amplitude_pct": rep.amplitude_hl_l,
                "turnover_rate": item["turnover_rate"] or rep.turnover_rate,
                "pct_3d": rep.pct_3d,
                "pct_5d": rep.pct_5d,
                "pct_10d": rep.pct_10d,
                "pct_20d": rep.pct_20d,
                "float_mcap": item["float_mcap"],
                "main_net_inflow_yi": item["main_net_inflow_yi"],
                "is_consecutive": rep.is_consecutive_lu,
                "consecutive_days": rep.consecutive_lu_days,
                "industry": "--",
                "reason_placeholder": ths_reason,
                "same_concept_lu": "--",
                "same_concept_up": "--",
                "highest_level": rep.highest_level,
                "highest_label": rep.highest_label,
                "nearest_gap_pct": rep.nearest_gap_pct,
                "nearest_gap_desc": rep.nearest_gap_desc,
                "lhb": rep.lhb.model_dump(),
                "regulatory": rep.regulatory.model_dump(),
                "severe": rep.severe.model_dump(),
                "sparkline": spark,
            }
        except Exception:
            return None

    with ThreadPoolExecutor(max_workers=3) as ex:
        futs = [ex.submit(_eval_one, it) for it in cands_map.values()]
        for fut in as_completed(futs):
            res = fut.result()
            if res is not None:
                evaluated.append(res)

    lhb_list = [x for x in evaluated if x["lhb"]["triggered"] or x["lhb"]["near"]]
    reg_list = [x for x in evaluated if x["regulatory"]["triggered"] or x["regulatory"]["near"]]
    sev_list = [x for x in evaluated if x["severe"]["triggered"] or x["severe"]["near"]]

    lhb_list.sort(key=lambda x: (not x["lhb"]["triggered"], x["lhb"]["gap_pct"] or 999, -abs(x["pct_chg"])))
    reg_list.sort(key=lambda x: (not x["regulatory"]["triggered"], x["regulatory"]["gap_pct"] or 999, -abs(x["pct_3d"])))
    sev_list.sort(key=lambda x: (not x["severe"]["triggered"], x["severe"]["gap_pct"] or 999, -abs(x["pct_10d"])))

    return {
        "updated_at": time.strftime("%H:%M:%S"),
        "scanned": len(evaluated),
        "counts": {
            "lhb": len(lhb_list),
            "regulatory": len(reg_list),
            "severe": len(sev_list),
        },
        "lhb": lhb_list,
        "regulatory": reg_list,
        "severe": sev_list,
    }


# ============================================================
# 1.1.3 热门题材 & 概念（前28排行 + 板块成分股）
# ============================================================
@app.get("/api/sectors")
def api_sectors(board_type: Literal["hy2", "gn"] = "hy2", count: int = 28):
    count = max(5, min(50, count))
    try:
        items = _tencent_provider.get_sector_rank(board_type=board_type, count=count)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"拉取热门板块失败: {exc}")
    return {
        "board_type": board_type,
        "updated_at": time.strftime("%H:%M:%S"),
        "items": items,
    }


@app.get("/api/sectors/{board_code}/stocks")
def api_sector_stocks(board_code: str, limit: int = 40):
    code = board_code.strip()
    if not BOARD_CODE_RE.fullmatch(code):
        raise HTTPException(status_code=400, detail="板块代码格式无效")
    limit = max(10, min(100, limit))
    try:
        stocks = _tencent_provider.get_sector_constituents(code, count=limit)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"拉取板块成分股失败: {exc}")

    # Annotate quick single-day anomaly tag & backfill pct_3d from local SQLite history (0ms!)
    enriched = []
    for s in stocks:
        flags = []
        if abs(s["pct_chg"]) >= 9.8:
            flags.append("涨停/大涨")
        if s["amplitude_pct"] >= 15.0:
            flags.append("高振幅异动")
        if s["turnover_rate"] >= 20.0:
            flags.append("高换手异动")
        pct_3d = None
        try:
            hdf = _tencent_provider.history_store.get_final_bars(s["symbol"], limit=6)
            if len(hdf) >= 4:
                base_c = float(hdf.iloc[-4]["close"])
                cur_c = float(s.get("close") or hdf.iloc[-1]["close"])
                if base_c > 0 and cur_c > 0:
                    pct_3d = round((cur_c - base_c) / base_c * 100.0, 2)
        except Exception:
            pct_3d = None
        enriched.append(
            {
                **s,
                "pct_3d": pct_3d,
                "is_consecutive": False,
                "anomaly_tag": " / ".join(flags) if flags else "正常",
            }
        )
    return {"board_code": code, "total": len(enriched), "items": enriched}


@app.get("/api/stock/{symbol}/mini")
def api_stock_mini(symbol: str, source: Literal["live", "sample"] = "live"):
    """Compact payload for universal hover preview: today's intraday + 5-day K-line & turnover."""
    code = symbol.strip()
    if not SYMBOL_RE.fullmatch(code):
        raise HTTPException(status_code=400, detail="股票代码格式无效，请输入6位数字A股代码")

    if source == "sample":
        kdf = _sample_provider.get_kline(code)
        intra = _sample_provider.get_intraday(code)
        name = code
    else:
        try:
            kdf = _tencent_provider.get_kline(code, days=10)
        except Exception:
            kdf = _sample_provider.get_kline(code)
        try:
            intra = _tencent_provider.get_intraday(code)
        except Exception:
            intra = {"symbol": code, "date": "", "prev_close": 0.0, "ticks": []}
        try:
            name = _tencent_provider.get_stock_name(code)
        except Exception:
            name = code

    kline5 = []
    if kdf is not None and not kdf.empty:
        tail = kdf.tail(5)
        for _, row in tail.iterrows():
            kline5.append(
                {
                    "date": str(row.get("date", ""))[:10],
                    "open": round(float(row.get("open") or 0), 2),
                    "high": round(float(row.get("high") or 0), 2),
                    "low": round(float(row.get("low") or 0), 2),
                    "close": round(float(row.get("close") or 0), 2),
                    "volume": float(row.get("volume") or 0),
                    "pct_chg": round(float(row.get("pct_chg") or 0), 2),
                    "turnover_rate": round(float(row.get("turnover_rate") or 0), 2),
                }
            )
    return {
        "symbol": code,
        "name": name,
        "intraday": intra,
        "kline5": kline5,
    }


@app.get("/api/stock/{symbol}/intraday-day")
def api_stock_intraday_day(
    symbol: str,
    date: str,
    source: Literal["live", "sample"] = "live",
):
    """Fetch real 1-min / 15-min intraday ticks for any clicked historical K-line date."""
    code = symbol.strip()
    dt = date.strip()[:10]
    if not SYMBOL_RE.fullmatch(code):
        raise HTTPException(status_code=400, detail="股票代码格式无效，请输入6位数字A股代码")
    if not TRAINER_DAY_RE.fullmatch(dt):
        raise HTTPException(status_code=400, detail="日期格式无效，需为 YYYY-MM-DD")

    if source == "sample":
        intra = _sample_provider.get_intraday(code)
        return {**intra, "date": dt, "granularity": 1, "is_historical": True}

    # Resolve prev_close & daily bar turnover for that exact date from K-line
    prev_close = 0.0
    day_turnover_rate = 0.0
    try:
        kdf = _tencent_provider.get_kline(code, days=90)
        if kdf is not None and not kdf.empty:
            dates_col = kdf["date"].astype(str).str.slice(0, 10).tolist()
            if dt in dates_col:
                idx = dates_col.index(dt)
                day_turnover_rate = round(float(kdf.iloc[idx].get("turnover_rate") or 0.0), 2)
                if idx > 0:
                    prev_close = round(float(kdf.iloc[idx - 1]["close"]), 2)
                else:
                    prev_close = round(float(kdf.iloc[idx]["open"]), 2)
    except Exception:
        pass

    # If requesting latest live day, use get_intraday directly
    live_intra = _tencent_provider.get_intraday(code)
    if live_intra.get("date") == dt and live_intra.get("ticks"):
        return {
            **live_intra,
            "turnover_rate": day_turnover_rate,
            "granularity": 1,
            "is_historical": False,
        }

    # Otherwise fetch historical 1-min (period=61) -> 15-min (period=41) via THS annual pack
    tx_sym = _tencent_provider._to_tx_code(code)
    gran = 1
    raw_bars = _trainer_service.get_ths_intraday_day(tx_sym, dt, period=61).get("bars") or []
    if len(raw_bars) < 20:
        b15 = _trainer_service.get_ths_intraday_day(tx_sym, dt, period=41).get("bars") or []
        if len(b15) >= 8:
            raw_bars = b15
            gran = 15
    if not raw_bars:
        for sc in (1, 5, 15):
            sm = _trainer_service.get_sina_min(tx_sym, scale=sc).get("days", {}).get(dt) or []
            if len(sm) >= 8:
                raw_bars = sm
                gran = sc
                break

    ticks: list[dict] = []
    cum_pv = 0.0
    cum_v = 0.0
    for b in raw_bars:
        mm = int(b[0])
        px = round(float(b[4]), 2)
        vol_hands = int(round(float(b[5]) / 100.0))
        if prev_close <= 0:
            prev_close = round(float(b[1]), 2) or px
        cum_pv += px * max(1.0, float(vol_hands))
        cum_v += max(1.0, float(vol_hands))
        avg_px = round(cum_pv / cum_v, 2)
        ticks.append(
            {
                "time": f"{mm // 60:02d}:{mm % 60:02d}",
                "price": px,
                "avg_price": avg_px,
                "volume": max(0, vol_hands),
                "pct_chg": round((px - prev_close) / prev_close * 100.0, 2) if prev_close > 0 else 0.0,
            }
        )

    surges = detect_surges_from_intraday_ticks(ticks, prev_close) if gran == 1 else []
    return {
        "symbol": code,
        "date": dt,
        "prev_close": round(prev_close, 2),
        "turnover_rate": day_turnover_rate,
        "granularity": gran,
        "data_source": f"同花顺历史{gran}分钟分时" if ticks else "暂无该日分时",
        "is_historical": True,
        "ticks": ticks,
        "surges": surges,
    }


# ============================================================
# 1.1.5 最近多板（全市场同花顺每日涨停池/炸板池聚合 + K线核验）
# ============================================================
@app.get("/api/multi-board")
def api_multi_board(
    window_days: int = 5,
    min_boards: int = 3,
    mode: Literal["limit_up", "touched", "pct_996"] = "limit_up",
    match_op: Literal["gte", "eq"] = "gte",
    exclude_st_bj: bool = True,
):
    window_days = max(3, min(20, window_days))
    min_boards = max(2, min(window_days, min_boards))
    try:
        snapshot = _tencent_provider.get_market_snapshot()
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"拉取全市场快照失败: {exc}")

    snap_map = {x["symbol"]: x for x in snapshot}
    ind_map = {x["symbol"]: x["industry"] for x in _get_stock_search_index()}
    ths_meta = _tencent_provider.get_ths_hot_meta_map()

    def _is_excluded(sym: str, name: str) -> bool:
        if not exclude_st_bj:
            return False
        if "ST" in (name or "").upper():
            return True
        if sym.startswith(("8", "4", "92")):
            return True
        return False

    # 1) Fetch THS official daily limit-up + open-limit (炸板) pools over exact last `window_days` trading days
    trading_dates = _tencent_provider.get_recent_trading_dates(window_days)
    lu_dates: dict[str, set[str]] = defaultdict(set)
    touched_dates: dict[str, set[str]] = defaultdict(set)
    pool_reason: dict[str, str] = {}
    pool_name: dict[str, str] = {}
    pool_has_data = False

    def _fetch_pool_day(d8: str) -> dict:
        try:
            return _tencent_provider.get_ths_daily_limit_pools(d8)
        except Exception:
            return {"date": d8, "limit_up": [], "open_limit": []}

    with ThreadPoolExecutor(max_workers=4) as ex:
        day_pools = list(ex.map(_fetch_pool_day, trading_dates))

    for dp in day_pools:
        d8 = str(dp.get("date") or "")
        for it in dp.get("limit_up") or []:
            if it.get("is_new"):
                continue
            sym = it["symbol"]
            nm = it.get("name") or ""
            pool_has_data = True
            lu_dates[sym].add(d8)
            touched_dates[sym].add(d8)
            if nm:
                pool_name[sym] = nm
            if it.get("reason"):
                pool_reason[sym] = it["reason"]
        for it in dp.get("open_limit") or []:
            if it.get("is_new"):
                continue
            sym = it["symbol"]
            nm = it.get("name") or ""
            pool_has_data = True
            touched_dates[sym].add(d8)
            if nm and sym not in pool_name:
                pool_name[sym] = nm
            if it.get("reason") and sym not in pool_reason:
                pool_reason[sym] = it["reason"]

    benchmarks = _load_benchmarks()
    hits: list[dict] = []

    def _fast_anomaly_from_snap(item: dict, sym: str, name: str) -> tuple[str, str]:
        is_20 = sym.startswith(("300", "301", "688", "689"))
        is_bj = sym.startswith(("8", "4", "92"))
        if item["pct_10d"] >= 95.0:
            return "SEVERE", "疑似严重异动"
        reg_line = 30.0 if (is_20 or is_bj) else 20.0
        if item["pct_5d"] >= reg_line * 1.15:
            return "REGULATORY", "疑似监管异动"
        amp_line = 30.0 if (is_20 or is_bj) else 15.0
        tr_line = 30.0 if is_20 else 20.0
        if abs(item["pct_chg"]) >= (15.0 if (is_20 or is_bj) else 9.5) or item["amplitude_pct"] >= amp_line or item["turnover_rate"] >= tr_line:
            return "LHB", "龙虎榜异动"
        return "NONE", "正常"

    def _build_hit_from_kdf(
        sym: str,
        item: dict,
        kdf,
        *,
        boards_override: Optional[int] = None,
        consec_override: Optional[int] = None,
        board_tags: Optional[list[str]] = None,
    ) -> dict:
        name = item["name"]
        t_info = ths_meta.get(sym) or {}
        ths_reason = (
            pool_reason.get(sym)
            or t_info.get("analyse_title")
            or ("+".join(t_info.get("concept_tags") or []) if t_info.get("concept_tags") else "")
            or "待接入归因"
        )
        spark: list[float] = []
        pct_3d = 0.0
        pct_5d = item["pct_5d"]
        pct_10d = item["pct_10d"]
        pct_20d = item["pct_20d"]
        anom_level, anom_label = _fast_anomaly_from_snap(item, sym, name)
        consec = consec_override or 0

        if kdf is not None and not kdf.empty and len(kdf) >= 3:
            try:
                _, bcode = get_board_and_benchmark(sym, name)
                anom = evaluate_stock_anomaly(kdf, benchmarks.get(bcode), symbol=sym, name=name)
                anom_level = anom.highest_level
                anom_label = anom.highest_label
                pct_3d = anom.pct_3d
                pct_5d = anom.pct_5d
                pct_10d = anom.pct_10d
                pct_20d = anom.pct_20d
                if consec_override is None:
                    consec = anom.consecutive_lu_days
                spark = [round(float(x), 2) for x in kdf["close"].tail(15).tolist()]
            except Exception:
                pass

        return {
            "symbol": sym,
            "name": name,
            "close": item["close"],
            "pct_chg": item["pct_chg"],
            "speed": item["speed"],
            "amplitude_pct": item["amplitude_pct"],
            "turnover_rate": item["turnover_rate"],
            "float_mcap": item["float_mcap"],
            "main_net_inflow_yi": item["main_net_inflow_yi"],
            "boards_in_window": boards_override if boards_override is not None else 0,
            "window_days": window_days,
            "board_dates": board_tags or [],
            "is_consecutive": consec >= 2,
            "consecutive_days": consec,
            "pct_3d": pct_3d,
            "pct_5d": pct_5d,
            "pct_10d": pct_10d,
            "pct_20d": pct_20d,
            "sparkline": spark,
            "industry": ind_map.get(sym) or "--",
            "reason_placeholder": ths_reason,
            "same_concept_lu": "--",
            "same_concept_up": "--",
            "anomaly_level": anom_level,
            "anomaly_label": anom_label,
        }

    # Path A: Full-market THS daily limit-up / touched pool exact count (covers all 5,500 A-shares!)
    if pool_has_data and mode in ("limit_up", "touched"):
        target_map = touched_dates if mode == "touched" else lu_dates
        matched_rows: list[tuple[str, int, int, list[str], dict]] = []
        for sym, dset in target_map.items():
            cnt = len(dset)
            if match_op == "eq":
                if cnt != min_boards:
                    continue
            else:
                if cnt < min_boards:
                    continue
            item = snap_map.get(sym)
            if item is None:
                continue  # skip suspended / delisted stocks absent from active market snapshot
            name = item["name"] or pool_name.get(sym) or sym
            if _is_excluded(sym, name):
                continue

            # Trailing consecutive closed limit-up days
            consec = 0
            sym_lu = lu_dates.get(sym, set())
            for d8 in reversed(trading_dates):
                if d8 in sym_lu:
                    consec += 1
                else:
                    break
            tags = [f"{d8[4:6]}-{d8[6:8]}({'封' if d8 in sym_lu else '炸'})" for d8 in sorted(dset)]
            matched_rows.append((sym, cnt, consec, tags, item))

        matched_rows.sort(key=lambda r: (-r[1], -r[2], -r[4]["pct_10d"], -r[4]["pct_5d"]))

        # Pull local SQLite bars in 0ms for all matched stocks; warm missing top-15 K-lines asynchronously
        kline_map: dict[str, object] = {}
        need_fetch: list[str] = []
        for idx_r, (sym, _, _, _, _) in enumerate(matched_rows):
            try:
                hdf = _tencent_provider.history_store.get_final_bars(sym, limit=30)
                if hdf is not None and len(hdf) >= 10:
                    kline_map[sym] = hdf
                elif idx_r < 15:
                    need_fetch.append(sym)
            except Exception:
                if idx_r < 15:
                    need_fetch.append(sym)

        if need_fetch and not os.getenv("PYTEST_CURRENT_TEST"):
            def _bg_warm_mb(syms: list[str]) -> None:
                for s in syms:
                    try:
                        _tencent_provider.get_kline(s, days=35)
                    except Exception:
                        continue

            threading.Thread(target=_bg_warm_mb, args=(need_fetch,), name="mzxstock-mb-warm", daemon=True).start()

        for sym, cnt, consec, tags, item in matched_rows:
            hits.append(
                _build_hit_from_kdf(
                    sym,
                    item,
                    kline_map.get(sym),
                    boards_override=cnt,
                    consec_override=consec,
                    board_tags=tags,
                )
            )
    else:
        # Path B: `pct_996` mode (or fallback if THS pools unavailable) — widened multi-horizon candidate pool
        cand_map: dict[str, dict] = {}
        # Seed with all stocks that touched limit-up at least once in window
        for sym in touched_dates.keys():
            if sym in snap_map and not _is_excluded(sym, snap_map[sym]["name"]):
                cand_map[sym] = snap_map[sym]
        for group in (
            sorted(snapshot, key=lambda x: x["pct_10d"], reverse=True)[:80],
            sorted(snapshot, key=lambda x: x["pct_5d"], reverse=True)[:80],
            sorted(snapshot, key=lambda x: x["pct_chg"], reverse=True)[:40],
        ):
            for it in group:
                if _is_excluded(it["symbol"], it["name"]):
                    continue
                if it["symbol"] not in cand_map and len(cand_map) < 160:
                    cand_map[it["symbol"]] = it

        def _check_one(item: dict) -> Optional[dict]:
            sym = item["symbol"]
            try:
                kdf = _tencent_provider.get_kline(sym, days=max(45, window_days + 25))
                mb = detect_recent_multi_board(
                    kdf,
                    symbol=sym,
                    name=item["name"],
                    window_days=window_days,
                    min_boards=min_boards,
                    mode=mode,
                    match_op=match_op,
                )
                if mb is None:
                    return None
                return _build_hit_from_kdf(
                    sym,
                    item,
                    kdf,
                    boards_override=mb["boards_in_window"],
                    consec_override=mb["consecutive_days"],
                )
            except Exception:
                return None

        with ThreadPoolExecutor(max_workers=4) as ex:
            futs = [ex.submit(_check_one, c) for c in cand_map.values()]
            for fut in as_completed(futs):
                res = fut.result()
                if res is not None:
                    hits.append(res)

    hits.sort(key=lambda x: (-x["boards_in_window"], -x["consecutive_days"], -x["pct_10d"], -x["pct_5d"]))
    return {
        "updated_at": time.strftime("%H:%M:%S"),
        "date_range": f"{trading_dates[0]}~{trading_dates[-1]}" if trading_dates else "",
        "window_days": window_days,
        "min_boards": min_boards,
        "match_op": match_op,
        "mode": mode,
        "exclude_st_bj": exclude_st_bj,
        "source_engine": "同花顺全市场涨停/炸板池" if (pool_has_data and mode in ("limit_up", "touched")) else "全市场K线宽池扫描",
        "total": len(hits),
        "items": hits,
    }


# ============================================================
# 1.1.4 资金情绪总览
# ============================================================
@app.get("/api/sentiment")
def api_sentiment(force: bool = False):
    try:
        data = _tencent_provider.get_sentiment_summary(force=force)
        data["updated_at"] = data.get("updated_at") or time.strftime("%H:%M:%S")
        return data
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"拉取资金情绪数据失败: {exc}")


# ============================================================
# 1.1.6 预设买点预警评估
# ============================================================
class PresetAlertRule(BaseModel):
    name: str = Field(default="龙头首阴低吸买点", max_length=40)
    min_pct_chg: float = Field(default=-5.0, ge=-30.0, le=30.0)
    max_pct_chg: float = Field(default=3.0, ge=-30.0, le=30.0)
    max_turnover_rate: float = Field(default=15.0, ge=0.5, le=100.0)
    min_amplitude_pct: float = Field(default=5.0, ge=0.0, le=40.0)
    min_sector_pct: float = Field(default=1.5, ge=-10.0, le=20.0)
    max_float_mcap: float = Field(default=300.0, ge=5.0, le=99999.0)


class AlertsEvaluateRequest(BaseModel):
    rules: list[PresetAlertRule] = Field(default_factory=lambda: [PresetAlertRule()])
    use_strategy_filter: bool = False
    strategy: StrategyParams = Field(default_factory=StrategyParams)


@app.post("/api/alerts/evaluate")
def api_alerts_evaluate(req: AlertsEvaluateRequest):
    try:
        hot_sectors = _tencent_provider.get_sector_rank("hy2", count=10)
        top_sector_pct = max((s["pct_chg"] for s in hot_sectors), default=0.0)
        snapshot = _tencent_provider.get_market_snapshot()
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"拉取预警行情失败: {exc}")

    # Active high-momentum universe (5-day gainers >= 10% or high turnover leaders)
    leaders = [
        x for x in snapshot
        if (x["pct_5d"] >= 10.0 or x["pct_10d"] >= 15.0) and not x["is_st"] and x["close"] > 0
    ]

    matches: list[dict] = []
    for rule in req.rules[:8]:
        sector_ok = top_sector_pct >= rule.min_sector_pct
        for st in leaders:
            if not (rule.min_pct_chg <= st["pct_chg"] <= rule.max_pct_chg):
                continue
            if st["turnover_rate"] > rule.max_turnover_rate or st["turnover_rate"] <= 0:
                continue
            if st["amplitude_pct"] < rule.min_amplitude_pct:
                continue
            if st["float_mcap"] > rule.max_float_mcap:
                continue
            matches.append(
                {
                    "rule_name": rule.name,
                    "rule_spec": {
                        **rule.model_dump(),
                        "use_strategy_filter": req.use_strategy_filter,
                    },
                    "symbol": st["symbol"],
                    "name": st["name"],
                    "close": st["close"],
                    "pct_chg": st["pct_chg"],
                    "speed": st["speed"],
                    "amplitude_pct": st["amplitude_pct"],
                    "turnover_rate": st["turnover_rate"],
                    "float_mcap": st["float_mcap"],
                    "pct_5d": st["pct_5d"],
                    "main_net_inflow_yi": st["main_net_inflow_yi"],
                    "sector_hot_ok": sector_ok,
                    "top_sector_pct": top_sector_pct,
                    "hit_reason": (
                        f"5日强势(+{st['pct_5d']:.1f}%)回调至 {st['pct_chg']:+.2f}%，"
                        f"换手 {st['turnover_rate']:.1f}% ≤ {rule.max_turnover_rate}%，"
                        f"振幅 {st['amplitude_pct']:.1f}% ≥ {rule.min_amplitude_pct}%"
                    ),
                }
            )

    matches.sort(key=lambda x: (-x["pct_5d"], x["turnover_rate"]))
    # Optional cross-filter using Screener's 体感参数 (off by default per spec)
    if req.use_strategy_filter and matches:
        filtered: list[dict] = []
        for m in matches[:24]:
            try:
                kdf = _tencent_provider.get_kline(m["symbol"], days=45)
                if len(kdf) < 12:
                    continue
                res, _ = analyze_stock(kdf, symbol=m["symbol"], name=m["name"], params=req.strategy)
                if res.status in ("BUY_SIGNAL", "CANDIDATE", "WATCH"):
                    m["hit_reason"] += f" | 体感参数命中: {res.status_label}"
                    m["strategy_status"] = res.status_label
                    filtered.append(m)
            except Exception:
                continue
        matches = filtered

    return {
        "updated_at": time.strftime("%H:%M:%S"),
        "top_sector": hot_sectors[0] if hot_sectors else None,
        "price_cage_note": "同花顺短线精灵「突破价格笼子」秒级逐笔流暂为占位（待接国内券商/逐笔行情源），当前已启用预设买点定时扫描提醒。",
        "use_strategy_filter": req.use_strategy_filter,
        "total": len(matches),
        "items": matches[:60],
    }


# ============================================================
# V2 SPRINT 1: 策略中枢 (独立页 · ①龙头首阴三层池 + 股/金 2x2 象限 + X3买前风控)
# ============================================================
class V2HubRequest(BaseModel):
    source: Literal["sample", "live"] = "live"
    regime_days: Literal[3, 5] = 5
    strategy: StrategyParams = Field(default_factory=StrategyParams)


@app.post("/api/v2/hub")
def api_v2_hub(req: V2HubRequest):
    pool, actual_source, notice = _load_dataset_pool(req.source, req.strategy.hot_rank_top_n)

    ths_meta: dict[str, dict] = {}
    benchmarks: dict[str, object] = {}
    sentiment_data: Optional[dict] = None
    hot_sectors_top: list[dict] = []
    hot_sector_names: set[str] = set()

    if actual_source == "live":
        ths_meta = _tencent_provider.get_ths_hot_meta_map()
        benchmarks = _load_benchmarks()
        try:
            sentiment_data = _tencent_provider.get_sentiment_summary()
        except Exception:
            sentiment_data = None
        try:
            hy_top = _tencent_provider.get_sector_rank("hy2", count=10)
            gn_top = _tencent_provider.get_sector_rank("gn", count=10)
            for s in hy_top[:8]:
                if s.get("pct_chg", 0) >= 1.5 or s.get("main_net_inflow_yi", 0) >= 5.0:
                    hot_sector_names.add(s["name"])
            for s in gn_top[:8]:
                if s.get("pct_chg", 0) >= 2.0 or s.get("main_net_inflow_yi", 0) >= 5.0:
                    hot_sector_names.add(s["name"])
            hot_sectors_top = hy_top[:6]
        except Exception:
            hot_sectors_top = []
    else:
        hot_sector_names = {"水产/玄学", "算力/AI", "消费电子"}

    regime = compute_market_regime(sentiment_data, window_days=req.regime_days)

    plugins = get_active_plugins()
    candidates: list[dict] = []
    for symbol, name, sector, hot_rank, df in pool:
        _, bcode = get_board_and_benchmark(symbol, name)
        bench_df = benchmarks.get(bcode) if actual_source == "live" else None
        t_info = ths_meta.get(symbol)
        for plugin in plugins:
            cand = plugin.evaluate(
                df,
                symbol=symbol,
                name=name,
                params=req.strategy,
                sector=sector,
                hot_rank=hot_rank,
                ths_info=t_info,
                bench_df=bench_df,  # type: ignore[arg-type]
                hot_sector_names=hot_sector_names,
            )
            if cand is not None:
                candidates.append(cand.model_dump())

    tier_order = {"BUYABLE": 0, "OPTIONAL": 1, "WATCH": 2}
    candidates.sort(
        key=lambda c: (
            tier_order.get(c["tier"], 9),
            -float(c.get("score") or 0.0),
            c.get("hot_rank") or 999,
        )
    )

    tiers: dict[str, list[dict]] = {"BUYABLE": [], "OPTIONAL": [], "WATCH": []}
    high_risk_cnt = 0
    for c in candidates:
        tiers.setdefault(c["tier"], []).append(c)
        if c.get("highest_risk") == "HIGH":
            high_risk_cnt += 1

    # Persist daily regime & X1 tiered pool snapshot into v2 SQLite accumulator (live mode)
    trade_date = regime.get("date") or (candidates[0]["latest_date"] if candidates else "")
    if actual_source == "live" and trade_date:
        try:
            _accumulator_store.log_daily_regime(regime)
            _accumulator_store.log_daily_pool(trade_date, regime["quadrant"], candidates)
        except Exception:
            pass

    hot_source = (
        "同花顺实时热榜"
        if any(str(c.get("sector", "")).startswith("同花顺") for c in candidates)
        else ("内置样本" if actual_source == "sample" else "腾讯资金热榜(兜底)")
    )

    payload = {
        "updated_at": time.strftime("%H:%M:%S"),
        "source": actual_source,
        "hot_source": hot_source,
        "notice": notice,
        "regime": regime,
        "strategies": list_strategy_slots(),
        "hot_sectors_top": hot_sectors_top,
        "counts": {
            "BUYABLE": len(tiers["BUYABLE"]),
            "OPTIONAL": len(tiers["OPTIONAL"]),
            "WATCH": len(tiers["WATCH"]),
            "HIGH_RISK": high_risk_cnt,
            "TOTAL": len(candidates),
        },
        "tiers": tiers,
        "accumulator_stats": _accumulator_store.get_stats(),
    }
    if actual_source == "live" and not _v2_monitor._frozen_date:
        try:
            _v2_monitor.freeze_pool(hub_payload=payload)
        except Exception:
            pass
    return payload


# ============================================================
# V2 SPRINT 2: X2 盘中三色买点监控、资金猛拉留痕与 Webhook 推送口
# ============================================================
@app.get("/api/v2/intraday/state")
def api_v2_intraday_state():
    return _v2_monitor.get_state()


@app.post("/api/v2/intraday/freeze")
def api_v2_intraday_freeze(req: V2HubRequest):
    hub_data = api_v2_hub(req)
    state = _v2_monitor.freeze_pool(hub_payload=hub_data)
    if req.source == "live":
        try:
            _v2_monitor.poll_once()
            state = _v2_monitor.get_state()
        except Exception:
            pass
    return state


@app.get("/api/v2/intraday/chart/{symbol}")
def api_v2_intraday_chart(symbol: str, source: Literal["live", "sample"] = "live"):
    code = symbol.strip()
    if not SYMBOL_RE.fullmatch(code):
        raise HTTPException(status_code=400, detail="股票代码格式无效，请输入6位数字A股代码")

    if source == "sample":
        intraday = _sample_provider.get_intraday(code)
        name = code
        for s in _sample_provider.get_hot_stocks(100):
            if s.symbol == code:
                name = s.name
                break
    else:
        intraday = {"symbol": code, "date": "", "prev_close": 0.0, "ticks": []}
        for provider in (_tencent_provider, _akshare_provider):
            try:
                cand = provider.get_intraday(code)
                if cand.get("ticks"):
                    intraday = cand
                    break
            except Exception:
                continue
        name = _tencent_provider.get_stock_name(code)

    ticks = intraday.get("ticks") or []
    prev_close = float(intraday.get("prev_close") or 0.0)
    trade_date = str(intraday.get("date") or "")

    # Merge live-captured SQLite surges + 1-minute intraday replay surges (deduped by HH:MM)
    live_surges = (
        _accumulator_store.get_surge_events_by_date(trade_date, symbol=code)
        if trade_date
        else []
    )
    replay_surges = detect_surges_from_intraday_ticks(ticks, prev_close)
    merged_surges: list[dict] = []
    seen_min: set[str] = set()
    for s in live_surges:
        hm = str(s.get("event_time") or "")[:5]
        if hm:
            seen_min.add(hm)
        merged_surges.append({**s, "source": "live_5s"})
    for s in replay_surges:
        hm = str(s.get("event_time") or "")[:5]
        if hm and hm not in seen_min:
            seen_min.add(hm)
            merged_surges.append(s)
    merged_surges.sort(key=lambda x: str(x.get("event_time") or ""))

    signals = [
        s
        for s in (_accumulator_store.get_signals_by_date(trade_date, limit=100) if trade_date else [])
        if s["symbol"] == code
    ]
    bands = PriceBands()
    price_levels = bands.compute_prices(prev_close)

    return {
        "symbol": code,
        "name": name,
        "date": trade_date,
        "prev_close": round(prev_close, 2),
        "data_source": intraday.get("data_source", "内置样本" if source == "sample" else ""),
        "price_levels": price_levels,
        "ticks": ticks,
        "surges": merged_surges,
        "signals": signals,
    }


@app.get("/api/v2/webhook/config")
def api_v2_webhook_get():
    return _webhook_notifier.get_config().model_dump()


@app.post("/api/v2/webhook/config")
def api_v2_webhook_save(cfg: WebhookConfig):
    try:
        saved = _webhook_notifier.save_config(cfg)
        return saved.model_dump()
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/v2/webhook/test")
def api_v2_webhook_test(cfg: WebhookConfig):
    return _webhook_notifier.send_test(cfg)


# ============================================================
# V2 SPRINT 3: X3 买后持仓卖出建议 + T+1/3/5 自动结算 + 胜率归因看板
# ============================================================
class V2OpenPositionRequest(BaseModel):
    symbol: str = Field(..., min_length=6, max_length=6)
    name: str = Field(default="", max_length=40)
    buy_price: float = Field(..., gt=0, le=100000)
    buy_date: Optional[str] = Field(default=None, max_length=10)
    strategy_id: str = Field(default="01_first_yin", max_length=32)
    stop_loss_pct: float = Field(default=-7.5, ge=-20.0, le=-1.0)
    max_hold_days: int = Field(default=5, ge=1, le=30)
    signal_id: Optional[int] = None
    color: str = Field(default="", max_length=12)
    quadrant: str = Field(default="", max_length=8)
    notes: str = Field(default="", max_length=200)


class V2ClosePositionRequest(BaseModel):
    close_price: float = Field(..., gt=0, le=100000)
    close_reason: str = Field(default="手动平仓", max_length=120)
    close_date: Optional[str] = Field(default=None, max_length=10)


@app.get("/api/v2/positions")
def api_v2_positions_list(
    status: Optional[Literal["OPEN", "CLOSED"]] = None,
    source: Literal["live", "sample"] = "live",
):
    rows = _accumulator_store.list_positions(status=status, limit=80)
    open_syms = sorted({r["symbol"] for r in rows if r["status"] == "OPEN"})

    live_quotes: dict[str, dict] = {}
    if open_syms and source == "live":
        try:
            live_quotes = _tencent_provider.get_realtime_quotes_batch(open_syms, bypass_cache=True)
        except Exception:
            live_quotes = {}

    kline_map: dict[str, object] = {}
    for sym in open_syms:
        try:
            if source == "sample":
                kline_map[sym] = _sample_provider.get_kline(sym, days=30)
            else:
                kline_map[sym] = _tencent_provider.get_kline(sym, days=30)
        except Exception:
            kline_map[sym] = None

    enriched_open = []
    closed_rows = []
    sell_alerts = 0
    for r in rows:
        if r["status"] == "OPEN":
            advice = evaluate_position_exit(
                r,
                kline_map.get(r["symbol"]),  # type: ignore[arg-type]
                live_quote=live_quotes.get(r["symbol"]),
            )
            if advice["peak_price"] > float(r.get("peak_price") or 0.0):
                try:
                    _accumulator_store.update_position_peak(r["id"], advice["peak_price"])
                except Exception:
                    pass
            if advice["severity"] in ("HIGH", "MEDIUM"):
                sell_alerts += 1
            enriched_open.append({**r, "exit_advice": advice})
        else:
            closed_rows.append(r)

    return {
        "updated_at": time.strftime("%H:%M:%S"),
        "open_count": len(enriched_open),
        "closed_count": len(closed_rows),
        "sell_alert_count": sell_alerts,
        "open_positions": enriched_open,
        "closed_positions": closed_rows[:30],
    }


@app.post("/api/v2/positions")
def api_v2_positions_open(req: V2OpenPositionRequest):
    code = req.symbol.strip()
    if not SYMBOL_RE.fullmatch(code):
        raise HTTPException(status_code=400, detail="股票代码格式无效，请输入6位数字A股代码")
    name = req.name.strip()
    if not name:
        try:
            name = _tencent_provider.get_stock_name(code)
        except Exception:
            name = code
    pos_id = _accumulator_store.open_position(
        symbol=code,
        name=name,
        buy_price=req.buy_price,
        buy_date=req.buy_date,
        strategy_id=req.strategy_id,
        stop_loss_pct=req.stop_loss_pct,
        max_hold_days=req.max_hold_days,
        signal_id=req.signal_id,
        color=req.color,
        quadrant=req.quadrant,
        notes=req.notes,
    )
    return {"ok": True, "id": pos_id, "symbol": code, "name": name}


@app.post("/api/v2/positions/{pos_id}/close")
def api_v2_positions_close(pos_id: int, req: V2ClosePositionRequest):
    ok = _accumulator_store.close_position(
        pos_id,
        close_price=req.close_price,
        close_reason=req.close_reason,
        close_date=req.close_date,
    )
    if not ok:
        raise HTTPException(status_code=404, detail="持仓记录不存在或已平仓")
    return {"ok": True, "id": pos_id}


@app.delete("/api/v2/positions/{pos_id}")
def api_v2_positions_delete(pos_id: int):
    ok = _accumulator_store.delete_position(pos_id)
    if not ok:
        raise HTTPException(status_code=404, detail="持仓记录不存在")
    return {"ok": True, "id": pos_id}


@app.post("/api/v2/settlement/run")
def api_v2_settlement_run():
    res = _run_default_v2_settlement()
    return {
        "updated_at": time.strftime("%H:%M:%S"),
        **res,
    }


@app.get("/api/v2/analytics")
def api_v2_analytics(
    horizon: Literal["t1", "t3", "t5"] = "t3",
    days: int = 90,
):
    days = max(7, min(365, days))
    signals = _accumulator_store.get_all_signals(days=days, limit=500)
    data = build_winrate_analytics(signals, horizon=horizon)
    return {
        "updated_at": time.strftime("%H:%M:%S"),
        "days": days,
        "last_settled_date": _v2_monitor._last_settled_date,
        **data,
    }


# ============================================================
# TAB 9: K线双盲训练 (v2.3 · 后端同花顺主源 + 新浪兜底代理)
# ============================================================
@app.get("/trainer")
def trainer_page():
    return FileResponse(
        STATIC_DIR / "trainer" / "index.html",
        media_type="text/html; charset=utf-8",
        headers={"Cache-Control": "no-cache"},
    )


@app.get("/api/trainer/universe.js")
def api_trainer_universe_js():
    return Response(
        content=_trainer_service.get_universe_js(),
        media_type="application/javascript; charset=utf-8",
        headers={"Cache-Control": "public, max-age=86400"},
    )


@app.get("/api/trainer/daily/{sym}")
def api_trainer_daily(sym: str):
    code = sym.lower().strip()
    if not TRAINER_SYM_RE.fullmatch(code):
        raise HTTPException(status_code=400, detail="代码格式无效，需为 sh/sz/bj + 6位数字")
    return _trainer_service.get_daily(code)


@app.get("/api/trainer/intraday/{sym}")
def api_trainer_intraday(
    sym: str,
    day: str,
    period: int = 61,
):
    code = sym.lower().strip()
    if not TRAINER_SYM_RE.fullmatch(code):
        raise HTTPException(status_code=400, detail="代码格式无效，需为 sh/sz/bj + 6位数字")
    if not TRAINER_DAY_RE.fullmatch(day.strip()):
        raise HTTPException(status_code=400, detail="日期格式无效，需为 YYYY-MM-DD")
    if period not in (61, 41):
        raise HTTPException(status_code=400, detail="period 仅支持 61(1分钟) 或 41(15分钟)")
    return _trainer_service.get_ths_intraday_day(code, day.strip(), period=period)


@app.get("/api/trainer/sina-min/{sym}")
def api_trainer_sina_min(
    sym: str,
    scale: int = 1,
):
    code = sym.lower().strip()
    if not TRAINER_SYM_RE.fullmatch(code):
        raise HTTPException(status_code=400, detail="代码格式无效，需为 sh/sz/bj + 6位数字")
    if scale not in (1, 5, 15, 30, 60):
        raise HTTPException(status_code=400, detail="scale 仅支持 1/5/15/30/60")
    return _trainer_service.get_sina_min(code, scale=scale)


# ============================================================
# PACKAGE B: 股票代码/名称搜索 + 我的持仓增强视图 + 异步历史回测任务
# ============================================================
_STOCK_INDEX_CACHE: list[dict] = []


def _get_stock_search_index() -> list[dict]:
    global _STOCK_INDEX_CACHE
    if _STOCK_INDEX_CACHE:
        return _STOCK_INDEX_CACHE
    try:
        raw = json.loads(_trainer_service.universe_path.read_text(encoding="utf-8"))
        ind_names = raw.get("indNames") or []
        ind_arr = raw.get("ind") or []
        out = []
        for idx, item in enumerate(raw.get("list") or []):
            tx_sym, name = str(item[0]), str(item[1])
            code = tx_sym[2:] if len(tx_sym) == 8 else tx_sym
            ind_i = ind_arr[idx] if idx < len(ind_arr) else -1
            ind_name = ind_names[ind_i] if 0 <= ind_i < len(ind_names) else ""
            out.append({"symbol": code, "name": name, "industry": ind_name})
        _STOCK_INDEX_CACHE = out
    except Exception:
        _STOCK_INDEX_CACHE = []
    return _STOCK_INDEX_CACHE


@app.get("/api/stocks/search")
def api_stocks_search(q: str = "", limit: int = 12):
    query = q.strip().upper()
    if not query:
        return {"items": []}
    limit = max(1, min(30, limit))
    idx = _get_stock_search_index()
    exact: list[dict] = []
    prefix: list[dict] = []
    contains: list[dict] = []
    for item in idx:
        sym = item["symbol"]
        nm = item["name"].upper()
        if sym == query or nm == query:
            exact.append(item)
        elif sym.startswith(query) or nm.startswith(query):
            prefix.append(item)
        elif query in sym or query in nm:
            contains.append(item)
        if len(exact) + len(prefix) >= limit * 2:
            break
    return {"items": (exact + prefix + contains)[:limit]}


@app.get("/api/holdings/enriched")
def api_holdings_enriched(source: Literal["live", "sample"] = "live"):
    """Rich multi-board-style holdings list (sparkline, 3d/5d/10d/20d, industry, X3 real-time exit advice)."""
    rows = _accumulator_store.list_positions(limit=80)
    open_syms = sorted({r["symbol"] for r in rows if r["status"] == "OPEN"})

    live_quotes: dict[str, dict] = {}
    if open_syms and source == "live":
        try:
            live_quotes = _tencent_provider.get_realtime_quotes_batch(open_syms, bypass_cache=True)
        except Exception:
            live_quotes = {}

    # Industry lookup from local universe index (0ms!)
    ind_map = {x["symbol"]: x["industry"] for x in _get_stock_search_index()}

    open_items = []
    closed_items = []
    sell_alerts = 0
    for r in rows:
        sym = r["symbol"]
        if r["status"] != "OPEN":
            closed_items.append({**r, "industry": ind_map.get(sym, "--")})
            continue
        kdf = None
        try:
            kdf = _sample_provider.get_kline(sym) if source == "sample" else _tencent_provider.get_kline(sym, days=35)
        except Exception:
            kdf = None

        q = live_quotes.get(sym) or {}
        advice = evaluate_position_exit(r, kdf, live_quote=q)
        if advice["peak_price"] > float(r.get("peak_price") or 0.0):
            try:
                _accumulator_store.update_position_peak(r["id"], advice["peak_price"])
            except Exception:
                pass
        if advice["severity"] in ("HIGH", "MEDIUM"):
            sell_alerts += 1

        spark = []
        pct_3d = pct_5d = pct_10d = pct_20d = 0.0
        amplitude_pct = float(q.get("amplitude_pct") or 0.0)
        turnover_rate = float(q.get("turnover_rate") or 0.0)
        float_mcap = float(q.get("float_mcap") or 0.0)
        if kdf is not None and not kdf.empty:
            tail15 = kdf.tail(15)
            spark = [
                {
                    "o": round(float(b["open"]), 2),
                    "h": round(float(b["high"]), 2),
                    "l": round(float(b["low"]), 2),
                    "c": round(float(b["close"]), 2),
                }
                for _, b in tail15.iterrows()
            ]
            closes = [float(x) for x in kdf["close"].tolist()]
            cur_c = float(q.get("close") or closes[-1])
            def _chg(n: int) -> float:
                if len(closes) > n and closes[-(n + 1)] > 0:
                    return round((cur_c - closes[-(n + 1)]) / closes[-(n + 1)] * 100.0, 2)
                return 0.0
            pct_3d, pct_5d, pct_10d, pct_20d = _chg(3), _chg(5), _chg(10), _chg(20)
            if turnover_rate <= 0:
                turnover_rate = round(float(kdf.iloc[-1].get("turnover_rate") or 0.0), 2)
            if amplitude_pct <= 0 and float(kdf.iloc[-1]["low"]) > 0:
                lo_v = float(kdf.iloc[-1]["low"])
                hi_v = float(kdf.iloc[-1]["high"])
                amplitude_pct = round((hi_v - lo_v) / lo_v * 100.0, 2)

        open_items.append(
            {
                **r,
                "industry": ind_map.get(sym, "--"),
                "sparkline": spark,
                "close": advice["current_price"],
                "pct_chg": advice["intraday_pct"],
                "amplitude_pct": round(amplitude_pct, 2),
                "turnover_rate": round(turnover_rate, 2),
                "float_mcap": round(float_mcap, 1),
                "pct_3d": pct_3d,
                "pct_5d": pct_5d,
                "pct_10d": pct_10d,
                "pct_20d": pct_20d,
                "exit_advice": advice,
            }
        )

    return {
        "updated_at": time.strftime("%H:%M:%S"),
        "open_count": len(open_items),
        "closed_count": len(closed_items),
        "sell_alert_count": sell_alerts,
        "open_positions": open_items,
        "closed_positions": closed_items[:40],
    }


class BacktestTaskRequest(BaseModel):
    source: Literal["sample", "live"] = "live"
    strategy_id: str = Field(default="01_first_yin", max_length=32)
    strategy_name: str = Field(default="① 龙头首阴", max_length=40)
    strategy: StrategyParams = Field(default_factory=StrategyParams)
    backtest: BacktestParams = Field(default_factory=BacktestParams)
    secondary_params: dict = Field(default_factory=dict)
    run_grid: bool = False


def _execute_backtest_task(task_id: int, req: BacktestTaskRequest) -> None:
    try:
        _accumulator_store.update_backtest_task(task_id, progress_pct=15)
        pool, actual_source, notice = _load_dataset_pool(req.source, req.strategy.hot_rank_top_n)
        _accumulator_store.update_backtest_task(task_id, progress_pct=45)

        all_dates = []
        for _, _, _, _, df in pool:
            if not df.empty and "date" in df.columns:
                all_dates.append(str(df.iloc[0]["date"])[:10])
                all_dates.append(str(df.iloc[-1]["date"])[:10])
        date_range = f"{min(all_dates)} ~ {max(all_dates)}" if all_dates else "--"

        report = run_backtest(pool, req.strategy, req.backtest)
        _accumulator_store.update_backtest_task(task_id, progress_pct=82)
        grid = run_param_grid(pool, req.strategy, req.backtest) if req.run_grid else []

        report_dict = report.model_dump()
        summary = {
            "source": actual_source,
            "pool_size": len(pool),
            "total_trades": report_dict.get("total_trades", 0),
            "win_rate_pct": report_dict.get("win_rate_pct", 0.0),
            "profit_loss_ratio": report_dict.get("profit_loss_ratio", 0.0),
            "total_return_pct": report_dict.get("total_return_pct", 0.0),
            "max_drawdown_pct": report_dict.get("max_drawdown_pct", 0.0),
            "avg_return_pct": report_dict.get("avg_return_pct", 0.0),
        }
        full_result = {
            "source": actual_source,
            "notice": notice,
            "date_range": date_range,
            "strategy_id": req.strategy_id,
            "strategy_name": req.strategy_name,
            "report": report_dict,
            "grid": grid,
        }
        _accumulator_store.update_backtest_task(
            task_id,
            status="DONE",
            progress_pct=100,
            date_range=date_range,
            summary=summary,
            result=full_result,
        )
    except Exception as exc:
        _accumulator_store.update_backtest_task(
            task_id,
            status="FAILED",
            progress_pct=100,
            error=str(exc),
        )


@app.post("/api/backtest/tasks")
def api_backtest_task_create(req: BacktestTaskRequest):
    task_id = _accumulator_store.create_backtest_task(
        strategy_id=req.strategy_id,
        strategy_name=req.strategy_name,
        source=req.source,
        params={
            "strategy": req.strategy.model_dump(),
            "backtest": req.backtest.model_dump(),
            "secondary_params": req.secondary_params,
            "run_grid": req.run_grid,
        },
    )
    if os.getenv("PYTEST_CURRENT_TEST"):
        _execute_backtest_task(task_id, req)
    else:
        threading.Thread(
            target=_execute_backtest_task,
            args=(task_id, req),
            name=f"mzxstock-bt-{task_id}",
            daemon=True,
        ).start()
    return _accumulator_store.get_backtest_task(task_id)


@app.get("/api/backtest/tasks")
def api_backtest_tasks_list(limit: int = 25):
    return {"items": _accumulator_store.list_backtest_tasks(limit=max(1, min(60, limit)))}


@app.get("/api/backtest/tasks/{task_id}")
def api_backtest_task_detail(task_id: int):
    task = _accumulator_store.get_backtest_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="回测任务不存在")
    return task


# ============================================================
# PACKAGE C: 策略中枢 MVP (10模型并行唱票Top5 + AI虚拟操盘日报 + 36战法目录)
# ============================================================
class V2VotingRunRequest(BaseModel):
    source: Literal["sample", "live"] = "live"
    strategy: StrategyParams = Field(default_factory=StrategyParams)


@app.post("/api/v2/voting/run")
def api_v2_voting_run(req: V2VotingRunRequest):
    from mzxstock.strategies.voting import run_voting_round

    pool, actual_source, notice = _load_dataset_pool(req.source, max(30, req.strategy.hot_rank_top_n))
    result = run_voting_round(pool, req.strategy)
    result["source"] = actual_source
    result["notice"] = notice
    round_id = _accumulator_store.save_vote_round(result)
    result["id"] = round_id
    return result


@app.get("/api/v2/voting/latest")
def api_v2_voting_latest(limit: int = 8):
    rounds = _accumulator_store.get_recent_vote_rounds(limit=max(1, min(30, limit)))
    latest = rounds[0]["payload"] if rounds else None
    if latest and rounds:
        latest["id"] = rounds[0]["id"]
    history = [
        {
            "id": r["id"],
            "trade_date": r["trade_date"],
            "run_time": r["run_time"],
            "scanned_count": r["scanned_count"],
            "top5": r["top5"],
        }
        for r in rounds
    ]
    return {"latest": latest, "history": history}


@app.post("/api/v2/paper/run")
def api_v2_paper_run(req: V2VotingRunRequest):
    from mzxstock.accumulator.paper_trader import run_ai_paper_trading_cycle
    from mzxstock.strategies.voting import run_voting_round

    pool, actual_source, _ = _load_dataset_pool(req.source, max(30, req.strategy.hot_rank_top_n))
    voting_res = run_voting_round(pool, req.strategy)
    voting_res["source"] = actual_source
    _accumulator_store.save_vote_round(voting_res)

    price_map: dict[str, dict] = {}
    for sym, name, _, _, df in pool:
        if not df.empty:
            price_map[sym] = {"close": float(df.iloc[-1]["close"]), "name": name}

    # Also mark any existing OPEN paper trades whose symbols aren't in today's hot pool
    open_trades = _accumulator_store.list_paper_trades(status="OPEN", limit=200)
    missing_syms = sorted({t["symbol"] for t in open_trades if t["symbol"] not in price_map})
    if missing_syms and actual_source == "live":
        try:
            qmap = _tencent_provider.get_realtime_quotes_batch(missing_syms)
            for s, q in qmap.items():
                if float(q.get("close") or 0) > 0:
                    price_map[s] = {"close": float(q["close"]), "name": q.get("name", s)}
        except Exception:
            pass

    report = run_ai_paper_trading_cycle(_accumulator_store, voting_res, price_map)
    return {
        "source": actual_source,
        "voting": voting_res,
        "report": report,
        "open_trades": _accumulator_store.list_paper_trades(status="OPEN", limit=60),
        "closed_trades": _accumulator_store.list_paper_trades(status="CLOSED", limit=60),
    }


@app.get("/api/v2/paper/reports")
def api_v2_paper_reports(limit: int = 10):
    reports = _accumulator_store.list_paper_daily_reports(limit=max(1, min(30, limit)))
    return {
        "latest": reports[0]["report"] if reports else None,
        "history": reports,
        "open_trades": _accumulator_store.list_paper_trades(status="OPEN", limit=60),
        "closed_trades": _accumulator_store.list_paper_trades(status="CLOSED", limit=60),
    }


@app.get("/api/strategies/catalog")
def api_strategies_catalog():
    from mzxstock.strategies.catalog import STRATEGY_CATALOG

    return {"total": len(STRATEGY_CATALOG), "items": STRATEGY_CATALOG}


# ============================================================
# PACKAGE D: 今日新闻 (4层智能分级与持仓/热股匹配) + 每日复盘模块
# ============================================================
_SAMPLE_NEWS_ITEMS = [
    {
        "id": "sample_1",
        "source": "同花顺快讯",
        "title": "拓维信息签署重大算力合同，华为昇腾AI服务器订单放量",
        "digest": "公司公告签署算力集群重大合同，华为昇腾生态与人工智能算力需求持续景气。",
        "time": "2026-12-14 09:20:00",
        "url": "",
        "tags": ["算力", "华为"],
        "stock_codes": ["002261"],
        "is_important_src": True,
    },
    {
        "id": "sample_2",
        "source": "同花顺快讯",
        "title": "央行宣布择机降准降息，支持科技与人工智能产业链高质量发展",
        "digest": "宏观流动性保持合理充裕，重点支持半导体芯片、光模块CPO与智算中心建设。",
        "time": "2026-12-14 08:45:00",
        "url": "",
        "tags": ["宏观", "半导体"],
        "stock_codes": [],
        "is_important_src": True,
    },
    {
        "id": "sample_3",
        "source": "新浪财经7×24",
        "title": "大众交通获机构调研，智能网联与无人驾驶运营规模扩大",
        "digest": "多家机构调研关注无人驾驶出租车商业化进展，短期板块关注度提升。",
        "time": "2026-12-14 10:15:00",
        "url": "",
        "tags": ["无人驾驶"],
        "stock_codes": ["600611"],
        "is_important_src": False,
    },
]


@app.get("/api/news/feed")
def api_news_feed(
    force: bool = False,
    source: Literal["live", "sample"] = "live",
):
    holdings = _accumulator_store.list_positions(status="OPEN", limit=60)
    hot_stocks: list[dict] = []
    hot_industries: list[str] = []

    if source == "sample":
        for h in _sample_provider.get_hot_stocks(15):
            hot_stocks.append({"symbol": h.symbol, "name": h.name, "sector": h.sector})
        hot_industries = ["人工智能", "算力", "半导体", "华为", "机器人"]
        return _news_engine.build_news_feed(
            holdings=holdings,
            hot_stocks=hot_stocks,
            hot_industries=hot_industries,
            force=force,
            raw_override=_SAMPLE_NEWS_ITEMS,
        )

    try:
        for h in _tencent_provider.get_hot_stocks(30):
            hot_stocks.append({"symbol": h.symbol, "name": h.name, "sector": h.sector})
    except Exception:
        pass

    # Only read already-warmed sector rank cache so homepage ticker responds in <1s
    try:
        cached_secs = _tencent_provider._cache_get("sector_rank:hy2:28") or _tencent_provider._cache_get("sector_rank:hy2:10")
        if isinstance(cached_secs, list):
            hot_industries = [str(s.get("name") or "") for s in cached_secs[:8] if s.get("name")]
    except Exception:
        hot_industries = []

    return _news_engine.build_news_feed(
        holdings=holdings,
        hot_stocks=hot_stocks,
        hot_industries=hot_industries,
        force=force,
    )


@app.get("/api/news/prefs")
def api_news_prefs_get():
    return _news_engine.get_prefs().model_dump()


@app.post("/api/news/prefs")
def api_news_prefs_save(prefs: NewsPrefs):
    saved = _news_engine.save_prefs(prefs)
    return {"ok": True, "prefs": saved.model_dump()}


@app.get("/api/review/daily")
def api_review_daily(
    strategy_id: str = "01_first_yin",
    source: Literal["live", "sample"] = "live",
):
    sentiment_data = None
    hot_sectors: list[dict] = []
    hot_concepts: list[dict] = []

    if source == "live":
        try:
            sentiment_data = _tencent_provider.get_sentiment_summary(force=False)
        except Exception:
            sentiment_data = None
        try:
            hot_sectors = _tencent_provider.get_sector_rank("hy2", count=10)
        except Exception:
            hot_sectors = []
        try:
            hot_concepts = _tencent_provider.get_sector_rank("gn", count=10)
        except Exception:
            hot_concepts = []

    recent_sigs = _accumulator_store.get_all_signals(days=10, limit=120)
    open_pos = _accumulator_store.list_positions(status="OPEN", limit=80)
    need_syms = sorted({s["symbol"] for s in recent_sigs} | {p["symbol"] for p in open_pos})

    quote_map: dict[str, float] = {}
    if source == "live" and need_syms:
        try:
            qbatch = _tencent_provider.get_realtime_quotes_batch(need_syms[:50])
            for sym, q in qbatch.items():
                if float(q.get("close") or 0) > 0:
                    quote_map[sym] = float(q["close"])
        except Exception:
            pass

    kline_cache: dict[str, object] = {}

    def _kline_lookup(sym: str):
        if sym in kline_cache:
            return kline_cache[sym]
        try:
            df = (
                _sample_provider.get_kline(sym)
                if source == "sample"
                else _tencent_provider.get_kline(sym, days=35)
            )
        except Exception:
            df = None
        kline_cache[sym] = df
        return df

    def _price_lookup(sym: str) -> Optional[float]:
        if sym in quote_map:
            return quote_map[sym]
        df = _kline_lookup(sym)
        if df is not None and not df.empty:
            px = float(df.iloc[-1]["close"])
            if px > 0:
                quote_map[sym] = px
                return px
        return None

    return build_daily_review(
        store=_accumulator_store,
        sentiment_data=sentiment_data,
        hot_sectors=hot_sectors,
        hot_concepts=hot_concepts,
        price_lookup=_price_lookup,
        kline_lookup=_kline_lookup,
        strategy_id=strategy_id,
    )








