"""Sprint 3 Post-Close T+1/T+3/T+5 Settlement & Multi-Dimensional Win-Rate Attribution Engine."""

from __future__ import annotations

from typing import Any, Callable, Optional

import pandas as pd

from mzxstock.accumulator.store import AccumulatorStore


def settle_pending_signals(
    store: AccumulatorStore,
    kline_fetcher: Callable[[str], pd.DataFrame],
) -> dict[str, Any]:
    """
    Settle unsettled X2 intraday signals against real post-trigger daily K-lines:
      - Uses realistic 5s-delayed sim_fill_price (falling back to trigger_price if absent).
      - Automatically marks unfillable (limit-up sealed) signals as settled with NULL returns so
        they never artificially inflate real win-rate metrics.
      - Computes T+1, T+3, T+5 close returns plus 5-day max gain & max drawdown.
    """
    pending = store.get_unsettled_signals(limit=400)
    if not pending:
        return {"checked": 0, "updated": 0, "fully_settled": 0, "unfillable_skipped": 0}

    kline_cache: dict[str, Optional[pd.DataFrame]] = {}
    updated = 0
    fully_settled = 0
    unfillable_skipped = 0

    for sig in pending:
        sig_id = int(sig["id"])
        sym = str(sig["symbol"])
        sig_date = str(sig["date"])[:10]

        if sig.get("unfillable"):
            store.update_signal_settlement(sig_id, None, None, None, None, None, settled=True)
            unfillable_skipped += 1
            fully_settled += 1
            continue

        entry_px = float(sig.get("sim_fill_price") or sig.get("trigger_price") or 0.0)
        if entry_px <= 0:
            continue

        if sym not in kline_cache:
            try:
                kline_cache[sym] = kline_fetcher(sym)
            except Exception:
                kline_cache[sym] = None

        df = kline_cache[sym]
        if df is None or df.empty or "date" not in df.columns:
            continue

        dates = df["date"].astype(str).str.slice(0, 10)
        future = df[dates > sig_date].reset_index(drop=True)
        if future.empty:
            continue

        def _ret_at(offset: int) -> Optional[float]:
            if len(future) >= offset:
                c = float(future.iloc[offset - 1]["close"])
                return round((c - entry_px) / entry_px * 100.0, 2)
            return None

        ret_t1 = _ret_at(1)
        ret_t3 = _ret_at(3)
        ret_t5 = _ret_at(5)

        win = future.iloc[:5]
        max_hi = float(win["high"].max())
        min_lo = float(win["low"].min())
        max_gain_t5 = round((max_hi - entry_px) / entry_px * 100.0, 2)
        max_dd_t5 = round((min_lo - entry_px) / entry_px * 100.0, 2)
        is_full = ret_t5 is not None

        store.update_signal_settlement(
            sig_id,
            ret_t1=ret_t1,
            ret_t3=ret_t3,
            ret_t5=ret_t5,
            max_gain_t5=max_gain_t5,
            max_dd_t5=max_dd_t5,
            settled=is_full,
        )
        updated += 1
        if is_full:
            fully_settled += 1

    return {
        "checked": len(pending),
        "updated": updated,
        "fully_settled": fully_settled,
        "unfillable_skipped": unfillable_skipped,
    }


def _summarize_bucket(rows: list[dict[str, Any]], ret_key: str) -> dict[str, Any]:
    vals = [float(r[ret_key]) for r in rows if r.get(ret_key) is not None and not r.get("unfillable")]
    n = len(vals)
    if n == 0:
        return {
            "count": 0,
            "wins": 0,
            "win_rate_pct": None,
            "avg_ret_pct": None,
            "profit_loss_ratio": None,
            "avg_max_gain_pct": None,
            "avg_max_dd_pct": None,
        }
    wins = [v for v in vals if v > 0]
    losses = [v for v in vals if v <= 0]
    avg_win = sum(wins) / len(wins) if wins else 0.0
    avg_loss = abs(sum(losses) / len(losses)) if losses else 0.0
    pl_ratio = round(avg_win / avg_loss, 2) if avg_loss > 0 else (9.99 if wins else 0.0)

    mg_vals = [float(r["max_gain_t5"]) for r in rows if r.get("max_gain_t5") is not None and r.get(ret_key) is not None and not r.get("unfillable")]
    md_vals = [float(r["max_dd_t5"]) for r in rows if r.get("max_dd_t5") is not None and r.get(ret_key) is not None and not r.get("unfillable")]

    return {
        "count": n,
        "wins": len(wins),
        "win_rate_pct": round(len(wins) / n * 100.0, 1),
        "avg_ret_pct": round(sum(vals) / n, 2),
        "profit_loss_ratio": pl_ratio,
        "avg_max_gain_pct": round(sum(mg_vals) / len(mg_vals), 2) if mg_vals else None,
        "avg_max_dd_pct": round(sum(md_vals) / len(md_vals), 2) if md_vals else None,
    }


