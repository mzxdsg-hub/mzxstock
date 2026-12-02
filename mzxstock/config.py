"""Strategy and backtest configuration models with tunable '体感' parameters."""

from __future__ import annotations

from typing import Literal
from pydantic import BaseModel, Field


class StrategyParams(BaseModel):
    """Tunable parameters for the 龙头首阴 (Leading Stock First-Yin) strategy."""

    # 人气池参数
    hot_rank_top_n: int = Field(
        default=30, ge=5, le=100, description="同花顺/东财人气排行前N名"
    )

    # 起点参数：向前寻找30个交易日内，第一次涨停且量比在1.5-3倍，超过3倍放弃
    origin_lookback_days: int = Field(
        default=30, ge=10, le=60, description="向前寻找起点的交易日窗口"
    )
    vol_ma_window: int = Field(
        default=5, ge=3, le=20, description="计算量比所用的前期均量周期(日)"
    )
    min_origin_vol_ratio: float = Field(
        default=1.5, ge=1.0, le=5.0, description="起点最低放量倍数(相对前期均量)"
    )
    max_origin_vol_ratio: float = Field(
        default=3.0, ge=1.5, le=8.0, description="起点最高放量倍数(超过则放弃)"
    )

    # 周期与连板启动参数：起点后5日为一周期，2个周期内有连续2板进入备选，3板强备选
    cycle_days: int = Field(
        default=5, ge=3, le=10, description="单个观察周期交易日数"
    )
    max_cycles: int = Field(
        default=2, ge=1, le=4, description="起点后允许启动的最大周期数"
    )
    min_consecutive_limit_ups: int = Field(
        default=2, ge=2, le=5, description="成为备选所需的最低连板数"
    )
    strong_consecutive_limit_ups: int = Field(
        default=3, ge=2, le=6, description="强龙头备选的连板数阈值"
    )

    # B点(首阴买点)参数：启动后第4-7日，非涨停且日内振幅较大，0轴下方收盘或水下深踩
    buy_window_start: int = Field(
        default=4, ge=2, le=8, description="B点买点最早出现日(相对启动首日, 1-indexed)"
    )
    buy_window_end: int = Field(
        default=7, ge=4, le=12, description="B点买点最晚出现日(相对启动首日, 1-indexed)"
    )
    min_amplitude_pct: float = Field(
        default=4.0, ge=1.0, le=20.0, description="B点日内最低振幅(%)"
    )
    require_below_zero_close: bool = Field(
        default=False,
        description="是否严格要求B点收盘在0轴下方(False时允许非涨停回调即可)",
    )
    max_buy_day_pct_chg: float = Field(
        default=3.0,
        ge=-10.0,
        le=9.5,
        description="B点当日最高允许收盘涨幅(%)，避免已大幅反包追高",
    )
    require_intraday_below_zero: bool = Field(
        default=False,
        description="是否强制要求B点盘中最低价跌破昨收(0%轴下方，默认非必要条件)",
    )
    buy_signal_valid_days: int = Field(
        default=1,
        ge=1,
        le=30,
        description="B点有效天数(1=仅最新交易日当日触发有效，超过则归为历史B点仅供复盘)",
    )

    # 过滤明牌一字连板（如新华传媒类纯新闻一字板无法换手）
    exclude_pure_one_word_boards: bool = Field(
        default=True,
        description="过滤连板全程无换手的一字明牌股",
    )


class BacktestParams(BaseModel):
    """Tunable parameters for historical backtesting."""

    hold_days: int = Field(
        default=4, ge=1, le=10, description="默认最大持有交易日数(3-5天行情)"
    )
    take_profit_pct: float = Field(
        default=20.0, ge=3.0, le=100.0, description="止盈目标(%)"
    )
    stop_loss_pct: float = Field(
        default=8.0, ge=2.0, le=30.0, description="止损线(%)"
    )
    exit_on_limit_up_break: bool = Field(
        default=True,
        description="若买入后次日涨停，延续持有直到首次断板止盈(抓二波)",
    )
    position_fraction: Literal["1/3", "1/2", "auto"] = Field(
        default="auto",
        description="单笔仓位：1/3、1/2 或 auto(按B点靠后程度和连板强度自动分配)",
    )
    entry_price_mode: Literal["close", "mid_low", "zero_axis"] = Field(
        default="close",
        description="模拟买入成交价：close(收盘价)、mid_low(水下均价)、zero_axis(0轴价)",
    )
    initial_capital: float = Field(
        default=100000.0, ge=10000.0, description="初始回测资金(元)"
    )
    commission_rate: float = Field(
        default=0.0003, ge=0.0, le=0.005, description="单边佣金费率"
    )
    stamp_tax_rate: float = Field(
        default=0.0005, ge=0.0, le=0.005, description="卖出印花税率"
    )
