"""Technical indicators and A-share limit-up/down helpers."""

from __future__ import annotations

import numpy as np
import pandas as pd


def get_limit_up_threshold(symbol: str, name: str = "") -> float:
    """Return the A-share limit-up percentage threshold based on board & ST status."""
    clean_name = (name or "").upper()
    if "ST" in clean_name:
        return 4.85

    code = str(symbol).strip()
    if code.startswith(("300", "301", "688", "689")):
        return 19.8
    if code.startswith(("8", "4", "92")):
        return 29.8
    return 9.85


def enrich_kline_df(
    df: pd.DataFrame,
    symbol: str,
    name: str = "",
    vol_ma_window: int = 5,
) -> pd.DataFrame:
    """Compute pct_chg, amplitude, vol_ratio, moving averages, and limit-up flags."""
    if df.empty:
        return df.copy()

    out = df.copy().reset_index(drop=True)
    for col in ("open", "high", "low", "close", "volume"):
        out[col] = pd.to_numeric(out[col], errors="coerce")

    out["prev_close"] = out["close"].shift(1)
    # If pct_chg already exists and is valid for row 0, keep it; else compute
    computed_pct = (out["close"] - out["prev_close"]) / out["prev_close"] * 100.0
    if "pct_chg" not in out.columns:
        out["pct_chg"] = computed_pct.fillna(0.0)
    else:
        out["pct_chg"] = pd.to_numeric(out["pct_chg"], errors="coerce").fillna(
            computed_pct.fillna(0.0)
        )

    out["amplitude_pct"] = (
        (out["high"] - out["low"]) / out["prev_close"].replace(0, np.nan) * 100.0
    ).fillna(0.0)

    out["intraday_low_pct"] = (
        (out["low"] - out["prev_close"]) / out["prev_close"].replace(0, np.nan) * 100.0
    ).fillna(0.0)
    out["intraday_high_pct"] = (
        (out["high"] - out["prev_close"]) / out["prev_close"].replace(0, np.nan) * 100.0
    ).fillna(0.0)

    # Volume moving average of previous `vol_ma_window` bars (excluding current bar)
    prev_vol_ma = out["volume"].shift(1).rolling(vol_ma_window, min_periods=2).mean()
    out["vol_ma5"] = out["volume"].rolling(5, min_periods=1).mean()
    out["vol_ma10"] = out["volume"].rolling(10, min_periods=1).mean()
    out["vol_ratio"] = (out["volume"] / prev_vol_ma.replace(0, np.nan)).fillna(1.0)

    # Price MAs
    out["ma5"] = out["close"].rolling(5, min_periods=1).mean()
    out["ma10"] = out["close"].rolling(10, min_periods=1).mean()
    out["ma20"] = out["close"].rolling(20, min_periods=1).mean()

    limit_thresh = get_limit_up_threshold(symbol, name)
    out["limit_threshold"] = limit_thresh

    # Exact A-share limit-up price (half-up rounded to 0.01 yuan)
    if limit_thresh < 6.0:
        limit_rate = 0.05
    elif limit_thresh < 15.0:
        limit_rate = 0.10
    elif limit_thresh < 25.0:
        limit_rate = 0.20
    else:
        limit_rate = 0.30

    exact_limit_px = np.floor(out["prev_close"] * (1.0 + limit_rate) * 100.0 + 0.5) / 100.0
    reached_limit = (out["close"] >= exact_limit_px - 1e-6) | (out["pct_chg"] >= limit_thresh)

    # Strictly sealed at exact daily high (close == high, excluding bombed boards / 炸板回落)
    out["is_limit_up"] = reached_limit & ((out["high"] - out["close"]).abs() <= 1e-4)

    # Touched limit-up intraday (盘中曾封板，含炸板破板)
    out["touched_limit_up"] = (
        out["is_limit_up"]
        | (out["high"] >= exact_limit_px - 1e-6)
        | (out["intraday_high_pct"] >= limit_thresh)
    )

    # Pure one-word board (一字板: open == high == low == close)
    out["is_one_word"] = out["is_limit_up"] & (
        (out["high"] - out["low"]).abs() <= out["close"] * 0.002
    )

    # T-board (T字板: open == high == close, low < open)
    out["is_t_board"] = (
        out["is_limit_up"]
        & (~out["is_one_word"])
        & ((out["high"] - out["open"]).abs() <= out["close"] * 0.003)
    )

    return out
