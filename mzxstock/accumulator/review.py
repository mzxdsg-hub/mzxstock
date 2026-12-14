"""Package D: Daily Review Engine (每日复盘模块).

Two core views per user's Feishu 12.14 specification:
  1) 策略维度复盘：昨日/近期「应买未买」踏空收益 vs 幸免亏损 + 「应卖未卖」持仓预警回溯 + 已平仓复盘
  2) 今日整体复盘：在选定战法视角下复盘今日大盘（股/金象限+成交对比）、领涨行业主线、核心龙头与10模型唱票共识
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Optional

from mzxstock.accumulator.exit_advisor import evaluate_position_exit
from mzxstock.accumulator.regime import compute_market_regime
from mzxstock.accumulator.store import AccumulatorStore

_CST = timezone(timedelta(hours=8))


def build_daily_review(
    *,
    store: AccumulatorStore,
    sentiment_data: Optional[dict[str, Any]],
    hot_sectors: list[dict[str, Any]],
    hot_concepts: list[dict[str, Any]],
    price_lookup: Callable[[str], Optional[float]],
    kline_lookup: Callable[[str], Any],
    strategy_id: str = "01_first_yin",
) -> dict[str, Any]:
    """Assemble strategy-level missed/held review + whole-market/sector/leader daily review."""
    now_cst = datetime.now(_CST)
    today_str = now_cst.strftime("%Y-%m-%d")

    # 1. Strategy-dimension review: recent triggered signals vs user's actual positions
    recent_signals = store.get_all_signals(days=10, limit=120)
    all_positions = store.list_positions(limit=100)
    held_pairs = {(p["symbol"], str(p["buy_date"])[:10]) for p in all_positions}
    held_syms = {p["symbol"] for p in all_positions if p["status"] == "OPEN"}

    missed_buys: list[dict[str, Any]] = []
    for sig in recent_signals:
        if sig.get("unfillable"):
            continue
        if strategy_id != "ALL" and sig.get("strategy_id") != strategy_id:
            continue
        sym = sig["symbol"]
        sdate = str(sig["date"])[:10]
        if (sym, sdate) in held_pairs or sym in held_syms:
            continue
        entry_px = float(sig.get("sim_fill_price") or sig.get("trigger_price") or 0.0)
        if entry_px <= 0:
            continue
        cur_px = price_lookup(sym)
        if cur_px is None or cur_px <= 0:
            continue
        diff_pct = round((cur_px - entry_px) / entry_px * 100.0, 2)
        missed_buys.append(
            {
                "date": sdate,
                "trigger_time": sig.get("trigger_time", ""),
                "symbol": sym,
                "name": sig.get("name", sym),
                "color": sig.get("color", ""),
                "has_surge": bool(sig.get("has_surge")),
                "entry_price": round(entry_px, 2),
                "current_price": round(cur_px, 2),
                "missed_pnl_pct": diff_pct,
                "verdict": "踏空盈利" if diff_pct > 0 else "幸免回撤",
            }
        )
        if len(missed_buys) >= 20:
            break

    # Open positions with active X3 sell warnings -> "应卖未卖" check
    unacted_sells: list[dict[str, Any]] = []
    for pos in all_positions:
        if pos["status"] != "OPEN":
            continue
        sym = pos["symbol"]
        kdf = kline_lookup(sym)
        cur_px = price_lookup(sym)
        lq = {"close": cur_px} if cur_px and cur_px > 0 else None
        adv = evaluate_position_exit(pos, kdf, live_quote=lq, today_str=today_str)
        if adv["severity"] in ("HIGH", "MEDIUM"):
            unacted_sells.append(
                {
                    "symbol": sym,
                    "name": pos["name"],
                    "buy_date": pos["buy_date"],
                    "buy_price": pos["buy_price"],
                    "current_price": adv["current_price"],
                    "pnl_pct": adv["pnl_pct"],
                    "peak_price": adv["peak_price"],
                    "drawdown_from_peak_pct": adv["drawdown_from_peak_pct"],
                    "action_label": adv["action_label"],
                    "reason": adv["reason"],
                }
            )

    recent_closed = [p for p in all_positions if p["status"] == "CLOSED"][:15]

    missed_gain_avg = (
        round(sum(x["missed_pnl_pct"] for x in missed_buys) / len(missed_buys), 2)
        if missed_buys
        else None
    )
    missed_profit_cnt = sum(1 for x in missed_buys if x["missed_pnl_pct"] > 0)
    avoided_loss_cnt = sum(1 for x in missed_buys if x["missed_pnl_pct"] <= 0)

    # 2. Whole-market / Sector / Leader daily review
    regime = compute_market_regime(sentiment_data, window_days=5)
    latest_votes = store.get_recent_vote_rounds(limit=1)
    vote_top5 = latest_votes[0]["top5"] if latest_votes else []
    latest_paper = store.list_paper_daily_reports(limit=1)
    paper_summary = latest_paper[0]["report"] if latest_paper else None

    return {
        "date": today_str,
        "updated_at": now_cst.strftime("%H:%M:%S"),
        "strategy_id": strategy_id,
        "strategy_review": {
            "missed_buys_count": len(missed_buys),
            "missed_profit_count": missed_profit_cnt,
            "avoided_loss_count": avoided_loss_cnt,
            "missed_avg_pnl_pct": missed_gain_avg,
            "unacted_sells_count": len(unacted_sells),
            "missed_buys": missed_buys,
            "unacted_sells": unacted_sells,
            "recent_closed": recent_closed,
        },
        "market_review": {
            "regime": regime,
            "sentiment": {
                "mood": (sentiment_data or {}).get("mood") or {},
                "breadth": (sentiment_data or {}).get("breadth") or {},
                "turnover": (sentiment_data or {}).get("turnover") or {},
                "limit_stats": (sentiment_data or {}).get("limit_stats") or {},
            },
            "top_industries": hot_sectors[:8],
            "top_concepts": hot_concepts[:8],
            "consensus_leaders": vote_top5,
            "paper_report": paper_summary,
        },
    }
