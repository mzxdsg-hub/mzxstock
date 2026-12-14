"""Backend data proxy for the integrated 「K线双盲训练 v2.3」 module.

Provides same-origin, cached Tonghuashun (10jqka) primary + Sina fallback endpoints
for multi-year daily K-lines (2025-present), 1-min / 15-min intraday replay bars,
and the 5,580-stock universe/industry/float metadata bundle.
"""

from __future__ import annotations

from collections import OrderedDict
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
import threading
import time
from typing import Any, Optional

import requests

_CST = timezone(timedelta(hours=8))
TRAINER_SYM_RE = re.compile(r"^(sh|sz|bj)\d{6}$")
TRAINER_DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

_HEADERS_THS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Referer": "https://stockpage.10jqka.com.cn/",
}
_HEADERS_SINA = {
    "User-Agent": _HEADERS_THS["User-Agent"],
    "Referer": "https://finance.sina.com.cn/",
}


def _parse_jsonp_dict(text: str) -> dict:
    if not text:
        return {}
    s = text.find("{")
    e = text.rfind("}")
    if s < 0 or e <= s:
        return {}
    try:
        obj = json.loads(text[s : e + 1])
        return obj if isinstance(obj, dict) else {}
    except Exception:
        return {}


def _parse_jsonp_list(text: str) -> list:
    if not text:
        return []
    s = text.find("[")
    e = text.rfind("]")
    if s < 0 or e <= s:
        return []
    try:
        arr = json.loads(text[s : e + 1])
        return arr if isinstance(arr, list) else []
    except Exception:
        return []


def _to_ths_code(sym: str) -> str:
    s = sym.lower().strip()
    if s == "sh000001":
        return "hs_1A0001"
    return "hs_" + s[2:]


