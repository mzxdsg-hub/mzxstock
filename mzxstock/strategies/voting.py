"""Strategy Hub MVP: 10-Model Parallel Voting Engine (选股智脑 · 一期唱票制 Top 5).

Flow (matching user's Feishu 12.14 architecture diagram):
  10 models run in parallel -> each outputs Top 5 stocks -> validate & filter ST/halted/nulls
  -> aggregate votes per stock -> rank by vote count desc -> Top 5 consensus candidates (e.g. 4/10 票)
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from typing import Any

import pandas as pd

from mzxstock.config import StrategyParams
from mzxstock.strategies.quant_models import QUANT_MODELS, QuantModelSpec

_CST = timezone(timedelta(hours=8))


def _is_valid_stock(symbol: str, name: str, df: pd.DataFrame) -> bool:
    if not symbol or not name or df is None or df.empty:
        return False
    up_name = name.upper()
    if "ST" in up_name or "退" in name:
        return False
    last = df.iloc[-1]
    if float(last.get("close") or 0.0) <= 0 or float(last.get("volume") or 0.0) <= 0:
        return False
    return True


def run_voting_round(
    pool: list[tuple[str, str, str, int, pd.DataFrame]],
    params: StrategyParams,
    *,
    top_k_per_model: int = 5,
    final_top_n: int = 5,
) -> dict[str, Any]:
    """Run all 10 quantitative models in parallel and tally consensus votes."""
    now_cst = datetime.now(_CST)
    valid_pool = [
        (sym, name, sector, rank, df)
        for (sym, name, sector, rank, df) in pool
        if _is_valid_stock(sym, name, df)
    ]

    def _run_one(spec: QuantModelSpec) -> dict[str, Any]:
        hits: list[dict[str, Any]] = []
        for sym, name, sector, rank, df in valid_pool:
            try:
                res = spec.evaluator(df, sym, name, params)
            except Exception:
                res = None
            if res is not None:
                last = df.iloc[-1]
                hits.append(
                    {
                        "symbol": sym,
                        "name": name,
                        "sector": sector,
                        "hot_rank": rank,
                        "close": round(float(last["close"]), 2),
                        "pct_chg": round(float(last.get("pct_chg") or 0.0), 2),
                        "score": float(res["score"]),
                        "reason": str(res["reason"]),
                    }
                )
        hits.sort(key=lambda x: (-x["score"], x["hot_rank"] or 999))
        return {
            "model_id": spec.model_id,
            "model_name": spec.model_name,
            "category": spec.category,
            "hit_total": len(hits),
            "top5": hits[:top_k_per_model],
        }

    with ThreadPoolExecutor(max_workers=5) as ex:
        model_results = list(ex.map(_run_one, QUANT_MODELS))

    total_models = len(QUANT_MODELS)
    tally: dict[str, dict[str, Any]] = {}
    for mr in model_results:
        for item in mr["top5"]:
            sym = item["symbol"]
            entry = tally.setdefault(
                sym,
                {
                    "symbol": sym,
                    "name": item["name"],
                    "sector": item["sector"],
                    "hot_rank": item["hot_rank"],
                    "close": item["close"],
                    "pct_chg": item["pct_chg"],
                    "votes": 0,
                    "total_models": total_models,
                    "score_sum": 0.0,
                    "nominations": [],
                },
            )
            entry["votes"] += 1
            entry["score_sum"] += item["score"]
            entry["nominations"].append(
                {
                    "model_id": mr["model_id"],
                    "model_name": mr["model_name"],
                    "score": item["score"],
                    "reason": item["reason"],
                }
            )

    ranked = list(tally.values())
    for r in ranked:
        r["avg_score"] = round(r["score_sum"] / max(1, r["votes"]), 1)
        r["votes_label"] = f"{r['votes']}/{total_models}"
        r["summary_reason"] = "；".join(
            f"[{n['model_name']}] {n['reason']}" for n in r["nominations"][:3]
        )
        del r["score_sum"]

    ranked.sort(key=lambda x: (-x["votes"], -x["avg_score"], x["hot_rank"] or 999))

    return {
        "trade_date": now_cst.strftime("%Y-%m-%d"),
        "run_time": now_cst.strftime("%H:%M:%S"),
        "scanned_count": len(valid_pool),
        "total_models": total_models,
        "mode": "MVP 等权唱票制（二期按历史胜率加权）",
        "top5": ranked[:final_top_n],
        "all_voted_count": len(ranked),
        "models": model_results,
    }
