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
