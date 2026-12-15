"""A-share 3-tier abnormal fluctuation (异动) engine & recent multi-board (最近多板) detector.

Aligned with Shanghai Stock Exchange Trading Rules (2026 Revision, Articles 5.4.2, 5.4.3, 6.10, 6.11)
and corresponding SZSE Main Board / ChiNext rules.
"""

from __future__ import annotations

from typing import Literal, Optional
import numpy as np
import pandas as pd
from pydantic import BaseModel, Field

from mzxstock.strategy.indicators import enrich_kline_df, get_limit_up_threshold


AnomalyLevel = Literal[
    "SEVERE",       # 严重异动（已触发）
    "NEAR_SEVERE",  # 即将严重异动
    "REGULATORY",   # 3日监管异动（已触发）
    "NEAR_REG",     # 即将触发监管异动
    "LHB",          # 当日龙虎榜异动（已触发）
    "NEAR_LHB",     # 接近龙虎榜异动
    "NONE",         # 正常
]


class TierStatus(BaseModel):
    triggered: bool = False
    near: bool = False
    gap_pct: Optional[float] = None  # 距触发还差多少百分点（0 表示已触发）
    metric_text: str = ""
    reasons: list[str] = Field(default_factory=list)


class AnomalyReport(BaseModel):
    symbol: str
    name: str
    board_type: str = "主板"
    benchmark_code: str = "sh000001"
    highest_level: AnomalyLevel = "NONE"
    highest_label: str = "正常"

    # Key multi-day returns & metrics
    pct_1d: float = 0.0
    pct_3d: float = 0.0
    pct_5d: float = 0.0
    pct_10d: float = 0.0
    pct_20d: float = 0.0
    amplitude_hl_l: float = 0.0  # (H - L) / L * 100 per SSE/SZSE rule
    turnover_rate: float = 0.0
    is_consecutive_lu: bool = False
    consecutive_lu_days: int = 0

    # Deviation values
    dev_1d: float = 0.0
    dev_3d: float = 0.0
    dev_10d: float = 0.0
    dev_30d: float = 0.0
    same_dir_reg_10d_count: int = 0
    turnover_ratio_3v5: float = 0.0

    # 3 tiers
    lhb: TierStatus = Field(default_factory=TierStatus)
    regulatory: TierStatus = Field(default_factory=TierStatus)
    severe: TierStatus = Field(default_factory=TierStatus)

    # Distance to the most urgent next threshold
    nearest_gap_pct: Optional[float] = None
    nearest_gap_desc: str = "--"


def get_board_and_benchmark(symbol: str, name: str = "") -> tuple[str, str]:
    """Return (board_label, benchmark_index_tx_code) for a given A-share code."""
    code = str(symbol).strip()
    is_st = "ST" in (name or "").upper()
    if code.startswith(("688", "689")):
        return ("科创板", "sh000688")
    if code.startswith(("300", "301")):
        return ("创业板", "sz399006")
    if code.startswith(("8", "4", "92")):
        return ("北交所", "sh000001")
    if code.startswith("6"):
        return ("沪ST" if is_st else "沪主板", "sh000001")
    return ("深ST" if is_st else "深主板", "sz399001")


def _align_benchmark(stock_df: pd.DataFrame, bench_df: Optional[pd.DataFrame]) -> pd.Series:
    """Align benchmark index closes by date onto stock_df; fallback to flat 100.0 if missing."""
    if bench_df is None or bench_df.empty or "date" not in bench_df.columns:
        return pd.Series(np.full(len(stock_df), 100.0), index=stock_df.index)
    bmap = dict(zip(bench_df["date"].astype(str), pd.to_numeric(bench_df["close"], errors="coerce")))
    aligned = stock_df["date"].astype(str).map(bmap).ffill().bfill()
    if aligned.isna().all():
        return pd.Series(np.full(len(stock_df), 100.0), index=stock_df.index)
    return aligned.astype(float)


