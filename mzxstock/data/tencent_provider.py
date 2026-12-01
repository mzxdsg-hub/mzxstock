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

    @classmethod
    def _to_em_f10_code(cls, symbol: str) -> str:
        tx = cls._to_tx_code(symbol)
        return tx[:2].upper() + tx[2:]

    def get_realtime_quote(self, symbol: str) -> dict:
        """Fetch real-time snapshot (name, OHLCV, pct_chg, turnover_rate, float/total mcap) via qt.gtimg.cn."""
        tx_code = self._to_tx_code(symbol)
        cache_key = f"qt_{tx_code}"
        cached = self._read_cache(cache_key, intraday=True)
        if isinstance(cached, dict) and cached.get("symbol"):
            return cached

        r = self._gentle_get(f"https://qt.gtimg.cn/q={tx_code}", timeout=6)
        text = r.text
        if '="' not in text:
            return {}
        parts = text.split('="', 1)[1].split("~")
        if len(parts) < 46 or not parts[1].strip():
            return {}

        def _f(idx: int) -> float:
            try:
                return float(parts[idx]) if idx < len(parts) and parts[idx] != "" else 0.0
            except Exception:
                return 0.0

        ts_raw = parts[30] if len(parts) > 30 else ""
        date_str = f"{ts_raw[:4]}-{ts_raw[4:6]}-{ts_raw[6:8]}" if len(ts_raw) >= 8 else ""
        snap = {
            "symbol": self._clean_symbol(symbol),
            "name": parts[1].strip(),
            "date": date_str,
            "close": round(_f(3), 2),
            "prev_close": round(_f(4), 2),
            "open": round(_f(5), 2),
            "volume": _f(6),
            "pct_chg": round(_f(32), 2),
            "high": round(_f(33), 2),
            "low": round(_f(34), 2),
            "turnover_rate": round(_f(38), 2),
            "amplitude_pct": round(_f(43), 2),
            "float_mcap": round(_f(44), 2),
            "total_mcap": round(_f(45), 2),
        }
        self._write_cache(cache_key, snap)
        return snap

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

    def get_kline(self, symbol: str, days: int = 60) -> pd.DataFrame:
        """Fetch daily OHLCV K-line (Tencent newfqkline -> Sohu hisHq [incl. BSE 920xxx] -> Yahoo Finance)."""
        tx_code = self._to_tx_code(symbol)
        cache_key = f"kline_{tx_code}_{days}"
        cached = self._read_cache(cache_key)
        if isinstance(cached, list) and cached:
            return pd.DataFrame(cached)

        df = pd.DataFrame()
        # 1. Tencent newfqkline (supports SH/SZ/BJ 920xxx + turnover_rate; skips if 501 WAF active)
        if time.monotonic() >= getattr(self, "_ifzq_blocked_until", 0.0):
            try:
                url = (
                    "https://proxy.finance.qq.com/ifzqgtimg/appstock/app/newfqkline/get"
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

        # 2. Sohu hisHq fallback (works on AWS for ALL SH/SZ/BJ 920xxx + includes turnover_rate)
        if df.empty or len(df) < 3:
            try:
                sohu_df = self._get_kline_sohu(symbol, days=days)
                if len(sohu_df) > len(df):
                    df = sohu_df
            except Exception:
                pass

        # 3. Yahoo Finance fallback (SH/SZ)
        if df.empty:
            try:
                df = self._get_kline_yahoo(symbol, days=days)
            except Exception:
                pass

        if not df.empty:
            self._write_cache(cache_key, df.to_dict(orient="records"))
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

    def get_stock_profile(self, symbol: str) -> dict:
        """Fetch F10 industry, sub-industry, region, concept themes (24h cached) + live float market cap."""
        code = self._clean_symbol(symbol)
        em_code = self._to_em_f10_code(code)

        # Static F10 fields cached for 24 hours
        f10_key = f"f10_{em_code}"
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
            industry = ""
            sub_industry = ""
            region = ""
            concepts: list[str] = []
            try:
                r1 = self._gentle_get(
                    f"https://emweb.securities.eastmoney.com/PC_HSF10/CompanySurvey/PageAjax?code={em_code}",
                    timeout=6,
                )
                jb_list = r1.json().get("jbzl") or []
                if jb_list:
                    jb = jb_list[0]
                    em_ind = str(jb.get("EM2016") or "").strip()
                    parts = [p.strip() for p in em_ind.split("-") if p.strip()]
                    if parts:
                        industry = parts[0]
                        sub_industry = parts[-1] if len(parts) > 1 else parts[0]
                    elif jb.get("INDUSTRYCSRC1"):
                        csrc = str(jb["INDUSTRYCSRC1"]).split("-")
                        industry = csrc[0].strip()
                        sub_industry = csrc[-1].strip()
                    region = str(jb.get("PROVINCE") or "").strip()
            except Exception:
                pass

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
            except Exception:
                pass

            f10 = {
                "industry": industry,
                "sub_industry": sub_industry,
                "region": region,
                "concepts": concepts,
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
            "float_mcap": snap.get("float_mcap", 0.0),
            "total_mcap": snap.get("total_mcap", 0.0),
            "turnover_rate": snap.get("turnover_rate", 0.0),
        }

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
