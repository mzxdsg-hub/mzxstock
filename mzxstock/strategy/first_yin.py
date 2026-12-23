"""Core 龙头首阴 (Leading Stock First Bearish Day) pattern detector."""

from __future__ import annotations

from typing import Literal, Optional
import pandas as pd
from pydantic import BaseModel, Field

from mzxstock.config import StrategyParams
from mzxstock.strategy.indicators import enrich_kline_df


StatusType = Literal[
    "BUY_SIGNAL",       # 今日/有效期内 B点触发（龙头首阴实时买点）
    "STRONG_CANDIDATE", # 强备选（3连板及以上，等待第4-7日首阴B点）
    "CANDIDATE",        # 购买备选（2连板，等待第4-7日首阴B点）
    "EXPIRED_BUY",      # 历史B点（已过有效买点期，仅供复盘参考）
    "FILTERED",         # 被风控条件排除（如超3倍爆量、明牌一字板等）
    "WATCH",            # 仅出现起点或暂无连板
]


class PatternSignal(BaseModel):
    """Annotated key nodes for a detected 龙头首阴 setup."""

    origin_idx: int
    origin_date: str
    origin_vol_ratio: float
    origin_pct_chg: float

    launch_start_idx: Optional[int] = None
    launch_start_date: Optional[str] = None
    launch_end_idx: Optional[int] = None
    launch_end_date: Optional[str] = None
    consecutive_limit_ups: int = 0
    cycle_number: Optional[int] = None

    buy_idx: Optional[int] = None
    buy_date: Optional[str] = None
    buy_day_num: Optional[int] = None  # 相对启动首日的第几天 (4..7)
    days_since_buy: Optional[int] = None  # 距离最新交易日已过去几个交易日 (0=今日触发)
    buy_close: Optional[float] = None
    buy_pct_chg: Optional[float] = None
    buy_amplitude_pct: Optional[float] = None
    buy_low_pct: Optional[float] = None
    is_ditian_like: bool = False  # 水下深砸拉起/准地天特征

    score: float = 0.0
    risk_level: Literal["低", "中低", "中", "高"] = "中"
    suggested_position: Literal["1/2仓", "1/3仓", "观望", "已过买点"] = "观望"
    reasons: list[str] = Field(default_factory=list)


class StockAnalysisResult(BaseModel):
    """Full analysis result for a single stock."""

    symbol: str
    name: str
    sector: str = ""
    hot_rank: Optional[int] = None
    latest_date: str = ""
    latest_close: float = 0.0
    latest_pct_chg: float = 0.0
    status: StatusType = "WATCH"
    status_label: str = "观察"
    signal: Optional[PatternSignal] = None
    all_b_points: list[dict] = Field(default_factory=list)
    filter_reason: Optional[str] = None
    summary: str = ""


def _find_consecutive_runs(is_limit_up: pd.Series, start_idx: int, end_idx: int) -> list[tuple[int, int]]:
    """Return list of (run_start, run_end) inclusive for consecutive True segments."""
    runs: list[tuple[int, int]] = []
    cur_start: Optional[int] = None
    for i in range(start_idx, end_idx + 1):
        if bool(is_limit_up.iloc[i]):
            if cur_start is None:
                cur_start = i
        else:
            if cur_start is not None:
                runs.append((cur_start, i - 1))
                cur_start = None
    if cur_start is not None:
        runs.append((cur_start, end_idx))
    return runs