class TrainerDataService:
    """Thread-safe, bounded-memory Tonghuashun + Sina proxy for K-line blind training."""

    def __init__(self, universe_path: Path) -> None:
        self.universe_path = universe_path
        self._lock = threading.Lock()
        self._universe_js: Optional[bytes] = None
        self._session = requests.Session()
        self._ths_blocked_until = 0.0

        # Bounded LRU caches: key -> (expire_ts, data)
        self._daily_cache: OrderedDict[str, tuple[float, dict[str, Any]]] = OrderedDict()
        self._ths_min_cache: OrderedDict[str, tuple[float, dict[str, list[list[float]]]]] = OrderedDict()
        self._sina_min_cache: OrderedDict[str, tuple[float, dict[str, list[list[float]]]]] = OrderedDict()

    def get_universe_js(self) -> bytes:
        with self._lock:
            if self._universe_js is not None:
                return self._universe_js
        raw_txt = self.universe_path.read_text(encoding="utf-8")
        payload = f"window.__TRAINER_RAW__ = {raw_txt};\n".encode("utf-8")
        with self._lock:
            self._universe_js = payload
        return payload

    @staticmethod
    def _lru_get(cache: OrderedDict, key: str) -> Any:
        item = cache.get(key)
        if item is None:
            return None
        exp, val = item
        if time.monotonic() > exp:
            cache.pop(key, None)
            return None
        cache.move_to_end(key)
        return val

    @staticmethod
    def _lru_set(cache: OrderedDict, key: str, val: Any, ttl_sec: float, max_items: int) -> None:
        cache[key] = (time.monotonic() + ttl_sec, val)
        cache.move_to_end(key)
        while len(cache) > max_items:
            cache.popitem(last=False)

    def _fetch_daily_ths(self, sym: str) -> list[list]:
        """Fetch Tonghuashun qfq daily bars (shares volume) covering 2025 through current year."""
        code = _to_ths_code(sym)
        now_year = datetime.now(_CST).year
        years = [str(y) for y in range(2025, max(2026, now_year) + 1)]
        by_date: dict[str, list] = {}

        # Pull annual packs + last.js (covers BSE/short-history stocks where current-year file may be empty)
        for suffix in [*years, "last"]:
            url = f"https://d.10jqka.com.cn/v6/line/{code}/01/{suffix}.js"
            try:
                r = self._session.get(url, headers=_HEADERS_THS, timeout=8)
                if r.status_code in (403, 429, 501):
                    self._ths_blocked_until = time.monotonic() + 300.0
                    break
                if r.status_code != 200:
                    continue
                obj = _parse_jsonp_dict(r.text)
                raw_data = str(obj.get("data") or "").strip()
                if not raw_data:
                    continue
                for row in raw_data.split(";"):
                    f = row.split(",")
                    if len(f) < 6 or len(f[0]) < 8:
                        continue
                    try:
                        d_raw = f[0].strip()
                        dt = f"{d_raw[:4]}-{d_raw[4:6]}-{d_raw[6:8]}"
                        if dt < "2025-01-01":
                            continue
                        o = round(float(f[1]), 2)
                        h = round(float(f[2]), 2)
                        l = round(float(f[3]), 2)
                        c = round(float(f[4]), 2)
                        v = float(f[5])
                        if o <= 0 or h <= 0 or l <= 0 or c <= 0 or v <= 0 or h < l:
                            continue
                        by_date[dt] = [dt, o, h, l, c, v]
                    except Exception:
                        continue
            except Exception:
                continue

        # Overlay today's live bar if trading/closed today
        if time.monotonic() >= self._ths_blocked_until:
            try:
                rt = self._session.get(
                    f"https://d.10jqka.com.cn/v6/line/{code}/01/today.js",
                    headers=_HEADERS_THS,
                    timeout=5,
                )
                if rt.status_code == 200:
                    t_obj = _parse_jsonp_dict(rt.text).get(code) or {}
                    d_raw = str(t_obj.get("1") or "").strip()
                    if len(d_raw) == 8:
                        dt = f"{d_raw[:4]}-{d_raw[4:6]}-{d_raw[6:8]}"
                        o = round(float(t_obj.get("7") or 0), 2)
                        h = round(float(t_obj.get("8") or 0), 2)
                        l = round(float(t_obj.get("9") or 0), 2)
                        c = round(float(t_obj.get("11") or 0), 2)
                        v = float(t_obj.get("13") or 0)
                        if dt >= "2025-01-01" and o > 0 and h > 0 and l > 0 and c > 0 and v > 0 and h >= l:
                            by_date[dt] = [dt, o, h, l, c, v]
            except Exception:
                pass

        return [by_date[d] for d in sorted(by_date.keys())]

    def _fetch_daily_sina(self, sym: str) -> list[list]:
        """Fallback: Sina 470-bar daily K-line (shares volume)."""
        url = (
            "https://quotes.sina.cn/cn/api/jsonp_v2.php/cb=/"
            f"CN_MarketDataService.getKLineData?symbol={sym}&scale=240&ma=no&datalen=470"
        )
        r = self._session.get(url, headers=_HEADERS_SINA, timeout=10)
        if r.status_code != 200:
            return []
        arr = _parse_jsonp_list(r.text)
        bars: list[list] = []
        for item in arr:
            try:
                dt = str(item.get("day") or "")[:10]
                if dt < "2025-01-01":
                    continue
                o = round(float(item["open"]), 2)
                h = round(float(item["high"]), 2)
                l = round(float(item["low"]), 2)
                c = round(float(item["close"]), 2)
                v = float(item["volume"])
                if o > 0 and c > 0 and v > 0 and h >= l:
                    bars.append([dt, o, h, l, c, v])
            except Exception:
                continue
        return bars

    @staticmethod
    def _looks_valid_daily(bars: list[list]) -> bool:
        if len(bars) < 150 or bars[0][0] > "2025-01-20":
            return False
        last_dt = bars[-1][0]
        try:
            stale = (datetime.now(_CST).date() - datetime.strptime(last_dt, "%Y-%m-%d").date()).days
            if stale > 30:
                return False
        except Exception:
            return False
        return True

    def get_daily(self, sym: str) -> dict[str, Any]:
        s = sym.lower().strip()
        with self._lock:
            cached = self._lru_get(self._daily_cache, s)
        if cached is not None:
            return cached

        source = "同花顺"
        bars: list[list] = []
        if time.monotonic() >= self._ths_blocked_until:
            bars = self._fetch_daily_ths(s)

        if not self._looks_valid_daily(bars):
            sina_bars = self._fetch_daily_sina(s)
            if len(sina_bars) > len(bars) or self._looks_valid_daily(sina_bars):
                bars = sina_bars
                source = "新浪(兜底)"

        payload = {"symbol": s, "source": source, "bars": bars}
        if bars:
            with self._lock:
                self._lru_set(self._daily_cache, s, payload, ttl_sec=900.0, max_items=240)
        return payload

    def get_ths_intraday_day(self, sym: str, day: str, period: int = 61) -> dict[str, Any]:
        """Return single-day THS 1-min (period=61) or 15-min (period=41) bars [[mm,o,h,l,c,v],...]."""
        s = sym.lower().strip()
        year = day[:4]
        cache_key = f"{s}|{period}|{year}"

        with self._lock:
            days_map = self._lru_get(self._ths_min_cache, cache_key)

        if days_map is None:
            code = _to_ths_code(s)
            days_map = {}
            if time.monotonic() >= self._ths_blocked_until:
                try:
                    url = f"https://d.10jqka.com.cn/v6/line/{code}/{period}/{year}.js"
                    r = self._session.get(url, headers=_HEADERS_THS, timeout=14)
                    if r.status_code in (403, 429, 501):
                        self._ths_blocked_until = time.monotonic() + 300.0
                    elif r.status_code == 200:
                        raw_data = str(_parse_jsonp_dict(r.text).get("data") or "").strip()
                        for row in raw_data.split(";"):
                            f = row.split(",")
                            if len(f) < 6 or len(f[0]) < 12:
                                continue
                            try:
                                t = f[0]
                                dt = f"{t[:4]}-{t[4:6]}-{t[6:8]}"
                                mm = int(t[8:10]) * 60 + int(t[10:12])
                                days_map.setdefault(dt, []).append(
                                    [mm, float(f[1]), float(f[2]), float(f[3]), float(f[4]), float(f[5])]
                                )
                            except Exception:
                                continue
                except Exception:
                    pass
            with self._lock:
                self._lru_set(self._ths_min_cache, cache_key, days_map, ttl_sec=1800.0, max_items=24)

        bars = days_map.get(day) or []

        # Live fallback for today's 1-minute intraday if not yet folded into annual pack
        today_str = datetime.now(_CST).strftime("%Y-%m-%d")
        if not bars and period == 61 and day == today_str and time.monotonic() >= self._ths_blocked_until:
            try:
                code = _to_ths_code(s)
                rt = self._session.get(
                    f"https://d.10jqka.com.cn/v6/time/{code}/last.js",
                    headers=_HEADERS_THS,
                    timeout=8,
                )
                if rt.status_code == 200:
                    info = _parse_jsonp_dict(rt.text).get(code) or {}
                    d_raw = str(info.get("date") or "")
                    info_day = f"{d_raw[:4]}-{d_raw[4:6]}-{d_raw[6:8]}" if len(d_raw) == 8 else ""
                    if info_day == day:
                        for row in str(info.get("data") or "").split(";"):
                            f = row.split(",")
                            if len(f) < 5 or len(f[0]) < 4 or not f[1]:
                                continue
                            mm = int(f[0][:2]) * 60 + int(f[0][2:4])
                            px = float(f[1])
                            vol = float(f[4] or 0.0)
                            bars.append([mm, px, px, px, px, vol])
            except Exception:
                pass

        return {"symbol": s, "day": day, "period": period, "bars": bars}

    def get_sina_min(self, sym: str, scale: int = 1) -> dict[str, Any]:
        """Proxy Sina minute K-lines grouped by date: {YYYY-MM-DD: [[mm,o,h,l,c,v],...]}."""
        s = sym.lower().strip()
        cache_key = f"{s}|{scale}"
        with self._lock:
            grouped = self._lru_get(self._sina_min_cache, cache_key)
        if grouped is not None:
            return {"symbol": s, "scale": scale, "days": grouped}

        grouped = {}
        try:
            url = (
                "https://quotes.sina.cn/cn/api/jsonp_v2.php/cb=/"
                f"CN_MarketDataService.getKLineData?symbol={s}&scale={scale}&ma=no&datalen=1023"
            )
            r = self._session.get(url, headers=_HEADERS_SINA, timeout=10)
            if r.status_code == 200:
                for item in _parse_jsonp_list(r.text):
                    try:
                        raw_day = str(item.get("day") or "")
                        dt = raw_day[:10]
                        hm = raw_day[11:16]
                        mm = int(hm[:2]) * 60 + int(hm[3:5]) if len(hm) == 5 else 900
                        grouped.setdefault(dt, []).append(
                            [
                                mm,
                                float(item["open"]),
                                float(item["high"]),
                                float(item["low"]),
                                float(item["close"]),
                                float(item["volume"]),
                            ]
                        )
                    except Exception:
                        continue
        except Exception:
            pass

        if grouped:
            with self._lock:
                self._lru_set(self._sina_min_cache, cache_key, grouped, ttl_sec=900.0, max_items=80)
        return {"symbol": s, "scale": scale, "days": grouped}
