"""Live A-share data provider powered by AKShare with local file caching."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
import json
from pathlib import Path
from typing import Optional
import pandas as pd


@dataclass
class HotStockInfo:
    symbol: str
    name: str
    sector: str = ""
    hot_rank: int = 0
    note: str = ""


class AKShareProvider:
    """Fetches THS/Eastmoney hot-ranked stocks, daily K-lines, and intraday ticks via AKShare."""

    def __init__(self, cache_dir: Optional[Path] = None, cache_ttl_minutes: int = 15) -> None:
        self.cache_dir = cache_dir or (Path.cwd() / ".mzxstock_cache")
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.cache_ttl = timedelta(minutes=cache_ttl_minutes)

    def _cache_path(self, key: str) -> Path:
        safe = "".join(c if c.isalnum() or c in ("_", "-") else "_" for c in key)
        return self.cache_dir / f"{safe}.json"

    def _read_cache(self, key: str) -> Optional[dict | list]:
        p = self._cache_path(key)
        if not p.exists():
            return None
        mtime = datetime.fromtimestamp(p.stat().st_mtime)
        if datetime.now() - mtime > self.cache_ttl:
            return None
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            return None

    def _write_cache(self, key: str, payload: dict | list) -> None:
        try:
            self._cache_path(key).write_text(
                json.dumps(payload, ensure_ascii=False), encoding="utf-8"
            )
        except Exception:
            pass

    @staticmethod
    def _clean_symbol(raw: str) -> str:
        s = str(raw).strip().upper()
        for prefix in ("SH", "SZ", "BJ"):
            if s.startswith(prefix):
                s = s[2:]
        if "." in s:
            s = s.split(".")[0]
        return s.zfill(6) if s.isdigit() else s

    def get_hot_stocks(self, top_n: int = 30) -> list[HotStockInfo]:
        """Fetch top-N hot-ranked A-share stocks via AKShare (Eastmoney / THS Wencai)."""
        cache_key = f"hot_rank_{top_n}"
        cached = self._read_cache(cache_key)
        if isinstance(cached, list) and cached:
            return [HotStockInfo(**item) for item in cached[:top_n]]

        import akshare as ak  # lazy import

        errors: list[str] = []
        stocks: list[HotStockInfo] = []

        # Primary: Eastmoney hot rank (mirrors A-share retail popularity closely)
        try:
            df = ak.stock_hot_rank_em()
            if df is not None and not df.empty:
                code_col = next((c for c in df.columns if "代码" in c), None)
                name_col = next((c for c in df.columns if "名称" in c or "简称" in c), None)
                rank_col = next((c for c in df.columns if "排名" in c), None)
                if code_col and name_col:
                    for idx, row in df.head(top_n).iterrows():
                        rank = int(row[rank_col]) if rank_col and pd.notna(row[rank_col]) else (idx + 1)
                        stocks.append(
                            HotStockInfo(
                                symbol=self._clean_symbol(row[code_col]),
                                name=str(row[name_col]).strip(),
                                sector="人气热榜",
                                hot_rank=rank,
                            )
                        )
        except Exception as exc:
            errors.append(f"stock_hot_rank_em: {exc}")

        # Fallback 1: Eastmoney rising hot rank (飙升榜)
        if not stocks and hasattr(ak, "stock_hot_up_em"):
            try:
                df = ak.stock_hot_up_em()
                if df is not None and not df.empty:
                    code_col = next((c for c in df.columns if "代码" in c), None)
                    name_col = next((c for c in df.columns if "名称" in c or "简称" in c), None)
                    if code_col and name_col:
                        for idx, row in df.head(top_n).iterrows():
                            stocks.append(
                                HotStockInfo(
                                    symbol=self._clean_symbol(row[code_col]),
                                    name=str(row[name_col]).strip(),
                                    sector="东财飙升榜",
                                    hot_rank=idx + 1,
                                )
                            )
            except Exception as exc:
                errors.append(f"stock_hot_up_em: {exc}")

        # Fallback 2: Xueqiu hot follow rank (雪球热门关注)
        if not stocks and hasattr(ak, "stock_hot_follow_xq"):
            try:
                df = ak.stock_hot_follow_xq(symbol="最热门")
                if df is not None and not df.empty:
                    code_col = next((c for c in df.columns if "代码" in c or "股票代码" in c), None)
                    name_col = next((c for c in df.columns if "名称" in c or "股票简称" in c), None)
                    if code_col and name_col:
                        for idx, row in df.head(top_n).iterrows():
                            stocks.append(
                                HotStockInfo(
                                    symbol=self._clean_symbol(row[code_col]),
                                    name=str(row[name_col]).strip(),
                                    sector="雪球人气榜",
                                    hot_rank=idx + 1,
                                )
                            )
            except Exception as exc:
                errors.append(f"stock_hot_follow_xq: {exc}")

        if not stocks:
            raise RuntimeError(f"无法从 AKShare 获取人气榜数据: {'; '.join(errors)}")

        self._write_cache(cache_key, [s.__dict__ for s in stocks])
        return stocks[:top_n]

    def get_kline(self, symbol: str, days: int = 90) -> pd.DataFrame:
        """Fetch forward-adjusted daily OHLCV K-line for an A-share symbol."""
        code = self._clean_symbol(symbol)
        cache_key = f"kline_{code}_{days}"
        cached = self._read_cache(cache_key)
        if isinstance(cached, list) and cached:
            return pd.DataFrame(cached)

        import akshare as ak

        end_dt = datetime.now()
        start_dt = end_dt - timedelta(days=int(days * 1.8) + 20)
        hist_fn = getattr(ak, "stock_zh_a_hist_em", None) or getattr(ak, "stock_zh_a_hist", None)
        if hist_fn is None:
            raise RuntimeError("当前 akshare 版本缺少 stock_zh_a_hist_em / stock_zh_a_hist 接口")
        df = hist_fn(
            symbol=code,
            period="daily",
            start_date=start_dt.strftime("%Y%m%d"),
            end_date=end_dt.strftime("%Y%m%d"),
            adjust="qfq",
        )
        if df is None or df.empty:
            return pd.DataFrame()

        rename_map = {
            "日期": "date",
            "开盘": "open",
            "收盘": "close",
            "最高": "high",
            "最低": "low",
            "成交量": "volume",
            "成交额": "amount",
            "涨跌幅": "pct_chg",
        }
        out = df.rename(columns=rename_map)
        keep_cols = [c for c in ["date", "open", "high", "low", "close", "volume", "amount", "pct_chg"] if c in out.columns]
        out = out[keep_cols].copy()
        out["date"] = out["date"].astype(str)
        out = out.tail(days).reset_index(drop=True)
        self._write_cache(cache_key, out.to_dict(orient="records"))
        return out

    def get_intraday(self, symbol: str) -> dict:
        """Fetch latest 1-minute intraday bars for a stock."""
        code = self._clean_symbol(symbol)
        cache_key = f"intraday_{code}"
        cached = self._read_cache(cache_key)
        if isinstance(cached, dict) and cached.get("ticks"):
            return cached

        import akshare as ak

        df = ak.stock_zh_a_hist_min_em(symbol=code, period="1", adjust="")
        if df is None or df.empty:
            return {"symbol": code, "date": "", "prev_close": 0.0, "ticks": []}

        # Filter to the latest trading date in the response
        df["day"] = df["时间"].astype(str).str.slice(0, 10)
        latest_day = df["day"].iloc[-1]
        day_df = df[df["day"] == latest_day].copy()
        prev_close = float(day_df["开盘"].iloc[0])

        cum_pv = 0.0
        cum_v = 0.0
        ticks = []
        for _, row in day_df.iterrows():
            px = float(row["收盘"])
            vol = float(row["成交量"])
            cum_pv += px * vol
            cum_v += vol
            avg = round(cum_pv / max(1.0, cum_v), 2)
            ticks.append(
                {
                    "time": str(row["时间"])[11:16],
                    "price": round(px, 2),
                    "avg_price": avg,
                    "volume": int(vol),
                    "pct_chg": round((px - prev_close) / max(0.01, prev_close) * 100.0, 2),
                }
            )

        payload = {
            "symbol": code,
            "date": latest_day,
            "prev_close": round(prev_close, 2),
            "ticks": ticks,
        }
        self._write_cache(cache_key, payload)
        return payload