def _cum_return(series: pd.Series, end_idx: int, days: int) -> float:
    """Percentage return over `days` trading bars ending at `end_idx` inclusive."""
    base_idx = end_idx - days
    if base_idx < 0 or end_idx >= len(series):
        return 0.0
    base = float(series.iloc[base_idx])
    cur = float(series.iloc[end_idx])
    if base <= 0:
        return 0.0
    return (cur / base - 1.0) * 100.0


def evaluate_stock_anomaly(
    df: pd.DataFrame,
    bench_df: Optional[pd.DataFrame],
    symbol: str,
    name: str = "",
) -> AnomalyReport:
    """Evaluate 3-tier A-share abnormal fluctuation rules (龙虎榜 / 监管异动 / 严重异动)."""
    board_label, bench_code = get_board_and_benchmark(symbol, name)
    if df is None or df.empty or len(df) < 2:
        return AnomalyReport(symbol=symbol, name=name, board_type=board_label, benchmark_code=bench_code)

    enr = enrich_kline_df(df, symbol=symbol, name=name)
    bench_close = _align_benchmark(enr, bench_df)
    n = len(enr)
    last = n - 1

    closes = enr["close"].astype(float)
    pct_1d = float(enr["pct_chg"].iloc[last])
    pct_3d = _cum_return(closes, last, 3)
    pct_5d = _cum_return(closes, last, 5)
    pct_10d = _cum_return(closes, last, 10)
    pct_20d = _cum_return(closes, last, 20)
    pct_30d = _cum_return(closes, last, 30)

    bench_1d = _cum_return(bench_close, last, 1)
    bench_3d = _cum_return(bench_close, last, 3)
    bench_10d = _cum_return(bench_close, last, 10)
    bench_30d = _cum_return(bench_close, last, 30)

    dev_1d = round(pct_1d - bench_1d, 2)
    dev_3d = round(pct_3d - bench_3d, 2)
    dev_10d = round(pct_10d - bench_10d, 2)
    dev_30d = round(pct_30d - bench_30d, 2)

    high_px = float(enr["high"].iloc[last])
    low_px = float(enr["low"].iloc[last])
    amp_hl_l = round(((high_px - low_px) / low_px * 100.0) if low_px > 0 else 0.0, 2)

    has_tr = "turnover_rate" in enr.columns
    tr_series = pd.to_numeric(enr["turnover_rate"], errors="coerce").fillna(0.0) if has_tr else pd.Series(0.0, index=enr.index)
    tr_today = round(float(tr_series.iloc[last]), 2)

    # Consecutive limit-ups ending today
    consec_lu = 0
    for i in range(last, -1, -1):
        if bool(enr["is_limit_up"].iloc[i]):
            consec_lu += 1
        else:
            break

    is_st = "ST" in (name or "").upper()
    is_20cm = board_label in ("科创板", "创业板")
    is_bj = board_label == "北交所"

    # ---------------- Tier 1: 当日龙虎榜异动 ----------------
    lhb_dev_thresh = 15.0 if (is_20cm or is_bj) else 7.0
    lhb_amp_thresh = 30.0 if (is_20cm or is_bj) else 15.0
    lhb_tr_thresh = 30.0 if is_20cm else 20.0

    lhb_reasons: list[str] = []
    if abs(dev_1d) >= lhb_dev_thresh:
        lhb_reasons.append(f"日偏离值 {dev_1d:+.2f}% 达 ±{lhb_dev_thresh:.0f}% 龙虎榜标准")
    if amp_hl_l >= lhb_amp_thresh:
        lhb_reasons.append(f"日振幅(H-L)/L {amp_hl_l:.2f}% ≥ {lhb_amp_thresh:.0f}%")
    if tr_today >= lhb_tr_thresh:
        lhb_reasons.append(f"日换手率 {tr_today:.2f}% ≥ {lhb_tr_thresh:.0f}%")

    lhb_dev_gap = max(0.0, round(lhb_dev_thresh - abs(dev_1d), 2))
    lhb_amp_gap = max(0.0, round(lhb_amp_thresh - amp_hl_l, 2))
    lhb_gap = 0.0 if lhb_reasons else min(lhb_dev_gap, lhb_amp_gap)
    lhb_near = (not lhb_reasons) and (lhb_dev_gap <= 2.0 or lhb_amp_gap <= 2.5)
    lhb_tier = TierStatus(
        triggered=bool(lhb_reasons),
        near=lhb_near,
        gap_pct=lhb_gap,
        metric_text=f"偏离{dev_1d:+.1f}% / 振幅{amp_hl_l:.1f}% / 换手{tr_today:.1f}%",
        reasons=lhb_reasons or ([f"距龙虎榜偏离差 {lhb_dev_gap:.1f}%"] if lhb_near else []),
    )

    # ---------------- Tier 2: 3日异常波动（监管异动） ----------------
    reg_dev_thresh = 12.0 if is_st else (30.0 if (is_20cm or is_bj) else 20.0)
    reg_reasons: list[str] = []

    # Official SSE 5.4.2 reset rule: scan chronologically over last 15 bars to track resets
    # Count same-direction 3-day regulatory triggers within last 10 trading days
    reg_triggers_10d: list[tuple[int, int]] = []  # (bar_idx, direction +1/-1)
    last_reset_idx = -1
    scan_start = max(3, n - 15)
    for i in range(scan_start, n):
        # Need at least 1, 2, or 3 bars since last_reset_idx (up to 3-day window)
        win = min(3, i - last_reset_idx)
        if win <= 0:
            continue
        best_dev = 0.0
        for w in range(1, win + 1):
            d_val = _cum_return(closes, i, w) - _cum_return(bench_close, i, w)
            if abs(d_val) > abs(best_dev):
                best_dev = d_val
        if abs(best_dev) >= reg_dev_thresh:
            direction = 1 if best_dev > 0 else -1
            if i >= n - 10:
                reg_triggers_10d.append((i, direction))
            last_reset_idx = i

    # Current active 3-day deviation (since last reset, or standard 3-day if today triggered)
    active_triggered_today = bool(reg_triggers_10d and reg_triggers_10d[-1][0] == last)
    if active_triggered_today:
        reg_reasons.append(f"3日累计偏离 {dev_3d:+.2f}% 触发 ±{reg_dev_thresh:.0f}% 监管异动")

    # Turnover trigger: 3d avg turnover / prev 5d avg turnover >= 30 and 3d sum >= 20%
    tr_ratio_3v5 = 0.0
    if has_tr and n >= 8:
        avg_3d = float(tr_series.iloc[last - 2 : last + 1].mean())
        sum_3d = float(tr_series.iloc[last - 2 : last + 1].sum())
        avg_prev_5d = float(tr_series.iloc[last - 7 : last - 2].mean())
        if avg_prev_5d > 0.01:
            tr_ratio_3v5 = round(avg_3d / avg_prev_5d, 2)
        if tr_ratio_3v5 >= 30.0 and sum_3d >= 20.0:
            reg_reasons.append(f"3日日均换手为前5日 {tr_ratio_3v5:.1f}倍(≥30倍)且累计换手{sum_3d:.1f}%")

    # Compute exact gap for tomorrow / current 2-day cumulative deviation toward 3-day threshold
    dev_2d = round(_cum_return(closes, last, 2) - _cum_return(bench_close, last, 2), 2) if n >= 3 else dev_1d
    ref_dev_for_gap = dev_3d if active_triggered_today else max([dev_1d, dev_2d, dev_3d], key=abs)
    reg_gap = 0.0 if reg_reasons else max(0.0, round(reg_dev_thresh - abs(ref_dev_for_gap), 2))
    reg_near = (not reg_reasons) and (reg_gap <= (8.0 if is_20cm else 6.0))
    if reg_near:
        reg_reasons_out = [f"近2-3日累计偏离 {ref_dev_for_gap:+.2f}%，距 ±{reg_dev_thresh:.0f}% 监管异动仅差 {reg_gap:.2f}%"]
    else:
        reg_reasons_out = reg_reasons

    reg_tier = TierStatus(
        triggered=bool(reg_reasons),
        near=reg_near,
        gap_pct=reg_gap,
        metric_text=f"3日偏离{dev_3d:+.1f}% (线±{reg_dev_thresh:.0f}%)",
        reasons=reg_reasons_out,
    )

    # ---------------- Tier 3: 严重异动（高阶监控 / 可触发停牌） ----------------
    sev_count_thresh = 3 if is_20cm else 4
    pos_cnt = sum(1 for _, d in reg_triggers_10d if d > 0)
    neg_cnt = sum(1 for _, d in reg_triggers_10d if d < 0)
    same_dir_cnt = max(pos_cnt, neg_cnt)

    sev_reasons: list[str] = []
    if same_dir_cnt >= sev_count_thresh:
        sev_reasons.append(f"10日内已 {same_dir_cnt} 次同向监管异动（达 {sev_count_thresh} 次严重异动线）")
    if dev_10d >= 100.0 or dev_10d <= -50.0:
        sev_reasons.append(f"10日累计偏离 {dev_10d:+.2f}% 触发严重异动(+100%/-50%)")
    if dev_30d >= 200.0 or dev_30d <= -70.0:
        sev_reasons.append(f"30日累计偏离 {dev_30d:+.2f}% 触发严重异动(+200%/-70%)")

    gap_10d = max(0.0, round(100.0 - dev_10d, 2)) if dev_10d >= 0 else max(0.0, round(50.0 - abs(dev_10d), 2))
    gap_30d = max(0.0, round(200.0 - dev_30d, 2)) if dev_30d >= 0 else max(0.0, round(70.0 - abs(dev_30d), 2))
    sev_gap = 0.0 if sev_reasons else min(gap_10d, gap_30d)
    sev_near = (not sev_reasons) and (
        same_dir_cnt >= sev_count_thresh - 1 or gap_10d <= 25.0 or gap_30d <= 35.0
    )
    sev_out = list(sev_reasons)
    if sev_near:
        if same_dir_cnt >= sev_count_thresh - 1:
            sev_out.append(f"10日内已 {same_dir_cnt}/{sev_count_thresh} 次同向异动，再触发1次即达严重异动")
        if gap_10d <= 25.0:
            sev_out.append(f"10日偏离 {dev_10d:+.1f}%，距 +100% 严重异动差 {gap_10d:.1f}%")
        elif gap_30d <= 35.0:
            sev_out.append(f"30日偏离 {dev_30d:+.1f}%，距 +200% 严重异动差 {gap_30d:.1f}%")

    sev_tier = TierStatus(
        triggered=bool(sev_reasons),
        near=sev_near,
        gap_pct=sev_gap,
        metric_text=f"10日偏离{dev_10d:+.1f}% / 30日{dev_30d:+.1f}% / 同向{same_dir_cnt}次",
        reasons=sev_out,
    )

    # Determine highest level & nearest urgent gap
    if sev_tier.triggered:
        highest: AnomalyLevel = "SEVERE"
        h_label = "严重异动(停牌风险)"
        nearest_gap = 0.0
        nearest_desc = "已触发严重异动"
    elif sev_tier.near:
        highest = "NEAR_SEVERE"
        h_label = "即将严重异动"
        nearest_gap = sev_gap
        nearest_desc = f"距严重异动差 {sev_gap:.1f}%"
    elif reg_tier.triggered:
        highest = "REGULATORY"
        h_label = "监管异动(公告)"
        nearest_gap = 0.0
        nearest_desc = f"已触监管异动(距严重差{sev_gap:.0f}%)"
    elif reg_tier.near:
        highest = "NEAR_REG"
        h_label = "即将监管异动"
        nearest_gap = reg_gap
        nearest_desc = f"距3日监管异动差 {reg_gap:.1f}%"
    elif lhb_tier.triggered:
        highest = "LHB"
        h_label = "龙虎榜异动"
        nearest_gap = reg_gap
        nearest_desc = f"已触龙虎榜(距3日差{reg_gap:.1f}%)"
    elif lhb_tier.near:
        highest = "NEAR_LHB"
        h_label = "接近龙虎榜"
        nearest_gap = lhb_gap
        nearest_desc = f"距龙虎榜差 {lhb_gap:.1f}%"
    else:
        highest = "NONE"
        h_label = "正常"
        nearest_gap = reg_gap
        nearest_desc = f"距3日异动差 {reg_gap:.1f}%"

    return AnomalyReport(
        symbol=symbol,
        name=name,
        board_type=board_label,
        benchmark_code=bench_code,
        highest_level=highest,
        highest_label=h_label,
        pct_1d=round(pct_1d, 2),
        pct_3d=round(pct_3d, 2),
        pct_5d=round(pct_5d, 2),
        pct_10d=round(pct_10d, 2),
        pct_20d=round(pct_20d, 2),
        amplitude_hl_l=amp_hl_l,
        turnover_rate=tr_today,
        is_consecutive_lu=consec_lu >= 2,
        consecutive_lu_days=consec_lu,
        dev_1d=dev_1d,
        dev_3d=dev_3d,
        dev_10d=dev_10d,
        dev_30d=dev_30d,
        same_dir_reg_10d_count=same_dir_cnt,
        turnover_ratio_3v5=tr_ratio_3v5,
        lhb=lhb_tier,
        regulatory=reg_tier,
        severe=sev_tier,
        nearest_gap_pct=nearest_gap,
        nearest_gap_desc=nearest_desc,
    )


