"""「资金猛拉」 (Capital Surge) detector for both live 5-second ticks and 1-minute intraday review."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from typing import Any, Optional


@dataclass
class _TickSample:
    ts: float
    time_str: str
    price: float
    pct_chg: float
    amount_wan: float
    bid3_vol_sum: float
    ask1_price: float


class SurgeDetector:
    """
    Sliding-window 「资金猛拉」 detector running on 5-second Level-1 batch snapshots.
    Detects two complementary patterns (accepts slight 3-5s free-feed delay and records every event):
      1) SPEED_SURGE: 1-min gain >= +1.2% (or 3-min >= +2.5%) AND 1-min turnover >= 2.2x trailing 5-min avg
      2) ORDERBOOK_SWEEP: 1-min gain >= +0.8% AND top-3 bid depth surges >= 2.5x while stepping above prior ask1
    """

    def __init__(
        self,
        *,
        speed_1m_threshold: float = 1.2,
        speed_3m_threshold: float = 2.5,
        amount_ratio_threshold: float = 2.2,
        min_1m_amount_wan: float = 300.0,
        cooldown_sec: float = 60.0,
    ) -> None:
        self.speed_1m_threshold = speed_1m_threshold
        self.speed_3m_threshold = speed_3m_threshold
        self.amount_ratio_threshold = amount_ratio_threshold
        self.min_1m_amount_wan = min_1m_amount_wan
        self.cooldown_sec = cooldown_sec
        self._windows: dict[str, deque[_TickSample]] = {}
        self._last_surge_ts: dict[str, float] = {}

    def reset(self) -> None:
        self._windows.clear()
        self._last_surge_ts.clear()

    def update(self, symbol: str, snap: dict[str, Any], now_ts: float) -> Optional[dict[str, Any]]:
        """Ingest one realtime snapshot for `symbol` and return a surge event dict if triggered."""
        price = float(snap.get("close") or 0.0)
        prev_close = float(snap.get("prev_close") or 0.0)
        if price <= 0 or prev_close <= 0:
            return None

        pct_chg = float(snap.get("pct_chg") or ((price - prev_close) / prev_close * 100.0))
        amount_wan = float(snap.get("amount_wan") or 0.0)
        bid3_vol = float(snap.get("bid3_vol_sum") or 0.0)
        ask1_px = float(snap.get("ask1_price") or price)
        time_str = str(snap.get("time") or "")[:5] or "00:00"

        win = self._windows.setdefault(symbol, deque(maxlen=90))
        prev_sample = win[-1] if win else None
        sample = _TickSample(
            ts=now_ts,
            time_str=time_str,
            price=price,
            pct_chg=round(pct_chg, 2),
            amount_wan=amount_wan,
            bid3_vol_sum=bid3_vol,
            ask1_price=ask1_px,
        )
        win.append(sample)

        # Prune samples older than 6.5 minutes
        while win and (now_ts - win[0].ts) > 390.0:
            win.popleft()

        if len(win) < 4:
            return None

        # Cooldown check so one continuous rally doesn't fire every 5 seconds
        if now_ts - self._last_surge_ts.get(symbol, -1e9) < self.cooldown_sec:
            return None

        # Find sample closest to 60s ago and 180s ago
        ref_1m = next((s for s in reversed(win) if now_ts - s.ts >= 45.0), win[0])
        ref_3m = next((s for s in reversed(win) if now_ts - s.ts >= 150.0), win[0])

        dt_1m = max(15.0, now_ts - ref_1m.ts)
        speed_1m = round((price - ref_1m.price) / ref_1m.price * 100.0, 2) if ref_1m.price > 0 else 0.0
        speed_3m = round((price - ref_3m.price) / ref_3m.price * 100.0, 2) if ref_3m.price > 0 else 0.0

        # Compute 1-minute incremental turnover vs trailing window per-minute average
        amt_1m = max(0.0, amount_wan - ref_1m.amount_wan) * (60.0 / dt_1m)
        total_span_min = max(1.0, (now_ts - win[0].ts) / 60.0)
        avg_amt_per_min = max(1.0, (amount_wan - win[0].amount_wan) / total_span_min)
        vol_ratio_1m = round(amt_1m / avg_amt_per_min, 2) if avg_amt_per_min > 0 else 1.0

        surge_type: Optional[str] = None
        if (
            (speed_1m >= self.speed_1m_threshold or speed_3m >= self.speed_3m_threshold)
            and vol_ratio_1m >= self.amount_ratio_threshold
            and (amt_1m >= self.min_1m_amount_wan or amount_wan == 0.0)
        ):
            surge_type = "速拉放量"
        elif (
            prev_sample is not None
            and speed_1m >= 0.8
            and prev_sample.bid3_vol_sum > 0
            and bid3_vol >= prev_sample.bid3_vol_sum * 2.5
            and price >= prev_sample.ask1_price > 0
        ):
            surge_type = "盘口抢筹"

        if surge_type is None:
            return None

        self._last_surge_ts[symbol] = now_ts
        return {
            "event_time": time_str,
            "symbol": symbol,
            "price": round(price, 2),
            "pct_chg": round(pct_chg, 2),
            "speed_1m": speed_1m,
            "vol_ratio_1m": vol_ratio_1m,
            "surge_type": surge_type,
        }


def detect_surges_from_intraday_ticks(
    ticks: list[dict[str, Any]],
    prev_close: float,
    *,
    speed_1m_threshold: float = 1.2,
    speed_3m_threshold: float = 2.4,
    vol_ratio_threshold: float = 2.2,
) -> list[dict[str, Any]]:
    """
    Reconstruct 「资金猛拉」 events directly from 1-minute intraday bars so post-close
    review charts ALWAYS display all intraday capital surges even without live polling.
    """
    if not ticks or len(ticks) < 6 or prev_close <= 0:
        return []

    events: list[dict[str, Any]] = []
    last_idx = -10
    vols = [max(0.0, float(t.get("volume") or 0.0)) for t in ticks]

    for i in range(5, len(ticks)):
        if i - last_idx < 3:
            continue
        cur = ticks[i]
        p_cur = float(cur.get("price") or 0.0)
        p_1m = float(ticks[i - 1].get("price") or 0.0)
        p_3m = float(ticks[max(0, i - 3)].get("price") or 0.0)
        if p_cur <= 0 or p_1m <= 0:
            continue

        speed_1m = round((p_cur - p_1m) / prev_close * 100.0, 2)
        speed_3m = round((p_cur - p_3m) / prev_close * 100.0, 2) if p_3m > 0 else 0.0

        # Compare current bar volume against trailing 5-minute baseline (excluding current bar)
        base_slice = vols[max(0, i - 5) : i]
        base_avg = sum(base_slice) / max(1, len(base_slice))
        v_cur = vols[i]
        vol_ratio = round(v_cur / base_avg, 2) if base_avg > 0 else 1.0

        if (speed_1m >= speed_1m_threshold or speed_3m >= speed_3m_threshold) and vol_ratio >= vol_ratio_threshold:
            last_idx = i
            pct_chg = round((p_cur - prev_close) / prev_close * 100.0, 2)
            events.append(
                {
                    "event_time": str(cur.get("time") or ""),
                    "price": round(p_cur, 2),
                    "pct_chg": pct_chg,
                    "speed_1m": speed_1m,
                    "vol_ratio_1m": vol_ratio,
                    "surge_type": "分时放量拉升",
                    "source": "intraday_replay",
                }
            )
    return events