def build_winrate_analytics(
    signals: list[dict[str, Any]],
    *,
    horizon: str = "t3",
) -> dict[str, Any]:
    """Build overall win-rate KPIs, 4-dimensional attribution slices, and human-confirmable tuning advice."""
    ret_key = {"t1": "ret_t1", "t3": "ret_t3", "t5": "ret_t5"}.get(horizon, "ret_t3")
    total_signals = len(signals)
    unfillable_count = sum(1 for s in signals if s.get("unfillable"))
    fillable_signals = [s for s in signals if not s.get("unfillable")]

    overall = _summarize_bucket(fillable_signals, ret_key)
    overall["total_signals"] = total_signals
    overall["fillable_signals"] = len(fillable_signals)
    overall["unfillable_count"] = unfillable_count
    overall["pending_count"] = max(0, len(fillable_signals) - overall["count"])

    # Slice 1: By 3-Color Buy Band (RED / YELLOW / GREEN)
    by_color = []
    for code, label in [
        ("RED", "🔴 红色最佳 (0轴 ≤+0.5%)"),
        ("YELLOW", "🟡 黄色次佳 (+1~3%)"),
        ("GREEN", "🟢 绿色基准 (+3~5%)"),
    ]:
        bucket = [s for s in fillable_signals if s.get("color") == code]
        by_color.append({"key": code, "label": label, **_summarize_bucket(bucket, ret_key)})

    # Slice 2: With vs Without ⚡ 资金猛拉
    by_surge = [
        {
            "key": "YES",
            "label": "⚡ 伴随资金猛拉",
            **_summarize_bucket([s for s in fillable_signals if s.get("has_surge")], ret_key),
        },
        {
            "key": "NO",
            "label": "常规触发 (无猛拉)",
            **_summarize_bucket([s for s in fillable_signals if not s.get("has_surge")], ret_key),
        },
    ]

    # Slice 3: By 股/金 2x2 Quadrant
    by_quadrant = []
    for quad, label in [
        ("++", "++ 主升进攻 (多红·流入)"),
        ("-+", "-+ 分歧承接 (多绿·流入)"),
        ("+-", "+- 缩量轮动 (多红·流出)"),
        ("--", "-- 退潮冰点 (多绿·流出)"),
    ]:
        bucket = [s for s in fillable_signals if s.get("quadrant") == quad]
        by_quadrant.append({"key": quad, "label": label, **_summarize_bucket(bucket, ret_key)})

    # Slice 4: By X1 Tier (①可买 vs ②可选)
    by_tier = [
        {
            "key": "BUYABLE",
            "label": "① 可买（核心池）",
            **_summarize_bucket([s for s in fillable_signals if s.get("tier") == "BUYABLE"], ret_key),
        },
        {
            "key": "OPTIONAL",
            "label": "② 可选（行业共振/临近）",
            **_summarize_bucket([s for s in fillable_signals if s.get("tier") == "OPTIONAL"], ret_key),
        },
    ]

    # Generate transparent, non-auto-mutating parameter tuning recommendations
    advice: list[dict[str, str]] = []
    settled_n = overall["count"]
    if settled_n < 10:
        advice.append(
            {
                "level": "INFO",
                "title": f"样本积累中（已结算 {settled_n} / 10 条）",
                "detail": "遵循无未来函数原则，待实盘满 10 条已结算买点样本后，系统将自动对比三色档位、资金猛拉与股/金象限胜率并输出参数调优建议（需人工确认生效）。",
            }
        )
    else:
        c_map = {x["key"]: x for x in by_color}
        if (
            c_map["RED"]["count"] >= 3
            and c_map["GREEN"]["count"] >= 3
            and (c_map["RED"]["win_rate_pct"] or 0) - (c_map["GREEN"]["win_rate_pct"] or 0) >= 15.0
        ):
            advice.append(
                {
                    "level": "SUGGEST",
                    "title": "🔴 0轴红档胜率显著领先绿档",
                    "detail": f"红档胜率 {c_map['RED']['win_rate_pct']}% vs 绿档 {c_map['GREEN']['win_rate_pct']}%，建议实盘收窄追高幅度，Webhook 最低推送级别设为「黄色及以上」。",
                }
            )
        s_yes, s_no = by_surge[0], by_surge[1]
        if (
            s_yes["count"] >= 3
            and s_no["count"] >= 3
            and (s_yes["win_rate_pct"] or 0) - (s_no["win_rate_pct"] or 0) >= 12.0
        ):
            advice.append(
                {
                    "level": "SUGGEST",
                    "title": "⚡ 资金猛拉显著提升胜率",
                    "detail": f"带猛拉信号胜率 {s_yes['win_rate_pct']}%（均收益 {s_yes['avg_ret_pct']:+.2f}%）高于常规触发 {s_no['win_rate_pct']}%，建议优先重仓「三色买点 + ⚡猛拉」共振标的。",
                }
            )
        q_map = {x["key"]: x for x in by_quadrant}
        if q_map["--"]["count"] >= 4 and (q_map["--"]["win_rate_pct"] or 0) < 40.0:
            advice.append(
                {
                    "level": "WARN",
                    "title": "-- 退潮冰点象限胜率偏低",
                    "detail": f"「-- 退潮冰点」象限下胜率仅 {q_map['--']['win_rate_pct']}%（{q_map['--']['count']}单），建议该象限下主动减半仓位或仅做红档试错。",
                }
            )
        if not advice:
            advice.append(
                {
                    "level": "OK",
                    "title": "各维度表现均衡，当前参数稳健",
                    "detail": f"当前 {horizon.upper()} 总胜率 {overall['win_rate_pct']}%、均收益 {overall['avg_ret_pct']:+.2f}%、盈亏比 {overall['profit_loss_ratio']}，暂无需调整规则，继续积累样本。",
                }
            )

    return {
        "horizon": horizon,
        "overall": overall,
        "slices": {
            "by_color": by_color,
            "by_surge": by_surge,
            "by_quadrant": by_quadrant,
            "by_tier": by_tier,
        },
        "tuning_advice": advice,
        "recent_signals": signals[:40],
    }
