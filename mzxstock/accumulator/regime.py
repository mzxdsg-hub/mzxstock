"""「股 / 金」2x2 market regime matrix calculator (红绿波动 × 资金冷热).

Per user specification, Sprint 1 uses the 2x2 quadrant strictly for dashboard
visualization and historical accumulation tagging — NEVER to hard-block X1/X2 signals.
"""

from __future__ import annotations

from typing import Optional

QUADRANT_META: dict[str, dict] = {
    "++": {
        "code": "++",
        "stock_label": "多红 (+)",
        "capital_label": "流入 (+)",
        "name": "主升进攻期",
        "tone": "up",
        "note": "股多红 + 资金流入：赚钱效应强，高标接力与首阴均偏友好（仅标注参考）",
    },
    "-+": {
        "code": "-+",
        "stock_label": "多绿 (-)",
        "capital_label": "流入 (+)",
        "name": "分歧承接期",
        "tone": "amber",
        "note": "股多绿 + 资金流入：放量分歧有承接，是龙头首阴 0 轴红点低吸的典型温床（仅标注参考）",
    },
    "+-": {
        "code": "+-",
        "stock_label": "多红 (+)",
        "capital_label": "流出 (-)",
        "name": "缩量轮动期",
        "tone": "sky",
        "note": "股多红 + 资金流出：缩量普反/电风扇轮动，防冲高回落，偏低吸不追高（仅标注参考）",
    },
    "--": {
        "code": "--",
        "stock_label": "多绿 (-)",
        "capital_label": "流出 (-)",
        "name": "退潮冰点期",
        "tone": "down",
        "note": "股多绿 + 资金流出：缩量普跌亏钱效应重，谨防接飞刀，严控仓位（仅标注参考）",
    },
}


def compute_market_regime(
    sentiment: Optional[dict],
    *,
    window_days: int = 5,
    snapshot: Optional[list[dict]] = None,
) -> dict:
    """
    Compute the 2x2 「股 (红绿波动)」 × 「金 (资金冷热)」 regime over `window_days` (3 or 5).

    Returns a dictionary containing signs ('+' / '-'), scores (-100..+100),
    active quadrant ('++', '-+', '+-', '--'), and readable component metrics.
    """
    win = 3 if window_days == 3 else 5

    if not sentiment:
        meta = QUADRANT_META["-+"]
        return {
            "date": "",
            "window_days": win,
            "stock_sign": "-",
            "capital_sign": "+",
            "quadrant": "-+",
            "quadrant_name": meta["name"],
            "quadrant_tone": meta["tone"],
            "quadrant_note": "样本/离线模式占位象限",
            "stock_score": 0.0,
            "capital_score": 0.0,
            "metrics": {
                "up_ratio_pct": 50.0,
                "index_up_days": 0,
                "window_days": win,
                "turnover_vs_avg_pct": 0.0,
                "turnover_diff_yi": 0.0,
                "main_net_inflow_yi": 0.0,
            },
            "matrix": QUADRANT_META,
            "mode_note": "仅展示与积累打标，暂不拦截 X1/X2 选股",
        }

    breadth = sentiment.get("breadth") or {}
    turnover = sentiment.get("turnover") or {}
    up_cnt = int(breadth.get("up_count") or 0)
    down_cnt = int(breadth.get("down_count") or 0)
    active_cnt = max(1, up_cnt + down_cnt)
    up_ratio = up_cnt / active_cnt  # 0.0 .. 1.0

    # 1. 「股」维度（红绿波动：多红 + vs 多绿 -）
    up_days = int(turnover.get("up_days_3d" if win == 3 else "up_days_5d") or 0)
    idx_up_ratio = up_days / float(win)
    # Blend today's full-market breadth (55%) + N-day index red-day ratio (45%)
    stock_raw = ((up_ratio - 0.5) * 2.0) * 55.0 + ((idx_up_ratio - 0.5) * 2.0) * 45.0
    stock_score = round(max(-100.0, min(100.0, stock_raw)), 1)
    stock_sign = "+" if stock_score >= 0.0 else "-"

    # 2. 「金」维度（资金冷热：流入 + vs 流出 -）
    # Compare today's effective turnover (projected during trading, actual after close) vs N-day avg
    eff_today = float(
        turnover.get("projected_yi") if turnover.get("is_intraday") else turnover.get("today_yi") or 0.0
    )
    avg_nd = float(turnover.get("avg_3d_yi" if win == 3 else "avg_5d_yi") or eff_today or 1.0)
    vs_avg_pct = ((eff_today - avg_nd) / avg_nd * 100.0) if avg_nd > 0 else 0.0

    # Compare vs previous day (same-time diff % intraday, full-day diff % after close)
    diff_pct = float(
        turnover.get("same_time_diff_pct")
        if turnover.get("is_intraday")
        else turnover.get("diff_pct") or 0.0
    )
    diff_yi = float(
        turnover.get("same_time_diff_yi")
        if turnover.get("is_intraday")
        else turnover.get("diff_yi") or 0.0
    )

    # Full-market net main capital flow (optional bonus signal if snapshot provided)
    net_flow_yi = 0.0
    if snapshot:
        net_flow_yi = round(sum(float(x.get("main_net_inflow_yi") or 0.0) for x in snapshot), 1)
    else:
        cf = sentiment.get("capital_flow") or {}
        in_sum = sum(float(x.get("main_net_inflow_yi") or 0.0) for x in (cf.get("inflow_top20") or []))
        out_sum = sum(float(x.get("main_net_inflow_yi") or 0.0) for x in (cf.get("outflow_top20") or []))
        net_flow_yi = round(in_sum + out_sum, 1)

    # Blend vs N-day avg (45%) + vs yesterday same-time/full-day (40%) + net main flow direction (15%)
    comp_avg = max(-1.0, min(1.0, vs_avg_pct / 15.0)) * 45.0
    comp_prev = max(-1.0, min(1.0, diff_pct / 15.0)) * 40.0
    comp_flow = max(-1.0, min(1.0, net_flow_yi / 250.0)) * 15.0
    capital_score = round(max(-100.0, min(100.0, comp_avg + comp_prev + comp_flow)), 1)
    capital_sign = "+" if capital_score >= 0.0 else "-"

    quadrant = f"{stock_sign}{capital_sign}"
    meta = QUADRANT_META[quadrant]

    return {
        "date": str(sentiment.get("date") or ""),
        "window_days": win,
        "stock_sign": stock_sign,
        "capital_sign": capital_sign,
        "quadrant": quadrant,
        "quadrant_name": meta["name"],
        "quadrant_tone": meta["tone"],
        "quadrant_note": meta["note"],
        "stock_score": stock_score,
        "capital_score": capital_score,
        "metrics": {
            "up_count": up_cnt,
            "down_count": down_cnt,
            "up_ratio_pct": round(up_ratio * 100.0, 1),
            "index_up_days": up_days,
            "window_days": win,
            "turnover_vs_avg_pct": round(vs_avg_pct, 1),
            "turnover_diff_yi": round(diff_yi, 1),
            "turnover_diff_pct": round(diff_pct, 1),
            "main_net_inflow_yi": net_flow_yi,
        },
        "matrix": QUADRANT_META,
        "mode_note": "仅展示与积累打标，暂不拦截 X1/X2 选股",
    }
