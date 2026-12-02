"""Persistent SQLite storage for immutable historical A-share daily K-lines."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
import threading
from typing import Iterable

import pandas as pd

_CST = timezone(timedelta(hours=8))


class KlineHistoryStore:
    """
    Stores closed A-share daily K-lines in SQLite (WAL mode) so yesterday's
    and prior trading days' bars are persisted on the server and never fetched twice.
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
                CREATE TABLE IF NOT EXISTS daily_kline (
                    symbol TEXT NOT NULL,
                    date TEXT NOT NULL,
                    open REAL NOT NULL,
                    high REAL NOT NULL,
                    low REAL NOT NULL,
                    close REAL NOT NULL,
                    volume REAL NOT NULL,
                    pct_chg REAL NOT NULL DEFAULT 0.0,
                    turnover_rate REAL NOT NULL DEFAULT 0.0,
                    is_final INTEGER NOT NULL DEFAULT 1,
                    PRIMARY KEY (symbol, date)
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_daily_kline_sym_date ON daily_kline(symbol, date)"
            )

    @staticmethod
    def is_bar_final(bar_date: str, now_cst: datetime | None = None) -> bool:
        """Return True if a daily bar date is already closed (immutable)."""
        now = now_cst or datetime.now(_CST)
        today_str = now.strftime("%Y-%m-%d")
        if bar_date < today_str:
            return True
        if bar_date == today_str:
            # A-share closes at 15:00 CST; lock after 15:05 CST or on weekends
            if now.weekday() >= 5:
                return True
            if now.hour * 100 + now.minute >= 1505:
                return True
        return False

    def upsert_final_bars(self, symbol: str, df: pd.DataFrame) -> int:
        """Persist all closed (final) daily bars from df into SQLite."""
        if df is None or df.empty:
            return 0
        now = datetime.now(_CST)
        rows: list[tuple] = []
        for _, row in df.iterrows():
            dt = str(row.get("date", "")).strip()
            if not dt or not self.is_bar_final(dt, now):
                continue
            try:
                rows.append(
                    (
                        symbol,
                        dt,
                        round(float(row["open"]), 2),
                        round(float(row["high"]), 2),
                        round(float(row["low"]), 2),
                        round(float(row["close"]), 2),
                        float(row.get("volume", 0.0) or 0.0),
                        round(float(row.get("pct_chg", 0.0) or 0.0), 2),
                        round(float(row.get("turnover_rate", 0.0) or 0.0), 2),
                        1,
                    )
                )
            except Exception:
                continue
        if not rows:
            return 0
        with self._lock, self._connect() as conn:
            conn.executemany(
                """
                INSERT INTO daily_kline
                    (symbol, date, open, high, low, close, volume, pct_chg, turnover_rate, is_final)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(symbol, date) DO UPDATE SET
                    open=excluded.open,
                    high=excluded.high,
                    low=excluded.low,
                    close=excluded.close,
                    volume=excluded.volume,
                    pct_chg=excluded.pct_chg,
                    turnover_rate=excluded.turnover_rate,
                    is_final=1
                """,
                rows,
            )
        return len(rows)

    def get_final_bars(self, symbol: str, limit: int = 120) -> pd.DataFrame:
        """Load persisted closed daily bars for symbol ordered oldest -> newest."""
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """
                SELECT date, open, high, low, close, volume, pct_chg, turnover_rate
                FROM (
                    SELECT date, open, high, low, close, volume, pct_chg, turnover_rate
                    FROM daily_kline
                    WHERE symbol = ? AND is_final = 1
                    ORDER BY date DESC
                    LIMIT ?
                )
                ORDER BY date ASC
                """,
                (symbol, limit),
            )
            data = cur.fetchall()
        if not data:
            return pd.DataFrame()
        return pd.DataFrame(
            data,
            columns=[
                "date",
                "open",
                "high",
                "low",
                "close",
                "volume",
                "pct_chg",
                "turnover_rate",
            ],
        )

    def get_persisted_stats(self) -> dict:
        """Return count of symbols and total closed bars persisted in SQLite."""
        with self._lock, self._connect() as conn:
            sym_cnt = conn.execute(
                "SELECT COUNT(DISTINCT symbol) FROM daily_kline WHERE is_final = 1"
            ).fetchone()[0]
            bar_cnt = conn.execute(
                "SELECT COUNT(*) FROM daily_kline WHERE is_final = 1"
            ).fetchone()[0]
            latest_dt = conn.execute(
                "SELECT MAX(date) FROM daily_kline WHERE is_final = 1"
            ).fetchone()[0]
        return {
            "persisted_symbols": int(sym_cnt or 0),
            "persisted_bars": int(bar_cnt or 0),
            "latest_persisted_date": latest_dt or "",
        }
