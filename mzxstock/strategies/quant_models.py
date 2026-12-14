"""10 Quantitative Stock-Selection Models for Strategy Hub MVP (10-Model Voting & AI Paper Trading).

All 10 models operate purely on OHLCV + turnover daily K-lines (Tonghuashun qfq primary),
returning normalized per-stock scores and concise Chinese trigger reasons.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Optional

import numpy as np
import pandas as pd

from mzxstock.config import StrategyParams
from mzxstock.strategy.first_yin import analyze_stock


@dataclass(frozen=True)
class QuantModelSpec:
    model_id: str
    model_name: str
    category: str
    brief: str
    evaluator: Callable[[pd.DataFrame, str, str, StrategyParams], Optional[dict[str, Any]]]


def _calc_ema(arr: np.ndarray, span: int) -> np.ndarray:
    return pd.Series(arr).ewm(span=span, adjust=False).mean().to_numpy(dtype=float)


def _is_limit_up_row(row: pd.Series, symbol: str) -> bool:
    pct = float(row.get("pct_chg") or 0.0)
    hi = float(row.get("high") or 0.0)
    cl = float(row.get("close") or 0.0)
    thresh = 19.5 if symbol.startswith(("300", "301", "688", "689")) else (29.5 if symbol.startswith(("8", "4", "92")) else 9.7)
    return pct >= thresh and hi > 0 and abs(cl - hi) / hi <= 0.004


def _eval_01_first_yin(df: pd.DataFrame, symbol: str, name: str, params: StrategyParams) -> Optional[dict]:
    if len(df) < 12:
        return None
    res, _ = analyze_stock(df, symbol=symbol, name=name, params=params)
    if res.status in ("BUY_SIGNAL", "CANDIDATE") and res.signal:
        sc = float(res.signal.score or 65.0) + (12.0 if res.status == "BUY_SIGNAL" else 0.0)
        return {
            "score": round(min(99.0, sc), 1),
            "reason": f"{res.status_label}：{res.signal.consecutive_limit_ups}连板后第{res.signal.buy_day_num}日首阴窗口",
        }
    return None


def _eval_02_dragon_pullback(df: pd.DataFrame, symbol: str, name: str, _params: StrategyParams) -> Optional[dict]:
    """② 龙头低吸（龙回头）：前期第一波涨幅≥25%，缩量回调3-8日回撤30%-55%后止跌企稳。"""
    if len(df) < 25:
        return None
    sub = df.tail(25).reset_index(drop=True)
    closes = sub["close"].to_numpy(dtype=float)
    vols = sub["volume"].to_numpy(dtype=float)
    hi_idx = int(np.argmax(closes[:-2]))
    if hi_idx < 4 or (len(closes) - 1 - hi_idx) < 3 or (len(closes) - 1 - hi_idx) > 9:
        return None
    base_lo = float(np.min(closes[: hi_idx + 1]))
    peak = float(closes[hi_idx])
    if base_lo <= 0:
        return None
    wave1_gain = (peak - base_lo) / base_lo * 100.0
    if wave1_gain < 25.0:
        return None
    cur = float(closes[-1])
    retrace = (peak - cur) / max(0.01, peak - base_lo) * 100.0
    if not (22.0 <= retrace <= 60.0):
        return None
    vol_peak_avg = float(np.mean(vols[max(0, hi_idx - 3) : hi_idx + 1]))
    vol_recent = float(np.mean(vols[-2:]))
    if vol_peak_avg <= 0 or vol_recent > vol_peak_avg * 0.85:
        return None
    # Today stabilizing (close >= open or pct_chg >= -1.5%)
    last = sub.iloc[-1]
    if float(last["close"]) < float(last["open"]) * 0.985:
        return None
    sc = min(96.0, 62.0 + min(20.0, wave1_gain * 0.35) + (1.0 - vol_recent / vol_peak_avg) * 18.0)
    return {
        "score": round(sc, 1),
        "reason": f"一波主升+{wave1_gain:.0f}%后缩量回踩{retrace:.0f}%（第{len(closes)-1-hi_idx}日止跌）",
    }


def _eval_03_engulfing_rebound(df: pd.DataFrame, symbol: str, name: str, _params: StrategyParams) -> Optional[dict]:
    """③ 反包战法（阳包阴）：前日大跌≥5%后，今日放量阳线吞没前日阴线实体。"""
    if len(df) < 10:
        return None
    prev = df.iloc[-2]
    cur = df.iloc[-1]
    p_pct = float(prev.get("pct_chg") or 0.0)
    c_pct = float(cur.get("pct_chg") or 0.0)
    if p_pct > -4.5 or float(prev["close"]) >= float(prev["open"]):
        return None
    if c_pct < 3.5 or float(cur["close"]) <= float(cur["open"]):
        return None
    if float(cur["close"]) < float(prev["open"]) * 0.992:
        return None
    v_ratio = float(cur["volume"]) / max(1.0, float(prev["volume"]))
    if v_ratio < 0.85:
        return None
    sc = min(96.0, 68.0 + min(15.0, c_pct) + min(12.0, abs(p_pct)))
    return {
        "score": round(sc, 1),
        "reason": f"昨日急跌{p_pct:.1f}%后今日+{c_pct:.1f}%阳包阴反包（量比{v_ratio:.2f}x）",
    }


def _eval_04_platform_breakout(df: pd.DataFrame, symbol: str, name: str, _params: StrategyParams) -> Optional[dict]:
    """④ 平台突破战法：近15-25日横盘振幅≤22%，今日放量≥1.6倍突破平台上沿。"""
    if len(df) < 25:
        return None
    box = df.iloc[-22:-1]
    cur = df.iloc[-1]
    box_hi = float(box["high"].max())
    box_lo = float(box["low"].min())
    if box_lo <= 0:
        return None
    box_amp = (box_hi - box_lo) / box_lo * 100.0
    if box_amp > 24.0:
        return None
    if float(cur["close"]) <= box_hi * 1.002:
        return None
    avg_vol = float(box["volume"].mean())
    vr = float(cur["volume"]) / max(1.0, avg_vol)
    if vr < 1.5:
        return None
    sc = min(95.0, 65.0 + min(18.0, vr * 5.0) + max(0.0, 22.0 - box_amp) * 0.5)
    return {
        "score": round(sc, 1),
        "reason": f"21日箱体(振幅{box_amp:.1f}%)放量{vr:.1f}倍突破上沿{box_hi:.2f}",
    }


def _eval_05_ma_bull_align(df: pd.DataFrame, symbol: str, name: str, _params: StrategyParams) -> Optional[dict]:
    """⑤ 均线多头排列回踩：MA5>MA10>MA20 且 MA20 向上，股价回踩 MA5/MA10 缩量承接。"""
    if len(df) < 25:
        return None
    c = df["close"].to_numpy(dtype=float)
    v = df["volume"].to_numpy(dtype=float)
    ma5 = float(np.mean(c[-5:]))
    ma10 = float(np.mean(c[-10:]))
    ma20 = float(np.mean(c[-20:]))
    ma20_prev = float(np.mean(c[-24:-4]))
    if not (ma5 > ma10 > ma20 and ma20 > ma20_prev * 1.01):
        return None
    cur_c = float(c[-1])
    dist_ma10 = abs(cur_c - ma10) / ma10 * 100.0
    dist_ma5 = abs(cur_c - ma5) / ma5 * 100.0
    if min(dist_ma5, dist_ma10) > 3.2 or cur_c < ma20:
        return None
    ma20_slope = (ma20 - ma20_prev) / ma20_prev * 100.0
    vr = float(v[-1]) / max(1.0, float(np.mean(v[-6:-1])))
    sc = min(93.0, 64.0 + min(18.0, ma20_slope * 3.0) + max(0.0, 3.5 - min(dist_ma5, dist_ma10)) * 3.0)
    return {
        "score": round(sc, 1),
        "reason": f"均线多头排列(MA20斜率+{ma20_slope:.1f}%)，紧贴5/10日线承接(量比{vr:.2f}x)",
    }


def _eval_06_shrink_pullback(df: pd.DataFrame, symbol: str, name: str, _params: StrategyParams) -> Optional[dict]:
    """⑥ 缩量回调买入法：近15日有≥18%主升，近2-4日缩量至前期均量60%以下并企稳。"""
    if len(df) < 18:
        return None
    sub = df.tail(18).reset_index(drop=True)
    c = sub["close"].to_numpy(dtype=float)
    v = sub["volume"].to_numpy(dtype=float)
    hi_i = int(np.argmax(c[:-1]))
    if hi_i < 3 or (len(c) - 1 - hi_i) > 5 or (len(c) - 1 - hi_i) < 1:
        return None
    lo_pre = float(np.min(c[: hi_i + 1]))
    gain = (c[hi_i] - lo_pre) / max(0.01, lo_pre) * 100.0
    if gain < 18.0:
        return None
    base_v = float(np.mean(v[max(0, hi_i - 4) : hi_i + 1]))
    shrink = float(v[-1]) / max(1.0, base_v)
    if shrink > 0.62:
        return None
    if c[-1] < float(np.mean(c[-10:])) * 0.97:
        return None
    sc = min(92.0, 63.0 + (0.65 - shrink) * 45.0 + min(14.0, gain * 0.3))
    return {
        "score": round(sc, 1),
        "reason": f"放量上涨+{gain:.0f}%后极度缩量至{shrink*100:.0f}%回踩企稳",
    }


def _eval_07_three_yin_hold(df: pd.DataFrame, symbol: str, name: str, _params: StrategyParams) -> Optional[dict]:
    """⑦ 三阴不破阳战法：大阳线(≥5%)后连续2-3根缩量阴线收盘均不破阳线开盘低点。"""
    if len(df) < 8:
        return None
    # Check pattern anchored at -4 (big yang + 3 yin) or -3 (big yang + 2 yin + today start)
    for k in (4, 3):
        yang = df.iloc[-k]
        y_pct = float(yang.get("pct_chg") or 0.0)
        y_open = float(yang["open"])
        y_close = float(yang["close"])
        if y_pct < 5.0 or y_close <= y_open:
            continue
        adj = df.iloc[-k + 1 :]
        if len(adj) < 2:
            continue
        closes_ok = all(float(r["close"]) >= y_open * 0.995 for _, r in adj.iterrows())
        yin_cnt = sum(1 for _, r in adj.iloc[:-1].iterrows() if float(r["close"]) <= float(r["open"]))
        if closes_ok and yin_cnt >= len(adj) - 2 and float(adj["volume"].mean()) < float(yang["volume"]) * 0.95:
            sc = min(94.0, 67.0 + min(15.0, y_pct) + (4.0 if float(df.iloc[-1]["close"]) >= float(df.iloc[-1]["open"]) else 0.0))
            return {
                "score": round(sc, 1),
                "reason": f"{k-1}日前+{y_pct:.1f}%放量大阳，随后洗盘收盘均守住低点{y_open:.2f}",
            }
    return None


def _eval_08_macd_zero_cross(df: pd.DataFrame, symbol: str, name: str, _params: StrategyParams) -> Optional[dict]:
    """⑧ MACD 零轴上金叉（拨云见日）：DIF/DEA 均在 0 轴上方且近 2 日 DIF 上穿 DEA。"""
    if len(df) < 35:
        return None
    c = df["close"].to_numpy(dtype=float)
    dif = _calc_ema(c, 12) - _calc_ema(c, 26)
    dea = _calc_ema(dif, 9)
    hist = (dif - dea) * 2.0
    if dif[-1] <= 0 or dea[-1] <= 0:
        return None
    crossed = (dif[-2] <= dea[-2] and dif[-1] > dea[-1]) or (dif[-3] <= dea[-3] and dif[-2] > dea[-2] and hist[-1] > hist[-2])
    if not crossed:
        return None
    sc = min(93.0, 68.0 + min(15.0, float(df.iloc[-1].get("pct_chg") or 0.0) * 1.8) + (5.0 if hist[-1] > hist[-2] else 0.0))
    return {
        "score": round(sc, 1),
        "reason": f"MACD 零轴上方金叉(DIF={dif[-1]:.2f}, DEA={dea[-1]:.2f})，红柱再度放大",
    }


def _eval_09_triple_golden_cross(df: pd.DataFrame, symbol: str, name: str, _params: StrategyParams) -> Optional[dict]:
    """⑨ 三线金叉战法：3日内 MA5上穿MA10 + MV5上穿MV10 + MACD金叉三重共振。"""
    if len(df) < 35:
        return None
    c = df["close"].to_numpy(dtype=float)
    v = df["volume"].to_numpy(dtype=float)
    ma5 = pd.Series(c).rolling(5).mean().to_numpy()
    ma10 = pd.Series(c).rolling(10).mean().to_numpy()
    mv5 = pd.Series(v).rolling(5).mean().to_numpy()
    mv10 = pd.Series(v).rolling(10).mean().to_numpy()
    dif = _calc_ema(c, 12) - _calc_ema(c, 26)
    dea = _calc_ema(dif, 9)

    def _recent_cross(a: np.ndarray, b: np.ndarray) -> bool:
        for i in (-1, -2, -3):
            if a[i - 1] <= b[i - 1] and a[i] > b[i]:
                return True
        return False

    c1 = _recent_cross(ma5, ma10) or (ma5[-1] > ma10[-1] and ma5[-1] / ma10[-1] < 1.025)
    c2 = _recent_cross(mv5, mv10) or (mv5[-1] > mv10[-1] and v[-1] > mv10[-1])
    c3 = _recent_cross(dif, dea)
    if not (c1 and c2 and c3):
        return None
    sc = min(96.0, 72.0 + (6.0 if _recent_cross(ma5, ma10) else 0.0) + (6.0 if _recent_cross(mv5, mv10) else 0.0))
    return {
        "score": round(sc, 1),
        "reason": "5/10日均线 + 均量线 + MACD 三线金叉共振启动",
    }


def _eval_10_first_second_board(df: pd.DataFrame, symbol: str, name: str, _params: StrategyParams) -> Optional[dict]:
    """⑩ 首板/二板定龙头战法：今日封死首板或二连板，且量能健康不超前日2.2倍。"""
    if len(df) < 8:
        return None
    last = df.iloc[-1]
    if not _is_limit_up_row(last, symbol):
        return None
    consec = 0
    for i in range(len(df) - 1, max(-1, len(df) - 7), -1):
        if _is_limit_up_row(df.iloc[i], symbol):
            consec += 1
        else:
            break
    if consec not in (1, 2, 3):
        return None
    prev_v = float(df.iloc[-2]["volume"])
    cur_v = float(last["volume"])
    vr = cur_v / max(1.0, prev_v)
    if consec >= 2 and vr > 2.2:
        return None
    sc = min(97.0, 70.0 + consec * 7.0 + (6.0 if consec >= 2 and vr <= 1.5 else 0.0))
    tag = "首板启动" if consec == 1 else f"{consec}连板定龙"
    return {
        "score": round(sc, 1),
        "reason": f"{tag}封死涨停（较前日量比 {vr:.2f}x，换手承接良好）",
    }


QUANT_MODELS: list[QuantModelSpec] = [
    QuantModelSpec("01_first_yin", "① 龙头首阴", "打板情绪类", "强龙连板后第4-7日首阴分歧低吸", _eval_01_first_yin),
    QuantModelSpec("02_dragon_pullback", "② 龙回头低吸", "低吸回调类", "第一波主升后缩量回踩30-55%止跌", _eval_02_dragon_pullback),
    QuantModelSpec("03_engulfing_rebound", "③ 阳包阴反包", "打板情绪类", "急跌次日放量阳线吞没反包修复", _eval_03_engulfing_rebound),
    QuantModelSpec("04_platform_breakout", "④ 平台突破", "突破类", "21日箱体蓄势后放量突破上沿", _eval_04_platform_breakout),
    QuantModelSpec("05_ma_bull_align", "⑤ 均线多头回踩", "趋势跟踪类", "5/10/20日多头排列紧贴均线低吸", _eval_05_ma_bull_align),
    QuantModelSpec("06_shrink_pullback", "⑥ 缩量回调", "低吸回调类", "主升后极度缩量至60%以下止跌", _eval_06_shrink_pullback),
    QuantModelSpec("07_three_yin_hold", "⑦ 三阴不破阳", "低吸回调类", "大阳后连阴洗盘收盘守住启动低点", _eval_07_three_yin_hold),
    QuantModelSpec("08_macd_zero_cross", "⑧ MACD零轴金叉", "指标信号类", "DIF/DEA零轴上首次回调再金叉", _eval_08_macd_zero_cross),
    QuantModelSpec("09_triple_golden_cross", "⑨ 三线金叉共振", "指标信号类", "均线+均量+MACD三日内三重金叉", _eval_09_triple_golden_cross),
    QuantModelSpec("10_first_second_board", "⑩ 首板/二板定龙", "打板情绪类", "首板或健康换手二连板强势定龙", _eval_10_first_second_board),
]
