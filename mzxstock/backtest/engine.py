"""Historical backtest engine and parameter grid tuning for 龙头首阴."""

from __future__ import annotations

from typing import Optional
import pandas as pd
from pydantic import BaseModel, Field

from mzxstock.config import BacktestParams, StrategyParams
from mzxstock.strategy.first_yin import PatternSignal, scan_historical_signals


class TradeRecord(BaseModel):
    symbol: str
    name: str
    sector: str = ""
    buy_date: str
    buy_day_num: int
    consecutive_limit_ups: int
    entry_price: float
    exit_date: str
    exit_price: float
    hold_days_actual: int
    exit_reason: str
    position_ratio: float
    return_pct: float
    pnl_amount: float
    score: float


class BuyDayStat(BaseModel):
    buy_day_num: int
    trades: int
    win_rate_pct: float
    avg_return_pct: float


class EquityPoint(BaseModel):
    date: str
    equity: float
    return_pct: float
    label: str = ""


class BacktestReport(BaseModel):
    total_trades: int = 0
    win_count: int = 0
    loss_count: int = 0
    win_rate_pct: float = 0.0
    avg_return_pct: float = 0.0
    avg_win_pct: float = 0.0
    avg_loss_pct: float = 0.0
    profit_loss_ratio: float = 0.0
    total_return_pct: float = 0.0
    final_capital: float = 100000.0
    max_drawdown_pct: float = 0.0
    by_buy_day: list[BuyDayStat] = Field(default_factory=list)
    equity_curve: list[EquityPoint] = Field(default_factory=list)
    trades: list[TradeRecord] = Field(default_factory=list)


class GridPoint(BaseModel):
    buy_window_start: int
    min_amplitude_pct: float
    hold_days: int
    total_trades: int
    win_rate_pct: float
    avg_return_pct: float
    profit_loss_ratio: float
    total_return_pct: float