def _evaluate_single_wave(
    df: pd.DataFrame,
    window_start: int,
    window_end: int,
    params: StrategyParams,
    hot_rank: Optional[int] = None,
) -> tuple[StatusType, Optional[PatternSignal], Optional[str], int]:
    """Evaluate one wave starting at or after `window_start`, returning (status, signal, filter_reason, next_cursor)."""
    # Step 1: 向前寻找30个交易日内，第一次涨停且量比在 [min_origin_vol_ratio, max_origin_vol_ratio]
    origin_idx: Optional[int] = None
    first_limit_up_idx: Optional[int] = None
    first_limit_up_vr: float = 0.0

    for i in range(window_start, window_end + 1):
        if bool(df["is_limit_up"].iloc[i]):
            vr = float(df["vol_ratio"].iloc[i])
            if first_limit_up_idx is None:
                first_limit_up_idx = i
                first_limit_up_vr = vr
            if params.min_origin_vol_ratio <= vr <= params.max_origin_vol_ratio:
                origin_idx = i
                break
            elif vr > params.max_origin_vol_ratio:
                # 规则：第一次涨停放量超过3倍直接放弃
                return (
                    "FILTERED",
                    PatternSignal(
                        origin_idx=i,
                        origin_date=str(df["date"].iloc[i]),
                        origin_vol_ratio=round(vr, 2),
                        origin_pct_chg=round(float(df["pct_chg"].iloc[i]), 2),
                        reasons=[
                            f"首次涨停({df['date'].iloc[i]})量比 {vr:.2f}x > 上限 {params.max_origin_vol_ratio:.1f}x，疑似爆量派发放弃"
                        ],
                    ),
                    f"起点爆量淘汰({vr:.2f}x > {params.max_origin_vol_ratio:.1f}x)",
                    i + 1,
                )

    if origin_idx is None:
        if first_limit_up_idx is not None:
            return (
                "WATCH",
                None,
                f"窗口内首次涨停量比 {first_limit_up_vr:.2f}x 不足 {params.min_origin_vol_ratio:.1f}x",
                window_end + 1,
            )
        return ("WATCH", None, f"近{params.origin_lookback_days}个交易日内无涨停起点", window_end + 1)

    origin_vr = float(df["vol_ratio"].iloc[origin_idx])
    origin_date = str(df["date"].iloc[origin_idx])
    origin_pct = float(df["pct_chg"].iloc[origin_idx])

    # Step 2: 起点起2个周期内(0..10日)寻找连续>=2日涨停
    # - 若起点次日直接连板（如三星新材一气呵成3连板），起点自身即连板第1板/启动第1日；
    # - 若起点后断板休整再连板（如东方海洋试盘后二波连板），起点单板长度=1自动跳过，仍取后续连板。
    if origin_idx >= window_end:
        sig = PatternSignal(
            origin_idx=origin_idx,
            origin_date=origin_date,
            origin_vol_ratio=round(origin_vr, 2),
            origin_pct_chg=round(origin_pct, 2),
            reasons=[f"刚出现合规起点({origin_date}，量比{origin_vr:.2f}x)，等待周期内连板启动"],
        )
        return ("WATCH", sig, None, window_end + 1)

    search_start = origin_idx
    search_end = min(window_end, origin_idx + params.cycle_days * params.max_cycles)

    # Also allow the consecutive run that started inside the 2 cycles to extend past search_end
    runs = _find_consecutive_runs(df["is_limit_up"], search_start, window_end)
    valid_runs = [
        (r_start, r_end)
        for (r_start, r_end) in runs
        if (r_end - r_start + 1) >= params.min_consecutive_limit_ups
        and r_start <= search_end
    ]

    if not valid_runs:
        sig = PatternSignal(
            origin_idx=origin_idx,
            origin_date=origin_date,
            origin_vol_ratio=round(origin_vr, 2),
            origin_pct_chg=round(origin_pct, 2),
            reasons=[
                f"已确认起点({origin_date}，量比{origin_vr:.2f}x)，但{params.max_cycles}个周期内尚未出现{params.min_consecutive_limit_ups}连板"
            ],
        )
        # If the 2 cycles after origin_idx already elapsed without launching, allow scanning for a newer origin
        next_cur = (origin_idx + 1) if (origin_idx + params.cycle_days * params.max_cycles < window_end) else (window_end + 1)
        return ("WATCH", sig, None, next_cur)

    # Pick the strongest / primary consecutive limit-up run
    run_start, run_end = max(valid_runs, key=lambda r: (r[1] - r[0], -r[0]))
    consec_count = run_end - run_start + 1
    cycle_num = (max(0, run_start - origin_idx - 1) // params.cycle_days) + 1

    # Filter out pure one-word boards (明牌消息一字板，如新华传媒)
    if params.exclude_pure_one_word_boards:
        run_slice = df.iloc[run_start : run_end + 1]
        if bool(run_slice["is_one_word"].all()):
            sig = PatternSignal(
                origin_idx=origin_idx,
                origin_date=origin_date,
                origin_vol_ratio=round(origin_vr, 2),
                origin_pct_chg=round(origin_pct, 2),
                launch_start_idx=run_start,
                launch_start_date=str(df["date"].iloc[run_start]),
                launch_end_idx=run_end,
                launch_end_date=str(df["date"].iloc[run_end]),
                consecutive_limit_ups=consec_count,
                cycle_number=cycle_num,
                reasons=[
                    f"连续{consec_count}日全一字板，明牌消息缺乏换手，按规则过滤"
                ],
            )
            return ("FILTERED", sig, "明牌一字连板过滤", run_end + 1)

    # Define Launch Box start: if the day immediately before run_start is a positive setup bar
    # (and after origin_idx), include it as Day 1 of launch (matching 东方海洋 1,2,3,4,5 box).
    launch_start_idx = run_start
    if (
        run_start - 1 > origin_idx
        and float(df["pct_chg"].iloc[run_start - 1]) > 0.5
        and not bool(df["is_limit_up"].iloc[run_start - 1])
    ):
        launch_start_idx = run_start - 1

    launch_end_idx = run_end
    reasons = [
        f"起点确认：{origin_date} 首次涨停，量比 {origin_vr:.2f}x（合规区间 {params.min_origin_vol_ratio:.1f}-{params.max_origin_vol_ratio:.1f}x）",
        f"第{cycle_num}周期内走出 {consec_count} 连板（{df['date'].iloc[run_start]} ~ {df['date'].iloc[run_end]}）",
    ]

    # Step 3: 在启动第4日至第7日中寻找首个非涨停、日内振幅大、跌破0轴的B点
    buy_idx: Optional[int] = None
    buy_day_num: Optional[int] = None
    for idx in range(launch_end_idx + 1, window_end + 1):
        day_num = idx - launch_start_idx + 1
        if day_num < params.buy_window_start:
            continue
        if day_num > params.buy_window_end:
            break

        if bool(df["is_limit_up"].iloc[idx]):
            continue

        amp = float(df["amplitude_pct"].iloc[idx])
        pct = float(df["pct_chg"].iloc[idx])
        low_pct = float(df["intraday_low_pct"].iloc[idx])

        if amp < params.min_amplitude_pct:
            continue
        if params.require_below_zero_close and pct >= 0:
            continue
        if not params.require_below_zero_close and pct > params.max_buy_day_pct_chg:
            continue
        if params.require_intraday_below_zero and low_pct >= 0:
            continue

        buy_idx = idx
        buy_day_num = day_num
        break

    # Scoring & risk evaluation
    base_score = 50.0
    if consec_count >= params.strong_consecutive_limit_ups:
        base_score += 18.0
    else:
        base_score += 10.0

    if hot_rank is not None:
        if hot_rank <= 10:
            base_score += 12.0
        elif hot_rank <= 20:
            base_score += 8.0
        elif hot_rank <= params.hot_rank_top_n:
            base_score += 5.0

    if buy_idx is not None and buy_day_num is not None:
        amp = float(df["amplitude_pct"].iloc[buy_idx])
        pct = float(df["pct_chg"].iloc[buy_idx])
        low_pct = float(df["intraday_low_pct"].iloc[buy_idx])
        close_px = float(df["close"].iloc[buy_idx])
        is_ditian = (low_pct <= -5.0) and ((pct - low_pct) >= 4.0)

        # 买点出现时间越靠后风险越小
        span = max(1, params.buy_window_end - params.buy_window_start)
        lateness_ratio = (buy_day_num - params.buy_window_start) / span
        base_score += 10.0 + 10.0 * lateness_ratio
        if low_pct < 0:
            base_score += 3.0
        if amp >= params.min_amplitude_pct + 4.0:
            base_score += 4.0
        if is_ditian:
            base_score += 5.0

        score = round(min(99.0, base_score), 1)
        if buy_day_num >= params.buy_window_end - 1:
            risk_level = "低"
        elif buy_day_num >= params.buy_window_start + 1:
            risk_level = "中低"
        else:
            risk_level = "中"

        suggested_pos: Literal["1/2仓", "1/3仓", "观望"] = (
            "1/2仓" if (score >= 78.0 and buy_day_num >= params.buy_window_start + 1) else "1/3仓"
        )

        buy_date = str(df["date"].iloc[buy_idx])
        days_since_buy = window_end - buy_idx
        is_fresh = days_since_buy < params.buy_signal_valid_days

        reasons.append(
            f"B点触发（第{buy_day_num}日 {buy_date}）：首阴断板，涨跌幅 {pct:+.2f}%，日内振幅 {amp:.2f}%，最低下探 {low_pct:+.2f}%"
        )
        if is_ditian:
            reasons.append("盘中水下深踩后承接强（准地天/强分歧转一致特征）")

        if is_fresh:
            day_tag = "今日(最新交易日)实时触发" if days_since_buy == 0 else f"近 {days_since_buy + 1} 个交易日内有效触发"
            reasons.append(
                f"{day_tag}：买点位于第{buy_day_num}日（越靠后风险越小），综合评分 {score}，建议 {suggested_pos}"
            )
            final_status: StatusType = "BUY_SIGNAL"
            final_pos: Literal["1/2仓", "1/3仓", "观望", "已过买点"] = suggested_pos
        else:
            reasons.append(
                f"该B点触发于 {days_since_buy} 个交易日前（{buy_date}），已超过 {params.buy_signal_valid_days} 日有效买点期，仅供复盘参考"
            )
            final_status = "EXPIRED_BUY"
            final_pos = "已过买点"

        sig = PatternSignal(
            origin_idx=origin_idx,
            origin_date=origin_date,
            origin_vol_ratio=round(origin_vr, 2),
            origin_pct_chg=round(origin_pct, 2),
            launch_start_idx=launch_start_idx,
            launch_start_date=str(df["date"].iloc[launch_start_idx]),
            launch_end_idx=launch_end_idx,
            launch_end_date=str(df["date"].iloc[launch_end_idx]),
            consecutive_limit_ups=consec_count,
            cycle_number=cycle_num,
            buy_idx=buy_idx,
            buy_date=buy_date,
            buy_day_num=buy_day_num,
            days_since_buy=days_since_buy,
            buy_close=round(close_px, 2),
            buy_pct_chg=round(pct, 2),
            buy_amplitude_pct=round(amp, 2),
            buy_low_pct=round(low_pct, 2),
            is_ditian_like=is_ditian,
            score=score,
            risk_level=risk_level,
            suggested_position=final_pos,
            reasons=reasons,
        )
        if final_status == "EXPIRED_BUY":
            # Skip Wave 1's immediate second-wave rebound limit-ups right after B-point,
            # then require at least 3 non-limit-up cooldown bars before a genuine Wave 2 origin.
            rebound_end = buy_idx + 1
            while rebound_end <= window_end and bool(df["is_limit_up"].iloc[rebound_end]):
                rebound_end += 1
            next_cur = rebound_end + 3
        else:
            next_cur = window_end + 1
        return (final_status, sig, None, next_cur)

    # No B-point yet, still in candidate pool
    status: StatusType = (
        "STRONG_CANDIDATE"
        if consec_count >= params.strong_consecutive_limit_ups
        else "CANDIDATE"
    )
    current_day_num = window_end - launch_start_idx + 1
    reasons.append(
        f"当前处于启动第{current_day_num}日，尚未出现合规首阴B点，纳入{'强龙头' if status == 'STRONG_CANDIDATE' else '观察'}备选池"
    )
    sig = PatternSignal(
        origin_idx=origin_idx,
        origin_date=origin_date,
        origin_vol_ratio=round(origin_vr, 2),
        origin_pct_chg=round(origin_pct, 2),
        launch_start_idx=launch_start_idx,
        launch_start_date=str(df["date"].iloc[launch_start_idx]),
        launch_end_idx=launch_end_idx,
        launch_end_date=str(df["date"].iloc[launch_end_idx]),
        consecutive_limit_ups=consec_count,
        cycle_number=cycle_num,
        score=round(min(85.0, base_score), 1),
        risk_level="中",
        suggested_position="观望",
        reasons=reasons,
    )
    next_cur = (launch_start_idx + params.buy_window_end) if current_day_num > params.buy_window_end else (window_end + 1)
    return (status, sig, None, next_cur)


def _evaluate_window(
    df: pd.DataFrame,
    window_start: int,
    window_end: int,
    params: StrategyParams,
    hot_rank: Optional[int] = None,
) -> tuple[StatusType, Optional[PatternSignal], Optional[str]]:
    """
    Progressively evaluate waves inside [window_start, window_end] inclusive.
    If an earlier wave already expired (EXPIRED_BUY) or failed to launch within 2 cycles,
    continue scanning forward so a fresh Wave 2 B-point or active candidate is never missed.
    """
    priority: dict[StatusType, int] = {
        "BUY_SIGNAL": 5,
        "STRONG_CANDIDATE": 4,
        "CANDIDATE": 3,
        "EXPIRED_BUY": 2,
        "FILTERED": 1,
        "WATCH": 0,
    }

    cursor = window_start
    best: Optional[tuple[StatusType, Optional[PatternSignal], Optional[str]]] = None
    best_rank = -1
    max_iters = 12

    for _ in range(max_iters):
        if cursor > window_end:
            break
        status, sig, reason, next_cursor = _evaluate_single_wave(
            df, cursor, window_end, params, hot_rank=hot_rank
        )

        # Treat a candidate wave whose buy_window already passed without B-point as lower priority than active waves
        eff_rank = priority[status]
        if status in ("STRONG_CANDIDATE", "CANDIDATE") and sig and sig.launch_start_idx is not None:
            if (window_end - sig.launch_start_idx + 1) > params.buy_window_end:
                eff_rank = 1

        # Prefer higher priority; on ties prefer the newer (later) wave!
        if best is None or eff_rank >= best_rank:
            best = (status, sig, reason)
            best_rank = eff_rank

        if status == "BUY_SIGNAL":
            break
        # Recent FILTERED (e.g. current wave >3x volume or pure one-word boards) stops here
        if status == "FILTERED" and sig and (window_end - sig.origin_idx) <= (params.cycle_days * params.max_cycles + params.buy_window_end):
            break
        if next_cursor <= cursor or next_cursor > window_end:
            break
        cursor = next_cursor

    return best if best is not None else ("WATCH", None, f"近{params.origin_lookback_days}个交易日内无涨停起点")


STATUS_LABELS: dict[StatusType, str] = {
    "BUY_SIGNAL": "今日B点",
    "STRONG_CANDIDATE": "强龙备选(3板+)",
    "CANDIDATE": "连板备选(2板)",
    "EXPIRED_BUY": "历史B点(已过)",
    "FILTERED": "风控过滤",
    "WATCH": "观察中",
}


def analyze_stock(
    df: pd.DataFrame,
    symbol: str,
    name: str,
    params: StrategyParams,
    sector: str = "",
    hot_rank: Optional[int] = None,
) -> tuple[StockAnalysisResult, pd.DataFrame]:
    """Analyze a stock's daily K-line and return structured result + enriched DataFrame."""
    enriched = enrich_kline_df(df, symbol=symbol, name=name, vol_ma_window=params.vol_ma_window)
    if enriched.empty:
        return (
            StockAnalysisResult(
                symbol=symbol,
                name=name,
                sector=sector,
                hot_rank=hot_rank,
                status="WATCH",
                status_label="数据不足",
                summary="暂无K线数据",
            ),
            enriched,
        )

    n = len(enriched)
    window_end = n - 1
    window_start = max(0, n - params.origin_lookback_days)

    status, signal, filter_reason = _evaluate_window(
        enriched,
        window_start=window_start,
        window_end=window_end,
        params=params,
        hot_rank=hot_rank,
    )

    latest = enriched.iloc[-1]
    summary = (
        signal.reasons[-1]
        if signal and signal.reasons
        else (filter_reason or "暂未形成龙头首阴结构")
    )

    status_label = STATUS_LABELS[status]
    if status == "BUY_SIGNAL" and signal and signal.days_since_buy and signal.days_since_buy > 0:
        status_label = f"近{signal.days_since_buy + 1}日B点"
    elif status == "EXPIRED_BUY" and signal and signal.days_since_buy is not None:
        status_label = f"历史B点({signal.days_since_buy}天前)"

    all_b_points = collect_b_points_from_enriched(
        enriched,
        params=params,
        symbol=symbol,
        name=name,
        sector=sector,
        hot_rank=hot_rank,
        primary_signal=signal,
    )

    result = StockAnalysisResult(
        symbol=symbol,
        name=name,
        sector=sector,
        hot_rank=hot_rank,
        latest_date=str(latest["date"]),
        latest_close=round(float(latest["close"]), 2),
        latest_pct_chg=round(float(latest["pct_chg"]), 2),
        status=status,
        status_label=status_label,
        signal=signal,
        all_b_points=all_b_points,
        filter_reason=filter_reason,
        summary=summary,
    )
    return result, enriched


def _format_b_point_record(
    enriched: pd.DataFrame,
    sig: PatternSignal,
    *,
    symbol: str,
    name: str,
    sector: str = "",
) -> dict:
    """Serialize a PatternSignal B-point together with post-buy T+1/T+3/T+5 realized outcomes."""
    n = len(enriched)
    b_idx = int(sig.buy_idx) if sig.buy_idx is not None else -1
    buy_close = float(sig.buy_close or 0.0)
    ret_t1: Optional[float] = None
    ret_t3: Optional[float] = None
    ret_t5: Optional[float] = None
    max_gain_t5: Optional[float] = None

    if 0 <= b_idx < n and buy_close > 0:
        if b_idx + 1 < n:
            ret_t1 = round((float(enriched["close"].iloc[b_idx + 1]) - buy_close) / buy_close * 100.0, 2)
        if b_idx + 3 < n:
            ret_t3 = round((float(enriched["close"].iloc[b_idx + 3]) - buy_close) / buy_close * 100.0, 2)
        if b_idx + 5 < n:
            ret_t5 = round((float(enriched["close"].iloc[b_idx + 5]) - buy_close) / buy_close * 100.0, 2)
        hi_end = min(n, b_idx + 6)
        if b_idx + 1 < hi_end:
            max_hi = float(enriched["high"].iloc[b_idx + 1 : hi_end].max())
            max_gain_t5 = round((max_hi - buy_close) / buy_close * 100.0, 2)

    days_since = (n - 1 - b_idx) if 0 <= b_idx < n else sig.days_since_buy
    return {
        "symbol": symbol,
        "name": name,
        "sector": sector,
        "origin_idx": sig.origin_idx,
        "origin_date": str(sig.origin_date)[:10],
        "origin_vol_ratio": sig.origin_vol_ratio,
        "launch_start_idx": sig.launch_start_idx,
        "launch_start_date": str(sig.launch_start_date or "")[:10],
        "launch_end_idx": sig.launch_end_idx,
        "launch_end_date": str(sig.launch_end_date or "")[:10],
        "consecutive_limit_ups": sig.consecutive_limit_ups,
        "buy_idx": b_idx if b_idx >= 0 else None,
        "buy_date": str(sig.buy_date or "")[:10],
        "buy_day_num": sig.buy_day_num or 0,
        "days_since_buy": days_since,
        "buy_close": round(buy_close, 2),
        "buy_pct_chg": round(float(sig.buy_pct_chg or 0.0), 2),
        "buy_amplitude_pct": round(float(sig.buy_amplitude_pct or 0.0), 2),
        "buy_low_pct": round(float(sig.buy_low_pct or 0.0), 2),
        "is_ditian_like": bool(sig.is_ditian_like),
        "score": sig.score,
        "risk_level": sig.risk_level,
        "ret_t1": ret_t1,
        "ret_t3": ret_t3,
        "ret_t5": ret_t5,
        "max_gain_t5": max_gain_t5,
        "reasons": list(sig.reasons or []),
    }


def collect_b_points_from_enriched(
    enriched: pd.DataFrame,
    params: StrategyParams,
    *,
    symbol: str = "",
    name: str = "",
    sector: str = "",
    hot_rank: Optional[int] = None,
    primary_signal: Optional[PatternSignal] = None,
) -> list[dict]:
    """Walk all waves across `enriched` K-line in O(N) to preserve every historical & active B-point."""
    n = len(enriched)
    if n < 6:
        return []

    by_date: dict[str, dict] = {}
    cursor = 0
    end_idx = n - 1
    for _ in range(32):
        if cursor > end_idx:
            break
        st, sig, _, nxt = _evaluate_single_wave(
            enriched, cursor, end_idx, params, hot_rank=hot_rank
        )
        if st in ("BUY_SIGNAL", "EXPIRED_BUY") and sig is not None and sig.buy_idx is not None and sig.buy_date:
            rec = _format_b_point_record(
                enriched, sig, symbol=symbol, name=name, sector=sector
            )
            by_date[rec["buy_date"]] = rec
        cursor = (cursor + 1) if nxt <= cursor else nxt

    if primary_signal is not None and primary_signal.buy_idx is not None and primary_signal.buy_date:
        rec = _format_b_point_record(
            enriched, primary_signal, symbol=symbol, name=name, sector=sector
        )
        by_date[rec["buy_date"]] = rec

    return sorted(by_date.values(), key=lambda x: x["buy_date"])


def scan_historical_signals(
    df: pd.DataFrame,
    symbol: str,
    name: str,
    params: StrategyParams,
    hot_rank: Optional[int] = None,
) -> tuple[list[PatternSignal], pd.DataFrame]:
    """Slide across a stock's full history to find all non-overlapping B-point signals."""
    enriched = enrich_kline_df(df, symbol=symbol, name=name, vol_ma_window=params.vol_ma_window)
    signals: list[PatternSignal] = []
    seen_buy_indices: set[int] = set()
    n = len(enriched)
    if n < 12:
        return signals, enriched

    for end_idx in range(10, n):
        start_idx = max(0, end_idx - params.origin_lookback_days + 1)
        status, sig, _ = _evaluate_window(
            enriched,
            window_start=start_idx,
            window_end=end_idx,
            params=params,
            hot_rank=hot_rank,
        )
        if status == "BUY_SIGNAL" and sig is not None and sig.buy_idx is not None:
            if sig.buy_idx not in seen_buy_indices:
                seen_buy_indices.add(sig.buy_idx)
                signals.append(sig)

    return signals, enriched
