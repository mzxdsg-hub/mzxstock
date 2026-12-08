"""Sprint 3 X3 Post-Buy Exit Advisor for ① 龙头首阴 & future v2 strategies.

Evaluates open positions against A-share T+1 rules and concrete exit triggers:
  1. HARD_STOP: loss reaches hard stop-loss threshold (default -7.5%)
  2. BOMBED_LIMIT_UP: intraday high near limit-up (>= +7% or limit-up) followed by >= 4.5% pullback
  3. TRAILING_PROFIT: reached >= +10% peak gain since entry, now pulled back >= 4.5% from peak
  4. NEXT_DAY_SURGE_TRIM: T+1 or later with >= +6% profit -> suggest partial/staged profit-taking
  5. TIME_STOP: held >= max_hold_days (default 5 trading days) without strong breakout (< +5%)
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Optional

import pandas as pd

from mzxstock.strategy.anomaly import get_board_and_benchmark

_CST = timezone(timedelta(hours=8))


def _limit_ratio_for_symbol(symbol: str, name: str = "") -> float:
    board, _ = get_board_and_benchmark(symbol, name)
    if "ST" in board:
        return 0.05
    if "北交" in board:
        return 0.30
    if "创业" in board or "科创" in board:
        return 0.20
    return 0.10


def evaluate_position_exit(
    pos: dict[str, Any],
    kline_df: Optional[pd.DataFrame],
    live_quote: Optional[dict[str, Any]] = None,
    today_str: Optional[str] = None,
) -> dict[str, Any]:
    """Compute live P&L, holding days, stop-loss line, and actionable X3 exit suggestion."""
    symbol = str(pos.get("symbol") or "")
    name = str(pos.get("name") or symbol)
    buy_date = str(pos.get("buy_date") or "")
    buy_price = float(pos.get("buy_price") or 0.0)
    stop_loss_pct = float(pos.get("stop_loss_pct") if pos.get("stop_loss_pct") is not None else -7.5)
    max_hold_days = int(pos.get("max_hold_days") or 5)
    stored_peak = float(pos.get("peak_price") or buy_price)

    now_day = today_str or datetime.now(_CST).strftime("%Y-%m-%d")
    is_t0_locked = bool(buy_date and buy_date >= now_day)

    # Derive holding trading days, historical peak since buy_date, and fallback latest price from K-line
    hold_trading_days = 0
    kline_peak = stored_peak
    last_close = buy_price
    prev_close = buy_price
    day_high = buy_price

    if kline_df is not None and not kline_df.empty and "date" in kline_df.columns:
        df = kline_df.copy()
        df["date_str"] = df["date"].astype(str).str.slice(0, 10)
        after = df[df["date_str"] > buy_date]
        hold_trading_days = int(len(after))
        since_buy = df[df["date_str"] >= buy_date]
        if not since_buy.empty:
            kline_peak = max(kline_peak, float(since_buy["high"].max()))
        last_close = float(df.iloc[-1]["close"])
        day_high = float(df.iloc[-1]["high"])
        if len(df) >= 2:
            prev_close = float(df.iloc[-2]["close"])

    # Overlay live quote if available
    cur_price = last_close
    intraday_pct = 0.0
    if live_quote and float(live_quote.get("close") or 0.0) > 0:
        cur_price = float(live_quote["close"])
        q_high = float(live_quote.get("high") or cur_price)
        q_prev = float(live_quote.get("prev_close") or prev_close)
        day_high = max(q_high, cur_price)
        if q_prev > 0:
            prev_close = q_prev
            intraday_pct = round((cur_price - q_prev) / q_prev * 100.0, 2)
        if not is_t0_locked:
            kline_peak = max(kline_peak, day_high, cur_price)
        else:
            kline_peak = max(kline_peak, cur_price)
    elif prev_close > 0:
        intraday_pct = round((cur_price - prev_close) / prev_close * 100.0, 2)

    peak_price = max(buy_price, kline_peak, cur_price)
    pnl_pct = round((cur_price - buy_price) / buy_price * 100.0, 2) if buy_price > 0 else 0.0
    peak_gain_pct = round((peak_price - buy_price) / buy_price * 100.0, 2) if buy_price > 0 else 0.0
    dd_from_peak_pct = (
        round((cur_price - peak_price) / peak_price * 100.0, 2) if peak_price > 0 else 0.0
    )
    stop_loss_price = round(buy_price * (1.0 + stop_loss_pct / 100.0), 2) if buy_price > 0 else 0.0

    # Check bombed limit-up / sharp intraday fade
    limit_ratio = _limit_ratio_for_symbol(symbol, name)
    intraday_high_pct = (
        (day_high - prev_close) / prev_close * 100.0 if prev_close > 0 else 0.0
    )
    pullback_from_day_high = (
        (day_high - cur_price) / day_high * 100.0 if day_high > 0 else 0.0
    )
    hit_limit_up_area = intraday_high_pct >= (limit_ratio * 100.0 - 0.6)
    bombed_or_faded = (
        (hit_limit_up_area and pullback_from_day_high >= 3.5)
        or (intraday_high_pct >= 7.0 and pullback_from_day_high >= 4.5)
    )

    # Determine highest-priority exit rule
    action_code = "HOLD"
    severity = "OK"  # HIGH (sell now) | MEDIUM (trim/warn) | OK (hold)
    action_label = "🟢 继续持有观察"
    reason = f"当前盈亏 {pnl_pct:+.2f}%，距硬止损 {stop_loss_price:.2f} 仍有空间，可继续观察二波承接"

    if pnl_pct <= stop_loss_pct:
        action_code = "HARD_STOP"
        severity = "HIGH"
        action_label = "🔴 触发硬止损·建议清仓"
        reason = f"当前浮亏 {pnl_pct:+.2f}% 已触及硬止损线 {stop_loss_pct:.1f}%（{stop_loss_price:.2f}），严格止损保护本金"
    elif not is_t0_locked and bombed_or_faded:
        action_code = "BOMBED_LIMIT_UP"
        severity = "HIGH"
        action_label = "🟠 炸板/冲高回落·建议兑现"
        reason = f"盘中最高冲至 +{intraday_high_pct:.1f}%，已从日内高点回落 {pullback_from_day_high:.1f}%，谨防长上影核按钮"
    elif not is_t0_locked and peak_gain_pct >= 10.0 and dd_from_peak_pct <= -4.5:
        action_code = "TRAILING_PROFIT"
        severity = "MEDIUM"
        action_label = "🟡 移动止盈·建议锁利"
        reason = f"持仓最高浮盈 +{peak_gain_pct:.1f}%（{peak_price:.2f}），当前回撤 {dd_from_peak_pct:.1f}%，建议兑现锁定利润"
    elif not is_t0_locked and hold_trading_days >= 1 and (pnl_pct >= 6.0 or intraday_pct >= 5.0):
        action_code = "NEXT_DAY_SURGE_TRIM"
        severity = "MEDIUM"
        action_label = "🟡 冲高分批兑现"
        reason = f"持仓 T+{hold_trading_days} 浮盈 {pnl_pct:+.2f}%（日内 {intraday_pct:+.2f}%），若封板不坚决可先落袋半仓，余仓博二波"
    elif not is_t0_locked and hold_trading_days >= max_hold_days and pnl_pct < 5.0:
        action_code = "TIME_STOP"
        severity = "MEDIUM"
        action_label = "🟠 时间止损·建议换仓"
        reason = f"已持有 {hold_trading_days} 个交易日（≥{max_hold_days}日）仍未走出强二波（{pnl_pct:+.2f}%），避免资金耗散"

    if is_t0_locked:
        if severity == "HIGH":
            action_label = f"🔒 T+1锁仓·明日预警({action_label.replace('🔴 ', '')})"
            reason = f"今日买入受A股T+1限制暂不可卖出；{reason}"
        else:
            action_label = "🔒 今日买入 (T+1锁仓)"
            reason = f"今日建仓价 {buy_price:.2f}，当前 {cur_price:.2f}（{pnl_pct:+.2f}%），次日开盘起启用止盈止损建议"

    return {
        "current_price": round(cur_price, 2),
        "intraday_pct": intraday_pct,
        "pnl_pct": pnl_pct,
        "peak_price": round(peak_price, 2),
        "peak_gain_pct": peak_gain_pct,
        "drawdown_from_peak_pct": dd_from_peak_pct,
        "stop_loss_price": stop_loss_price,
        "hold_trading_days": hold_trading_days,
        "is_t0_locked": is_t0_locked,
        "action_code": action_code,
        "severity": severity,
        "action_label": action_label,
        "reason": reason,
    }