def _simulate_single_trade(
    df: pd.DataFrame,
    sig: PatternSignal,
    symbol: str,
    name: str,
    sector: str,
    bt: BacktestParams,
) -> Optional[TradeRecord]:
    """Simulate a trade starting on sig.buy_idx."""
    if sig.buy_idx is None or sig.buy_idx >= len(df) - 1:
        return None

    b_idx = sig.buy_idx
    row = df.iloc[b_idx]
    prev_close = float(row["prev_close"]) if pd.notna(row["prev_close"]) else float(row["open"])

    if bt.entry_price_mode == "mid_low":
        entry_px = round((prev_close + float(row["low"])) / 2.0, 2)
    elif bt.entry_price_mode == "zero_axis":
        entry_px = round(min(prev_close, float(row["high"])), 2)
    else:
        entry_px = round(float(row["close"]), 2)

    if entry_px <= 0:
        return None

    if bt.position_fraction == "1/2":
        pos_ratio = 0.5
    elif bt.position_fraction == "1/3":
        pos_ratio = round(1.0 / 3.0, 4)
    else:
        pos_ratio = 0.5 if sig.suggested_position == "1/2仓" else round(1.0 / 3.0, 4)

    exit_idx = min(len(df) - 1, b_idx + bt.hold_days)
    exit_px = float(df.iloc[exit_idx]["close"])
    exit_reason = f"持有满{bt.hold_days}日收盘止盈/平仓"

    stop_px = entry_px * (1.0 - bt.stop_loss_pct / 100.0)
    tp_px = entry_px * (1.0 + bt.take_profit_pct / 100.0)

    # Walk forward day by day (T+1 onward in A-shares)
    in_limit_up_streak = False
    max_scan = min(len(df) - 1, b_idx + max(bt.hold_days, 10))
    for i in range(b_idx + 1, max_scan + 1):
        bar = df.iloc[i]
        days_held = i - b_idx
        bar_open = float(bar["open"])
        bar_high = float(bar["high"])
        bar_low = float(bar["low"])
        bar_close = float(bar["close"])
        is_lu = bool(bar["is_limit_up"])

        # Stop-loss check (gap down or intraday breach)
        if bar_open <= stop_px:
            exit_idx = i
            exit_px = bar_open
            exit_reason = f"次日/盘中低开触及止损(-{bt.stop_loss_pct:.0f}%)"
            break
        if bar_low <= stop_px:
            exit_idx = i
            exit_px = round(stop_px, 2)
            exit_reason = f"盘中触及止损(-{bt.stop_loss_pct:.0f}%)"
            break

        # Limit-up streak continuation (抓二波连板，断板止盈)
        if bt.exit_on_limit_up_break:
            if is_lu:
                in_limit_up_streak = True
                # Keep holding through limit-up!
                if i == len(df) - 1:
                    exit_idx = i
                    exit_px = bar_close
                    exit_reason = "连板延续至样本末日"
                continue
            elif in_limit_up_streak:
                # First non-limit-up day after streak -> exit at close
                exit_idx = i
                exit_px = bar_close
                exit_reason = "二波连板断板止盈"
                break

        # Fixed take-profit check
        if bar_high >= tp_px:
            exit_idx = i
            exit_px = round(max(bar_open, tp_px), 2)
            exit_reason = f"触发目标止盈(+{bt.take_profit_pct:.0f}%)"
            break

        if days_held >= bt.hold_days:
            exit_idx = i
            exit_px = bar_close
            exit_reason = f"持有满{bt.hold_days}日收盘平仓"
            break

    gross_ret = (exit_px - entry_px) / entry_px
    fee = bt.commission_rate * 2.0 + bt.stamp_tax_rate
    net_ret = gross_ret - fee

    return TradeRecord(
        symbol=symbol,
        name=name,
        sector=sector,
        buy_date=str(df.iloc[b_idx]["date"]),
        buy_day_num=sig.buy_day_num or 0,
        consecutive_limit_ups=sig.consecutive_limit_ups,
        entry_price=round(entry_px, 2),
        exit_date=str(df.iloc[exit_idx]["date"]),
        exit_price=round(exit_px, 2),
        hold_days_actual=exit_idx - b_idx,
        exit_reason=exit_reason,
        position_ratio=round(pos_ratio, 3),
        return_pct=round(net_ret * 100.0, 2),
        pnl_amount=0.0,  # filled during portfolio simulation
        score=sig.score,
    )


