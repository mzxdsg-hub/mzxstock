"""Strategy Plugin ①: 龙头首阴 (Leading Stock First Bearish Day) with 3-tier classification & X3 pre-buy risk labels."""

from __future__ import annotations

from typing import Optional

import pandas as pd

from mzxstock.config import StrategyParams
from mzxstock.strategies.base import (
    BaseStrategyPlugin,
    PriceBands,
    RiskFlag,
    SellTemplate,
    StrategyCandidate,
)
from mzxstock.strategy.anomaly import evaluate_stock_anomaly
from mzxstock.strategy.first_yin import analyze_stock


def _match_hot_sector(
    sector_text: str,
    ths_info: Optional[dict],
    hot_sector_names: Optional[set[str]],
) -> Optional[str]:
    """Return matched hot industry/concept name if this stock belongs to today's top hot themes."""
    if not hot_sector_names:
        return None
    tags: list[str] = []
    if ths_info:
        tags.extend(ths_info.get("concept_tags") or [])
        reason = ths_info.get("analyse_title") or ""
        if reason:
            tags.extend(p.strip() for p in reason.replace("+", " ").split() if p.strip())
    if sector_text:
        tags.append(sector_text)
    for hot_name in hot_sector_names:
        if len(hot_name) < 2:
            continue
        clean_hot = hot_name.replace("Ⅱ", "").replace("Ⅰ", "").strip()
        if len(clean_hot) < 2:
            continue
        for t in tags:
            if clean_hot in t or (len(t) >= 2 and t in clean_hot):
                return hot_name
    return None


def _build_prebuy_risk_flags(
    df: pd.DataFrame,
    enriched: pd.DataFrame,
    bench_df: Optional[pd.DataFrame],
    symbol: str,
    name: str,
    filter_reason: Optional[str],
) -> tuple[list[RiskFlag], str]:
    """Evaluate X3 pre-buy risk flags: severe/regulatory anomalies, bombed limit-up, strategy risk filters."""
    flags: list[RiskFlag] = []

    if filter_reason:
        flags.append(
            RiskFlag(
                code="STRATEGY_FILTERED",
                label="策略风控过滤",
                severity="HIGH",
                detail=filter_reason,
            )
        )

    if df is not None and len(df) >= 3:
        try:
            anom = evaluate_stock_anomaly(df, bench_df, symbol=symbol, name=name)
            if anom.severe.triggered or anom.severe.near:
                flags.append(
                    RiskFlag(
                        code="SEVERE_ANOMALY",
                        label="严重异动停牌线" if anom.severe.triggered else "临近严重异动",
                        severity="HIGH",
                        detail=anom.severe.metric_text,
                    )
                )
            if anom.regulatory.triggered or anom.regulatory.near:
                flags.append(
                    RiskFlag(
                        code="REGULATORY_ANOMALY",
                        label="3日监管异动" if anom.regulatory.triggered else "临近监管异动",
                        severity="MEDIUM",
                        detail=anom.regulatory.metric_text,
                    )
                )
            if anom.lhb.triggered:
                flags.append(
                    RiskFlag(
                        code="LHB_ACTIVE",
                        label="龙虎榜高强度",
                        severity="LOW",
                        detail=anom.lhb.metric_text,
                    )
                )
        except Exception:
            pass

    # Detect today's intraday bombed limit-up (touched limit-up high but failed to seal)
    if enriched is not None and len(enriched) >= 2:
        last = enriched.iloc[-1]
        try:
            high_pct = float(last.get("intraday_high_pct", 0.0) or 0.0)
            limit_th = float(last.get("limit_threshold", 9.85) or 9.85)
            is_lu = bool(last.get("is_limit_up", False))
            close_pct = float(last.get("pct_chg", 0.0) or 0.0)
            if not is_lu and high_pct >= limit_th and (high_pct - close_pct) >= 2.5:
                flags.append(
                    RiskFlag(
                        code="BOMBED_BOARD",
                        label="盘中炸板回落",
                        severity="MEDIUM",
                        detail=f"最高冲至 +{high_pct:.1f}% 回落至 {close_pct:+.1f}%",
                    )
                )
        except Exception:
            pass

    sev_rank = {"HIGH": 3, "MEDIUM": 2, "LOW": 1, "NONE": 0}
    highest = "NONE"
    for f in flags:
        if sev_rank[f.severity] > sev_rank[highest]:
            highest = f.severity
    return flags, highest


