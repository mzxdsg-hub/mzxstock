"""Real-time A-share data provider powered by Tencent Finance (腾讯财经) APIs."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
import threading
import time
from typing import Optional
import pandas as pd
import requests

from mzxstock.data.akshare_provider import HotStockInfo
from mzxstock.data.cache_store import KlineHistoryStore

_CST = timezone(timedelta(hours=8))


class TencentProvider:
    """Fetches real-time A-share hot/active stocks, qfq daily K-lines, and 1-min intraday via Tencent Finance."""

    HEADERS = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
        ),
        "Referer": "https://gu.qq.com/",
    }

    def __init__(
        self,
        cache_dir: Optional[Path] = None,
        cache_ttl_minutes: int = 10,
        min_request_interval_sec: float = 0.22,
    ) -> None:
        self.cache_dir = cache_dir or (Path.cwd() / ".mzxstock_cache")
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.cache_ttl_minutes = cache_ttl_minutes
        self.min_interval = min_request_interval_sec
        self._rate_lock = threading.Lock()
        self._mem_lock = threading.Lock()
        self._mem_cache: dict[str, tuple[float, dict | list]] = {}
        self._last_req_ts = 0.0
        self.history_store = KlineHistoryStore(self.cache_dir / "history.db")
        self._warm_state: dict = {
            "running": False,
            "last_warm_at": "",
            "last_warm_date": "",
            "last_warm_post_close": False,
            "warmed_count": 0,
            "interval_min": cache_ttl_minutes,
        }
        self.session = requests.Session()
        self.session.headers.update(self.HEADERS)

    def _gentle_get(
        self, url: str, timeout: int = 8, extra_headers: Optional[dict] = None
    ) -> requests.Response:
        """Rate-limited GET so outbound traffic stays polite (~4-5 req/s max)."""
        with self._rate_lock:
            wait = self.min_interval - (time.monotonic() - self._last_req_ts)
            if wait > 0:
                time.sleep(wait)
            self._last_req_ts = time.monotonic()
        headers = {**self.HEADERS, **extra_headers} if extra_headers else self.HEADERS
        r = requests.get(url, headers=headers, timeout=timeout)
        r.raise_for_status()
        return r

    @staticmethod
    def _is_market_hours(now_cst: Optional[datetime] = None) -> bool:
        """Return True during A-share trading window (Mon-Fri 09:15-15:10 CST)."""
        now = now_cst or datetime.now(_CST)
        if now.weekday() >= 5:
            return False
        hhmm = now.hour * 100 + now.minute
        return 915 <= hhmm <= 1510

    @staticmethod
    def _is_active_trading_session(now_cst: Optional[datetime] = None) -> bool:
        """Return True during active A-share auction/continuous sessions (pauses at 11:34-12:57 lunch break)."""
        now = now_cst or datetime.now(_CST)
        if now.weekday() >= 5:
            return False
        hhmm = now.hour * 100 + now.minute
        return (915 <= hhmm <= 1133) or (1258 <= hhmm <= 1506)

    @classmethod
    def _last_market_close_ts(cls, now_cst: Optional[datetime] = None) -> float:
        """Return POSIX timestamp of the most recent A-share 15:05 CST close."""
        now = now_cst or datetime.now(_CST)
        d = now.date()
        # Walk back to latest weekday whose 15:05 CST is in the past
        for offset in range(7):
            cand_date = d - timedelta(days=offset)
            if cand_date.weekday() >= 5:
                continue
            close_dt = datetime(
                cand_date.year, cand_date.month, cand_date.day, 15, 5, 0, tzinfo=_CST
            )
            if close_dt <= now:
                return close_dt.timestamp()
        return (now - timedelta(hours=18)).timestamp()

    def _is_cache_fresh(
        self,
        cached_ts: float,
        intraday: bool = False,
        ttl_seconds: Optional[float] = None,
    ) -> bool:
        """Check cache validity: 5s for live quotes, custom ttl_seconds, 10m for historical/hot-lists, locked after close."""
        now_ts = time.time()
        if self._is_market_hours():
            if ttl_seconds is not None:
                ttl_sec = float(ttl_seconds)
            elif intraday:
                ttl_sec = 5.0
            else:
                ttl_sec = self.cache_ttl_minutes * 60.0
            return (now_ts - cached_ts) <= ttl_sec
        # Outside market hours: once fetched after the latest market close, keep locked (up to 18h)
        last_close = self._last_market_close_ts()
        return cached_ts >= last_close and (now_ts - cached_ts) <= 18 * 3600.0

    def _effective_ttl(self, intraday: bool = False) -> timedelta:
        if not self._is_market_hours():
            return timedelta(hours=12)
        if intraday:
            return timedelta(seconds=5)
        return timedelta(minutes=self.cache_ttl_minutes)

    @staticmethod
    def _clean_symbol(raw: str) -> str:
        s = str(raw).strip().lower()
        for prefix in ("sh", "sz", "bj"):
            if s.startswith(prefix):
                s = s[2:]
        if "." in s:
            s = s.split(".")[0]
        return s.zfill(6) if s.isdigit() else s

    @classmethod
    def _to_tx_code(cls, symbol: str) -> str:
        raw = str(symbol).strip().lower()
        if raw.startswith(("sh", "sz", "bj")):
            return raw
        code = cls._clean_symbol(raw)
        if code.startswith(("8", "4", "92")):
            return f"bj{code}"
        if code.startswith(("6", "9")):
            return f"sh{code}"
        return f"sz{code}"

    def _cache_path(self, key: str) -> Path:
        safe = "".join(c if c.isalnum() or c in ("_", "-") else "_" for c in key)
        return self.cache_dir / f"tx_{safe}.json"

    def _read_cache(
        self,
        key: str,
        intraday: bool = False,
        ttl_seconds: Optional[float] = None,
    ) -> Optional[dict | list]:
        with self._mem_lock:
            mem = self._mem_cache.get(key)
            if mem is not None:
                ts, payload = mem
                if self._is_cache_fresh(ts, intraday=intraday, ttl_seconds=ttl_seconds):
                    return payload
                self._mem_cache.pop(key, None)

        p = self._cache_path(key)
        if not p.exists():
            return None
        mtime_ts = p.stat().st_mtime
        if not self._is_cache_fresh(mtime_ts, intraday=intraday, ttl_seconds=ttl_seconds):
            return None
        try:
            payload = json.loads(p.read_text(encoding="utf-8"))
            with self._mem_lock:
                self._mem_cache[key] = (mtime_ts, payload)
            return payload
        except Exception:
            return None

    def _write_cache(self, key: str, payload: dict | list) -> None:
        now_ts = time.time()
        with self._mem_lock:
            self._mem_cache[key] = (now_ts, payload)
        try:
            self._cache_path(key).write_text(
                json.dumps(payload, ensure_ascii=False), encoding="utf-8"
            )
        except Exception:
            pass

    def _fetch_board_rank(self, sort_type: str, count: int) -> list[dict]:
        url = (
            "https://proxy.finance.qq.com/cgi/cgi-bin/rank/hs/getBoardRankList"
            f"?_appver=11.17.0&board_code=aStock&sort_type={sort_type}"
            f"&direct=down&offset=0&count={count}"
        )
        r = self._gentle_get(url, timeout=8)
        data = r.json()
        if data.get("code") != 0:
            raise RuntimeError(f"Tencent rank error ({sort_type}): {data.get('msg')}")
        return data.get("data", {}).get("rank_list", [])

    def get_ths_hot_list(self, list_type: str = "hour") -> list[dict]:
        """
        Fetch authentic 同花顺实时热股榜 (Top 100) in a single polite request,
        including rank, popularity score, popularity_tag (e.g. 4天4板), concept_tags,
        and surge attribution (analyse_title / analyse).
        """
        lt = "day" if list_type == "day" else "hour"
        cache_key = f"ths_hot_list_{lt}"
        cached = self._read_cache(cache_key)
        if isinstance(cached, list) and cached:
            return cached

        url = (
            "https://dq.10jqka.com.cn/fuyao/hot_list_data/out/hot_list/v1/stock"
            f"?stock_type=a&type={lt}&list_type=normal"
        )
        r = self._gentle_get(
            url,
            timeout=8,
            extra_headers={"Referer": "https://eq.10jqka.com.cn/"},
        )
        payload = r.json()
        if payload.get("status_code") != 0:
            raise RuntimeError(f"同花顺热榜返回异常: {payload.get('status_msg')}")
        raw_list = payload.get("data", {}).get("stock_list") or []
        parsed: list[dict] = []
        for idx, item in enumerate(raw_list, start=1):
            code = self._clean_symbol(str(item.get("code") or ""))
            name = str(item.get("name") or "").strip()
            if not code or not name:
                continue
            tag_obj = item.get("tag") if isinstance(item.get("tag"), dict) else {}
            concepts = [
                str(c).strip()
                for c in (tag_obj.get("concept_tag") or [])
                if str(c).strip()
            ]
            pop_tag = str(tag_obj.get("popularity_tag") or "").strip()
            reason_title = str(item.get("analyse_title") or "").strip()
            reason_detail = str(item.get("analyse") or "").strip()
            # Strip trailing boilerplate disclaimer from detail if present
            if "（免责声明：" in reason_detail:
                reason_detail = reason_detail.split("（免责声明：", 1)[0].strip()
            try:
                rate_val = float(item.get("rate") or 0.0)
            except Exception:
                rate_val = 0.0
            try:
                order_val = int(item.get("order") or idx)
            except Exception:
                order_val = idx
            try:
                chg_val = int(item.get("hot_rank_chg") or 0)
            except Exception:
                chg_val = 0
            parsed.append(
                {
                    "symbol": code,
                    "name": name,
                    "order": order_val,
                    "rate": rate_val,
                    "hot_rank_chg": chg_val,
                    "popularity_tag": pop_tag,
                    "concept_tags": concepts,
                    "analyse_title": reason_title,
                    "analyse": reason_detail,
                }
            )
        if parsed:
            self._write_cache(cache_key, parsed)
        return parsed

    def get_ths_hot_meta_map(self) -> dict[str, dict]:
        """Return {symbol: ths_hot_item} lookup map without raising on upstream errors."""
        try:
            return {it["symbol"]: it for it in self.get_ths_hot_list("hour")}
        except Exception:
            return {}

    def get_hot_stocks(self, top_n: int = 30) -> list[HotStockInfo]:
        """
        Build live A-share hot pool:
        1) Primary: 同花顺实时热股榜 (authentic retail/short-term popularity rank + tags + reason)
        2) Fallback: Tencent dual-rank (涨幅领涨 + 资金热榜) if THS is unreachable
        """
        cache_key = f"hot_pool_ths_v1_{top_n}"
        cached = self._read_cache(cache_key)
        if isinstance(cached, list) and cached:
            return [HotStockInfo(**item) for item in cached[:top_n]]

        # 1. Primary: 同花顺实时热榜 (hour)
        try:
            ths_list = self.get_ths_hot_list("hour")
            merged_ths: list[HotStockInfo] = []
            seen_ths: set[str] = set()
            for item in ths_list:
                code = item["symbol"]
                name = item["name"]
                if not code or code in seen_ths:
                    continue
                if "ST" in name.upper() or name.startswith(("N", "C")):
                    continue
                seen_ths.add(code)
                pop_tag = item.get("popularity_tag") or ""
                concepts = item.get("concept_tags") or []
                reason_title = item.get("analyse_title") or ""
                if pop_tag:
                    sec_label = f"同花顺热榜·{pop_tag}"
                elif concepts:
                    sec_label = f"同花顺热榜·{'/'.join(concepts[:2])}"
                else:
                    sec_label = "同花顺热榜"
                merged_ths.append(
                    HotStockInfo(
                        symbol=code,
                        name=name,
                        sector=sec_label,
                        hot_rank=int(item.get("order") or (len(merged_ths) + 1)),
                        note=reason_title or " / ".join(concepts[:3]),
                    )
                )
                if len(merged_ths) >= top_n:
                    break
            if merged_ths:
                self._write_cache(cache_key, [s.__dict__ for s in merged_ths])
                return merged_ths
        except Exception:
            pass

        # 2. Automatic fallback: Tencent top gainers + top turnover
        half = max(10, top_n // 2 + 5)
        gainers = self._fetch_board_rank("priceRatio", half)
        turnover = self._fetch_board_rank("turnover", half)

        merged: list[HotStockInfo] = []
        seen: set[str] = set()

        combined = []
        for i in range(max(len(gainers), len(turnover))):
            if i < len(gainers):
                combined.append(("涨幅领涨", gainers[i]))
            if i < len(turnover):
                combined.append(("资金热榜", turnover[i]))

        rank = 1
        for tag, item in combined:
            tx_code = str(item.get("code", ""))
            code = self._clean_symbol(tx_code)
            name = str(item.get("name", "")).strip()
            if not code or code in seen:
                continue
            # Skip ST / delisting / newly listed N/C stocks with no 30-day history
            if "ST" in name.upper() or name.startswith(("N", "C")):
                continue
            seen.add(code)
            merged.append(
                HotStockInfo(
                    symbol=code,
                    name=name,
                    sector=f"腾讯·{tag}",
                    hot_rank=rank,
                )
            )
            rank += 1
            if len(merged) >= top_n:
                break

        if not merged:
            raise RuntimeError("实时人气榜单返回为空")

        self._write_cache(cache_key, [s.__dict__ for s in merged])
        return merged

    @classmethod
    def _to_yahoo_symbol(cls, symbol: str) -> str:
        code = cls._clean_symbol(symbol)
        if code.startswith(("6", "9")) and not code.startswith("92"):
            return f"{code}.SS"
        if code.startswith(("8", "4", "92")):
            return f"{code}.BJ"
        return f"{code}.SZ"

    def _get_kline_yahoo(self, symbol: str, days: int = 60) -> pd.DataFrame:
        """Fetch real-time A-share daily OHLCV from Yahoo Finance v8 (reliable on AWS/overseas)."""
        ys = self._to_yahoo_symbol(symbol)
        rng = "6mo" if days > 65 else "3mo"
        url = f"https://query1.finance.yahoo.com/v8/finance/chart/{ys}?range={rng}&interval=1d"
        r = self._gentle_get(url, timeout=8)
        payload = r.json()
        results = payload.get("chart", {}).get("result") or []
        if not results:
            return pd.DataFrame()
        res = results[0]
        timestamps = res.get("timestamp") or []
        quotes = (res.get("indicators", {}).get("quote") or [{}])[0]
        opens = quotes.get("open") or []
        highs = quotes.get("high") or []
        lows = quotes.get("low") or []
        closes = quotes.get("close") or []
        vols = quotes.get("volume") or []

        rows = []
        seen_dates: set[str] = set()
        for ts, o, h, l, c, v in zip(timestamps, opens, highs, lows, closes, vols):
            if o is None or h is None or l is None or c is None:
                continue
            dt_str = datetime.fromtimestamp(ts, _CST).strftime("%Y-%m-%d")
            if dt_str in seen_dates:
                # Replace with latest intraday-updated bar for same trading day
                rows[-1] = {
                    "date": dt_str,
                    "open": round(float(o), 2),
                    "high": round(float(h), 2),
                    "low": round(float(l), 2),
                    "close": round(float(c), 2),
                    "volume": float(v or 0.0),
                }
                continue
            seen_dates.add(dt_str)
            rows.append(
                {
                    "date": dt_str,
                    "open": round(float(o), 2),
                    "high": round(float(h), 2),
                    "low": round(float(l), 2),
                    "close": round(float(c), 2),
                    "volume": float(v or 0.0),
                }
            )
        if not rows:
            return pd.DataFrame()
        df = pd.DataFrame(rows).tail(days).reset_index(drop=True)
        df["pct_chg"] = (df["close"].pct_change().fillna(0.0) * 100.0).round(2)
        return df

    def _get_intraday_yahoo(self, symbol: str) -> dict:
        """Fetch real-time 1-minute intraday ticks from Yahoo Finance v8."""
        ys = self._to_yahoo_symbol(symbol)
        url = f"https://query1.finance.yahoo.com/v8/finance/chart/{ys}?range=1d&interval=1m"
        r = self._gentle_get(url, timeout=8)
        payload = r.json()
        results = payload.get("chart", {}).get("result") or []
        if not results:
            return {"symbol": self._clean_symbol(symbol), "date": "", "prev_close": 0.0, "ticks": []}
        res = results[0]
        meta = res.get("meta") or {}
        prev_close = float(meta.get("chartPreviousClose") or meta.get("previousClose") or 0.0)
        timestamps = res.get("timestamp") or []
        quotes = (res.get("indicators", {}).get("quote") or [{}])[0]
        closes = quotes.get("close") or []
        vols = quotes.get("volume") or []

        ticks = []
        trade_date = ""
        cum_pv = 0.0
        cum_v = 0.0
        for ts, c, v in zip(timestamps, closes, vols):
            if c is None:
                continue
            dt = datetime.fromtimestamp(ts, _CST)
            trade_date = dt.strftime("%Y-%m-%d")
            px = round(float(c), 2)
            vol = float(v or 0.0)
            if prev_close <= 0:
                prev_close = px
            cum_pv += px * max(1.0, vol)
            cum_v += max(1.0, vol)
            avg_px = round(cum_pv / cum_v, 2)
            ticks.append(
                {
                    "time": dt.strftime("%H:%M"),
                    "price": px,
                    "avg_price": avg_px,
                    "volume": int(vol),
                    "pct_chg": round((px - prev_close) / prev_close * 100.0, 2),
                }
            )
        return {
            "symbol": self._clean_symbol(symbol),
            "date": trade_date,
            "prev_close": round(prev_close, 2),
            "ticks": ticks,
        }

    @classmethod
    def _to_em_f10_code(cls, symbol: str) -> str:
        tx = cls._to_tx_code(symbol)
        return tx[:2].upper() + tx[2:]

    @classmethod
    def _parse_qt_parts(cls, symbol: str, parts: list[str]) -> dict:
        if len(parts) < 46 or not parts[1].strip():
            return {}

        def _f(idx: int) -> float:
            try:
                return float(parts[idx]) if idx < len(parts) and parts[idx] != "" else 0.0
            except Exception:
                return 0.0

        ts_raw = parts[30] if len(parts) > 30 else ""
        date_str = f"{ts_raw[:4]}-{ts_raw[4:6]}-{ts_raw[6:8]}" if len(ts_raw) >= 8 else ""
        time_str = f"{ts_raw[8:10]}:{ts_raw[10:12]}:{ts_raw[12:14]}" if len(ts_raw) >= 14 else ""
        return {
            "symbol": cls._clean_symbol(symbol),
            "name": parts[1].strip(),
            "date": date_str,
            "time": time_str,
            "close": round(_f(3), 2),
            "prev_close": round(_f(4), 2),
            "open": round(_f(5), 2),
            "volume": _f(6),
            "amount_wan": round(_f(37), 2),
            "bid1_price": round(_f(9), 2),
            "bid1_vol": _f(10),
            "bid3_vol_sum": _f(10) + _f(12) + _f(14),
            "ask1_price": round(_f(19), 2),
            "ask1_vol": _f(20),
            "pct_chg": round(_f(32), 2),
            "high": round(_f(33), 2),
            "low": round(_f(34), 2),
            "turnover_rate": round(_f(38), 2),
            "amplitude_pct": round(_f(43), 2),
            "float_mcap": round(_f(44), 2),
            "total_mcap": round(_f(45), 2),
        }

    def get_realtime_quote(self, symbol: str, *, bypass_cache: bool = False) -> dict:
        """Fetch real-time snapshot (name, OHLCV, pct_chg, turnover_rate, float/total mcap) via qt.gtimg.cn."""
        tx_code = self._to_tx_code(symbol)
        cache_key = f"qt_{tx_code}"
        if not bypass_cache:
            cached = self._read_cache(cache_key, intraday=True)
            if isinstance(cached, dict) and cached.get("symbol"):
                return cached

        r = self._gentle_get(f"https://qt.gtimg.cn/q={tx_code}", timeout=6)
        text = r.text
        if '="' not in text:
            return {}
        parts = text.split('="', 1)[1].split("~")
        snap = self._parse_qt_parts(symbol, parts)
        if snap:
            self._write_cache(cache_key, snap)
        return snap

    def get_realtime_quotes_batch(
        self, symbols: list[str], *, bypass_cache: bool = False
    ) -> dict[str, dict]:
        """Batch-fetch real-time snapshots in 1 HTTP request per 40 stocks via qt.gtimg.cn."""
        result: dict[str, dict] = {}
        missing: list[tuple[str, str]] = []
        for sym in symbols:
            code = self._clean_symbol(sym)
            tx_code = self._to_tx_code(code)
            if not bypass_cache:
                cached = self._read_cache(f"qt_{tx_code}", intraday=True)
                if isinstance(cached, dict) and cached.get("symbol"):
                    result[code] = cached
                    continue
            missing.append((code, tx_code))

        for i in range(0, len(missing), 40):
            chunk = missing[i : i + 40]
            q_str = ",".join(tx for _, tx in chunk)
            try:
                r = self._gentle_get(f"https://qt.gtimg.cn/q={q_str}", timeout=8)
                for line in r.text.splitlines():
                    if '="' not in line:
                        continue
                    head, body = line.split('="', 1)
                    tx_code = head.replace("v_", "").strip().lower()
                    parts = body.rstrip('";').split("~")
                    code = self._clean_symbol(tx_code)
                    snap = self._parse_qt_parts(code, parts)
                    if snap:
                        self._write_cache(f"qt_{tx_code}", snap)
                        result[code] = snap
            except Exception:
                continue
        return result

    def _get_kline_sohu(self, symbol: str, days: int = 60) -> pd.DataFrame:
        """Fetch historical A-share daily OHLCV + turnover_rate from Sohu hisHq (works for SH/SZ/BJ 920xxx on AWS)."""
        code = self._clean_symbol(symbol)
        end_dt = datetime.now(_CST)
        start_dt = end_dt - timedelta(days=int(days * 1.9) + 25)
        url = (
            f"https://q.stock.sohu.com/hisHq?code=cn_{code}"
            f"&start={start_dt.strftime('%Y%m%d')}&end={end_dt.strftime('%Y%m%d')}"
        )
        r = self._gentle_get(url, timeout=8)
        payload = r.json()
        if not isinstance(payload, list) or not payload or payload[0].get("status") != 0:
            return pd.DataFrame()
        hq = payload[0].get("hq") or []
        if not hq:
            return pd.DataFrame()

        rows = []
        # Sohu format (newest-first): [date, open, close, chg, pct_chg%, low, high, volume, amount, turnover%]
        for item in reversed(hq):
            if len(item) < 8:
                continue
            try:
                pct_val = float(str(item[4]).replace("%", ""))
            except Exception:
                pct_val = 0.0
            try:
                tr_val = float(str(item[9]).replace("%", "")) if len(item) > 9 and item[9] != "-" else 0.0
            except Exception:
                tr_val = 0.0
            rows.append(
                {
                    "date": str(item[0]),
                    "open": round(float(item[1]), 2),
                    "close": round(float(item[2]), 2),
                    "low": round(float(item[5]), 2),
                    "high": round(float(item[6]), 2),
                    "volume": float(item[7]),
                    "pct_chg": round(pct_val, 2),
                    "turnover_rate": round(tr_val, 2),
                }
            )
        if not rows:
            return pd.DataFrame()

        # Overlay live intraday bar from qt.gtimg.cn if Sohu hasn't published today's bar yet
        try:
            snap = self.get_realtime_quote(code)
            if snap and snap.get("date") and snap.get("close", 0) > 0 and snap.get("open", 0) > 0:
                live_row = {
                    "date": snap["date"],
                    "open": snap["open"],
                    "close": snap["close"],
                    "low": snap["low"] or min(snap["open"], snap["close"]),
                    "high": snap["high"] or max(snap["open"], snap["close"]),
                    "volume": snap["volume"],
                    "pct_chg": snap["pct_chg"],
                    "turnover_rate": snap["turnover_rate"],
                }
                if rows[-1]["date"] == snap["date"]:
                    rows[-1] = live_row
                elif snap["date"] > rows[-1]["date"]:
                    rows.append(live_row)
        except Exception:
            pass

        df = pd.DataFrame(rows).tail(days).reset_index(drop=True)
        return df

    @staticmethod
    def _overlay_live_quote_on_df(hist_df: pd.DataFrame, snap: dict) -> pd.DataFrame:
        """Append or update today's live bar onto persisted historical bars."""
        if not snap or not snap.get("date") or snap.get("close", 0) <= 0 or snap.get("open", 0) <= 0:
            return hist_df
        rows = hist_df.to_dict(orient="records")
        live_row = {
            "date": snap["date"],
            "open": snap["open"],
            "close": snap["close"],
            "low": snap["low"] or min(snap["open"], snap["close"]),
            "high": snap["high"] or max(snap["open"], snap["close"]),
            "volume": snap["volume"],
            "pct_chg": snap["pct_chg"],
            "turnover_rate": snap["turnover_rate"],
        }
        if rows and rows[-1]["date"] == snap["date"]:
            rows[-1] = live_row
        elif not rows or snap["date"] > rows[-1]["date"]:
            rows.append(live_row)
        return pd.DataFrame(rows)

    @staticmethod
    def _parse_ths_jsonp(text: str) -> dict:
        """Extract JSON object from a Tonghuashun quotebridge_...({...}) JSONP payload."""
        if not text:
            return {}
        m = re.search(r"\((\{.*\})\)\s*;?\s*$", text.strip(), re.S)
        if not m:
            start = text.find("{")
            end = text.rfind("}")
            if start < 0 or end <= start:
                return {}
            raw_json = text[start : end + 1]
        else:
            raw_json = m.group(1)
        try:
            obj = json.loads(raw_json)
            return obj if isinstance(obj, dict) else {}
        except Exception:
            return {}

    def _get_kline_ths(self, symbol: str, days: int = 60) -> pd.DataFrame:
        """Fetch Tonghuashun pre-adjusted (qfq) daily OHLCV + turnover_rate (last.js + today.js)."""
        code = self._clean_symbol(symbol)
        ths_key = f"hs_{code}"
        ths_headers = {"Referer": "https://stockpage.10jqka.com.cn/"}

        r = self._gentle_get(
            f"https://d.10jqka.com.cn/v6/line/{ths_key}/01/last.js",
            timeout=8,
            extra_headers=ths_headers,
        )
        obj = self._parse_ths_jsonp(r.text)
        raw_data = str(obj.get("data") or "").strip()
        if not raw_data:
            return pd.DataFrame()

        rows: list[dict] = []
        # THS format: date(YYYYMMDD),open,high,low,close,volume(shares),amount(yuan),turnover_rate(%)
        for chunk in raw_data.split(";"):
            parts = chunk.split(",")
            if len(parts) < 6 or len(parts[0]) < 8:
                continue
            try:
                d_raw = parts[0].strip()
                d_fmt = f"{d_raw[:4]}-{d_raw[4:6]}-{d_raw[6:8]}"
                o = round(float(parts[1]), 2)
                h = round(float(parts[2]), 2)
                l = round(float(parts[3]), 2)
                c = round(float(parts[4]), 2)
                vol_hands = round(float(parts[5]) / 100.0, 2)
                tr = round(float(parts[7]), 2) if len(parts) > 7 and parts[7] != "" else 0.0
                if o <= 0 or c <= 0:
                    continue
                rows.append(
                    {
                        "date": d_fmt,
                        "open": o,
                        "close": c,
                        "high": h,
                        "low": l,
                        "volume": vol_hands,
                        "turnover_rate": tr,
                    }
                )
            except Exception:
                continue

        if not rows:
            return pd.DataFrame()

        # Overlay today's live THS candle (today.js) so intraday / just-closed bar is always fresh
        today_overlaid = False
        try:
            r_today = self._gentle_get(
                f"https://d.10jqka.com.cn/v6/line/{ths_key}/01/today.js",
                timeout=6,
                extra_headers=ths_headers,
            )
            t_obj = self._parse_ths_jsonp(r_today.text).get(ths_key) or {}
            t_raw = str(t_obj.get("1") or "").strip()
            if len(t_raw) == 8:
                t_date = f"{t_raw[:4]}-{t_raw[4:6]}-{t_raw[6:8]}"
                t_open = round(float(t_obj.get("7") or 0.0), 2)
                t_high = round(float(t_obj.get("8") or 0.0), 2)
                t_low = round(float(t_obj.get("9") or 0.0), 2)
                t_close = round(float(t_obj.get("11") or 0.0), 2)
                t_vol_hands = round(float(t_obj.get("13") or 0.0) / 100.0, 2)
                t_tr = round(float(t_obj.get("1968584") or 0.0), 2)
                if t_open > 0 and t_close > 0:
                    live_row = {
                        "date": t_date,
                        "open": t_open,
                        "close": t_close,
                        "high": t_high or max(t_open, t_close),
                        "low": t_low or min(t_open, t_close),
                        "volume": t_vol_hands,
                        "turnover_rate": t_tr,
                    }
                    if rows[-1]["date"] == t_date:
                        rows[-1] = live_row
                    elif t_date > rows[-1]["date"]:
                        rows.append(live_row)
                    today_overlaid = True
        except Exception:
            pass

        df = pd.DataFrame(rows)
        if not today_overlaid:
            try:
                snap = self.get_realtime_quote(code)
                df = self._overlay_live_quote_on_df(df, snap)
            except Exception:
                pass
        df["pct_chg"] = (df["close"].pct_change().fillna(0.0) * 100.0).round(2)
        return df.tail(days).reset_index(drop=True)

    def get_local_kline_with_quote(
        self, symbol: str, days: int = 90, snap: Optional[dict] = None
    ) -> pd.DataFrame:
        """
        Zero-upstream-history synthesis: read cached/persisted historical bars from local memory or SQLite
        and overlay the latest real-time quote snapshot onto today's bar (0 Tonghuashun K-line requests).
        """
        code = self._clean_symbol(symbol)
        tx_code = self._to_tx_code(code)
        fetch_days = max(days, 90)
        cache_key = f"kline_ths_{tx_code}"

        base_df = pd.DataFrame()
        cached = self._read_cache(cache_key)
        if isinstance(cached, list) and len(cached) >= 3:
            base_df = pd.DataFrame(cached)
        else:
            try:
                base_df = self.history_store.get_final_bars(code, limit=fetch_days)
            except Exception:
                base_df = pd.DataFrame()

        if base_df.empty:
            return base_df

        quote = snap if snap is not None else self.get_realtime_quote(code)
        if quote:
            base_df = self._overlay_live_quote_on_df(base_df, quote)
        return base_df.tail(days).reset_index(drop=True)

    def get_kline(self, symbol: str, days: int = 60) -> pd.DataFrame:
        """
        Fetch daily OHLCV K-line with 3-tier caching:
        1) In-memory + disk 10-min/post-close hot cache (unified per symbol)
        2) Persistent SQLite closed historical bars + tiny qt.gtimg.cn live overlay (zero history re-fetch!)
        3) Upstream chain: Tonghuashun 10jqka qfq (primary) -> Tencent newfqkline -> Sohu hisHq -> Yahoo
        """
        code = self._clean_symbol(symbol)
        tx_code = self._to_tx_code(code)
        fetch_days = max(days, 90)
        cache_key = f"kline_ths_{tx_code}"

        # Tier 1: Hot memory/disk cache (historical bars locked 10-min/post-close; live today bar overlaid in market hours)
        cached = self._read_cache(cache_key)
        if isinstance(cached, list) and len(cached) >= min(days, 3):
            df_cached = pd.DataFrame(cached)
            if self._is_market_hours():
                try:
                    snap = self.get_realtime_quote(code)
                    if snap:
                        df_cached = self._overlay_live_quote_on_df(df_cached, snap)
                except Exception:
                    pass
            return df_cached.tail(days).reset_index(drop=True)

        # Tier 2: Persistent SQLite closed bars + single live quote overlay
        try:
            hist_df = self.history_store.get_final_bars(code, limit=fetch_days)
            if len(hist_df) >= min(days, 40):
                last_dt_str = str(hist_df.iloc[-1]["date"])
                now_cst = datetime.now(_CST)
                last_dt = datetime.strptime(last_dt_str, "%Y-%m-%d").date()
                gap_days = (now_cst.date() - last_dt).days
                # If persisted history is within 4 calendar days (covers weekends/holidays),
                # only overlay the tiny qt.gtimg.cn realtime quote without re-pulling history!
                if gap_days <= 4:
                    snap = self.get_realtime_quote(code)
                    if snap and snap.get("date"):
                        snap_dt = datetime.strptime(snap["date"], "%Y-%m-%d").date()
                        # Ensure no missing trading day between last_dt and snap_dt (<=4 cal days & <=1 trading day gap)
                        if (snap_dt - last_dt).days <= 4 and (
                            snap["date"] == last_dt_str
                            or (snap_dt.weekday() == 0 and (snap_dt - last_dt).days <= 3)
                            or (snap_dt - last_dt).days <= 1
                        ):
                            merged_df = self._overlay_live_quote_on_df(hist_df, snap)
                            self.history_store.upsert_final_bars(code, merged_df.tail(2))
                            self._write_cache(cache_key, merged_df.to_dict(orient="records"))
                            return merged_df.tail(days).reset_index(drop=True)
        except Exception:
            pass

        # Tier 3: Cold fetch from upstream (and persist closed bars to SQLite permanently)
        df = pd.DataFrame()

        # 3a. Tonghuashun (10jqka) pre-adjusted daily K-line + today.js (PRIMARY)
        if time.monotonic() >= getattr(self, "_ths_blocked_until", 0.0):
            try:
                ths_df = self._get_kline_ths(code, days=fetch_days)
                if len(ths_df) >= 3:
                    df = ths_df
            except requests.HTTPError as exc:
                if exc.response is not None and exc.response.status_code in (403, 429, 501):
                    self._ths_blocked_until = time.monotonic() + 600.0
            except Exception:
                pass

        # 3b. Tencent newfqkline fallback (supports SH/SZ/BJ 920xxx + turnover_rate; skips if 501 WAF active)
        if (df.empty or len(df) < 3) and time.monotonic() >= getattr(self, "_ifzq_blocked_until", 0.0):
            try:
                url = (
                    "https://proxy.finance.qq.com/ifzqgtimg/appstock/app/newfqkline/get"
                    f"?param={tx_code},day,,,{fetch_days},qfq"
                )
                r = self._gentle_get(url, timeout=8)
                payload = r.json()
                stock_data = payload.get("data", {}).get(tx_code, {})
                raw_bars = stock_data.get("qfqday") or stock_data.get("day") or []
                rows = []
                for item in raw_bars:
                    if len(item) < 6:
                        continue
                    tr = 0.0
                    if len(item) > 7:
                        try:
                            tr = float(item[7])
                        except Exception:
                            tr = 0.0
                    rows.append(
                        {
                            "date": str(item[0]),
                            "open": float(item[1]),
                            "close": float(item[2]),
                            "high": float(item[3]),
                            "low": float(item[4]),
                            "volume": float(item[5]),
                            "turnover_rate": round(tr, 2),
                        }
                    )
                if rows:
                    df = pd.DataFrame(rows)
                    df["pct_chg"] = (df["close"].pct_change().fillna(0.0) * 100.0).round(2)
            except requests.HTTPError as exc:
                if exc.response is not None and exc.response.status_code in (403, 501):
                    self._ifzq_blocked_until = time.monotonic() + 1800.0
            except Exception:
                pass

        # 3c. Sohu hisHq fallback (works on AWS for ALL SH/SZ/BJ 920xxx + includes turnover_rate)
        if df.empty or len(df) < 3:
            try:
                sohu_df = self._get_kline_sohu(code, days=fetch_days)
                if len(sohu_df) > len(df):
                    df = sohu_df
            except Exception:
                pass

        # 3d. Yahoo Finance fallback (SH/SZ)
        if df.empty:
            try:
                df = self._get_kline_yahoo(code, days=fetch_days)
            except Exception:
                pass

        if not df.empty:
            self.history_store.upsert_final_bars(code, df)
            self._write_cache(cache_key, df.to_dict(orient="records"))
            return df.tail(days).reset_index(drop=True)
        return df

    def get_stock_name(self, symbol: str) -> str:
        """Fetch real-time Chinese stock name via qt.gtimg.cn."""
        try:
            snap = self.get_realtime_quote(symbol)
            if snap.get("name"):
                return snap["name"]
        except Exception:
            pass
        return self._clean_symbol(symbol)

    def _get_profile_ths(self, code: str) -> dict:
        """Fetch Tonghuashun F10 company region, Shenwan industry, and concept tags (SH/SZ/BJ)."""
        ths_headers = {"Referer": "https://basic.10jqka.com.cn/"}
        industry = ""
        sub_industry = ""
        region = ""
        concepts: list[str] = []

        try:
            rc = self._gentle_get(
                f"https://basic.10jqka.com.cn/{code}/company.html",
                timeout=6,
                extra_headers=ths_headers,
            )
            rc.encoding = "gbk"
            txt = rc.text
            m_reg = re.search(r"所属地域.*?<span[^>]*>(.*?)</span>", txt, re.S)
            if m_reg:
                region = re.sub(r"<[^>]+>", "", m_reg.group(1)).strip()
            m_ind = re.search(r"所属申万行业.*?<span[^>]*>(.*?)</span>", txt, re.S)
            if m_ind:
                raw_ind = re.sub(r"<[^>]+>", "", m_ind.group(1)).strip()
                parts = [p.strip() for p in re.split(r"[—\-/]+", raw_ind) if p.strip()]
                if parts:
                    industry = parts[0]
                    sub_industry = parts[-1] if len(parts) > 1 else parts[0]
        except Exception:
            pass

        try:
            rgn = self._gentle_get(
                f"https://basic.10jqka.com.cn/{code}/concept.html",
                timeout=6,
                extra_headers=ths_headers,
            )
            rgn.encoding = "gbk"
            for g in re.findall(
                r'class="gnName"[^>]*>\s*(?:<a[^>]*>)?\s*([^<\n]+)', rgn.text
            ):
                bname = g.strip()
                if bname and bname not in concepts:
                    concepts.append(bname)
                if len(concepts) >= 14:
                    break
        except Exception:
            pass

        return {
            "industry": industry,
            "sub_industry": sub_industry,
            "region": region,
            "concepts": concepts,
            "f10_source": "同花顺F10" if (industry or concepts or region) else "",
        }

    def get_stock_profile(self, symbol: str) -> dict:
        """Fetch F10 industry, sub-industry, region, concept themes (THS primary, EastMoney fallback, 24h cached)."""
        code = self._clean_symbol(symbol)
        em_code = self._to_em_f10_code(code)

        # Static F10 fields cached for 24 hours (v2 key prioritizes THS F10)
        f10_key = f"f10_ths_{code}"
        f10_path = self._cache_path(f10_key)
        f10: Optional[dict] = None
        if f10_path.exists():
            mtime = datetime.fromtimestamp(f10_path.stat().st_mtime)
            if datetime.now() - mtime <= timedelta(hours=24):
                try:
                    f10 = json.loads(f10_path.read_text(encoding="utf-8"))
                except Exception:
                    f10 = None

        if f10 is None:
            # 1. Primary: Tonghuashun F10 (basic.10jqka.com.cn)
            ths_f10 = self._get_profile_ths(code)
            industry = ths_f10.get("industry", "")
            sub_industry = ths_f10.get("sub_industry", "")
            region = ths_f10.get("region", "")
            concepts = list(ths_f10.get("concepts") or [])
            f10_source = ths_f10.get("f10_source", "")

            # 2. Fallback: EastMoney F10 for any missing fields
            if not industry or not region:
                try:
                    r1 = self._gentle_get(
                        f"https://emweb.securities.eastmoney.com/PC_HSF10/CompanySurvey/PageAjax?code={em_code}",
                        timeout=6,
                    )
                    jb_list = r1.json().get("jbzl") or []
                    if jb_list:
                        jb = jb_list[0]
                        if not industry:
                            em_ind = str(jb.get("EM2016") or "").strip()
                            parts = [p.strip() for p in em_ind.split("-") if p.strip()]
                            if parts:
                                industry = parts[0]
                                sub_industry = parts[-1] if len(parts) > 1 else parts[0]
                            elif jb.get("INDUSTRYCSRC1"):
                                csrc = str(jb["INDUSTRYCSRC1"]).split("-")
                                industry = csrc[0].strip()
                                sub_industry = csrc[-1].strip()
                        if not region:
                            region = str(jb.get("PROVINCE") or "").strip()
                        if not f10_source and (industry or region):
                            f10_source = "东方财富F10(兜底)"
                except Exception:
                    pass

            if not concepts:
                try:
                    r2 = self._gentle_get(
                        f"https://emweb.securities.eastmoney.com/PC_HSF10/CoreConception/PageAjax?code={em_code}",
                        timeout=6,
                    )
                    ssbk = r2.json().get("ssbk") or []
                    for item in ssbk:
                        bname = str(item.get("BOARD_NAME") or "").strip()
                        if bname and bname not in concepts:
                            concepts.append(bname)
                        if len(concepts) >= 14:
                            break
                    if not f10_source and concepts:
                        f10_source = "东方财富F10(兜底)"
                except Exception:
                    pass

            f10 = {
                "industry": industry,
                "sub_industry": sub_industry,
                "region": region,
                "concepts": concepts,
                "f10_source": f10_source,
            }
            if industry or concepts or region:
                self._write_cache(f10_key, f10)

        snap = {}
        try:
            snap = self.get_realtime_quote(code)
        except Exception:
            snap = {}

        return {
            "symbol": code,
            "industry": f10.get("industry", ""),
            "sub_industry": f10.get("sub_industry", ""),
            "region": f10.get("region", ""),
            "concepts": f10.get("concepts", []),
            "f10_source": f10.get("f10_source", ""),
            "float_mcap": snap.get("float_mcap", 0.0),
            "total_mcap": snap.get("total_mcap", 0.0),
            "turnover_rate": snap.get("turnover_rate", 0.0),
        }

    def _get_intraday_ths(self, symbol: str) -> dict:
        """Fetch real-time 1-minute intraday ticks from Tonghuashun (exact per-min volume, amount & VWAP)."""
        code = self._clean_symbol(symbol)
        ths_key = f"hs_{code}"
        r = self._gentle_get(
            f"https://d.10jqka.com.cn/v6/time/{ths_key}/last.js",
            timeout=8,
            extra_headers={"Referer": "https://stockpage.10jqka.com.cn/"},
        )
        info = self._parse_ths_jsonp(r.text).get(ths_key) or {}
        raw_data = str(info.get("data") or "").strip()
        if not raw_data:
            return {"symbol": code, "date": "", "prev_close": 0.0, "ticks": []}

        d_raw = str(info.get("date") or "").strip()
        trade_date = f"{d_raw[:4]}-{d_raw[4:6]}-{d_raw[6:8]}" if len(d_raw) == 8 else d_raw
        try:
            prev_close = float(info.get("pre") or 0.0)
        except Exception:
            prev_close = 0.0

        ticks: list[dict] = []
        # THS intraday row: HHMM,price,bar_amount_yuan,avg_price,bar_volume_shares
        for row in raw_data.split(";"):
            parts = row.split(",")
            if len(parts) < 5 or not parts[1]:
                continue
            try:
                t_raw = parts[0].strip()
                px = float(parts[1])
                if px <= 0:
                    continue
                avg_px = float(parts[3]) if parts[3] else px
                vol_hands = int(round(float(parts[4] or 0.0) / 100.0))
                if prev_close <= 0:
                    prev_close = px
                t_fmt = f"{t_raw[:2]}:{t_raw[2:]}" if len(t_raw) == 4 else t_raw
                ticks.append(
                    {
                        "time": t_fmt,
                        "price": round(px, 2),
                        "avg_price": round(avg_px, 2),
                        "volume": max(0, vol_hands),
                        "pct_chg": round((px - prev_close) / prev_close * 100.0, 2),
                    }
                )
            except Exception:
                continue

        return {
            "symbol": code,
            "date": trade_date,
            "prev_close": round(prev_close, 2),
            "data_source": "同花顺分时",
            "ticks": ticks,
        }

    def get_intraday(self, symbol: str) -> dict:
        """Fetch real-time 1-minute intraday ticks (Tonghuashun primary -> Tencent -> Yahoo fallback)."""
        code = self._clean_symbol(symbol)
        tx_code = self._to_tx_code(code)
        cache_key = f"intraday_ths_{tx_code}"
        cached = self._read_cache(cache_key, intraday=True, ttl_seconds=30.0)
        if isinstance(cached, dict) and cached.get("ticks"):
            return cached

        result = {"symbol": code, "date": "", "prev_close": 0.0, "ticks": []}

        # 1. Primary: Tonghuashun 1-minute intraday (exact per-min volume, amount & VWAP)
        if time.monotonic() >= getattr(self, "_ths_blocked_until", 0.0):
            try:
                ths_res = self._get_intraday_ths(code)
                if ths_res.get("ticks"):
                    result = ths_res
            except requests.HTTPError as exc:
                if exc.response is not None and exc.response.status_code in (403, 429, 501):
                    self._ths_blocked_until = time.monotonic() + 600.0
            except Exception:
                pass

        # 2. Fallback 1: Tencent minute query
        if not result.get("ticks") and time.monotonic() >= getattr(self, "_ifzq_blocked_until", 0.0):
            try:
                url = f"https://proxy.finance.qq.com/ifzqgtimg/appstock/app/minute/query?code={tx_code}"
                r = self._gentle_get(url, timeout=8)
                payload = r.json()
                stock_data = payload.get("data", {}).get(tx_code, {})
                min_info = stock_data.get("data", {})
                raw_lines = min_info.get("data", [])
                trade_date = str(min_info.get("date", ""))
                if len(trade_date) == 8:
                    trade_date = f"{trade_date[:4]}-{trade_date[4:6]}-{trade_date[6:]}"

                qt = stock_data.get("qt", {}).get(tx_code, [])
                prev_close = float(qt[4]) if len(qt) > 4 and qt[4] else 0.0

                ticks = []
                prev_cum_vol = 0.0
                for line in raw_lines:
                    parts = str(line).split()
                    if len(parts) < 4:
                        continue
                    t_raw, px_s, cum_vol_s, cum_amt_s = parts[0], parts[1], parts[2], parts[3]
                    px = float(px_s)
                    cum_vol = float(cum_vol_s)
                    cum_amt = float(cum_amt_s)
                    bar_vol = max(0.0, cum_vol - prev_cum_vol)
                    prev_cum_vol = cum_vol
                    avg_px = round(cum_amt / (cum_vol * 100.0), 2) if cum_vol > 0 else px
                    if prev_close <= 0:
                        prev_close = px
                    t_fmt = f"{t_raw[:2]}:{t_raw[2:]}" if len(t_raw) == 4 else t_raw
                    ticks.append(
                        {
                            "time": t_fmt,
                            "price": round(px, 2),
                            "avg_price": avg_px,
                            "volume": int(bar_vol),
                            "pct_chg": round((px - prev_close) / prev_close * 100.0, 2),
                        }
                    )
                if ticks:
                    result = {
                        "symbol": code,
                        "date": trade_date,
                        "prev_close": round(prev_close, 2),
                        "data_source": "腾讯分时(兜底)",
                        "ticks": ticks,
                    }
            except requests.HTTPError as exc:
                if exc.response is not None and exc.response.status_code in (403, 501):
                    self._ifzq_blocked_until = time.monotonic() + 1800.0
            except Exception:
                pass

        # 3. Fallback 2: Yahoo Finance 1-minute intraday
        if not result.get("ticks"):
            try:
                y_res = self._get_intraday_yahoo(code)
                if y_res.get("ticks"):
                    y_res["data_source"] = "Yahoo分时(兜底)"
                    result = y_res
            except Exception:
                pass

        if result.get("ticks"):
            self._write_cache(cache_key, result)
        return result

    # ============================================================
    # PHASE 2 & 3: BENCHMARK INDICES, SECTORS, FULL MARKET & SENTIMENT
    # ============================================================
    def get_index_kline(self, index_tx_code: str, days: int = 45, force: bool = False) -> pd.DataFrame:
        """Fetch benchmark index daily OHLCV + amount (万元) via Sohu zs_ + live qt overlay."""
        tx = index_tx_code.lower()
        code6 = self._clean_symbol(tx)
        cache_key = f"idx_{tx}_{days}"
        if not force:
            cached = self._read_cache(cache_key)
            if isinstance(cached, list) and cached:
                return pd.DataFrame(cached)

        end_dt = datetime.now(_CST)
        start_dt = end_dt - timedelta(days=int(days * 1.9) + 20)
        rows = []
        try:
            url = (
                f"https://q.stock.sohu.com/hisHq?code=zs_{code6}"
                f"&start={start_dt.strftime('%Y%m%d')}&end={end_dt.strftime('%Y%m%d')}"
            )
            r = self._gentle_get(url, timeout=8)
            payload = r.json()
            if isinstance(payload, list) and payload and payload[0].get("status") == 0:
                for item in reversed(payload[0].get("hq") or []):
                    if len(item) < 9:
                        continue
                    try:
                        pct = float(str(item[4]).replace("%", ""))
                    except Exception:
                        pct = 0.0
                    try:
                        amt_wan = float(item[8])
                    except Exception:
                        amt_wan = 0.0
                    rows.append(
                        {
                            "date": str(item[0]),
                            "open": float(item[1]),
                            "close": float(item[2]),
                            "low": float(item[5]),
                            "high": float(item[6]),
                            "volume": float(item[7]),
                            "amount_yi": round(amt_wan / 10000.0, 2),
                            "pct_chg": round(pct, 2),
                        }
                    )
        except Exception:
            pass

        # Live overlay from qt.gtimg.cn
        try:
            r_qt = self._gentle_get(f"https://qt.gtimg.cn/q={tx}", timeout=6)
            if '="' in r_qt.text:
                parts = r_qt.text.split('="', 1)[1].split("~")
                if len(parts) > 37 and parts[3]:
                    ts_raw = parts[30] if len(parts) > 30 else ""
                    d_str = f"{ts_raw[:4]}-{ts_raw[4:6]}-{ts_raw[6:8]}" if len(ts_raw) >= 8 else ""
                    amt_wan = float(parts[37]) if parts[37] else 0.0
                    live_row = {
                        "date": d_str,
                        "open": float(parts[5] or parts[3]),
                        "close": float(parts[3]),
                        "low": float(parts[34] or parts[3]),
                        "high": float(parts[33] or parts[3]),
                        "volume": float(parts[6] or 0.0),
                        "amount_yi": round(amt_wan / 10000.0, 2),
                        "pct_chg": round(float(parts[32] or 0.0), 2),
                    }
                    if d_str:
                        if rows and rows[-1]["date"] == d_str:
                            rows[-1] = live_row
                        elif not rows or d_str > rows[-1]["date"]:
                            rows.append(live_row)
        except Exception:
            pass

        if not rows:
            return pd.DataFrame()
        df = pd.DataFrame(rows).tail(days).reset_index(drop=True)
        self._write_cache(cache_key, df.to_dict(orient="records"))
        return df

    @staticmethod
    def _parse_float(val, default: float = 0.0) -> float:
        try:
            if val is None or val == "" or val == "-":
                return default
            return float(val)
        except Exception:
            return default

    def _load_sector_daily_history(self) -> dict[str, dict[str, float]]:
        p = self.cache_dir / "sector_daily_history.json"
        if p.exists():
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return data
            except Exception:
                pass
        return {}

    def _save_sector_daily_history(self, hist: dict[str, dict[str, float]]) -> None:
        p = self.cache_dir / "sector_daily_history.json"
        # Keep only the latest 12 trading days per board to keep file tiny
        trimmed = {}
        for code, dm in hist.items():
            if isinstance(dm, dict):
                keys = sorted(dm.keys())[-12:]
                trimmed[code] = {k: dm[k] for k in keys}
        try:
            p.write_text(json.dumps(trimmed, ensure_ascii=False), encoding="utf-8")
        except Exception:
            pass

    def get_sector_rank(self, board_type: str = "hy2", count: int = 28) -> list[dict]:
        """Fetch top-N hot industries (hy2) or concepts (gn) sorted by real-time pct_chg, with pct_yest/pct_3d/pct_5d."""
        btype = "gn" if board_type == "gn" else "hy2"
        cache_key = f"sector_rank_v2_{btype}_{count}"
        cached = self._read_cache(cache_key, intraday=True, ttl_seconds=60.0)
        if isinstance(cached, list) and cached:
            return cached

        url = (
            "https://proxy.finance.qq.com/cgi/cgi-bin/rank/pt/getRank"
            f"?board_type={btype}&sort_type=priceRatio&direct=down&offset=0&count={count}"
        )
        r = self._gentle_get(url, timeout=8)
        payload = r.json()
        if payload.get("code") != 0:
            raise RuntimeError(f"Tencent sector rank error: {payload.get('msg')}")

        today_str = datetime.now(_CST).strftime("%Y-%m-%d")
        sec_hist = self._load_sector_daily_history()
        hist_dirty = False

        items = []
        for idx, row in enumerate(payload.get("data", {}).get("rank_list") or []):
            lzg = row.get("lzg") or {}
            bcode = str(row.get("code") or "")
            zgb = str(row.get("zgb") or "--")
            zdf = round(self._parse_float(row.get("zdf")), 2)

            raw_d5 = row.get("zdf_d5") if row.get("zdf_d5") not in (None, "") else row.get("zf_5d")
            raw_d3 = row.get("zdf_d3") if row.get("zdf_d3") not in (None, "") else row.get("zf_3d")
            raw_yest = row.get("zdf_yest") if row.get("zdf_yest") not in (None, "") else row.get("pre_zdf")

            pct_5d: Optional[float] = round(self._parse_float(raw_d5), 2) if raw_d5 not in (None, "") else None
            pct_3d: Optional[float] = round(self._parse_float(raw_d3), 2) if raw_d3 not in (None, "") else None
            pct_yest: Optional[float] = round(self._parse_float(raw_yest), 2) if raw_yest not in (None, "") else None

            if bcode:
                bmap = sec_hist.setdefault(bcode, {})
                if bmap.get(today_str) != zdf:
                    bmap[today_str] = zdf
                    hist_dirty = True
                prev_dates = sorted(d for d in bmap.keys() if d < today_str)
                if pct_yest is None and prev_dates:
                    pct_yest = round(float(bmap[prev_dates[-1]]), 2)
                if pct_3d is None and len(prev_dates) >= 2:
                    prod = (1.0 + zdf / 100.0) * (1.0 + float(bmap[prev_dates[-1]]) / 100.0) * (1.0 + float(bmap[prev_dates[-2]]) / 100.0)
                    pct_3d = round((prod - 1.0) * 100.0, 2)
                if pct_5d is None and len(prev_dates) >= 4:
                    prod = 1.0 + zdf / 100.0
                    for pdt in prev_dates[-4:]:
                        prod *= 1.0 + float(bmap[pdt]) / 100.0
                    pct_5d = round((prod - 1.0) * 100.0, 2)

            leader_code = self._clean_symbol(lzg.get("code") or "") if lzg.get("code") else ""
            # Cold-start backfill: if local board history has <3 days, derive reference from leader K-line in SQLite/THS
            if (pct_yest is None or pct_3d is None or pct_5d is None) and leader_code:
                try:
                    ldf = self.history_store.get_final_bars(leader_code, limit=8)
                    if len(ldf) < 6 and idx < 15:
                        ldf = self.get_kline(leader_code, days=10)
                    if len(ldf) >= 6:
                        closes = [float(x) for x in ldf["close"].tolist()]
                        if pct_yest is None and len(closes) >= 3 and closes[-3] > 0:
                            pct_yest = round((closes[-2] - closes[-3]) / closes[-3] * 100.0, 2)
                        if pct_3d is None and len(closes) >= 4 and closes[-4] > 0:
                            pct_3d = round((closes[-1] - closes[-4]) / closes[-4] * 100.0, 2)
                        if pct_5d is None and len(closes) >= 6 and closes[-6] > 0:
                            pct_5d = round((closes[-1] - closes[-6]) / closes[-6] * 100.0, 2)
                except Exception:
                    pass

            zljlr_yi = round(self._parse_float(row.get("zljlr")) / 10000.0, 2)
            items.append(
                {
                    "rank": idx + 1,
                    "code": bcode,
                    "name": str(row.get("name") or ""),
                    "pct_chg": zdf,
                    "speed": round(self._parse_float(row.get("speed")), 2),
                    "pct_3d": pct_3d,
                    "pct_5d": pct_5d,
                    "pct_yest": pct_yest,
                    "up_ratio": zgb,  # 上涨家数/总家数
                    "turnover_rate": round(self._parse_float(row.get("hsl")), 2),
                    "main_net_inflow_yi": zljlr_yi,
                    "leader_name": str(lzg.get("name") or ""),
                    "leader_code": leader_code,
                    "leader_pct": round(self._parse_float(lzg.get("zdf")), 2),
                }
            )
        if hist_dirty:
            self._save_sector_daily_history(sec_hist)
        self._write_cache(cache_key, items)
        return items

    def _normalize_rank_stock(self, row: dict) -> dict:
        tx_code = str(row.get("code") or "")
        code = self._clean_symbol(tx_code)
        name = str(row.get("name") or "").strip()
        zdf = round(self._parse_float(row.get("zdf")), 2)
        zllr = self._parse_float(row.get("zllr"))
        zllc = self._parse_float(row.get("zllc"))
        zljlr = self._parse_float(row.get("zljlr"))
        zllr_d5 = self._parse_float(row.get("zllr_d5"))
        zllc_d5 = self._parse_float(row.get("zllc_d5"))
        zljlr_5d = round((zllr_d5 - zllc_d5) / 10000.0, 2)

        # Limit-up / limit-down heuristic by board
        is_st = "ST" in name.upper()
        if is_st:
            lu_t, ld_t = 4.8, -4.8
        elif code.startswith(("300", "301", "688", "689")):
            lu_t, ld_t = 19.7, -19.7
        elif code.startswith(("8", "4", "92")):
            lu_t, ld_t = 29.7, -29.7
        else:
            lu_t, ld_t = 9.8, -9.8

        return {
            "symbol": code,
            "tx_code": tx_code,
            "name": name,
            "close": round(self._parse_float(row.get("zxj")), 2),
            "pct_chg": zdf,
            "speed": round(self._parse_float(row.get("speed")), 2),
            "amplitude_pct": round(self._parse_float(row.get("zf")), 2),
            "turnover_rate": round(self._parse_float(row.get("hsl")), 2),
            "float_mcap": round(self._parse_float(row.get("ltsz")), 2),
            "total_mcap": round(self._parse_float(row.get("zsz")), 2),
            "turnover_wan": round(self._parse_float(row.get("turnover")), 1),
            "pct_5d": round(self._parse_float(row.get("zdf_d5")), 2),
            "pct_10d": round(self._parse_float(row.get("zdf_d10")), 2),
            "pct_20d": round(self._parse_float(row.get("zdf_d20")), 2),
            "main_net_inflow_yi": round(zljlr / 10000.0, 2),
            "main_inflow_yi": round(zllr / 10000.0, 2),
            "main_outflow_yi": round(zllc / 10000.0, 2),
            "main_net_inflow_5d_yi": zljlr_5d,
            "is_limit_up": zdf >= lu_t,
            "is_limit_down": zdf <= ld_t,
            "is_st": is_st,
        }

    def get_sector_constituents(self, board_code: str, count: int = 50) -> list[dict]:
        """Fetch constituent stocks of a Tencent sector/concept board."""
        cache_key = f"sector_stocks_{board_code}_{count}"
        cached = self._read_cache(cache_key, intraday=True, ttl_seconds=60.0)
        if isinstance(cached, list) and cached:
            return cached

        url = (
            "https://proxy.finance.qq.com/cgi/cgi-bin/rank/hs/getBoardRankList"
            f"?_appver=11.17.0&board_code={board_code}&sort_type=priceRatio"
            f"&direct=down&offset=0&count={min(200, count)}"
        )
        r = self._gentle_get(url, timeout=8)
        payload = r.json()
        if payload.get("code") != 0:
            raise RuntimeError(f"Tencent sector constituents error: {payload.get('msg')}")

        items = [self._normalize_rank_stock(x) for x in (payload.get("data", {}).get("rank_list") or [])]
        self._write_cache(cache_key, items)
        return items

    def get_market_snapshot(self) -> list[dict]:
        """
        Gently fetch full A-share market snapshot (~5500 stocks in count=200 pages, 3 workers).
        Cached 10 minutes during trading hours and 60 minutes after market close.
        """
        cache_key = "market_snapshot_all"
        p = self._cache_path(cache_key)
        ttl = timedelta(minutes=10) if self._is_market_hours() else timedelta(minutes=60)
        if p.exists():
            mtime = datetime.fromtimestamp(p.stat().st_mtime)
            if datetime.now() - mtime <= ttl:
                try:
                    data = json.loads(p.read_text(encoding="utf-8"))
                    if isinstance(data, list) and len(data) > 1000:
                        return data
                except Exception:
                    pass

        first_url = (
            "https://proxy.finance.qq.com/cgi/cgi-bin/rank/hs/getBoardRankList"
            "?_appver=11.17.0&board_code=aStock&sort_type=priceRatio&direct=down&offset=0&count=200"
        )
        r0 = self._gentle_get(first_url, timeout=8).json()
        if r0.get("code") != 0:
            raise RuntimeError(f"Tencent market snapshot error: {r0.get('msg')}")

        total = int(r0.get("data", {}).get("total") or 0)
        all_rows = list(r0.get("data", {}).get("rank_list") or [])
        offsets = list(range(200, min(total, 6000), 200))

        def _fetch_page(off: int) -> list[dict]:
            url = (
                "https://proxy.finance.qq.com/cgi/cgi-bin/rank/hs/getBoardRankList"
                f"?_appver=11.17.0&board_code=aStock&sort_type=priceRatio&direct=down&offset={off}&count=200"
            )
            rp = self._gentle_get(url, timeout=8).json()
            return list(rp.get("data", {}).get("rank_list") or []) if rp.get("code") == 0 else []

        with ThreadPoolExecutor(max_workers=3) as ex:
            futs = [ex.submit(_fetch_page, off) for off in offsets]
            for fut in as_completed(futs):
                try:
                    all_rows.extend(fut.result())
                except Exception:
                    continue

        seen: set[str] = set()
        normalized: list[dict] = []
        for row in all_rows:
            item = self._normalize_rank_stock(row)
            if item["symbol"] and item["symbol"] not in seen and item["close"] > 0:
                seen.add(item["symbol"])
                normalized.append(item)

        if len(normalized) > 500:
            self._write_cache(cache_key, normalized)
        return normalized

    def get_recent_trading_dates(self, n: int = 12) -> list[str]:
        """Return the latest `n` A-share trading dates in YYYYMMDD format (ascending)."""
        try:
            df = self.get_kline("600519", days=max(25, n + 10))
            if df is not None and not df.empty:
                dates = [str(d).replace("-", "")[:8] for d in df["date"].tail(n).tolist()]
                if len(dates) >= min(n, 3):
                    return dates
        except Exception:
            pass
        # Fallback: recent weekdays in CST
        out: list[str] = []
        cur = datetime.now(_CST)
        while len(out) < n:
            if cur.weekday() < 5:
                out.append(cur.strftime("%Y%m%d"))
            cur -= timedelta(days=1)
        return list(reversed(out))

    def get_ths_daily_limit_pools(self, trade_date: str) -> dict:
        """
        Fetch Tonghuashun official daily limit-up pool (收盘涨停) + open-limit pool (盘中炸板).
        - Historical closed trading days are permanently cached on disk (0 upstream hits on repeat).
        - Today's trading session is cached for 3 minutes, and locked after 15:05 CST.
        """
        d8 = str(trade_date).replace("-", "").strip()[:8]
        now_cst = datetime.now(_CST)
        today8 = now_cst.strftime("%Y%m%d")
        is_closed_day = (d8 < today8) or (d8 == today8 and (now_cst.hour > 15 or (now_cst.hour == 15 and now_cst.minute >= 5)))

        cache_path = self.cache_dir / f"ths_limit_pool_{d8}.json"
        if cache_path.exists():
            try:
                cached = json.loads(cache_path.read_text(encoding="utf-8"))
                if isinstance(cached, dict) and cached.get("date") == d8:
                    if is_closed_day and cached.get("closed_locked"):
                        return cached
                    mtime = datetime.fromtimestamp(cache_path.stat().st_mtime)
                    if datetime.now() - mtime <= timedelta(minutes=3):
                        return cached
            except Exception:
                pass

        ths_headers = {
            "Referer": "https://data.10jqka.com.cn/datacenterph/limitup/limtupInfo.html",
            "Origin": "https://data.10jqka.com.cn",
        }
        fields = "199112,10,9001,330323,330324,330325,9002,330329,133971,133970,1968584,3475914,9003,9004"

        def _fetch_ep(ep: str) -> list[dict]:
            rows: list[dict] = []
            page = 1
            while page <= 5:
                url = (
                    f"https://data.10jqka.com.cn/dataapi/limit_up/{ep}"
                    f"?page={page}&limit=200&field={fields}"
                    f"&filter=HS,GEM2STAR,ST&date={d8}&order_field=330324&order_type=0"
                )
                r = self._gentle_get(url, timeout=8, extra_headers=ths_headers)
                obj = r.json()
                if obj.get("status_code") != 0:
                    break
                data = obj.get("data") or {}
                info = data.get("info") or []
                for it in info:
                    code = str(it.get("code") or "").strip()
                    if not code:
                        continue
                    rows.append(
                        {
                            "symbol": code,
                            "name": str(it.get("name") or "").strip(),
                            "reason": str(it.get("reason_type") or "").strip(),
                            "limit_up_type": str(it.get("limit_up_type") or "").strip(),
                            "open_num": int(it.get("open_num") or 0),
                            "is_new": int(it.get("is_new") or 0),
                            "high_days": str(it.get("high_days") or "").strip(),
                            "change_rate": round(self._parse_float(it.get("change_rate")), 2),
                            "turnover_rate": round(self._parse_float(it.get("turnover_rate")), 2),
                        }
                    )
                pg = data.get("page") or {}
                if page >= int(pg.get("count") or 1):
                    break
                page += 1
            return rows

        limit_up = _fetch_ep("limit_up_pool")
        open_limit = _fetch_ep("open_limit_pool")
        payload = {
            "date": d8,
            "closed_locked": bool(is_closed_day and (limit_up or open_limit)),
            "limit_up": limit_up,
            "open_limit": open_limit,
        }
        if limit_up or open_limit:
            try:
                cache_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            except Exception:
                pass
        return payload

    def get_recent_consecutive_leaders(
        self,
        window_days: int = 10,
        min_consec: int = 2,
        limit: int = 45,
    ) -> list[HotStockInfo]:
        """
        Collect full-market non-ST/non-BJ stocks that achieved >= `min_consec` consecutive
        sealed limit-ups within the last `window_days` trading days (from THS daily limit-up pools).
        Ensures off-hot-list consecutive leaders (e.g. 三星新材) are never missed by the B-point scanner.
        """
        cache_key = f"consec_leaders_v1_{window_days}_{min_consec}_{limit}"
        cached = self._read_cache(cache_key)
        if isinstance(cached, list) and cached:
            if not hasattr(self, "_consec_reason_map"):
                self._consec_reason_map = {}
            for item in cached:
                if item.get("symbol") and item.get("note"):
                    self._consec_reason_map[item["symbol"]] = str(item["note"])
            return [HotStockInfo(**item) for item in cached[:limit]]

        dates = self.get_recent_trading_dates(window_days)
        if not dates:
            return []

        def _load_one(d8: str) -> dict:
            try:
                return self.get_ths_daily_limit_pools(d8)
            except Exception:
                return {"date": d8, "limit_up": []}

        with ThreadPoolExecutor(max_workers=4) as ex:
            day_pools = list(ex.map(_load_one, dates))

        lu_indices: dict[str, set[int]] = {}
        names: dict[str, str] = {}
        reasons: dict[str, str] = {}
        for idx, dp in enumerate(day_pools):
            for it in dp.get("limit_up") or []:
                if it.get("is_new"):
                    continue
                sym = str(it.get("symbol") or "").strip()
                nm = str(it.get("name") or "").strip()
                if not sym or "ST" in nm.upper() or sym.startswith(("8", "4", "92")):
                    continue
                lu_indices.setdefault(sym, set()).add(idx)
                if nm:
                    names[sym] = nm
                if it.get("reason"):
                    reasons[sym] = str(it["reason"])

        if not hasattr(self, "_consec_reason_map"):
            self._consec_reason_map: dict[str, str] = {}
        self._consec_reason_map.update(reasons)

        n_days = len(dates)
        scored: list[tuple[int, int, int, str]] = []
        for sym, idx_set in lu_indices.items():
            seq = sorted(idx_set)
            max_run = cur = 1
            best_end = seq[-1]
            for i in range(1, len(seq)):
                if seq[i] == seq[i - 1] + 1:
                    cur += 1
                    if cur >= max_run:
                        max_run = cur
                        best_end = seq[i]
                else:
                    cur = 1
            if max_run >= min_consec:
                # Prioritize >=3-board leaders or 2-board leaders still within active 7-day B-point window
                in_active_win = 1 if (max_run >= 3 or best_end >= n_days - 6) else 0
                scored.append((in_active_win, max_run, best_end, sym))

        scored.sort(reverse=True)
        out: list[HotStockInfo] = []
        for _, max_run, _, sym in scored[:limit]:
            out.append(
                HotStockInfo(
                    symbol=sym,
                    name=names.get(sym, sym),
                    sector=f"连板龙池·{max_run}连板",
                    hot_rank=0,
                    note=reasons.get(sym, ""),
                )
            )
        if out:
            self._write_cache(cache_key, [x.__dict__ for x in out])
        return out

    def get_consec_leader_reason_map(self) -> dict[str, str]:
        return dict(getattr(self, "_consec_reason_map", {}))

    @staticmethod
    def _compute_intraday_turnover_progress(
        trade_date: str, now_cst: Optional[datetime] = None
    ) -> tuple[bool, float]:
        """
        Return (is_intraday, cumulative_volume_share) using A-share's empirical
        U-shaped intraday turnover curve (morning 09:30-11:30 ~60%, afternoon 13:00-15:00 ~40%).
        Returns (False, 1.0) once market closes (>=15:00 CST) or for prior dates.
        """
        now = now_cst or datetime.now(_CST)
        if now.weekday() >= 5 or trade_date != now.strftime("%Y-%m-%d"):
            return False, 1.0
        hhmm = now.hour * 100 + now.minute
        if hhmm < 930 or hhmm >= 1500:
            return False, 1.0

        if hhmm <= 1130:
            elapsed = (now.hour - 9) * 60 + (now.minute - 30)
        elif hhmm < 1300:
            elapsed = 120
        else:
            elapsed = 120 + (now.hour - 13) * 60 + now.minute
        m = max(5, min(240, elapsed))

        # Empirical A-share cumulative turnover checkpoints: (elapsed_trading_min, share)
        curve = (
            (0, 0.00),
            (15, 0.14),
            (30, 0.24),
            (60, 0.38),
            (90, 0.50),
            (120, 0.60),
            (150, 0.69),
            (180, 0.78),
            (210, 0.87),
            (240, 1.00),
        )
        for i in range(1, len(curve)):
            m0, p0 = curve[i - 1]
            m1, p1 = curve[i]
            if m <= m1:
                ratio = (m - m0) / max(1, (m1 - m0))
                return True, round(p0 + (p1 - p0) * ratio, 4)
        return True, 1.0

    def _load_saved_index_curves(self) -> dict[str, dict[str, float]]:
        p = self.cache_dir / "index_intraday_curves.json"
        if not p.exists():
            return {}
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _save_index_curves(self, curves: dict[str, dict[str, float]]) -> None:
        # Retain latest 7 trading days of 1-minute cumulative curves
        trimmed = {k: curves[k] for k in sorted(curves.keys())[-7:]}
        try:
            (self.cache_dir / "index_intraday_curves.json").write_text(
                json.dumps(trimmed, ensure_ascii=False), encoding="utf-8"
            )
        except Exception:
            pass

    def _persist_closed_ths_curve(self, trade_date: str) -> None:
        """Persist today's closed 1-minute SH+SZ cumulative turnover from THS so tomorrow's 较上一日此时 is 100% exact on AWS."""
        import re

        curves = self._load_saved_index_curves()
        if trade_date in curves and len(curves[trade_date]) >= 200:
            return
        compact_date = trade_date.replace("-", "")
        per_code: dict[str, dict[str, float]] = {}
        for ths_code in ("hs_1A0001", "hs_399001"):
            try:
                r = self._gentle_get(
                    f"https://d.10jqka.com.cn/v6/time/{ths_code}/last.js",
                    timeout=6,
                    extra_headers={"Referer": "https://stockpage.10jqka.com.cn/"},
                )
                m = re.search(r"\((\{.*\})\)", r.text, re.S)
                if not m:
                    continue
                obj = json.loads(m.group(1)).get(ths_code) or {}
                if str(obj.get("date") or "") != compact_date:
                    continue
                bars = [b for b in str(obj.get("data") or "").split(";") if b]
                cum = 0.0
                c_map: dict[str, float] = {}
                for b in bars:
                    parts = b.split(",")
                    if len(parts) < 3 or not parts[0]:
                        continue
                    try:
                        cum += float(parts[2] or 0.0) / 1e8
                    except Exception:
                        continue
                    c_map[parts[0]] = round(cum, 2)
                if len(c_map) >= 200:
                    per_code[ths_code] = c_map
            except Exception:
                continue
        if len(per_code) == 2:
            sh_m = per_code["hs_1A0001"]
            sz_m = per_code["hs_399001"]
            all_hm = sorted(set(sh_m.keys()) | set(sz_m.keys()))
            merged: dict[str, float] = {}
            last_sh = 0.0
            last_sz = 0.0
            for hm in all_hm:
                if hm in sh_m:
                    last_sh = sh_m[hm]
                if hm in sz_m:
                    last_sz = sz_m[hm]
                merged[hm] = round(last_sh + last_sz, 2)
            curves[trade_date] = merged
            self._save_index_curves(curves)

    def _get_prev_day_minute_curve(
        self, prev_date: str, prev_sh_yi: float, prev_sz_yi: float
    ) -> tuple[dict[str, float], str]:
        """
        Resolve yesterday's minute-by-minute cumulative SH+SZ turnover (亿元):
        1) Local persisted curve (saved from THS/Tencent — 0 network calls, 100% exact)
        2) Tencent 5-day 1-min API (exact yuan turnover, skipped if 501 WAF active)
        3) Yahoo Finance 5d/5m exact yesterday volume curve × yesterday's exact SH/SZ daily turnover (AWS-proof!)
        """
        curves = self._load_saved_index_curves()
        if prev_date in curves and len(curves[prev_date]) >= 40:
            return curves[prev_date], "exact_cached"

        compact_prev = prev_date.replace("-", "")
        # Tier 2: Tencent 5-day 1-minute cumulative turnover
        if time.monotonic() >= getattr(self, "_ifzq_blocked_until", 0.0):
            try:
                per_idx: dict[str, dict[str, float]] = {}
                for code in ("sh000001", "sz399001"):
                    r = self._gentle_get(
                        f"https://proxy.finance.qq.com/ifzqgtimg/appstock/app/day/query?code={code}",
                        timeout=6,
                    )
                    days = r.json().get("data", {}).get(code, {}).get("data") or []
                    for d_obj in days:
                        if str(d_obj.get("date") or "") == compact_prev:
                            cmap: dict[str, float] = {}
                            for line in d_obj.get("data") or []:
                                ps = str(line).split()
                                if len(ps) >= 4:
                                    cmap[ps[0]] = round(float(ps[3]) / 1e8, 2)
                            if len(cmap) >= 60:
                                per_idx[code] = cmap
                            break
                if len(per_idx) == 2:
                    sh_m, sz_m = per_idx["sh000001"], per_idx["sz399001"]
                    all_hm = sorted(set(sh_m.keys()) | set(sz_m.keys()))
                    merged: dict[str, float] = {}
                    l_sh = l_sz = 0.0
                    for hm in all_hm:
                        if hm in sh_m:
                            l_sh = sh_m[hm]
                        if hm in sz_m:
                            l_sz = sz_m[hm]
                        merged[hm] = round(l_sh + l_sz, 2)
                    curves[prev_date] = merged
                    self._save_index_curves(curves)
                    return merged, "exact_tencent"
            except requests.HTTPError as exc:
                if exc.response is not None and exc.response.status_code in (403, 501):
                    self._ifzq_blocked_until = time.monotonic() + 1800.0
            except Exception:
                pass

        # Tier 3: Yahoo Finance 5d/5m exact yesterday volume curve scaled to yesterday's real SH/SZ turnover
        try:
            per_yh: dict[str, dict[str, float]] = {}
            for ys, full_yi in (("000001.SS", prev_sh_yi), ("399001.SZ", prev_sz_yi)):
                if full_yi <= 0:
                    continue
                r = self._gentle_get(
                    f"https://query1.finance.yahoo.com/v8/finance/chart/{ys}?range=5d&interval=5m",
                    timeout=6,
                )
                res = (r.json().get("chart", {}).get("result") or [None])[0]
                if not res:
                    continue
                ts_list = res.get("timestamp") or []
                vols = (res.get("indicators", {}).get("quote") or [{}])[0].get("volume") or []
                day_bars: list[tuple[str, float]] = []
                for t_val, v_val in zip(ts_list, vols):
                    dt = datetime.fromtimestamp(t_val, _CST)
                    if dt.strftime("%Y-%m-%d") == prev_date:
                        day_bars.append((dt.strftime("%H%M"), float(v_val or 0.0)))
                tot_v = sum(v for _, v in day_bars)
                if tot_v > 0 and len(day_bars) >= 30:
                    cum_v = 0.0
                    cmap = {}
                    for hm, v in day_bars:
                        cum_v += v
                        cmap[hm] = round(full_yi * (cum_v / tot_v), 2)
                    per_yh[ys] = cmap
            if len(per_yh) == 2:
                sh_m, sz_m = per_yh["000001.SS"], per_yh["399001.SZ"]
                all_hm = sorted(set(sh_m.keys()) | set(sz_m.keys()))
                merged = {}
                l_sh = l_sz = 0.0
                for hm in all_hm:
                    if hm in sh_m:
                        l_sh = sh_m[hm]
                    if hm in sz_m:
                        l_sz = sz_m[hm]
                    merged[hm] = round(l_sh + l_sz, 2)
                curves[prev_date] = merged
                self._save_index_curves(curves)
                return merged, "yahoo_5m"
        except Exception:
            pass

        return {}, "curve_est"

    @staticmethod
    def _lookup_curve_at_hhmm(curve: dict[str, float], target_hhmm: str) -> Optional[float]:
        """Find cumulative turnover at exact target_hhmm or nearest earlier minute."""
        if not curve:
            return None
        if target_hhmm in curve:
            return curve[target_hhmm]
        earlier = [hm for hm in curve.keys() if hm <= target_hhmm]
        if earlier:
            return curve[max(earlier)]
        return curve[min(curve.keys())]

    def get_sentiment_summary(self, force: bool = False) -> dict:
        """Compute full-market sentiment (1.1.4): breadth, 2-market turnover (SH+SZ) + real-time same-time diff, limit stats, cap tiers, capital flow, 3d history."""
        if not force:
            cached = self._read_cache("sentiment_summary")
            if (
                isinstance(cached, dict)
                and cached.get("date")
                and cached.get("turnover", {}).get("market_scope") == "沪深两市"
                and "prev_same_time_yi" in (cached.get("turnover") or {})
            ):
                return dict(cached)
        snapshot = self.get_market_snapshot()
        sh_df = self.get_index_kline("sh000001", days=10, force=force)
        sz_df = self.get_index_kline("sz399001", days=10, force=force)

        # 1. Breadth & Limit counts
        up_cnt = sum(1 for x in snapshot if x["pct_chg"] > 0)
        down_cnt = sum(1 for x in snapshot if x["pct_chg"] < 0)
        flat_cnt = len(snapshot) - up_cnt - down_cnt
        total_cnt = max(1, len(snapshot))

        lu_stocks = [x for x in snapshot if x["is_limit_up"]]
        ld_stocks = [x for x in snapshot if x["is_limit_down"]]
        lu_cnt = len(lu_stocks)
        ld_cnt = len(ld_stocks)
        lu_ratio_pct = round(lu_cnt / total_cnt * 100.0, 3)

        # Yesterday's limit-up today average premium (approximate via strong 5d/10d active leaders or cached prev LU list)
        prev_lu_avg_pct: Optional[float] = None
        hist_path = self.cache_dir / "sentiment_history.json"
        history: dict[str, dict] = {}
        if hist_path.exists():
            try:
                history = json.loads(hist_path.read_text(encoding="utf-8"))
            except Exception:
                history = {}

        trade_date = str(sh_df.iloc[-1]["date"]) if not sh_df.empty else datetime.now(_CST).strftime("%Y-%m-%d")
        snap_by_sym = {x["symbol"]: x for x in snapshot}
        prev_dates = sorted([d for d in history.keys() if d < trade_date])
        if prev_dates:
            prev_lu_syms = history[prev_dates[-1]].get("lu_symbols") or []
            matched = [snap_by_sym[s]["pct_chg"] for s in prev_lu_syms if s in snap_by_sym]
            if matched:
                prev_lu_avg_pct = round(sum(matched) / len(matched), 2)

        # Fallback estimate if first day running: inspect top 15 high 5-day gainers that were limit-up yesterday
        if prev_lu_avg_pct is None:
            candidates = sorted(snapshot, key=lambda x: x["pct_5d"], reverse=True)[:15]
            prev_lu_rets: list[float] = []
            for cand in candidates:
                try:
                    kdf = self.get_kline(cand["symbol"], days=6)
                    if len(kdf) >= 2:
                        yest_pct = float(kdf.iloc[-2]["pct_chg"])
                        if yest_pct >= 9.8:
                            prev_lu_rets.append(cand["pct_chg"])
                except Exception:
                    continue
            if prev_lu_rets:
                prev_lu_avg_pct = round(sum(prev_lu_rets) / len(prev_lu_rets), 2)

        # 2. Two-market turnover (沪深两市: SH + SZ) & real-time 「较上一日此时」 exact comparison
        daily_5d = []
        if not sh_df.empty and not sz_df.empty:
            sz_map = {str(r["date"]): float(r["amount_yi"]) for _, r in sz_df.iterrows()}
            for _, r in sh_df.tail(6).iterrows():
                d = str(r["date"])
                sh_amt = float(r["amount_yi"])
                sz_amt = sz_map.get(d, 0.0)
                if d == trade_date and (sh_amt <= 0.0 or sz_amt <= 0.0):
                    # Safeguard against transient qt.gtimg.cn timeout on one of the two indices:
                    # fall back to summing all individual SH/SZ stocks from the live snapshot (~99.98% exact)
                    if sh_amt <= 0.0:
                        sh_amt = round(
                            sum(x["turnover_wan"] for x in snapshot if x["tx_code"].startswith("sh")) / 10000.0,
                            2,
                        )
                    if sz_amt <= 0.0:
                        sz_amt = round(
                            sum(x["turnover_wan"] for x in snapshot if x["tx_code"].startswith("sz")) / 10000.0,
                            2,
                        )
                daily_5d.append(
                    {
                        "date": d,
                        "sh_yi": round(sh_amt, 2),
                        "sz_yi": round(sz_amt, 2),
                        "turnover_yi": round(sh_amt + sz_amt, 1),
                        "sh_pct": round(float(r["pct_chg"]), 2),
                    }
                )

        today_amt = daily_5d[-1]["turnover_yi"] if daily_5d else 0.0
        prev_item = daily_5d[-2] if len(daily_5d) >= 2 else None
        prev_amt = prev_item["turnover_yi"] if prev_item else today_amt
        now_cst = datetime.now(_CST)
        is_intraday, progress = self._compute_intraday_turnover_progress(trade_date, now_cst)

        compare_time = "15:00"
        same_time_source = "close"
        if is_intraday:
            hhmm_num = now_cst.hour * 100 + now_cst.minute
            if 1130 < hhmm_num < 1300:
                target_hhmm = "1130"
                compare_time = "11:30"
            else:
                target_hhmm = now_cst.strftime("%H%M")
                compare_time = now_cst.strftime("%H:%M")

            prev_same_time_amt: Optional[float] = None
            if prev_item:
                prev_curve, same_time_source = self._get_prev_day_minute_curve(
                    prev_item["date"], prev_item["sh_yi"], prev_item["sz_yi"]
                )
                prev_same_time_amt = self._lookup_curve_at_hhmm(prev_curve, target_hhmm)

            if prev_same_time_amt is not None and prev_same_time_amt > 0:
                eff_progress = min(1.0, max(0.02, prev_same_time_amt / max(1.0, prev_amt)))
                same_time_diff_amt = round(today_amt - prev_same_time_amt, 1)
                projected_amt = round(today_amt / eff_progress, 1)
                diff_amt = round(projected_amt - prev_amt, 1)
                progress = round(eff_progress, 4)
            else:
                prev_same_time_amt = round(prev_amt * progress, 1)
                same_time_diff_amt = round(today_amt - prev_same_time_amt, 1)
                projected_amt = round(today_amt / progress, 1) if progress > 0 else today_amt
                diff_amt = round(projected_amt - prev_amt, 1)
                same_time_source = "curve_est"
            same_time_diff_pct = (
                round((same_time_diff_amt / prev_same_time_amt) * 100.0, 1)
                if prev_same_time_amt > 0
                else 0.0
            )
        else:
            # Market closed: persist today's exact 1-min THS curve on disk for tomorrow's 较上一日此时
            if trade_date == now_cst.strftime("%Y-%m-%d") and (now_cst.hour * 100 + now_cst.minute) >= 1502:
                try:
                    self._persist_closed_ths_curve(trade_date)
                except Exception:
                    pass
            prev_same_time_amt = prev_amt
            projected_amt = today_amt
            diff_amt = round(today_amt - prev_amt, 1)
            same_time_diff_amt = diff_amt
            same_time_diff_pct = round((diff_amt / prev_amt) * 100.0, 1) if prev_amt > 0 else 0.0
        diff_pct = round((diff_amt / prev_amt) * 100.0, 1) if prev_amt > 0 else 0.0

        # Use projected full-day turnover for today during trading hours so 3d/5d averages aren't depressed intraday
        daily_for_avg = [dict(x) for x in daily_5d]
        if is_intraday and daily_for_avg:
            daily_for_avg[-1]["turnover_yi"] = projected_amt
        last3 = daily_for_avg[-3:] if len(daily_for_avg) >= 3 else daily_for_avg
        last5 = daily_for_avg[-5:] if len(daily_for_avg) >= 5 else daily_for_avg
        avg_3d_amt = round(sum(x["turnover_yi"] for x in last3) / max(1, len(last3)), 1)
        avg_5d_amt = round(sum(x["turnover_yi"] for x in last5) / max(1, len(last5)), 1)
        up_days_3d = sum(1 for x in last3 if x["sh_pct"] > 0)
        up_days_5d = sum(1 for x in last5 if x["sh_pct"] > 0)
        sh_pct_today = daily_5d[-1]["sh_pct"] if daily_5d else 0.0

        # 3. Market-cap tier comparison (float_mcap: 0-50, 50-300, 300+)
        small = [x["pct_chg"] for x in snapshot if 0 < x["float_mcap"] < 50]
        mid = [x["pct_chg"] for x in snapshot if 50 <= x["float_mcap"] < 300]
        large = [x["pct_chg"] for x in snapshot if x["float_mcap"] >= 300]
        cap_compare = {
            "large_avg_pct": round(sum(large) / max(1, len(large)), 2),
            "large_count": len(large),
            "mid_avg_pct": round(sum(mid) / max(1, len(mid)), 2),
            "mid_count": len(mid),
            "small_avg_pct": round(sum(small) / max(1, len(small)), 2),
            "small_count": len(small),
            "sh_pct": sh_pct_today,
        }

        # 4. Capital flow Top 20 (single-day zljlr & 5-day zljlr_5d)
        non_zero_flow = [x for x in snapshot if x["main_net_inflow_yi"] != 0.0]
        inflow_top20 = sorted(non_zero_flow, key=lambda x: x["main_net_inflow_yi"], reverse=True)[:20]
        outflow_top20 = sorted(non_zero_flow, key=lambda x: x["main_net_inflow_yi"])[:20]

        non_zero_5d = [x for x in snapshot if x["main_net_inflow_5d_yi"] != 0.0]
        inflow_5d_top20 = sorted(non_zero_5d, key=lambda x: x["main_net_inflow_5d_yi"], reverse=True)[:20]
        outflow_5d_top20 = sorted(non_zero_5d, key=lambda x: x["main_net_inflow_5d_yi"])[:20]

        # 5. Persist daily snapshot into sentiment_history.json for 3-day comparison
        history[trade_date] = {
            "date": trade_date,
            "up_count": up_cnt,
            "down_count": down_cnt,
            "flat_count": flat_cnt,
            "turnover_yi": today_amt,
            "diff_turnover_yi": diff_amt,
            "limit_up_count": lu_cnt,
            "limit_down_count": ld_cnt,
            "limit_up_ratio_pct": lu_ratio_pct,
            "prev_lu_avg_pct": prev_lu_avg_pct,
            "large_avg_pct": cap_compare["large_avg_pct"],
            "mid_avg_pct": cap_compare["mid_avg_pct"],
            "small_avg_pct": cap_compare["small_avg_pct"],
            "sh_pct": sh_pct_today,
            "lu_symbols": [x["symbol"] for x in lu_stocks[:120]],
        }
        # Keep only last 15 trading days
        for old_k in sorted(history.keys())[:-15]:
            history.pop(old_k, None)
        try:
            hist_path.write_text(json.dumps(history, ensure_ascii=False), encoding="utf-8")
        except Exception:
            pass

        # Build 3-day comparison list (always align turnover_yi to latest 沪深两市 index sum)
        raw_last3 = daily_5d[-3:] if len(daily_5d) >= 3 else daily_5d
        history_3d = []
        for d_item in reversed(raw_last3):
            d = d_item["date"]
            if d in history:
                rec = dict(history[d])
                rec["turnover_yi"] = d_item["turnover_yi"]
                rec.pop("lu_symbols", None)
                history_3d.append(rec)
            else:
                history_3d.append(
                    {
                        "date": d,
                        "turnover_yi": d_item["turnover_yi"],
                        "sh_pct": d_item["sh_pct"],
                        "up_count": None,
                        "down_count": None,
                        "limit_up_count": None,
                        "limit_down_count": None,
                        "limit_up_ratio_pct": None,
                        "prev_lu_avg_pct": None,
                        "large_avg_pct": None,
                        "mid_avg_pct": None,
                        "small_avg_pct": None,
                    }
                )

        # Simple composite mood score (1.1.4.0 此时情绪 - 初版指标)
        up_ratio = up_cnt / total_cnt
        mood_score = round(
            min(
                100.0,
                max(
                    0.0,
                    up_ratio * 60.0
                    + min(25.0, lu_cnt / 4.0)
                    + (15.0 if diff_amt > 0 else max(0.0, 10.0 + diff_amt / 500.0))
                    - min(20.0, ld_cnt * 0.8),
                ),
            ),
            1,
        )
        if mood_score >= 70:
            mood_label = "亢奋 / 主升赚钱效应"
        elif mood_score >= 52:
            mood_label = "偏暖 / 结构性轮动"
        elif mood_score >= 35:
            mood_label = "分歧 / 弱震荡"
        else:
            mood_label = "冰点 / 谨慎防守"

        payload = {
            "date": trade_date,
            "mood": {"score": mood_score, "label": mood_label},
            "breadth": {
                "up_count": up_cnt,
                "down_count": down_cnt,
                "flat_count": flat_cnt,
                "total_count": total_cnt,
            },
            "turnover": {
                "market_scope": "沪深两市",
                "is_intraday": is_intraday,
                "compare_time": compare_time,
                "same_time_source": same_time_source,
                "progress_pct": round(progress * 100.0, 1),
                "today_yi": today_amt,
                "projected_yi": projected_amt,
                "prev_yi": prev_amt,
                "prev_same_time_yi": prev_same_time_amt,
                "diff_yi": diff_amt,
                "same_time_diff_yi": same_time_diff_amt,
                "same_time_diff_pct": same_time_diff_pct,
                "diff_pct": diff_pct,
                "avg_3d_yi": avg_3d_amt,
                "avg_5d_yi": avg_5d_amt,
                "up_days_3d": up_days_3d,
                "up_days_5d": up_days_5d,
                "daily_5d": daily_5d[-5:],
            },
            "limit_stats": {
                "limit_up_count": lu_cnt,
                "limit_down_count": ld_cnt,
                "limit_up_ratio_pct": lu_ratio_pct,
                "prev_lu_avg_pct": prev_lu_avg_pct,
            },
            "cap_compare": cap_compare,
            "capital_flow": {
                "inflow_top20": inflow_top20,
                "outflow_top20": outflow_top20,
                "inflow_5d_top20": inflow_5d_top20,
                "outflow_5d_top20": outflow_5d_top20,
            },
            "history_3d": history_3d,
        }
        self._write_cache("sentiment_summary", payload)
        return payload

    def warm_hot_pool(self, top_n: int = 30) -> dict:
        """
        Gently pre-warm market sentiment, benchmark indices, and top-N hot stocks
        (K-lines, intraday ticks, F10 profiles) into server cache/SQLite.
        Skips any item already fresh in cache so no duplicate upstream calls are made.
        """
        now_cst = datetime.now(_CST)
        today_str = now_cst.strftime("%Y-%m-%d")
        in_market = self._is_market_hours(now_cst)

        # Outside trading hours: if today's post-close warm already completed, skip completely
        if (
            not in_market
            and self._warm_state.get("last_warm_post_close")
            and self._warm_state.get("last_warm_date") == today_str
        ):
            return self.get_cache_status()

        if self._warm_state.get("running"):
            return self.get_cache_status()

        self._warm_state["running"] = True
        warmed = 0
        try:
            # 1. Warm benchmark indices (used by sentiment & anomaly checks)
            for bcode in ("sh000001", "sz399001", "sz399006", "sh000688"):
                try:
                    self.get_index_kline(bcode, days=45)
                except Exception:
                    pass

            # 2. Warm full-market sentiment snapshot (pinned on homepage)
            try:
                self.get_sentiment_summary()
            except Exception:
                pass

            # 3. Warm hot pool + recent consecutive-board leaders quotes & K-lines
            hot = self.get_hot_stocks(top_n=top_n)
            seen_syms = {s.symbol for s in hot}
            syms = [s.symbol for s in hot]
            try:
                for ld in self.get_recent_consecutive_leaders(window_days=10, min_consec=2, limit=40):
                    if ld.symbol not in seen_syms:
                        seen_syms.add(ld.symbol)
                        syms.append(ld.symbol)
            except Exception:
                pass
            try:
                self.get_realtime_quotes_batch(syms)
            except Exception:
                pass

            def _warm_one(sym: str) -> bool:
                ok = False
                try:
                    df = self.get_kline(sym, days=90)
                    if not df.empty:
                        ok = True
                except Exception:
                    pass
                try:
                    self.get_intraday(sym)
                except Exception:
                    pass
                try:
                    self.get_stock_profile(sym)
                except Exception:
                    pass
                return ok

            with ThreadPoolExecutor(max_workers=2) as ex:
                for res in ex.map(_warm_one, syms):
                    if res:
                        warmed += 1

            self._warm_state.update(
                {
                    "last_warm_at": now_cst.strftime("%H:%M:%S"),
                    "last_warm_date": today_str,
                    "last_warm_post_close": not in_market,
                    "warmed_count": warmed,
                }
            )
        finally:
            self._warm_state["running"] = False

        return self.get_cache_status()

    def get_cache_status(self) -> dict:
        """Return server-side cache & persistent SQLite store telemetry."""
        db_stats = self.history_store.get_persisted_stats()
        return {
            "market_open": self._is_market_hours(),
            "interval_min": self.cache_ttl_minutes,
            "running": bool(self._warm_state.get("running")),
            "last_warm_at": self._warm_state.get("last_warm_at") or "",
            "warmed_count": int(self._warm_state.get("warmed_count") or 0),
            "persisted_symbols": db_stats["persisted_symbols"],
            "persisted_bars": db_stats["persisted_bars"],
            "latest_persisted_date": db_stats["latest_persisted_date"],
        }