def run_backtest(
    stock_datasets: list[tuple[str, str, str, Optional[int], pd.DataFrame]],
    strategy_params: StrategyParams,
    backtest_params: BacktestParams,
) -> BacktestReport:
    """
    Run portfolio backtest across a list of (symbol, name, sector, hot_rank, df).
    """
    raw_trades: list[TradeRecord] = []
    for symbol, name, sector, hot_rank, df in stock_datasets:
        if df.empty or len(df) < 12:
            continue
        signals, enriched = scan_historical_signals(
            df, symbol=symbol, name=name, params=strategy_params, hot_rank=hot_rank
        )
        for sig in signals:
            trade = _simulate_single_trade(
                enriched, sig, symbol=symbol, name=name, sector=sector, bt=backtest_params
            )
            if trade is not None:
                raw_trades.append(trade)

    # Sort chronologically by buy_date then symbol
    raw_trades.sort(key=lambda t: (t.buy_date, t.symbol))

    capital = backtest_params.initial_capital
    peak = capital
    max_dd = 0.0
    equity_curve: list[EquityPoint] = [
        EquityPoint(date="起点", equity=round(capital, 2), return_pct=0.0, label="初始资金")
    ]

    final_trades: list[TradeRecord] = []
    for tr in raw_trades:
        alloc = capital * tr.position_ratio
        pnl = alloc * (tr.return_pct / 100.0)
        capital += pnl
        peak = max(peak, capital)
        dd = (peak - capital) / peak * 100.0 if peak > 0 else 0.0
        max_dd = max(max_dd, dd)

        updated = tr.model_copy(update={"pnl_amount": round(pnl, 2)})
        final_trades.append(updated)
        equity_curve.append(
            EquityPoint(
                date=tr.exit_date,
                equity=round(capital, 2),
                return_pct=round(
                    (capital - backtest_params.initial_capital)
                    / backtest_params.initial_capital
                    * 100.0,
                    2,
                ),
                label=f"{tr.name} ({tr.return_pct:+.1f}%)",
            )
        )

    total_trades = len(final_trades)
    if total_trades == 0:
        return BacktestReport(
            final_capital=round(backtest_params.initial_capital, 2),
            equity_curve=equity_curve,
        )

    wins = [t.return_pct for t in final_trades if t.return_pct > 0]
    losses = [t.return_pct for t in final_trades if t.return_pct <= 0]

    win_rate = len(wins) / total_trades * 100.0
    avg_ret = sum(t.return_pct for t in final_trades) / total_trades
    avg_win = sum(wins) / len(wins) if wins else 0.0
    avg_loss = abs(sum(losses) / len(losses)) if losses else 0.0
    pl_ratio = round(avg_win / avg_loss, 2) if avg_loss > 0 else (9.99 if avg_win > 0 else 0.0)
    total_ret = (capital - backtest_params.initial_capital) / backtest_params.initial_capital * 100.0

    # Breakdown by buy_day_num (第4/5/6/7日风险与胜率对比)
    by_day_map: dict[int, list[TradeRecord]] = {}
    for t in final_trades:
        by_day_map.setdefault(t.buy_day_num, []).append(t)

    by_buy_day = []
    for day_num in sorted(by_day_map.keys()):
        group = by_day_map[day_num]
        g_wins = sum(1 for t in group if t.return_pct > 0)
        by_buy_day.append(
            BuyDayStat(
                buy_day_num=day_num,
                trades=len(group),
                win_rate_pct=round(g_wins / len(group) * 100.0, 1),
                avg_return_pct=round(sum(t.return_pct for t in group) / len(group), 2),
            )
        )

    return BacktestReport(
        total_trades=total_trades,
        win_count=len(wins),
        loss_count=len(losses),
        win_rate_pct=round(win_rate, 1),
        avg_return_pct=round(avg_ret, 2),
        avg_win_pct=round(avg_win, 2),
        avg_loss_pct=round(avg_loss, 2),
        profit_loss_ratio=pl_ratio,
        total_return_pct=round(total_ret, 2),
        final_capital=round(capital, 2),
        max_drawdown_pct=round(max_dd, 2),
        by_buy_day=by_buy_day,
        equity_curve=equity_curve,
        trades=final_trades,
    )


def run_param_grid(
    stock_datasets: list[tuple[str, str, str, Optional[int], pd.DataFrame]],
    base_strategy: StrategyParams,
    base_backtest: BacktestParams,
) -> list[GridPoint]:
    """Evaluate sensitivity across buy_window_start, min_amplitude_pct, and hold_days."""
    results: list[GridPoint] = []
    for b_start in (4, 5, 6):
        for amp in (6.0, 8.0, 10.0):
            for hold in (3, 4, 5):
                sp = base_strategy.model_copy(
                    update={
                        "buy_window_start": b_start,
                        "buy_window_end": max(base_strategy.buy_window_end, b_start + 2),
                        "min_amplitude_pct": amp,
                    }
                )
                bp = base_backtest.model_copy(update={"hold_days": hold})
                rep = run_backtest(stock_datasets, sp, bp)
                results.append(
                    GridPoint(
                        buy_window_start=b_start,
                        min_amplitude_pct=amp,
                        hold_days=hold,
                        total_trades=rep.total_trades,
                        win_rate_pct=rep.win_rate_pct,
                        avg_return_pct=rep.avg_return_pct,
                        profit_loss_ratio=rep.profit_loss_ratio,
                        total_return_pct=rep.total_return_pct,
                    )
                )
    results.sort(key=lambda g: (g.total_return_pct, g.win_rate_pct), reverse=True)
    return results