def detect_recent_multi_board(
    df: pd.DataFrame,
    symbol: str,
    name: str = "",
    window_days: int = 5,
    min_boards: int = 3,
    mode: Literal["limit_up", "touched", "pct_996"] = "limit_up",
    match_op: Literal["gte", "eq"] = "gte",
) -> Optional[dict]:
    """Check if a stock had >= (or ==) `min_boards` limit-up / touched / >9.96% bars in last `window_days`."""
    if df is None or df.empty or len(df) < window_days:
        return None
    enr = enrich_kline_df(df, symbol=symbol, name=name)
    tail = enr.tail(window_days)
    if mode == "pct_996":
        hits = (tail["pct_chg"] >= 9.96).sum()
    elif mode == "touched":
        hits = tail["touched_limit_up"].sum()
    else:
        hits = tail["is_limit_up"].sum()
    hits_int = int(hits)
    if match_op == "eq":
        if hits_int != min_boards:
            return None
    else:
        if hits_int < min_boards:
            return None

    closes = enr["close"].astype(float)
    last = len(enr) - 1
    consec = 0
    for i in range(last, -1, -1):
        if bool(enr["is_limit_up"].iloc[i]):
            consec += 1
        else:
            break

    spark = [round(float(x), 2) for x in closes.tail(15).tolist()]
    return {
        "boards_in_window": hits_int,
        "window_days": window_days,
        "is_consecutive": consec >= 2,
        "consecutive_days": consec,
        "pct_3d": round(_cum_return(closes, last, 3), 2),
        "pct_5d": round(_cum_return(closes, last, 5), 2),
        "pct_10d": round(_cum_return(closes, last, 10), 2),
        "pct_20d": round(_cum_return(closes, last, 20), 2),
        "sparkline": spark,
        "limit_threshold": get_limit_up_threshold(symbol, name),
    }
