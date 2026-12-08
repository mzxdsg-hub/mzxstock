"""SQLite persistence store for mzxstock v2 data accumulation & win-rate validation."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
import threading
from typing import Any

_CST = timezone(timedelta(hours=8))


class AccumulatorStore:
    """
    Persistent SQLite database (WAL mode) storing:
    - Sprint 1: daily 股/金 2x2 regime logs & daily X1 tiered candidate snapshots
    - Sprint 2 (schema ready): X2 intraday 3-color buy alerts & 资金猛拉 surge events
    - Sprint 3 (schema ready): T+1/T+3/T+5 post-close settlement & win-rate attribution
    """

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0)
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        return conn

    def _init_db(self) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS daily_regime_log (
                    date TEXT NOT NULL,
                    window_days INTEGER NOT NULL,
                    stock_sign TEXT NOT NULL,
                    capital_sign TEXT NOT NULL,
                    quadrant TEXT NOT NULL,
                    stock_score REAL NOT NULL,
                    capital_score REAL NOT NULL,
                    metrics_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (date, window_days)
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS v2_daily_pool (
                    date TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    strategy_id TEXT NOT NULL,
                    tier TEXT NOT NULL,
                    score REAL NOT NULL,
                    quadrant TEXT NOT NULL,
                    highest_risk TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (date, symbol, strategy_id)
                )
                """
            )
            # Pre-initialized tables for Sprint 2 (X2 intraday alerts + 资金猛拉 events) & Sprint 3 settlement
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS v2_intraday_signals (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    date TEXT NOT NULL,
                    trigger_time TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    name TEXT NOT NULL,
                    strategy_id TEXT NOT NULL,
                    tier TEXT NOT NULL,
                    color TEXT NOT NULL,
                    trigger_price REAL NOT NULL,
                    sim_fill_price REAL,
                    unfillable INTEGER NOT NULL DEFAULT 0,
                    has_surge INTEGER NOT NULL DEFAULT 0,
                    quadrant TEXT NOT NULL DEFAULT '',
                    risk_flags_json TEXT NOT NULL DEFAULT '[]',
                    ret_t1 REAL,
                    ret_t3 REAL,
                    ret_t5 REAL,
                    settled INTEGER NOT NULL DEFAULT 0
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS v2_surge_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    date TEXT NOT NULL,
                    event_time TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    price REAL NOT NULL,
                    pct_chg REAL NOT NULL,
                    speed_1m REAL NOT NULL,
                    vol_ratio_1m REAL NOT NULL,
                    surge_type TEXT NOT NULL
                )
                """
            )

    def log_daily_regime(self, regime: dict[str, Any]) -> None:
        dt = str(regime.get("date") or "").strip()
        if not dt:
            return
        now_s = datetime.now(_CST).strftime("%Y-%m-%d %H:%M:%S")
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO daily_regime_log
                    (date, window_days, stock_sign, capital_sign, quadrant, stock_score, capital_score, metrics_json, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(date, window_days) DO UPDATE SET
                    stock_sign=excluded.stock_sign,
                    capital_sign=excluded.capital_sign,
                    quadrant=excluded.quadrant,
                    stock_score=excluded.stock_score,
                    capital_score=excluded.capital_score,
                    metrics_json=excluded.metrics_json,
                    updated_at=excluded.updated_at
                """,
                (
                    dt,
                    int(regime.get("window_days") or 5),
                    str(regime.get("stock_sign") or "-"),
                    str(regime.get("capital_sign") or "+"),
                    str(regime.get("quadrant") or "-+"),
                    float(regime.get("stock_score") or 0.0),
                    float(regime.get("capital_score") or 0.0),
                    json.dumps(regime.get("metrics") or {}, ensure_ascii=False),
                    now_s,
                ),
            )

    def log_daily_pool(self, trade_date: str, quadrant: str, candidates: list[dict[str, Any]]) -> int:
        if not trade_date or not candidates:
            return 0
        now_s = datetime.now(_CST).strftime("%Y-%m-%d %H:%M:%S")
        rows = [
            (
                trade_date,
                str(c["symbol"]),
                str(c["strategy_id"]),
                str(c["tier"]),
                float(c.get("score") or 0.0),
                quadrant,
                str(c.get("highest_risk") or "NONE"),
                json.dumps(c, ensure_ascii=False),
                now_s,
            )
            for c in candidates
        ]
        with self._lock, self._connect() as conn:
            conn.executemany(
                """
                INSERT INTO v2_daily_pool
                    (date, symbol, strategy_id, tier, score, quadrant, highest_risk, payload_json, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(date, symbol, strategy_id) DO UPDATE SET
                    tier=excluded.tier,
                    score=excluded.score,
                    quadrant=excluded.quadrant,
                    highest_risk=excluded.highest_risk,
                    payload_json=excluded.payload_json,
                    updated_at=excluded.updated_at
                """,
                rows,
            )
        return len(rows)

    def get_stats(self) -> dict[str, Any]:
        with self._lock, self._connect() as conn:
            regime_days = conn.execute(
                "SELECT COUNT(DISTINCT date) FROM daily_regime_log"
            ).fetchone()[0]
            pool_rows = conn.execute("SELECT COUNT(*) FROM v2_daily_pool").fetchone()[0]
            signal_rows = conn.execute("SELECT COUNT(*) FROM v2_intraday_signals").fetchone()[0]
            surge_rows = conn.execute("SELECT COUNT(*) FROM v2_surge_events").fetchone()[0]
            recent_regimes = conn.execute(
                """
                SELECT date, quadrant, stock_score, capital_score
                FROM daily_regime_log
                WHERE window_days = 5
                ORDER BY date DESC
                LIMIT 5
                """
            ).fetchall()
        return {
            "regime_days": int(regime_days or 0),
            "pool_snapshots": int(pool_rows or 0),
            "intraday_signals": int(signal_rows or 0),
            "surge_events": int(surge_rows or 0),
            "recent_regimes": [
                {
                    "date": r[0],
                    "quadrant": r[1],
                    "stock_score": r[2],
                    "capital_score": r[3],
                }
                for r in recent_regimes
            ],
        }

    # ------------------------------------------------------------
    # Sprint 2: X2 Intraday 3-Color Signals & 资金猛拉 Surge Events
    # ------------------------------------------------------------
    def insert_intraday_signal(
        self,
        *,
        date: str,
        trigger_time: str,
        symbol: str,
        name: str,
        strategy_id: str,
        tier: str,
        color: str,
        trigger_price: float,
        has_surge: bool = False,
        quadrant: str = "",
        risk_flags: list[dict] | None = None,
    ) -> int:
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO v2_intraday_signals
                    (date, trigger_time, symbol, name, strategy_id, tier, color,
                     trigger_price, has_surge, quadrant, risk_flags_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    date,
                    trigger_time,
                    symbol,
                    name,
                    strategy_id,
                    tier,
                    color,
                    round(float(trigger_price), 2),
                    1 if has_surge else 0,
                    quadrant,
                    json.dumps(risk_flags or [], ensure_ascii=False),
                ),
            )
            return int(cur.lastrowid or 0)

    def update_signal_sim_fill(
        self, signal_id: int, sim_fill_price: float, unfillable: bool = False
    ) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                UPDATE v2_intraday_signals
                SET sim_fill_price = ?, unfillable = ?
                WHERE id = ?
                """,
                (round(float(sim_fill_price), 2), 1 if unfillable else 0, signal_id),
            )

    def mark_signal_surge(self, date: str, symbol: str) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                UPDATE v2_intraday_signals
                SET has_surge = 1
                WHERE date = ? AND symbol = ?
                """,
                (date, symbol),
            )

    def get_signals_by_date(self, date: str, limit: int = 80) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT id, date, trigger_time, symbol, name, strategy_id, tier, color,
                       trigger_price, sim_fill_price, unfillable, has_surge, quadrant,
                       risk_flags_json, ret_t1, ret_t3, ret_t5, settled
                FROM v2_intraday_signals
                WHERE date = ?
                ORDER BY id DESC
                LIMIT ?
                """,
                (date, limit),
            ).fetchall()
        out = []
        for r in rows:
            try:
                rf = json.loads(r[13]) if r[13] else []
            except Exception:
                rf = []
            out.append(
                {
                    "id": r[0],
                    "date": r[1],
                    "trigger_time": r[2],
                    "symbol": r[3],
                    "name": r[4],
                    "strategy_id": r[5],
                    "tier": r[6],
                    "color": r[7],
                    "trigger_price": r[8],
                    "sim_fill_price": r[9],
                    "unfillable": bool(r[10]),
                    "has_surge": bool(r[11]),
                    "quadrant": r[12],
                    "risk_flags": rf,
                    "ret_t1": r[14],
                    "ret_t3": r[15],
                    "ret_t5": r[16],
                    "settled": bool(r[17]),
                }
            )
        return out

    def insert_surge_event(
        self,
        *,
        date: str,
        event_time: str,
        symbol: str,
        price: float,
        pct_chg: float,
        speed_1m: float,
        vol_ratio_1m: float,
        surge_type: str,
    ) -> int:
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO v2_surge_events
                    (date, event_time, symbol, price, pct_chg, speed_1m, vol_ratio_1m, surge_type)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    date,
                    event_time,
                    symbol,
                    round(float(price), 2),
                    round(float(pct_chg), 2),
                    round(float(speed_1m), 2),
                    round(float(vol_ratio_1m), 2),
                    surge_type,
                ),
            )
            return int(cur.lastrowid or 0)

    def get_surge_events_by_date(
        self, date: str, symbol: str | None = None, limit: int = 120
    ) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            if symbol:
                rows = conn.execute(
                    """
                    SELECT id, date, event_time, symbol, price, pct_chg, speed_1m, vol_ratio_1m, surge_type
                    FROM v2_surge_events
                    WHERE date = ? AND symbol = ?
                    ORDER BY event_time ASC, id ASC
                    LIMIT ?
                    """,
                    (date, symbol, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT id, date, event_time, symbol, price, pct_chg, speed_1m, vol_ratio_1m, surge_type
                    FROM v2_surge_events
                    WHERE date = ?
                    ORDER BY id DESC
                    LIMIT ?
                    """,
                    (date, limit),
                ).fetchall()
        return [
            {
                "id": r[0],
                "date": r[1],
                "event_time": r[2],
                "symbol": r[3],
                "price": r[4],
                "pct_chg": r[5],
                "speed_1m": r[6],
                "vol_ratio_1m": r[7],
                "surge_type": r[8],
            }
            for r in rows
        ]

