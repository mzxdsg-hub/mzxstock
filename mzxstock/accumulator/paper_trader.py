"""AI Virtual Paper-Trading & Daily Trading Report Engine for Strategy Hub MVP.

Each of the 10 quantitative models maintains its own virtual ledger in SQLite:
  - Automatically buys its top nominated stocks (max 3 concurrent slots per model)
  - Enforces A-share T+1 rule (never sells same-day buys)
  - Executes virtual sells on stop-loss (-7%), take-profit (+15%), trailing stop, or 5-day time stop
  - Generates a structured Daily AI Trading Report for operator review & future model weighting
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

import pandas as pd

from mzxstock.accumulator.store import AccumulatorStore

_CST = timezone(timedelta(hours=8))


def run_ai_paper_trading_cycle(
    store: AccumulatorStore,
    voting_result: dict[str, Any],
    price_map: dict[str, dict[str, Any]],
    *,
    trade_date: str | None = None,
) -> dict[str, Any]:
    """
    Execute one virtual trading cycle across all 10 models:
      1. Mark-to-market & exit check on existing OPEN paper trades (T+1+)
      2. Open new virtual buys from today's model Top-2 signals (up to 3 slots/model)
      3. Persist & return today's per-model AI Daily Trading Report
    """
    today = (trade_date or voting_result.get("trade_date") or datetime.now(_CST).strftime("%Y-%m-%d"))[:10]
    open_trades = store.list_paper_trades(status="OPEN", limit=300)

    today_sells: list[dict[str, Any]] = []
    open_by_model: dict[str, list[dict[str, Any]]] = {}

    # 1. Evaluate OPEN virtual positions for T+1+ exit rules
    for tr in open_trades:
        sym = tr["symbol"]
        mid = tr["strategy_id"]
        buy_px = float(tr["buy_price"])
        buy_dt = str(tr["buy_date"])[:10]
        p_info = price_map.get(sym)
        cur_px = float(p_info["close"]) if p_info and float(p_info.get("close") or 0) > 0 else float(tr.get("last_price") or buy_px)
        peak_px = max(float(tr.get("peak_price") or buy_px), cur_px)
        pnl_pct = round((cur_px - buy_px) / buy_px * 100.0, 2) if buy_px > 0 else 0.0
        peak_gain = round((peak_px - buy_px) / buy_px * 100.0, 2) if buy_px > 0 else 0.0
        dd_peak = round((cur_px - peak_px) / peak_px * 100.0, 2) if peak_px > 0 else 0.0

        hold_days = int(tr.get("hold_days") or 0)
        if buy_dt < today:
            try:
                d_diff = (datetime.strptime(today, "%Y-%m-%d").date() - datetime.strptime(buy_dt, "%Y-%m-%d").date()).days
                hold_days = max(1, int(round(d_diff * 5 / 7))) if d_diff > 2 else max(1, d_diff)
            except Exception:
                hold_days = max(1, hold_days + 1)

        exit_reason = ""
        if buy_dt < today:
            if pnl_pct <= -7.0:
                exit_reason = f"AI硬止损({pnl_pct:+.2f}%)"
            elif pnl_pct >= 15.0:
                exit_reason = f"AI目标止盈({pnl_pct:+.2f}%)"
            elif peak_gain >= 10.0 and dd_peak <= -4.5:
                exit_reason = f"AI移动止盈(最高+{peak_gain:.1f}%回撤{dd_peak:.1f}%)"
            elif hold_days >= 5:
                exit_reason = f"AI时间止损/换股(T+{hold_days}, {pnl_pct:+.2f}%)"

        if exit_reason:
            store.close_paper_trade(tr["id"], sell_price=cur_px, sell_date=today, sell_reason=exit_reason, pnl_pct=pnl_pct)
            today_sells.append(
                {
                    "strategy_id": mid,
                    "strategy_name": tr["strategy_name"],
                    "symbol": sym,
                    "name": tr["name"],
                    "buy_date": buy_dt,
                    "buy_price": buy_px,
                    "sell_price": round(cur_px, 2),
                    "pnl_pct": pnl_pct,
                    "reason": exit_reason,
                }
            )
        else:
            store.update_paper_trade_mark(tr["id"], last_price=cur_px, peak_price=peak_px, hold_days=hold_days, unrealized_pnl_pct=pnl_pct)
            open_by_model.setdefault(mid, []).append({**tr, "last_price": cur_px, "unrealized_pnl_pct": pnl_pct, "hold_days": hold_days})

    # 2. Open new virtual buys from each model's top signals (max 3 open positions per model)
    today_buys: list[dict[str, Any]] = []
    for mr in voting_result.get("models") or []:
        mid = mr["model_id"]
        mname = mr["model_name"]
        cur_open = open_by_model.get(mid) or []
        held_syms = {x["symbol"] for x in cur_open}
        slots_left = max(0, 3 - len(cur_open))
        if slots_left <= 0:
            continue
        for cand in (mr.get("top5") or [])[:2]:
            if slots_left <= 0:
                break
            sym = cand["symbol"]
            if sym in held_syms:
                continue
            px = float(cand.get("close") or 0.0)
            if px <= 0:
                continue
            tid = store.open_paper_trade(
                strategy_id=mid,
                strategy_name=mname,
                symbol=sym,
                name=cand["name"],
                buy_date=today,
                buy_price=px,
                buy_reason=cand["reason"],
            )
            held_syms.add(sym)
            slots_left -= 1
            entry = {
                "id": tid,
                "strategy_id": mid,
                "strategy_name": mname,
                "symbol": sym,
                "name": cand["name"],
                "buy_date": today,
                "buy_price": px,
                "last_price": px,
                "unrealized_pnl_pct": 0.0,
                "reason": cand["reason"],
            }
            today_buys.append(entry)
            open_by_model.setdefault(mid, []).append(entry)

    # 3. Build per-model scoreboard & save daily report snapshot
    all_closed = store.list_paper_trades(status="CLOSED", limit=500)
    closed_by_model: dict[str, list[dict]] = {}
    for tr in all_closed:
        closed_by_model.setdefault(tr["strategy_id"], []).append(tr)

    scoreboard = []
    for mr in voting_result.get("models") or []:
        mid = mr["model_id"]
        mname = mr["model_name"]
        op = open_by_model.get(mid) or []
        cl = closed_by_model.get(mid) or []
        wins = sum(1 for x in cl if float(x.get("pnl_pct") or 0.0) > 0)
        win_rate = round(wins / len(cl) * 100.0, 1) if cl else None
        avg_realized = round(sum(float(x.get("pnl_pct") or 0.0) for x in cl) / len(cl), 2) if cl else 0.0
        avg_unreal = round(sum(float(x.get("unrealized_pnl_pct") or 0.0) for x in op) / len(op), 2) if op else 0.0
        scoreboard.append(
            {
                "strategy_id": mid,
                "strategy_name": mname,
                "open_count": len(op),
                "closed_count": len(cl),
                "win_rate_pct": win_rate,
                "avg_realized_pnl_pct": avg_realized,
                "avg_unrealized_pnl_pct": avg_unreal,
                "today_buys": sum(1 for b in today_buys if b["strategy_id"] == mid),
                "today_sells": sum(1 for s in today_sells if s["strategy_id"] == mid),
            }
        )

    scoreboard.sort(key=lambda x: (-(x["win_rate_pct"] or -1), -x["avg_unrealized_pnl_pct"]))
    report = {
        "trade_date": today,
        "generated_at": datetime.now(_CST).strftime("%H:%M:%S"),
        "today_buys_count": len(today_buys),
        "today_sells_count": len(today_sells),
        "open_total": sum(len(v) for v in open_by_model.values()),
        "scoreboard": scoreboard,
        "today_buys": today_buys[:30],
        "today_sells": today_sells[:30],
    }
    store.save_paper_daily_report(today, report)
    return report
