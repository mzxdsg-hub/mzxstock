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
                    max_gain_t5 REAL,
                    max_dd_t5 REAL,
                    settled INTEGER NOT NULL DEFAULT 0
                )
                """
            )
            # Safe migration for existing Sprint 1/2 SQLite databases
            existing_cols = {
                row[1]
                for row in conn.execute("PRAGMA table_info(v2_intraday_signals)").fetchall()
            }
            if "max_gain_t5" not in existing_cols:
                conn.execute("ALTER TABLE v2_intraday_signals ADD COLUMN max_gain_t5 REAL")
            if "max_dd_t5" not in existing_cols:
                conn.execute("ALTER TABLE v2_intraday_signals ADD COLUMN max_dd_t5 REAL")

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
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS v2_positions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    symbol TEXT NOT NULL,
                    name TEXT NOT NULL,
                    strategy_id TEXT NOT NULL DEFAULT '01_first_yin',
                    buy_date TEXT NOT NULL,
                    buy_price REAL NOT NULL,
                    stop_loss_pct REAL NOT NULL DEFAULT -7.5,
                    max_hold_days INTEGER NOT NULL DEFAULT 5,
                    signal_id INTEGER,
                    color TEXT NOT NULL DEFAULT '',
                    quadrant TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'OPEN',
                    close_price REAL,
                    close_date TEXT,
                    close_reason TEXT,
                    peak_price REAL,
                    notes TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS v2_backtest_tasks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    status TEXT NOT NULL DEFAULT 'RUNNING',
                    progress_pct INTEGER NOT NULL DEFAULT 0,
                    strategy_id TEXT NOT NULL DEFAULT '01_first_yin',
                    strategy_name TEXT NOT NULL DEFAULT '① 龙头首阴',
                    source TEXT NOT NULL DEFAULT 'live',
                    date_range TEXT NOT NULL DEFAULT '',
                    params_json TEXT NOT NULL DEFAULT '{}',
                    summary_json TEXT NOT NULL DEFAULT '{}',
                    result_json TEXT NOT NULL DEFAULT '{}',
                    error TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    finished_at TEXT NOT NULL DEFAULT ''
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS v2_vote_rounds (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    trade_date TEXT NOT NULL,
                    run_time TEXT NOT NULL,
                    scanned_count INTEGER NOT NULL DEFAULT 0,
                    top5_json TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS v2_paper_trades (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    strategy_id TEXT NOT NULL,
                    strategy_name TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    name TEXT NOT NULL,
                    buy_date TEXT NOT NULL,
                    buy_price REAL NOT NULL,
                    buy_reason TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'OPEN',
                    last_price REAL,
                    peak_price REAL,
                    hold_days INTEGER NOT NULL DEFAULT 0,
                    unrealized_pnl_pct REAL NOT NULL DEFAULT 0,
                    sell_date TEXT,
                    sell_price REAL,
                    sell_reason TEXT,
                    pnl_pct REAL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS v2_paper_daily_reports (
                    trade_date TEXT PRIMARY KEY,
                    report_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS b_point_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    source TEXT NOT NULL DEFAULT 'live',
                    strategy_id TEXT NOT NULL DEFAULT '01_first_yin',
                    symbol TEXT NOT NULL,
                    name TEXT NOT NULL,
                    sector TEXT NOT NULL DEFAULT '',
                    origin_date TEXT NOT NULL DEFAULT '',
                    origin_vol_ratio REAL NOT NULL DEFAULT 0,
                    launch_start_date TEXT NOT NULL DEFAULT '',
                    launch_end_date TEXT NOT NULL DEFAULT '',
                    consecutive_limit_ups INTEGER NOT NULL DEFAULT 0,
                    buy_date TEXT NOT NULL,
                    buy_day_num INTEGER NOT NULL DEFAULT 0,
                    buy_close REAL NOT NULL DEFAULT 0,
                    buy_pct_chg REAL NOT NULL DEFAULT 0,
                    buy_amplitude_pct REAL NOT NULL DEFAULT 0,
                    buy_low_pct REAL NOT NULL DEFAULT 0,
                    is_ditian_like INTEGER NOT NULL DEFAULT 0,
                    score REAL NOT NULL DEFAULT 0,
                    risk_level TEXT NOT NULL DEFAULT '中',
                    ret_t1 REAL,
                    ret_t3 REAL,
                    ret_t5 REAL,
                    max_gain_t5 REAL,
                    reasons_json TEXT NOT NULL DEFAULT '[]',
                    first_seen_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE(source, strategy_id, symbol, buy_date)
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_b_point_hist_date ON b_point_history(source, buy_date DESC)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_b_point_hist_sym ON b_point_history(source, symbol, buy_date DESC)"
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
            settled_rows = conn.execute(
                "SELECT COUNT(*) FROM v2_intraday_signals WHERE settled = 1 AND unfillable = 0"
            ).fetchone()[0]
            surge_rows = conn.execute("SELECT COUNT(*) FROM v2_surge_events").fetchone()[0]
            open_pos_rows = conn.execute(
                "SELECT COUNT(*) FROM v2_positions WHERE status = 'OPEN'"
            ).fetchone()[0]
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
            "settled_signals": int(settled_rows or 0),
            "surge_events": int(surge_rows or 0),
            "open_positions": int(open_pos_rows or 0),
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

    # ------------------------------------------------------------
    # Sprint 3: T+1/T+3/T+5 Settlement & X3 Post-Buy Positions
    # ------------------------------------------------------------
    @staticmethod
    def _row_to_signal(r: tuple) -> dict[str, Any]:
        try:
            rf = json.loads(r[13]) if r[13] else []
        except Exception:
            rf = []
        return {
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
            "max_gain_t5": r[17],
            "max_dd_t5": r[18],
            "settled": bool(r[19]),
        }

    def get_unsettled_signals(self, limit: int = 400) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT id, date, trigger_time, symbol, name, strategy_id, tier, color,
                       trigger_price, sim_fill_price, unfillable, has_surge, quadrant,
                       risk_flags_json, ret_t1, ret_t3, ret_t5, max_gain_t5, max_dd_t5, settled
                FROM v2_intraday_signals
                WHERE settled = 0
                ORDER BY date ASC, id ASC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [self._row_to_signal(r) for r in rows]

    def update_signal_settlement(
        self,
        signal_id: int,
        ret_t1: float | None,
        ret_t3: float | None,
        ret_t5: float | None,
        max_gain_t5: float | None,
        max_dd_t5: float | None,
        settled: bool = False,
    ) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                UPDATE v2_intraday_signals
                SET ret_t1 = ?, ret_t3 = ?, ret_t5 = ?, max_gain_t5 = ?, max_dd_t5 = ?, settled = ?
                WHERE id = ?
                """,
                (ret_t1, ret_t3, ret_t5, max_gain_t5, max_dd_t5, 1 if settled else 0, signal_id),
            )

    def get_all_signals(self, days: int = 90, limit: int = 500) -> list[dict[str, Any]]:
        cutoff = (datetime.now(_CST) - timedelta(days=max(1, days))).strftime("%Y-%m-%d")
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT id, date, trigger_time, symbol, name, strategy_id, tier, color,
                       trigger_price, sim_fill_price, unfillable, has_surge, quadrant,
                       risk_flags_json, ret_t1, ret_t3, ret_t5, max_gain_t5, max_dd_t5, settled
                FROM v2_intraday_signals
                WHERE date >= ?
                ORDER BY date DESC, id DESC
                LIMIT ?
                """,
                (cutoff, limit),
            ).fetchall()
        return [self._row_to_signal(r) for r in rows]

    def open_position(
        self,
        *,
        symbol: str,
        name: str,
        buy_price: float,
        buy_date: str | None = None,
        strategy_id: str = "01_first_yin",
        stop_loss_pct: float = -7.5,
        max_hold_days: int = 5,
        signal_id: int | None = None,
        color: str = "",
        quadrant: str = "",
        notes: str = "",
    ) -> int:
        now_cst = datetime.now(_CST)
        b_date = (buy_date or now_cst.strftime("%Y-%m-%d"))[:10]
        now_s = now_cst.strftime("%Y-%m-%d %H:%M:%S")
        px = round(float(buy_price), 2)
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO v2_positions
                    (symbol, name, strategy_id, buy_date, buy_price, stop_loss_pct, max_hold_days,
                     signal_id, color, quadrant, status, peak_price, notes, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'OPEN', ?, ?, ?, ?)
                """,
                (
                    symbol,
                    name or symbol,
                    strategy_id,
                    b_date,
                    px,
                    round(float(stop_loss_pct), 2),
                    int(max_hold_days),
                    signal_id,
                    color,
                    quadrant,
                    px,
                    notes.strip()[:200],
                    now_s,
                    now_s,
                ),
            )
            return int(cur.lastrowid or 0)

    def list_positions(self, status: str | None = None, limit: int = 80) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            if status:
                rows = conn.execute(
                    """
                    SELECT id, symbol, name, strategy_id, buy_date, buy_price, stop_loss_pct,
                           max_hold_days, signal_id, color, quadrant, status, close_price,
                           close_date, close_reason, peak_price, notes, created_at, updated_at
                    FROM v2_positions
                    WHERE status = ?
                    ORDER BY id DESC
                    LIMIT ?
                    """,
                    (status, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT id, symbol, name, strategy_id, buy_date, buy_price, stop_loss_pct,
                           max_hold_days, signal_id, color, quadrant, status, close_price,
                           close_date, close_reason, peak_price, notes, created_at, updated_at
                    FROM v2_positions
                    ORDER BY CASE status WHEN 'OPEN' THEN 0 ELSE 1 END, id DESC
                    LIMIT ?
                    """,
                    (limit,),
                ).fetchall()
        out = []
        for r in rows:
            buy_px = float(r[5] or 0.0)
            close_px = float(r[12]) if r[12] is not None else None
            realized_pnl = (
                round((close_px - buy_px) / buy_px * 100.0, 2)
                if close_px is not None and buy_px > 0
                else None
            )
            out.append(
                {
                    "id": r[0],
                    "symbol": r[1],
                    "name": r[2],
                    "strategy_id": r[3],
                    "buy_date": r[4],
                    "buy_price": buy_px,
                    "stop_loss_pct": float(r[6]),
                    "max_hold_days": int(r[7]),
                    "signal_id": r[8],
                    "color": r[9],
                    "quadrant": r[10],
                    "status": r[11],
                    "close_price": close_px,
                    "close_date": r[13],
                    "close_reason": r[14],
                    "peak_price": float(r[15]) if r[15] is not None else buy_px,
                    "notes": r[16],
                    "created_at": r[17],
                    "updated_at": r[18],
                    "realized_pnl_pct": realized_pnl,
                }
            )
        return out

    def update_position_peak(self, pos_id: int, peak_price: float) -> None:
        now_s = datetime.now(_CST).strftime("%Y-%m-%d %H:%M:%S")
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                UPDATE v2_positions
                SET peak_price = MAX(COALESCE(peak_price, buy_price), ?), updated_at = ?
                WHERE id = ? AND status = 'OPEN'
                """,
                (round(float(peak_price), 2), now_s, pos_id),
            )

    def close_position(
        self,
        pos_id: int,
        close_price: float,
        close_reason: str = "手动平仓",
        close_date: str | None = None,
    ) -> bool:
        now_cst = datetime.now(_CST)
        c_date = (close_date or now_cst.strftime("%Y-%m-%d"))[:10]
        now_s = now_cst.strftime("%Y-%m-%d %H:%M:%S")
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """
                UPDATE v2_positions
                SET status = 'CLOSED', close_price = ?, close_date = ?, close_reason = ?, updated_at = ?
                WHERE id = ? AND status = 'OPEN'
                """,
                (round(float(close_price), 2), c_date, close_reason.strip()[:120], now_s, pos_id),
            )
            return cur.rowcount > 0

    def delete_position(self, pos_id: int) -> bool:
        with self._lock, self._connect() as conn:
            cur = conn.execute("DELETE FROM v2_positions WHERE id = ?", (pos_id,))
            return cur.rowcount > 0

    # ------------------------------------------------------------
    # Package B: Persistent Async Backtest Tasks
    # ------------------------------------------------------------
    def create_backtest_task(
        self,
        *,
        strategy_id: str,
        strategy_name: str,
        source: str,
        params: dict[str, Any],
    ) -> int:
        now_s = datetime.now(_CST).strftime("%Y-%m-%d %H:%M:%S")
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO v2_backtest_tasks
                    (status, progress_pct, strategy_id, strategy_name, source, params_json, created_at)
                VALUES ('RUNNING', 5, ?, ?, ?, ?, ?)
                """,
                (
                    strategy_id,
                    strategy_name,
                    source,
                    json.dumps(params, ensure_ascii=False),
                    now_s,
                ),
            )
            return int(cur.lastrowid or 0)

    def update_backtest_task(
        self,
        task_id: int,
        *,
        status: str | None = None,
        progress_pct: int | None = None,
        date_range: str | None = None,
        summary: dict[str, Any] | None = None,
        result: dict[str, Any] | None = None,
        error: str | None = None,
    ) -> None:
        fields = []
        vals: list[Any] = []
        if status is not None:
            fields.append("status = ?")
            vals.append(status)
            if status in ("DONE", "FAILED"):
                fields.append("finished_at = ?")
                vals.append(datetime.now(_CST).strftime("%Y-%m-%d %H:%M:%S"))
        if progress_pct is not None:
            fields.append("progress_pct = ?")
            vals.append(int(progress_pct))
        if date_range is not None:
            fields.append("date_range = ?")
            vals.append(date_range)
        if summary is not None:
            fields.append("summary_json = ?")
            vals.append(json.dumps(summary, ensure_ascii=False))
        if result is not None:
            fields.append("result_json = ?")
            vals.append(json.dumps(result, ensure_ascii=False))
        if error is not None:
            fields.append("error = ?")
            vals.append(error[:500])
        if not fields:
            return
        vals.append(task_id)
        with self._lock, self._connect() as conn:
            conn.execute(
                f"UPDATE v2_backtest_tasks SET {', '.join(fields)} WHERE id = ?",
                vals,
            )

    def list_backtest_tasks(self, limit: int = 30) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT id, status, progress_pct, strategy_id, strategy_name, source,
                       date_range, params_json, summary_json, error, created_at, finished_at
                FROM v2_backtest_tasks
                ORDER BY id DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        out = []
        for r in rows:
            out.append(
                {
                    "id": r[0],
                    "status": r[1],
                    "progress_pct": r[2],
                    "strategy_id": r[3],
                    "strategy_name": r[4],
                    "source": r[5],
                    "date_range": r[6],
                    "params": json.loads(r[7]) if r[7] else {},
                    "summary": json.loads(r[8]) if r[8] else {},
                    "error": r[9],
                    "created_at": r[10],
                    "finished_at": r[11],
                }
            )
        return out

    def get_backtest_task(self, task_id: int) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            r = conn.execute(
                """
                SELECT id, status, progress_pct, strategy_id, strategy_name, source,
                       date_range, params_json, summary_json, result_json, error, created_at, finished_at
                FROM v2_backtest_tasks
                WHERE id = ?
                """,
                (task_id,),
            ).fetchone()
        if not r:
            return None
        return {
            "id": r[0],
            "status": r[1],
            "progress_pct": r[2],
            "strategy_id": r[3],
            "strategy_name": r[4],
            "source": r[5],
            "date_range": r[6],
            "params": json.loads(r[7]) if r[7] else {},
            "summary": json.loads(r[8]) if r[8] else {},
            "result": json.loads(r[9]) if r[9] else {},
            "error": r[10],
            "created_at": r[11],
            "finished_at": r[12],
        }

    # ------------------------------------------------------------
    # Package C: 10-Model Voting Rounds & AI Paper Trading
    # ------------------------------------------------------------
    def save_vote_round(self, payload: dict[str, Any]) -> int:
        now_s = datetime.now(_CST).strftime("%Y-%m-%d %H:%M:%S")
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO v2_vote_rounds (trade_date, run_time, scanned_count, top5_json, payload_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    str(payload.get("trade_date") or now_s[:10]),
                    str(payload.get("run_time") or now_s[11:]),
                    int(payload.get("scanned_count") or 0),
                    json.dumps(payload.get("top5") or [], ensure_ascii=False),
                    json.dumps(payload, ensure_ascii=False),
                    now_s,
                ),
            )
            return int(cur.lastrowid or 0)

    def get_recent_vote_rounds(self, limit: int = 12) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT id, trade_date, run_time, scanned_count, top5_json, payload_json, created_at
                FROM v2_vote_rounds
                ORDER BY id DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        out = []
        for r in rows:
            out.append(
                {
                    "id": r[0],
                    "trade_date": r[1],
                    "run_time": r[2],
                    "scanned_count": r[3],
                    "top5": json.loads(r[4]) if r[4] else [],
                    "payload": json.loads(r[5]) if r[5] else {},
                    "created_at": r[6],
                }
            )
        return out

    def open_paper_trade(
        self,
        *,
        strategy_id: str,
        strategy_name: str,
        symbol: str,
        name: str,
        buy_date: str,
        buy_price: float,
        buy_reason: str = "",
    ) -> int:
        now_s = datetime.now(_CST).strftime("%Y-%m-%d %H:%M:%S")
        px = round(float(buy_price), 2)
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO v2_paper_trades
                    (strategy_id, strategy_name, symbol, name, buy_date, buy_price, buy_reason,
                     status, last_price, peak_price, hold_days, unrealized_pnl_pct, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, 'OPEN', ?, ?, 0, 0, ?)
                """,
                (strategy_id, strategy_name, symbol, name, buy_date[:10], px, buy_reason[:200], px, px, now_s),
            )
            return int(cur.lastrowid or 0)

    def update_paper_trade_mark(
        self,
        trade_id: int,
        *,
        last_price: float,
        peak_price: float,
        hold_days: int,
        unrealized_pnl_pct: float,
    ) -> None:
        now_s = datetime.now(_CST).strftime("%Y-%m-%d %H:%M:%S")
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                UPDATE v2_paper_trades
                SET last_price = ?, peak_price = ?, hold_days = ?, unrealized_pnl_pct = ?, updated_at = ?
                WHERE id = ? AND status = 'OPEN'
                """,
                (round(last_price, 2), round(peak_price, 2), int(hold_days), round(unrealized_pnl_pct, 2), now_s, trade_id),
            )

    def close_paper_trade(
        self,
        trade_id: int,
        *,
        sell_price: float,
        sell_date: str,
        sell_reason: str,
        pnl_pct: float,
    ) -> None:
        now_s = datetime.now(_CST).strftime("%Y-%m-%d %H:%M:%S")
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                UPDATE v2_paper_trades
                SET status = 'CLOSED', sell_price = ?, sell_date = ?, sell_reason = ?,
                    pnl_pct = ?, last_price = ?, updated_at = ?
                WHERE id = ? AND status = 'OPEN'
                """,
                (round(sell_price, 2), sell_date[:10], sell_reason[:160], round(pnl_pct, 2), round(sell_price, 2), now_s, trade_id),
            )

    def list_paper_trades(self, status: str | None = None, limit: int = 200) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            if status:
                rows = conn.execute(
                    """
                    SELECT id, strategy_id, strategy_name, symbol, name, buy_date, buy_price,
                           buy_reason, status, last_price, peak_price, hold_days, unrealized_pnl_pct,
                           sell_date, sell_price, sell_reason, pnl_pct, updated_at
                    FROM v2_paper_trades WHERE status = ? ORDER BY id DESC LIMIT ?
                    """,
                    (status, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT id, strategy_id, strategy_name, symbol, name, buy_date, buy_price,
                           buy_reason, status, last_price, peak_price, hold_days, unrealized_pnl_pct,
                           sell_date, sell_price, sell_reason, pnl_pct, updated_at
                    FROM v2_paper_trades ORDER BY id DESC LIMIT ?
                    """,
                    (limit,),
                ).fetchall()
        return [
            {
                "id": r[0],
                "strategy_id": r[1],
                "strategy_name": r[2],
                "symbol": r[3],
                "name": r[4],
                "buy_date": r[5],
                "buy_price": r[6],
                "buy_reason": r[7],
                "status": r[8],
                "last_price": r[9],
                "peak_price": r[10],
                "hold_days": r[11],
                "unrealized_pnl_pct": r[12],
                "sell_date": r[13],
                "sell_price": r[14],
                "sell_reason": r[15],
                "pnl_pct": r[16],
                "updated_at": r[17],
            }
            for r in rows
        ]

    def save_paper_daily_report(self, trade_date: str, report: dict[str, Any]) -> None:
        now_s = datetime.now(_CST).strftime("%Y-%m-%d %H:%M:%S")
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO v2_paper_daily_reports (trade_date, report_json, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(trade_date) DO UPDATE SET
                    report_json = excluded.report_json,
                    updated_at = excluded.updated_at
                """,
                (trade_date[:10], json.dumps(report, ensure_ascii=False), now_s),
            )

    def list_paper_daily_reports(self, limit: int = 15) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT trade_date, report_json, updated_at
                FROM v2_paper_daily_reports
                ORDER BY trade_date DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [
            {"trade_date": r[0], "report": json.loads(r[1]) if r[1] else {}, "updated_at": r[2]}
            for r in rows
        ]

    # ------------------------------------------------------------
    # Permanent Historical B-Point Archive (全量永久留存历史B点)
    # ------------------------------------------------------------
    def upsert_b_points(
        self,
        records: list[dict[str, Any]],
        *,
        source: str = "live",
        strategy_id: str = "01_first_yin",
    ) -> int:
        if not records:
            return 0
        now_s = datetime.now(_CST).strftime("%Y-%m-%d %H:%M:%S")
        saved = 0
        with self._lock, self._connect() as conn:
            for rec in records:
                sym = str(rec.get("symbol") or "").strip()
                bdate = str(rec.get("buy_date") or "").strip()[:10]
                if not sym or not bdate:
                    continue
                conn.execute(
                    """
                    INSERT INTO b_point_history (
                        source, strategy_id, symbol, name, sector,
                        origin_date, origin_vol_ratio, launch_start_date, launch_end_date,
                        consecutive_limit_ups, buy_date, buy_day_num, buy_close,
                        buy_pct_chg, buy_amplitude_pct, buy_low_pct, is_ditian_like,
                        score, risk_level, ret_t1, ret_t3, ret_t5, max_gain_t5,
                        reasons_json, first_seen_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(source, strategy_id, symbol, buy_date) DO UPDATE SET
                        name = CASE WHEN excluded.name != '' THEN excluded.name ELSE b_point_history.name END,
                        sector = CASE WHEN excluded.sector != '' THEN excluded.sector ELSE b_point_history.sector END,
                        origin_date = CASE WHEN excluded.origin_date != '' THEN excluded.origin_date ELSE b_point_history.origin_date END,
                        origin_vol_ratio = CASE WHEN excluded.origin_vol_ratio > 0 THEN excluded.origin_vol_ratio ELSE b_point_history.origin_vol_ratio END,
                        launch_start_date = CASE WHEN excluded.launch_start_date != '' THEN excluded.launch_start_date ELSE b_point_history.launch_start_date END,
                        launch_end_date = CASE WHEN excluded.launch_end_date != '' THEN excluded.launch_end_date ELSE b_point_history.launch_end_date END,
                        consecutive_limit_ups = CASE WHEN excluded.consecutive_limit_ups > 0 THEN excluded.consecutive_limit_ups ELSE b_point_history.consecutive_limit_ups END,
                        buy_day_num = CASE WHEN excluded.buy_day_num > 0 THEN excluded.buy_day_num ELSE b_point_history.buy_day_num END,
                        buy_close = CASE WHEN excluded.buy_close > 0 THEN excluded.buy_close ELSE b_point_history.buy_close END,
                        buy_pct_chg = excluded.buy_pct_chg,
                        buy_amplitude_pct = CASE WHEN excluded.buy_amplitude_pct > 0 THEN excluded.buy_amplitude_pct ELSE b_point_history.buy_amplitude_pct END,
                        buy_low_pct = excluded.buy_low_pct,
                        is_ditian_like = excluded.is_ditian_like,
                        score = CASE WHEN excluded.score > 0 THEN excluded.score ELSE b_point_history.score END,
                        risk_level = excluded.risk_level,
                        ret_t1 = COALESCE(excluded.ret_t1, b_point_history.ret_t1),
                        ret_t3 = COALESCE(excluded.ret_t3, b_point_history.ret_t3),
                        ret_t5 = COALESCE(excluded.ret_t5, b_point_history.ret_t5),
                        max_gain_t5 = COALESCE(excluded.max_gain_t5, b_point_history.max_gain_t5),
                        reasons_json = CASE WHEN excluded.reasons_json != '[]' THEN excluded.reasons_json ELSE b_point_history.reasons_json END,
                        updated_at = excluded.updated_at
                    """,
                    (
                        source,
                        strategy_id,
                        sym,
                        str(rec.get("name") or sym),
                        str(rec.get("sector") or ""),
                        str(rec.get("origin_date") or "")[:10],
                        float(rec.get("origin_vol_ratio") or 0.0),
                        str(rec.get("launch_start_date") or "")[:10],
                        str(rec.get("launch_end_date") or "")[:10],
                        int(rec.get("consecutive_limit_ups") or 0),
                        bdate,
                        int(rec.get("buy_day_num") or 0),
                        round(float(rec.get("buy_close") or 0.0), 2),
                        round(float(rec.get("buy_pct_chg") or 0.0), 2),
                        round(float(rec.get("buy_amplitude_pct") or 0.0), 2),
                        round(float(rec.get("buy_low_pct") or 0.0), 2),
                        1 if rec.get("is_ditian_like") else 0,
                        round(float(rec.get("score") or 0.0), 1),
                        str(rec.get("risk_level") or "中"),
                        rec.get("ret_t1"),
                        rec.get("ret_t3"),
                        rec.get("ret_t5"),
                        rec.get("max_gain_t5"),
                        json.dumps(rec.get("reasons") or [], ensure_ascii=False),
                        now_s,
                        now_s,
                    ),
                )
                saved += 1
        return saved

    def list_b_point_history(
        self,
        *,
        source: str = "live",
        symbol: str | None = None,
        strategy_id: str = "01_first_yin",
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        limit = max(1, min(1000, int(limit)))
        with self._lock, self._connect() as conn:
            if symbol:
                rows = conn.execute(
                    """
                    SELECT id, symbol, name, sector, origin_date, origin_vol_ratio,
                           launch_start_date, launch_end_date, consecutive_limit_ups,
                           buy_date, buy_day_num, buy_close, buy_pct_chg, buy_amplitude_pct,
                           buy_low_pct, is_ditian_like, score, risk_level,
                           ret_t1, ret_t3, ret_t5, max_gain_t5, reasons_json,
                           first_seen_at, updated_at
                    FROM b_point_history
                    WHERE source = ? AND strategy_id = ? AND symbol = ?
                    ORDER BY buy_date DESC
                    LIMIT ?
                    """,
                    (source, strategy_id, symbol.strip(), limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT id, symbol, name, sector, origin_date, origin_vol_ratio,
                           launch_start_date, launch_end_date, consecutive_limit_ups,
                           buy_date, buy_day_num, buy_close, buy_pct_chg, buy_amplitude_pct,
                           buy_low_pct, is_ditian_like, score, risk_level,
                           ret_t1, ret_t3, ret_t5, max_gain_t5, reasons_json,
                           first_seen_at, updated_at
                    FROM b_point_history
                    WHERE source = ? AND strategy_id = ?
                    ORDER BY buy_date DESC, score DESC
                    LIMIT ?
                    """,
                    (source, strategy_id, limit),
                ).fetchall()
        return [
            {
                "id": r[0],
                "symbol": r[1],
                "name": r[2],
                "sector": r[3],
                "origin_date": r[4],
                "origin_vol_ratio": r[5],
                "launch_start_date": r[6],
                "launch_end_date": r[7],
                "consecutive_limit_ups": r[8],
                "buy_date": r[9],
                "buy_day_num": r[10],
                "buy_close": r[11],
                "buy_pct_chg": r[12],
                "buy_amplitude_pct": r[13],
                "buy_low_pct": r[14],
                "is_ditian_like": bool(r[15]),
                "score": r[16],
                "risk_level": r[17],
                "ret_t1": r[18],
                "ret_t3": r[19],
                "ret_t5": r[20],
                "max_gain_t5": r[21],
                "reasons": json.loads(r[22]) if r[22] else [],
                "first_seen_at": r[23],
                "updated_at": r[24],
            }
            for r in rows
        ]

    def get_b_point_history_summary(
        self,
        *,
        source: str = "live",
        strategy_id: str = "01_first_yin",
    ) -> dict[str, Any]:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                """
                SELECT COUNT(*),
                       COUNT(DISTINCT symbol),
                       SUM(CASE WHEN max_gain_t5 IS NOT NULL AND max_gain_t5 >= 3.0 THEN 1 ELSE 0 END),
                       SUM(CASE WHEN max_gain_t5 IS NOT NULL THEN 1 ELSE 0 END),
                       AVG(max_gain_t5),
                       AVG(ret_t3)
                FROM b_point_history
                WHERE source = ? AND strategy_id = ?
                """,
                (source, strategy_id),
            ).fetchone()
        total = int(row[0] or 0)
        distinct_syms = int(row[1] or 0)
        win5_hits = int(row[2] or 0)
        win5_eval = int(row[3] or 0)
        avg_max_t5 = round(float(row[4]), 2) if row[4] is not None else None
        avg_ret_t3 = round(float(row[5]), 2) if row[5] is not None else None
        win_rate_5d_3pct = round(win5_hits / win5_eval * 100.0, 1) if win5_eval > 0 else None
        return {
            "total": total,
            "distinct_symbols": distinct_syms,
            "evaluated_5d_count": win5_eval,
            "win_rate_5d_impulse_pct": win_rate_5d_3pct,
            "avg_max_gain_t5_pct": avg_max_t5,
            "avg_ret_t3_pct": avg_ret_t3,
        }



