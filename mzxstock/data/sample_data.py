"""High-fidelity built-in A-share sample dataset including 东方海洋 (002086) & 新华传媒 (600825)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
import math
import numpy as np
import pandas as pd


@dataclass
class SampleStockMeta:
    symbol: str
    name: str
    sector: str
    hot_rank: int
    note: str


def _trading_dates(n: int, end: date = date(2025, 3, 21)) -> list[str]:
    """Generate `n` weekday trading dates ending on `end`."""
    days: list[str] = []
    cur = end
    while len(days) < n:
        if cur.weekday() < 5:
            days.append(cur.strftime("%Y-%m-%d"))
        cur -= timedelta(days=1)
    days.reverse()
    return days


def _build_ohlcv_from_steps(
    dates: list[str],
    start_price: float,
    base_vol: float,
    steps: list[tuple[float, float, float, float, float]],
) -> pd.DataFrame:
    """
    Build daily OHLCV DataFrame from relative step specs:
    each tuple is (open_pct, high_pct, low_pct, close_pct, vol_mult) relative to prev_close & base_vol.
    """
    rows = []
    prev_close = start_price
    for d, (op_p, hi_p, lo_p, cl_p, vm) in zip(dates, steps):
        o = round(prev_close * (1.0 + op_p / 100.0), 2)
        h = round(prev_close * (1.0 + hi_p / 100.0), 2)
        l = round(prev_close * (1.0 + lo_p / 100.0), 2)
        c = round(prev_close * (1.0 + cl_p / 100.0), 2)
        h = max(h, o, c)
        l = min(l, o, c)
        vol = int(base_vol * vm)
        pct = round((c - prev_close) / prev_close * 100.0, 2)
        rows.append(
            {
                "date": d,
                "open": o,
                "high": h,
                "low": l,
                "close": c,
                "volume": vol,
                "amount": round(vol * c * 100, 2),
                "pct_chg": pct,
            }
        )
        prev_close = c
    return pd.DataFrame(rows)


def _generate_intraday_curve(
    prev_close: float,
    open_px: float,
    high_px: float,
    low_px: float,
    close_px: float,
    seed: int = 42,
) -> list[dict]:
    """Generate realistic 240-minute A-share intraday (分时) ticks with VWAP line."""
    rng = np.random.default_rng(seed)
    n_pts = 120  # 2-minute intervals (09:30-11:30, 13:00-15:00)
    times: list[str] = []
    # Morning session
    for m in range(0, 120, 2):
        hh = 9 + (30 + m) // 60
        mm = (30 + m) % 60
        times.append(f"{hh:02d}:{mm:02d}")
    # Afternoon session
    for m in range(0, 120, 2):
        hh = 13 + m // 60
        mm = m % 60
        times.append(f"{hh:02d}:{mm:02d}")

    # Key waypoints to mirror volatile 龙头首阴 intraday action (open near high, dip deep below 0%, rebound waves)
    waypoints = [
        (0, open_px),
        (6, high_px),
        (18, prev_close * 0.992),
        (36, low_px + (prev_close - low_px) * 0.15),
        (55, prev_close * 0.975),
        (74, low_px),
        (92, prev_close * 1.002),
        (106, prev_close * 0.968),
        (n_pts - 1, close_px),
    ]
    xs = [w[0] for w in waypoints]
    ys = [w[1] for w in waypoints]
    base_curve = np.interp(np.arange(n_pts), xs, ys)
    noise = rng.normal(0, (high_px - low_px) * 0.035, size=n_pts)
    noise[0] = 0.0
    noise[-1] = 0.0
    prices = np.clip(base_curve + noise, low_px, high_px)
    prices[0] = open_px
    prices[-1] = close_px

    # Volume spikes at open, midday dip, and late rebound
    vols = (rng.exponential(1.0, size=n_pts) * 18000).astype(int)
    vols[:8] = (vols[:8] * 3.2).astype(int)
    vols[70:78] = (vols[70:78] * 2.5).astype(int)
    vols[88:96] = (vols[88:96] * 2.8).astype(int)

    cum_pv = 0.0
    cum_v = 0
    ticks: list[dict] = []
    for t, p, v in zip(times, prices, vols):
        px = round(float(p), 2)
        cum_pv += px * int(v)
        cum_v += int(v)
        avg = round(cum_pv / max(1, cum_v), 2)
        ticks.append(
            {
                "time": t,
                "price": px,
                "avg_price": avg,
                "volume": int(v),
                "pct_chg": round((px - prev_close) / prev_close * 100.0, 2),
            }
        )
    return ticks


class SampleDataProvider:
    """Provides realistic historical K-line & intraday data for demo, screening, and backtesting."""

    def __init__(self) -> None:
        self._stocks: list[SampleStockMeta] = [
            SampleStockMeta(
                "002086", "东方海洋", "海洋经济", 2, "经典案例：起点2.1x量，启动4连板，第6日首阴水下大振幅B点后走3连板二波"
            ),
            SampleStockMeta(
                "002105", "信隆健康", "机器人/大健康", 4, "强龙首阴案例：起点1.8x量，3连板后第5日首阴深水反抽B点"
            ),
            SampleStockMeta(
                "600243", "青海华鼎", "工业母机", 7, "第7日晚买点低风险案例：起点2.4x量，4连板后第7日首阴B点"
            ),
            SampleStockMeta(
                "002265", "建设工业", "军工机器人", 9, "2连板首阴案例：起点1.9x量，2连板后第4日早买点首阴（高波动）"
            ),
            SampleStockMeta(
                "000595", "宝塔实业", "重组/高端制造", 12, "首阴失败止损样本：起点2.2x量，3连板后第4日首阴买入次日核按钮止损"
            ),
            SampleStockMeta(
                "600611", "大众交通", "无人驾驶", 5, "历史双波案例：两次触发龙头首阴B点，展现高盈亏比二波"
            ),
            SampleStockMeta(
                "002703", "浙江世宝", "智能汽车", 14, "强龙备选：刚走出3连板，处于启动第4日尚未断板，等待首阴B点"
            ),
            SampleStockMeta(
                "002400", "省广集团", "AI营销", 18, "2连板备选：刚走2连板，进入购买备选池等待首阴机会"
            ),
            SampleStockMeta(
                "600825", "新华传媒", "文化传媒", 6, "明牌反例：新闻刺激全程一字板无换手，按规则自动过滤"
            ),
            SampleStockMeta(
                "002607", "中公教育", "教育/AI", 21, "爆量反例：首次涨停量比4.4x超过3倍上限，按规则自动放弃"
            ),
            SampleStockMeta(
                "300059", "东方财富", "金融科技", 3, "大盘人气权重：未形成小票连板龙头首阴结构，仅观察"
            ),
            SampleStockMeta(
                "002517", "恺英网络", "AI游戏", 25, "稳健首阴案例：起点2.6x量，3连板后第6日首阴水下放量B点"
            ),
        ]
        self._kline_cache: dict[str, pd.DataFrame] = {}
        self._build_all()

    def get_hot_stocks(self, top_n: int = 30) -> list[SampleStockMeta]:
        return sorted(self._stocks, key=lambda s: s.hot_rank)[:top_n]

    def get_kline(self, symbol: str) -> pd.DataFrame:
        return self._kline_cache[symbol].copy()

    def get_stock_profile(self, symbol: str) -> dict:
        meta = next((s for s in self._stocks if s.symbol == symbol), None)
        if not meta:
            return {"symbol": symbol, "industry": "", "sub_industry": "", "region": "", "concepts": [], "float_mcap": 0.0, "total_mcap": 0.0, "turnover_rate": 0.0}
        return {
            "symbol": symbol,
            "industry": meta.sector.split("/")[0],
            "sub_industry": meta.sector,
            "region": "山东" if symbol == "002086" else "国内",
            "concepts": [meta.sector, "人气股", "题材股"],
            "float_mcap": 52.0 if symbol == "002086" else 85.0,
            "total_mcap": 68.0 if symbol == "002086" else 110.0,
            "turnover_rate": 11.2,
        }

    def get_intraday(self, symbol: str, bar_idx: int | None = None) -> dict:
        df = self._kline_cache[symbol]
        idx = (len(df) - 1) if bar_idx is None else max(1, min(len(df) - 1, bar_idx))
        row = df.iloc[idx]
        prev_close = float(df.iloc[idx - 1]["close"])
        ticks = _generate_intraday_curve(
            prev_close=prev_close,
            open_px=float(row["open"]),
            high_px=float(row["high"]),
            low_px=float(row["low"]),
            close_px=float(row["close"]),
            seed=int(symbol) % 10000 + idx,
        )
        return {
            "symbol": symbol,
            "date": str(row["date"]),
            "prev_close": round(prev_close, 2),
            "ticks": ticks,
        }

    def _build_all(self) -> None:
        # 1. 东方海洋 (002086) - faithfully mirrors the attached screenshot!
        # Calm base -> Origin (limit-up ~2.15x vol) -> 5d consolidation -> Launch box (1: small up, 2: LU, 3: LU, 4: T-LU, 5: T-LU)
        # -> Day 6 B-point (bearish high-vol huge amplitude dipping deep below 0%) -> Days 7, 8, 9 consecutive limit-ups!
        base_calm = [
            (0.0, 1.2, -0.8, 0.5, 0.9),
            (0.2, 1.0, -1.1, -0.5, 0.85),
            (-0.3, 0.9, -1.2, 0.0, 0.8),
            (0.1, 1.4, -0.6, 0.6, 1.0),
            (0.0, 0.8, -1.0, -0.4, 0.9),
            (-0.2, 1.1, -0.9, 0.3, 0.95),
            (0.3, 1.3, -0.5, 0.4, 1.0),
            (-0.1, 0.7, -1.3, -0.6, 0.9),
            (0.0, 1.0, -0.8, 0.2, 0.88),
            (0.2, 1.2, -0.5, 0.5, 0.95),
        ]
        dfhy_steps = base_calm + [
            # 起点 (idx 10): 首次涨停, 量比 ~2.15x (合规 1.5-3.0x)
            (1.2, 10.0, 0.5, 10.0, 2.05),
            # 起点后洗盘整理 5 天
            (1.5, 4.2, -1.5, 2.0, 1.8),
            (-1.0, 1.5, -3.5, -2.5, 1.3),
            (-1.2, 2.1, -2.8, 1.2, 1.2),
            (0.5, 3.8, -0.8, 2.8, 1.6),
            (-0.8, 1.8, -3.2, -1.6, 1.4),
            # 启动框 [1, 2, 3, 4, 5] (idx 16..20)
            (0.5, 3.5, -0.5, 2.2, 2.1),   # 1: 启动预热阳线
            (1.8, 10.0, 0.6, 10.0, 3.2),  # 2: 涨停
            (4.5, 10.0, 2.2, 10.0, 2.6),  # 3: 连板
            (10.0, 10.0, 6.2, 10.0, 1.9), # 4: T字涨停
            (10.0, 10.0, 7.1, 10.0, 1.7), # 5: T字涨停 (4连板!)
            # B点 (idx 21, 启动第6日): 首阴断板，放巨量，盘中深踩水下 -9.5%，振幅 11.8%，0轴下方收盘
            (0.9, 2.3, -9.5, -4.1, 5.4),
            # 二波主升 (idx 22..25): 7, 8, 9 连板
            (-2.0, 10.0, -3.5, 10.0, 4.8),
            (3.2, 10.0, 1.5, 10.0, 4.2),
            (5.0, 10.0, 3.0, 10.0, 3.9),
            (2.0, 6.5, -2.0, 1.8, 4.5),
        ]
        self._kline_cache["002086"] = _build_ohlcv_from_steps(
            _trading_dates(len(dfhy_steps)), start_price=1.82, base_vol=145000, steps=dfhy_steps
        )

        # 2. 信隆健康 (002105): 起点1.85x, 3连板, 第5日首阴B点(当前刚出B点/后续走强)
        xljk_steps = base_calm + [
            (0.8, 10.0, 0.2, 10.0, 1.82),  # 起点
            (2.0, 4.5, -1.8, -0.9, 1.5),
            (-0.5, 2.0, -2.4, 0.8, 1.2),
            (0.4, 2.5, -1.0, 1.4, 1.3),
            # 启动: 1 预热 + 2,3,4 三连板
            (0.6, 3.2, -0.6, 2.5, 1.7),
            (2.0, 10.0, 1.0, 10.0, 2.9),
            (4.8, 10.0, 2.5, 10.0, 2.4),
            (7.5, 10.0, 4.0, 10.0, 2.1),
            # B点 (第5日): 首阴水下深踩 -7.8% 拉回 -1.8%，准地天特征
            (1.2, 3.4, -7.8, -1.8, 4.6),
            # 后续反包连板
            (1.5, 10.0, 0.0, 10.0, 4.1),
            (4.0, 10.0, 1.8, 10.0, 3.8),
            (1.0, 5.2, -3.0, -1.2, 4.4),
        ]
        self._kline_cache["002105"] = _build_ohlcv_from_steps(
            _trading_dates(len(xljk_steps)), start_price=4.95, base_vol=92000, steps=xljk_steps
        )

        # 3. 青海华鼎 (600243): 起点2.4x, 4连板, 第7日首阴B点（最靠后低风险）
        qhhd_steps = base_calm + [
            (1.0, 10.0, 0.0, 10.0, 2.38),  # 起点
            (-1.0, 2.0, -3.0, -1.5, 1.6),
            (0.2, 1.8, -1.8, 0.5, 1.2),
            # 启动: 1 预热 + 2,3,4,5,6 五连板 -> 第7日B点
            (0.8, 3.0, -0.4, 1.9, 1.5),
            (2.2, 10.0, 1.1, 10.0, 2.7),
            (4.0, 10.0, 2.0, 10.0, 2.5),
            (6.5, 10.0, 3.8, 10.0, 2.2),
            (8.0, 10.0, 5.2, 10.0, 2.0),
            (9.2, 10.0, 6.0, 10.0, 2.3),
            # B点 (第7日): 首阴大振幅 12.6%
            (2.1, 4.2, -8.4, -2.6, 5.2),
            # 后续二波
            (-1.0, 10.0, -2.5, 10.0, 4.5),
            (3.0, 10.0, 1.0, 10.0, 4.0),
            (2.5, 7.0, -1.0, 3.2, 4.7),
        ]
        self._kline_cache["600243"] = _build_ohlcv_from_steps(
            _trading_dates(len(qhhd_steps)), start_price=3.68, base_vol=110000, steps=qhhd_steps
        )

        # 4. 建设工业 (002265): 起点1.95x, 2连板, 第4日早买点B点(小赚)
        jsgy_steps = base_calm + [
            (0.5, 10.0, -0.2, 10.0, 1.95),
            (1.0, 3.0, -2.0, -0.5, 1.5),
            (-0.5, 1.5, -2.2, 0.4, 1.1),
            # 启动: 1 预热 + 2,3 二连板 -> 第4日B点
            (0.4, 2.8, -0.6, 1.8, 1.5),
            (1.5, 10.0, 0.5, 10.0, 2.8),
            (3.8, 10.0, 1.5, 10.0, 2.5),
            # 第4日B点: 振幅 9.8%, 0轴下方收盘
            (0.8, 3.2, -6.6, -2.4, 4.0),
            # 次日震荡走高 +6.5%
            (-0.5, 7.8, -2.0, 6.5, 3.6),
            (1.2, 4.5, -1.5, 2.1, 3.2),
            (-0.8, 2.0, -3.5, -1.8, 2.8),
        ]
        self._kline_cache["002265"] = _build_ohlcv_from_steps(
            _trading_dates(len(jsgy_steps)), start_price=12.40, base_vol=165000, steps=jsgy_steps
        )

        # 5. 宝塔实业 (000595): 首阴止损反面教材（第4日偏早买点，次日低开下杀触发止损）
        btsy_steps = base_calm + [
            (0.9, 10.0, 0.0, 10.0, 2.2),
            (0.5, 2.5, -2.2, -1.0, 1.4),
            # 启动: 1,2,3 三连板 -> 第4日首阴B点(偏早，风险偏高)
            (1.5, 10.0, 0.4, 10.0, 2.7),
            (3.5, 10.0, 1.2, 10.0, 2.5),
            (5.5, 10.0, 2.8, 10.0, 2.4),
            # 第4日 B点
            (1.0, 3.5, -5.8, -3.2, 4.9),
            # 退潮止损
            (-4.5, -1.2, -9.8, -8.5, 3.8),
            (-3.0, 0.5, -6.2, -4.1, 2.9),
            (-1.0, 1.8, -3.5, -1.2, 2.2),
        ]
        self._kline_cache["000595"] = _build_ohlcv_from_steps(
            _trading_dates(len(btsy_steps)), start_price=5.42, base_vol=130000, steps=btsy_steps
        )

        # 6. 大众交通 (600611): 长周期含两次龙头首阴B点（用于展示历史多次信号回测）
        dzjt_steps = (
            base_calm
            + [
                # 第一波
                (1.0, 10.0, 0.2, 10.0, 2.1),
                (1.2, 3.0, -1.5, 0.5, 1.5),
                (0.5, 2.5, -1.0, 1.8, 1.4),
                (2.0, 10.0, 0.8, 10.0, 2.8),
                (4.2, 10.0, 2.0, 10.0, 2.6),
                (6.0, 10.0, 3.5, 10.0, 2.4),
                # 第一波B点 (第5日)
                (1.5, 4.0, -6.8, -1.5, 4.8),
                # 二波涨停
                (0.5, 10.0, -1.0, 10.0, 4.5),
                (3.0, 10.0, 1.0, 10.0, 4.2),
                (1.5, 5.0, -2.5, -1.0, 3.8),
            ]
            + [
                # 回调休整 10 天
                (-2.0, 0.5, -4.0, -2.5, 2.1),
                (-1.0, 1.2, -3.0, -1.2, 1.7),
                (-0.5, 1.5, -2.0, 0.2, 1.4),
                (0.0, 1.0, -1.8, -0.6, 1.2),
                (-0.3, 1.2, -1.5, 0.4, 1.1),
                (0.2, 1.4, -0.9, 0.6, 1.0),
                (-0.2, 0.8, -1.4, -0.5, 1.0),
                (0.1, 1.1, -0.8, 0.3, 0.95),
                (0.0, 1.3, -0.7, 0.5, 1.0),
                (-0.1, 0.9, -1.1, -0.2, 0.95),
            ]
            + [
                # 第二波 (当前最新B点!)
                (0.8, 10.0, 0.0, 10.0, 2.25),  # 新起点
                (0.5, 2.8, -1.8, -0.6, 1.5),
                (0.2, 2.2, -1.0, 1.4, 1.4),
                (1.8, 10.0, 0.5, 10.0, 2.9),
                (3.8, 10.0, 1.8, 10.0, 2.6),
                (6.5, 10.0, 3.0, 10.0, 2.3),
                (8.0, 10.0, 4.5, 10.0, 2.2),
                # 最新当日 B点 (第6日)
                (1.4, 3.6, -7.2, -2.1, 5.1),
            ]
        )
        self._kline_cache["600611"] = _build_ohlcv_from_steps(
            _trading_dates(len(dzjt_steps)), start_price=4.15, base_vol=210000, steps=dzjt_steps
        )

        # 7. 浙江世宝 (002703): 强龙备选（3连板进行中，未断板）
        zjsb_steps = base_calm + [
            (0.6, 10.0, -0.3, 10.0, 2.0),
            (1.2, 3.2, -1.5, -0.4, 1.5),
            (-0.4, 1.8, -2.0, 0.6, 1.2),
            (0.5, 2.4, -0.8, 1.6, 1.5),
            (2.0, 10.0, 0.8, 10.0, 2.8),
            (4.5, 10.0, 2.0, 10.0, 2.5),
            (7.0, 10.0, 4.0, 10.0, 2.3),
        ]
        self._kline_cache["002703"] = _build_ohlcv_from_steps(
            _trading_dates(len(zjsb_steps)), start_price=11.20, base_vol=98000, steps=zjsb_steps
        )

        # 8. 省广集团 (002400): 2连板备选
        sgjt_steps = base_calm + [
            (0.7, 10.0, 0.0, 10.0, 1.75),
            (0.5, 2.2, -1.8, -0.6, 1.4),
            (0.0, 1.8, -1.2, 0.9, 1.2),
            (1.5, 10.0, 0.4, 10.0, 2.6),
            (3.6, 10.0, 1.5, 10.0, 2.4),
        ]
        self._kline_cache["002400"] = _build_ohlcv_from_steps(
            _trading_dates(len(sgjt_steps)), start_price=6.30, base_vol=240000, steps=sgjt_steps
        )

        # 9. 新华传媒 (600825): 明牌新闻全程一字板，按规则过滤
        xhcm_steps = base_calm + [
            (1.0, 10.0, 0.5, 10.0, 2.0),
            (0.2, 1.5, -1.2, 0.4, 1.2),
            # 全程一字涨停 (open == high == low == close == 10%)
            (10.0, 10.0, 10.0, 10.0, 0.4),
            (10.0, 10.0, 10.0, 10.0, 0.35),
            (10.0, 10.0, 10.0, 10.0, 0.5),
            (10.0, 10.0, 10.0, 10.0, 0.6),
            (2.0, 5.0, -8.0, -5.2, 6.2),
        ]
        self._kline_cache["600825"] = _build_ohlcv_from_steps(
            _trading_dates(len(xhcm_steps)), start_price=4.60, base_vol=155000, steps=xhcm_steps
        )

        # 10. 中公教育 (002607): 首次涨停量比 4.4x > 3.0x，爆量放弃
        zgjy_steps = base_calm + [
            (1.5, 10.0, 0.2, 10.0, 4.4),  # 超3倍爆量！
            (2.0, 5.0, -2.0, -1.2, 3.1),
            (-1.0, 2.0, -3.5, 0.5, 2.2),
            (1.5, 10.0, 0.5, 10.0, 3.5),
            (3.0, 10.0, 1.0, 10.0, 3.2),
            (1.0, 4.0, -6.5, -3.0, 5.0),
        ]
        self._kline_cache["002607"] = _build_ohlcv_from_steps(
            _trading_dates(len(zgjy_steps)), start_price=2.85, base_vol=320000, steps=zgjy_steps
        )

        # 11. 东方财富 (300059): 大盘股无连板，观察中
        dfcf_steps = base_calm + [
            (0.8, 3.5, -0.5, 2.8, 1.3),
            (1.0, 4.2, -1.0, 3.1, 1.5),
            (-0.5, 2.0, -2.5, -1.2, 1.2),
            (0.3, 2.4, -1.1, 1.5, 1.1),
            (0.6, 3.0, -0.4, 2.2, 1.2),
            (-0.8, 1.5, -2.8, -1.5, 1.1),
        ]
        self._kline_cache["300059"] = _build_ohlcv_from_steps(
            _trading_dates(len(dfcf_steps)), start_price=21.50, base_vol=850000, steps=dfcf_steps
        )

        # 12. 恺英网络 (002517): 起点2.55x, 3连板, 第6日B点后温和上涨
        kywl_steps = base_calm + [
            (1.1, 10.0, 0.1, 10.0, 2.55),
            (0.8, 2.6, -1.9, -0.7, 1.6),
            (-0.3, 1.5, -1.8, 0.6, 1.2),
            (0.4, 2.8, -0.5, 1.5, 1.4),
            # 启动: 1 预热 + 2,3,4 三连板 + 5 一字/T板 -> 第6日B点
            (0.8, 3.4, -0.4, 2.1, 1.7),
            (2.2, 10.0, 1.0, 10.0, 2.9),
            (4.6, 10.0, 2.2, 10.0, 2.6),
            (6.8, 10.0, 3.8, 10.0, 2.3),
            (8.2, 10.0, 5.5, 10.0, 2.0),
            # 第6日 B点
            (1.0, 3.1, -6.4, -1.9, 4.7),
            # 后续走强
            (0.4, 10.0, -1.2, 10.0, 4.3),
            (2.8, 7.5, 0.5, 5.4, 4.0),
            (0.5, 3.2, -2.2, -0.8, 3.4),
        ]
        self._kline_cache["002517"] = _build_ohlcv_from_steps(
            _trading_dates(len(kywl_steps)), start_price=14.10, base_vol=180000, steps=kywl_steps
        )