class FirstYinPlugin(BaseStrategyPlugin):
    """① 龙头首阴 plugin wrapping core first_yin detector into v2 3-tier + X2/X3 schema."""

    slot_num = 1
    strategy_id = "01_first_yin"
    strategy_name = "① 龙头首阴"
    enabled = True

    def evaluate(
        self,
        df: pd.DataFrame,
        symbol: str,
        name: str,
        params: StrategyParams,
        *,
        sector: str = "",
        hot_rank: Optional[int] = None,
        ths_info: Optional[dict] = None,
        bench_df: Optional[pd.DataFrame] = None,
        hot_sector_names: Optional[set[str]] = None,
    ) -> Optional[StrategyCandidate]:
        res, enriched = analyze_stock(
            df,
            symbol=symbol,
            name=name,
            params=params,
            sector=sector,
            hot_rank=hot_rank,
        )

        last_close = float(res.latest_close or 0.0)
        prev_close = (
            float(enriched.iloc[-2]["close"])
            if enriched is not None and len(enriched) >= 2
            else last_close
        )
        # Anchor price for next/current session intraday bands:
        # After close or preparing next session: latest_close is tomorrow's 0% axis;
        # When evaluating today's live bar: prev_close is today's 0% axis.
        anchor_px = round(prev_close if prev_close > 0 else last_close, 2)

        bands = PriceBands(
            red_max_pct=0.5,
            yellow_min_pct=1.0,
            yellow_max_pct=3.0,
            green_min_pct=3.0,
            green_max_pct=5.0,
        )
        sell_tpl = SellTemplate(
            stop_loss_pct=7.5,
            exit_on_limit_up_break=True,
            next_day_surge_take_profit_pct=6.0,
            max_hold_days=4,
            summary="硬止损 -7.5% | 二波涨停延续至断板止盈 | 次日冲高 +6% 分批减仓 | 4日未走强退出",
        )

        matched_hot = _match_hot_sector(sector, ths_info, hot_sector_names)
        risk_flags, highest_risk = _build_prebuy_risk_flags(
            df, enriched, bench_df, symbol, name, res.filter_reason
        )

        sig = res.signal
        consec = sig.consecutive_limit_ups if sig else 0
        buy_day_num = sig.buy_day_num if sig else None
        score = float(sig.score) if sig else 0.0
        reasons = list(sig.reasons) if (sig and sig.reasons) else [res.summary]

        # Compute how many days into the launch wave we currently are (for candidates waiting for Day 4-7)
        current_wave_day: Optional[int] = None
        if sig and sig.launch_start_idx is not None and enriched is not None and len(enriched) > 0:
            current_wave_day = (len(enriched) - 1) - sig.launch_start_idx + 1

        # 3-Tier Classification: ① 可买 / ② 可选 / ③ 观察
        tier: str = "WATCH"
        tier_label: str = "③ 观察"
        sub_status: str = res.status_label
        sector_boost = False
        sector_boost_reason = ""
        suggested_pos = sig.suggested_position if sig else "观望"

        if res.status == "BUY_SIGNAL":
            tier = "BUYABLE"
            tier_label = "① 可买"
            sub_status = f"今日首阴B点(第{buy_day_num}日)"
        elif res.status == "STRONG_CANDIDATE":
            # 3-board+ leader already at/entering buy window (tomorrow is Day 4..7)
            if current_wave_day is not None and (params.buy_window_start - 1) <= current_wave_day <= params.buy_window_end:
                tier = "BUYABLE"
                tier_label = "① 可买"
                sub_status = f"强龙{consec}板·待首阴(第{current_wave_day}日)"
                suggested_pos = "1/3仓(等首阴)"
                reasons.append(f"强龙处于启动第{current_wave_day}日，次日/盘中首阴断板即满足买点窗口")
            elif matched_hot and current_wave_day is not None and current_wave_day == params.buy_window_start - 2:
                tier = "OPTIONAL"
                tier_label = "② 可选"
                sub_status = f"差1日达窗口·行业大买({matched_hot})"
                sector_boost = True
                sector_boost_reason = f"命中今日强势行业/题材「{matched_hot}」"
                suggested_pos = "轻仓备选"
                score = min(98.0, round(score + 5.0, 1))
                reasons.append(f"虽差1日进入标准买点窗口，但所属强势板块「{matched_hot}」资金大买，纳入可选")
            else:
                tier = "OPTIONAL"
                tier_label = "② 可选"
                sub_status = f"强龙备选({consec}板)"
                suggested_pos = "备选跟踪"
        elif res.status == "CANDIDATE":
            if matched_hot:
                tier = "OPTIONAL"
                tier_label = "② 可选"
                sub_status = f"{consec}板连板·行业强势({matched_hot})"
                sector_boost = True
                sector_boost_reason = f"命中今日强势行业/题材「{matched_hot}」"
                suggested_pos = "轻仓备选"
                score = min(95.0, round(score + 6.0, 1))
                reasons.append(f"连板备选叠加强势板块「{matched_hot}」共振，纳入可选池")
            elif current_wave_day is not None and (params.buy_window_start - 1) <= current_wave_day <= params.buy_window_end:
                tier = "OPTIONAL"
                tier_label = "② 可选"
                sub_status = f"{consec}板备选·临近窗口(第{current_wave_day}日)"
                suggested_pos = "备选跟踪"
            else:
                tier = "WATCH"
                tier_label = "③ 观察"
                sub_status = f"{consec}板观察"
        elif res.status == "EXPIRED_BUY":
            days_ago = sig.days_since_buy if sig else 99
            if days_ago <= 2 and matched_hot:
                tier = "OPTIONAL"
                tier_label = "② 可选"
                sub_status = f"B点后{days_ago}日·行业仍强({matched_hot})"
                sector_boost = True
                sector_boost_reason = f"B点后{days_ago}日内且「{matched_hot}」仍强势"
                suggested_pos = "轻仓低吸观察"
            else:
                tier = "WATCH"
                tier_label = "③ 观察"
                sub_status = f"历史B点({days_ago}天前)"
        elif res.status == "FILTERED":
            tier = "WATCH"
            tier_label = "③ 观察"
            sub_status = "风控过滤"
            suggested_pos = "回避"
        else:
            tier = "WATCH"
            tier_label = "③ 观察"
            sub_status = "观察中"

        return StrategyCandidate(
            symbol=res.symbol,
            name=res.name,
            hot_rank=hot_rank,
            sector=sector,
            industry=matched_hot or "",
            ths_popularity_tag=(ths_info or {}).get("popularity_tag") or "",
            ths_reason=(ths_info or {}).get("analyse_title") or "",
            latest_date=res.latest_date,
            latest_close=last_close,
            latest_pct_chg=res.latest_pct_chg,
            prev_close=round(prev_close, 2),
            strategy_id=self.strategy_id,
            strategy_name=self.strategy_name,
            tier=tier,  # type: ignore[arg-type]
            tier_label=tier_label,
            sub_status=sub_status,
            anchor_price=anchor_px,
            price_bands=bands,
            price_levels=bands.compute_prices(anchor_px),
            sell_template=sell_tpl,
            score=score,
            suggested_position=suggested_pos,
            consecutive_limit_ups=consec,
            buy_day_num=buy_day_num,
            sector_boost=sector_boost,
            sector_boost_reason=sector_boost_reason,
            risk_flags=risk_flags,
            highest_risk=highest_risk,  # type: ignore[arg-type]
            reasons=reasons,
        )
