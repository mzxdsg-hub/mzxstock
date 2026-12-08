"""Sprint 2 X2 Intraday 3-Color Buy-Point Monitor & Full-Day Schedule Engine.

Schedule (CST Mon-Fri):
  - 09:15 (or first live load): freeze today's X1 ①可买 + ②可选 watch pool
  - 09:30-11:30 & 13:00-15:00: poll frozen pool every 5 seconds in 1 batch qt.gtimg.cn request
  - Detects 3-color buy bands (RED <=+0.5% / YELLOW +1-3% / GREEN +3-5%) with upgrade-only dedup
  - Runs 资金猛拉 sliding-window detector & persists every surge event to SQLite
  - Backfills realistic 5-second delayed sim_fill_price (ask1) + unfillable flag for Sprint 3
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import threading
import time
from typing import Any, Callable, Optional

from mzxstock.accumulator.store import AccumulatorStore
from mzxstock.intraday.notifier import WebhookNotifier
from mzxstock.intraday.surge_detector import SurgeDetector

_CST = timezone(timedelta(hours=8))
_COLOR_RANK = {"RED": 3, "YELLOW": 2, "GREEN": 1}


def classify_price_band(pct_chg: float, price_bands: Optional[dict] = None) -> Optional[str]:
    """Classify intraday pct_chg into RED (best), YELLOW (good), GREEN (baseline), or None."""
    pb = price_bands or {}
    red_max = float(pb.get("red_max_pct", 0.5))
    y_min = float(pb.get("yellow_min_pct", 1.0))
    y_max = float(pb.get("yellow_max_pct", 3.0))
    g_min = float(pb.get("green_min_pct", 3.0))
    g_max = float(pb.get("green_max_pct", 5.0))

    # Avoid triggering RED on limit-down crashes (<= -9.5%)
    if -9.5 < pct_chg <= red_max:
        return "RED"
    if y_min <= pct_chg <= y_max:
        return "YELLOW"
    if g_min < pct_chg <= g_max:
        return "GREEN"
    return None


class IntradayMonitor:
    """Background 5-second X2 monitor for frozen ①可买 + ②可选 pools."""

    def __init__(
        self,
        *,
        provider: Any,
        store: AccumulatorStore,
        notifier: WebhookNotifier,
        pool_builder: Callable[[], dict[str, Any]],
        settler_cb: Optional[Callable[[], dict[str, Any]]] = None,
        poll_interval_sec: float = 5.0,
    ) -> None:
        self.provider = provider
        self.store = store
        self.notifier = notifier
        self.pool_builder = pool_builder
        self.settler_cb = settler_cb
        self.poll_interval_sec = poll_interval_sec
        self.surge_detector = SurgeDetector()

        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None

        self._frozen_date: str = ""
        self._last_settled_date: str = ""
        self._quadrant: str = "--"
        self._watched: dict[str, dict[str, Any]] = {}  # symbol -> candidate dict
        self._live_quotes: dict[str, dict[str, Any]] = {}  # symbol -> latest tick metrics
        self._best_triggered_color: dict[str, str] = {}  # symbol -> best color triggered today
        self._pending_fills: list[tuple[int, str, float]] = []  # (signal_id, symbol, trigger_ts)
        self._last_poll_at: str = ""
        self._poll_count: int = 0

    @staticmethod
    def get_market_phase(now_cst: Optional[datetime] = None) -> tuple[str, str]:
        """Return (phase_code, chinese_label) for current A-share session."""
        now = now_cst or datetime.now(_CST)
        if now.weekday() >= 5:
            return "POST_CLOSE", "休市(周末)"
        hhmm = now.hour * 100 + now.minute
        if hhmm < 915:
            return "PRE_OPEN", "盘前等待(09:15冻结)"
        if 915 <= hhmm < 930:
            return "PRE_MARKET", "盘前已冻结·待开盘"
        if 930 <= hhmm <= 1130 or 1300 <= hhmm < 1500:
            return "TRADING", "盘中5秒盯盘中"
        if 1130 < hhmm < 1300:
            return "LUNCH_BREAK", "午间休市"
        return "POST_CLOSE", "盘后已收盘"

    def freeze_pool(self, hub_payload: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        """Freeze today's X1 ①可买 + ②可选 candidates into the intraday watch pool."""
        payload = hub_payload if hub_payload is not None else self.pool_builder()
        tiers = payload.get("tiers") or {}
        selected = list(tiers.get("BUYABLE") or []) + list(tiers.get("OPTIONAL") or [])
        quadrant = str((payload.get("regime") or {}).get("quadrant") or "--")
        today_str = datetime.now(_CST).strftime("%Y-%m-%d")

        with self._lock:
            is_new_day = self._frozen_date != today_str
            self._frozen_date = today_str
            self._quadrant = quadrant
            self._watched = {c["symbol"]: c for c in selected[:35]}
            if is_new_day:
                self._best_triggered_color.clear()
                self._pending_fills.clear()
                self._live_quotes.clear()
                self.surge_detector.reset()
                # Hydrate dedup map from any signals already persisted in SQLite today
                for sig in self.store.get_signals_by_date(today_str, limit=200):
                    sym = sig["symbol"]
                    col = sig["color"]
                    prev_col = self._best_triggered_color.get(sym)
                    if not prev_col or _COLOR_RANK.get(col, 0) > _COLOR_RANK.get(prev_col, 0):
                        self._best_triggered_color[sym] = col

        return self.get_state()

    def process_batch_quotes(
        self,
        quotes: dict[str, dict[str, Any]],
        *,
        now_ts: Optional[float] = None,
        now_cst: Optional[datetime] = None,
    ) -> dict[str, list[dict[str, Any]]]:
        """
        Evaluate a batch of realtime snapshots against the frozen pool:
        - backfill 5s delayed sim_fill_price on previous signals
        - run 资金猛拉 surge detection
        - fire RED/YELLOW/GREEN alerts with upgrade-only dedup
        """
        ts = now_ts if now_ts is not None else time.monotonic()
        dt_cst = now_cst or datetime.now(_CST)
        today_str = dt_cst.strftime("%Y-%m-%d")
        time_now = dt_cst.strftime("%H:%M:%S")

        new_signals: list[dict[str, Any]] = []
        new_surges: list[dict[str, Any]] = []

        with self._lock:
            watched_copy = dict(self._watched)
            quadrant = self._quadrant
            pending_copy = list(self._pending_fills)
            self._pending_fills.clear()

        # 1. Backfill realistic 5s-delayed sim_fill_price (ask1) for recently triggered signals
        still_pending: list[tuple[int, str, float]] = []
        for sig_id, sym, trig_ts in pending_copy:
            q = quotes.get(sym)
            if q and (ts - trig_ts) >= 3.0:
                ask1_px = float(q.get("ask1_price") or 0.0)
                ask1_vol = float(q.get("ask1_vol") or 0.0)
                cur_px = float(q.get("close") or 0.0)
                pct = float(q.get("pct_chg") or 0.0)
                # At limit-up with zero ask1 volume -> unfillable!
                unfillable = ask1_vol <= 0 and pct >= 9.5
                fill_px = ask1_px if ask1_px > 0 else cur_px
                if fill_px > 0:
                    self.store.update_signal_sim_fill(sig_id, fill_px, unfillable=unfillable)
            elif (ts - trig_ts) < 25.0:
                still_pending.append((sig_id, sym, trig_ts))

        if still_pending:
            with self._lock:
                self._pending_fills.extend(still_pending)

        # 2. Evaluate each watched symbol
        for sym, cand in watched_copy.items():
            q = quotes.get(sym)
            if not q:
                continue
            price = float(q.get("close") or 0.0)
            prev_close = float(q.get("prev_close") or cand.get("anchor_price") or 0.0)
            if price <= 0 or prev_close <= 0:
                continue

            pct_chg = round((price - prev_close) / prev_close * 100.0, 2)
            band = classify_price_band(pct_chg, cand.get("price_bands"))

            # Run 资金猛拉 detector
            surge = self.surge_detector.update(sym, q, ts)
            has_surge_now = surge is not None
            if surge is not None:
                surge_id = self.store.insert_surge_event(
                    date=today_str,
                    event_time=surge["event_time"],
                    symbol=sym,
                    price=surge["price"],
                    pct_chg=surge["pct_chg"],
                    speed_1m=surge["speed_1m"],
                    vol_ratio_1m=surge["vol_ratio_1m"],
                    surge_type=surge["surge_type"],
                )
                surge["id"] = surge_id
                surge["name"] = cand.get("name", sym)
                new_surges.append(surge)
                self.store.mark_signal_surge(today_str, sym)

            with self._lock:
                prev_best = self._best_triggered_color.get(sym)
                live_entry = self._live_quotes.get(sym) or {}
                surge_cnt = int(live_entry.get("surge_count") or 0) + (1 if has_surge_now else 0)
                self._live_quotes[sym] = {
                    "price": round(price, 2),
                    "prev_close": round(prev_close, 2),
                    "pct_chg": pct_chg,
                    "current_band": band,
                    "ask1_price": float(q.get("ask1_price") or price),
                    "turnover_rate": float(q.get("turnover_rate") or 0.0),
                    "time": q.get("time") or time_now,
                    "surge_count": surge_cnt,
                    "last_surge_time": surge["event_time"] if surge else live_entry.get("last_surge_time", ""),
                }

                # Upgrade-only deduplication: GREEN -> YELLOW -> RED triggers new alert; never re-spams same/worse
                should_trigger = (
                    band is not None
                    and (
                        prev_best is None
                        or _COLOR_RANK.get(band, 0) > _COLOR_RANK.get(prev_best, 0)
                    )
                )
                if should_trigger and band is not None:
                    self._best_triggered_color[sym] = band

            if should_trigger and band is not None:
                trig_time = str(q.get("time") or time_now)
                sig_id = self.store.insert_intraday_signal(
                    date=today_str,
                    trigger_time=trig_time,
                    symbol=sym,
                    name=cand.get("name", sym),
                    strategy_id=cand.get("strategy_id", "01_first_yin"),
                    tier=cand.get("tier", "BUYABLE"),
                    color=band,
                    trigger_price=price,
                    has_surge=has_surge_now or surge_cnt > 0,
                    quadrant=quadrant,
                    risk_flags=cand.get("risk_flags") or [],
                )
                with self._lock:
                    self._pending_fills.append((sig_id, sym, ts))

                sig_payload = {
                    "id": sig_id,
                    "date": today_str,
                    "trigger_time": trig_time,
                    "symbol": sym,
                    "name": cand.get("name", sym),
                    "strategy_id": cand.get("strategy_id", "01_first_yin"),
                    "strategy_name": cand.get("strategy_name", "① 龙头首阴"),
                    "tier": cand.get("tier", "BUYABLE"),
                    "tier_label": cand.get("tier_label", "① 可买"),
                    "color": band,
                    "trigger_price": round(price, 2),
                    "pct_chg": pct_chg,
                    "has_surge": has_surge_now or surge_cnt > 0,
                    "quadrant": quadrant,
                    "risk_flags": cand.get("risk_flags") or [],
                }
                new_signals.append(sig_payload)
                self.notifier.send_signal_async(sig_payload)

        with self._lock:
            self._last_poll_at = time_now
            self._poll_count += 1

        return {"signals": new_signals, "surges": new_surges}

    def poll_once(self) -> dict[str, list[dict[str, Any]]]:
        """Fetch one batch snapshot for all frozen symbols and process alerts/surges."""
        with self._lock:
            syms = list(self._watched.keys())
        if not syms:
            return {"signals": [], "surges": []}
        quotes = self.provider.get_realtime_quotes_batch(syms, bypass_cache=True)
        return self.process_batch_quotes(quotes)

    def _run_loop(self) -> None:
        if self._stop_event.wait(4.0):
            return
        while not self._stop_event.is_set():
            now_cst = datetime.now(_CST)
            today_str = now_cst.strftime("%Y-%m-%d")
            phase, _ = self.get_market_phase(now_cst)

            # Auto-freeze at >= 09:15 on any trading day if not yet frozen today
            if now_cst.weekday() < 5 and (now_cst.hour * 100 + now_cst.minute) >= 915:
                with self._lock:
                    need_freeze = self._frozen_date != today_str
                if need_freeze:
                    try:
                        self.freeze_pool()
                    except Exception:
                        pass

            # Auto-settle T+1/T+3/T+5 win rates at >= 15:10 CST once per trading day
            if (
                self.settler_cb is not None
                and now_cst.weekday() < 5
                and (now_cst.hour * 100 + now_cst.minute) >= 1510
            ):
                with self._lock:
                    need_settle = self._last_settled_date != today_str
                if need_settle:
                    try:
                        self.settler_cb()
                        with self._lock:
                            self._last_settled_date = today_str
                    except Exception:
                        pass

            if phase == "TRADING":
                try:
                    self.poll_once()
                except Exception:
                    pass
                if self._stop_event.wait(self.poll_interval_sec):
                    break
            else:
                if self._stop_event.wait(30.0):
                    break

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run_loop, name="mzxstock-v2-monitor", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=1.5)

    def get_state(self) -> dict[str, Any]:
        now_cst = datetime.now(_CST)
        today_str = now_cst.strftime("%Y-%m-%d")
        phase, phase_label = self.get_market_phase(now_cst)
        with self._lock:
            frozen_date = self._frozen_date
            last_settled_date = self._last_settled_date
            quadrant = self._quadrant
            last_poll = self._last_poll_at
            poll_cnt = self._poll_count
            watched_rows = []
            for sym, cand in self._watched.items():
                lq = self._live_quotes.get(sym) or {}
                watched_rows.append(
                    {
                        "symbol": sym,
                        "name": cand.get("name", sym),
                        "tier": cand.get("tier"),
                        "tier_label": cand.get("tier_label"),
                        "strategy_name": cand.get("strategy_name"),
                        "anchor_price": cand.get("anchor_price"),
                        "price_levels": cand.get("price_levels") or {},
                        "highest_risk": cand.get("highest_risk", "NONE"),
                        "risk_flags": cand.get("risk_flags") or [],
                        "live_price": lq.get("price", cand.get("latest_close")),
                        "live_pct_chg": lq.get("pct_chg", cand.get("latest_pct_chg")),
                        "current_band": lq.get("current_band"),
                        "triggered_color": self._best_triggered_color.get(sym),
                        "surge_count": lq.get("surge_count", 0),
                        "last_surge_time": lq.get("last_surge_time", ""),
                    }
                )

        query_date = frozen_date or today_str
        signals = self.store.get_signals_by_date(query_date, limit=60)
        surges = self.store.get_surge_events_by_date(query_date, limit=60)
        wh_cfg = self.notifier.get_config()

        return {
            "phase": phase,
            "phase_label": phase_label,
            "frozen_date": frozen_date,
            "last_settled_date": last_settled_date,
            "quadrant": quadrant,
            "watched_count": len(watched_rows),
            "watched": watched_rows,
            "signals": signals,
            "surges": surges,
            "last_poll_at": last_poll,
            "poll_count": poll_cnt,
            "poll_interval_sec": self.poll_interval_sec,
            "webhook_enabled": wh_cfg.enabled and bool(wh_cfg.url),
            "webhook_provider": wh_cfg.provider,
        }
