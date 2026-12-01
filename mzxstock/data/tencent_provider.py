"""Real-time A-share data provider powered by Tencent Finance (腾讯财经) APIs."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import threading
import time
from typing import Optional
import pandas as pd
import requests

from mzxstock.data.akshare_provider import HotStockInfo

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
        cache_ttl_minutes: int = 5,
        min_request_interval_sec: float = 0.22,
    ) -> None:
        self.cache_dir = cache_dir or (Path.cwd() / ".mzxstock_cache")
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.cache_ttl_minutes = cache_ttl_minutes
        self.min_interval = min_request_interval_sec
        self._rate_lock = threading.Lock()
        self._last_req_ts = 0.0
        self.session = requests.Session()
        self.session.headers.update(self.HEADERS)

    def _gentle_get(self, url: str, timeout: int = 8) -> requests.Response:
        """Rate-limited GET so outbound traffic stays polite (~4-5 req/s max)."""
        with self._rate_lock:
            wait = self.min_interval - (time.monotonic() - self._last_req_ts)
            if wait > 0:
                time.sleep(wait)
            self._last_req_ts = time.monotonic()
        r = requests.get(url, headers=self.HEADERS, timeout=timeout)
        r.raise_for_status()
        return r

    @staticmethod
    def _is_market_hours() -> bool:
        """Return True during A-share trading window (Mon-Fri 09:20-15:10 CST)."""
        now = datetime.now(_CST)
        if now.weekday() >= 5:
            return False
        hhmm = now.hour * 100 + now.minute
        return 920 <= hhmm <= 1510

    def _effective_ttl(self, intraday: bool = False) -> timedelta:
        if not self._is_market_hours():
            return timedelta(minutes=60)
        return timedelta(minutes=2 if intraday else self.cache_ttl_minutes)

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

    def _read_cache(self, key: str, intraday: bool = False) -> Optional[dict | list]:
        p = self._cache_path(key)
        if not p.exists():
            return None
        mtime = datetime.fromtimestamp(p.stat().st_mtime)
        if datetime.now() - mtime > self._effective_ttl(intraday=intraday):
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

    def get_hot_stocks(self, top_n: int = 30) -> list[HotStockInfo]:
        """
        Build live A-share hot pool by combining Tencent's top gainers/limit-up leaders
        (priceRatio) and top money-flow/turnover stocks (turnover).
        """
        cache_key = f"hot_pool_{top_n}"
        cached = self._read_cache(cache_key)
        if isinstance(cached, list) and cached:
            return [HotStockInfo(**item) for item in cached[:top_n]]

        half = max(10, top_n // 2 + 5)
        gainers = self._fetch_board_rank("priceRatio", half)
        turnover = self._fetch_board_rank("turnover", half)

        merged: list[HotStockInfo] = []
        seen: set[str] = set()

        # Interleave strong gainers & high-turnover leaders (exclude BJ if desired? keep all A-shares, prioritize non-ST)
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
            raise RuntimeError("腾讯财经实时榜单返回为空")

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

    def get_kline(self, symbol: str, days: int = 60) -> pd.DataFrame:
        """Fetch forward-adjusted daily OHLCV K-line (Tencent primary, Yahoo Finance automatic fallback)."""
        tx_code = self._to_tx_code(symbol)
        cache_key = f"kline_{tx_code}_{days}"
        cached = self._read_cache(cache_key)
        if isinstance(cached, list) and cached:
            return pd.DataFrame(cached)

        df = pd.DataFrame()
        # Skip Tencent ifzqgtimg if it recently returned 501 WAF on this host IP
        if time.monotonic() >= getattr(self, "_ifzq_blocked_until", 0.0):
            try:
                url = (
                    "https://proxy.finance.qq.com/ifzqgtimg/appstock/app/fqkline/get"
                    f"?param={tx_code},day,,,{days},qfq"
                )
                r = self._gentle_get(url, timeout=8)
                payload = r.json()
                stock_data = payload.get("data", {}).get(tx_code, {})
                raw_bars = stock_data.get("qfqday") or stock_data.get("day") or []
                rows = []
                for item in raw_bars:
                    if len(item) < 6:
                        continue
                    rows.append(
                        {
                            "date": str(item[0]),
                            "open": float(item[1]),
                            "close": float(item[2]),
                            "high": float(item[3]),
                            "low": float(item[4]),
                            "volume": float(item[5]),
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

        if df.empty:
            df = self._get_kline_yahoo(symbol, days=days)

        if not df.empty:
            self._write_cache(cache_key, df.to_dict(orient="records"))
        return df

    def get_stock_name(self, symbol: str) -> str:
        """Fetch real-time Chinese stock name via qt.gtimg.cn."""
        tx_code = self._to_tx_code(symbol)
        try:
            r = self._gentle_get(f"https://qt.gtimg.cn/q={tx_code}", timeout=5)
            text = r.text
            if '="' in text:
                parts = text.split('="', 1)[1].split("~")
                if len(parts) > 2 and parts[1].strip():
                    return parts[1].strip()
        except Exception:
            pass
        return self._clean_symbol(symbol)

    def get_intraday(self, symbol: str) -> dict:
        """Fetch real-time 1-minute intraday ticks (Tencent primary, Yahoo Finance automatic fallback)."""
        tx_code = self._to_tx_code(symbol)
        cache_key = f"intraday_{tx_code}"
        cached = self._read_cache(cache_key, intraday=True)
        if isinstance(cached, dict) and cached.get("ticks"):
            return cached

        result = {"symbol": self._clean_symbol(symbol), "date": "", "prev_close": 0.0, "ticks": []}
        if time.monotonic() >= getattr(self, "_ifzq_blocked_until", 0.0):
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
                        "symbol": self._clean_symbol(symbol),
                        "date": trade_date,
                        "prev_close": round(prev_close, 2),
                        "ticks": ticks,
                    }
            except requests.HTTPError as exc:
                if exc.response is not None and exc.response.status_code in (403, 501):
                    self._ifzq_blocked_until = time.monotonic() + 1800.0
            except Exception:
                pass

        if not result.get("ticks"):
            try:
                result = self._get_intraday_yahoo(symbol)
            except Exception:
                pass

        if result.get("ticks"):
            self._write_cache(cache_key, result)
        return result
