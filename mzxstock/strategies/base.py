"""Unified plugin protocol for X1 daily stock selection strategies."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Literal, Optional

import pandas as pd
from pydantic import BaseModel, Field

from mzxstock.config import StrategyParams


class PriceBands(BaseModel):
    """Three-color intraday buy-point percentage thresholds relative to anchor_price."""

    red_max_pct: float = Field(default=0.5, description="红色最佳买点上限(%)，0轴附近或水下")
    yellow_min_pct: float = Field(default=1.0, description="黄色次佳买点下限(%)")
    yellow_max_pct: float = Field(default=3.0, description="黄色次佳买点上限(%)")
    green_min_pct: float = Field(default=3.0, description="绿色基准买点下限(%)")
    green_max_pct: float = Field(default=5.0, description="绿色基准买点上限(%)")

    def compute_prices(self, anchor_price: float) -> dict[str, float]:
        """Convert percentage thresholds into exact yuan price levels."""
        if anchor_price <= 0:
            return {
                "red_max": 0.0,
                "yellow_min": 0.0,
                "yellow_max": 0.0,
                "green_min": 0.0,
                "green_max": 0.0,
            }
        return {
            "red_max": round(anchor_price * (1.0 + self.red_max_pct / 100.0), 2),
            "yellow_min": round(anchor_price * (1.0 + self.yellow_min_pct / 100.0), 2),
            "yellow_max": round(anchor_price * (1.0 + self.yellow_max_pct / 100.0), 2),
            "green_min": round(anchor_price * (1.0 + self.green_min_pct / 100.0), 2),
            "green_max": round(anchor_price * (1.0 + self.green_max_pct / 100.0), 2),
        }


class SellTemplate(BaseModel):
    """Default post-buy risk & take-profit template attached by each strategy."""

    stop_loss_pct: float = Field(default=7.5, description="硬止损线(%)")
    exit_on_limit_up_break: bool = Field(default=True, description="二波涨停持有至首次断板止盈")
    next_day_surge_take_profit_pct: float = Field(default=6.0, description="次日早盘冲高分批止盈参考(%)")
    max_hold_days: int = Field(default=4, description="时间止损最大持有交易日")
    summary: str = Field(
        default="硬止损 -7.5% | 涨停延续至断板止盈 | 次日冲高 +6% 分批减仓 | 4日未走强退出"
    )


class RiskFlag(BaseModel):
    """Pre-buy X3 risk label attached to a candidate (never silently hides the stock)."""

    code: str
    label: str
    severity: Literal["HIGH", "MEDIUM", "LOW"]
    detail: str = ""


class StrategyCandidate(BaseModel):
    """Standardized X1 output record consumed by v2 Hub UI, X2 intraday monitor, and accumulator."""

    symbol: str
    name: str
    hot_rank: Optional[int] = None
    sector: str = ""
    industry: str = ""
    ths_popularity_tag: str = ""
    ths_reason: str = ""
    latest_date: str = ""
    latest_close: float = 0.0
    latest_pct_chg: float = 0.0
    prev_close: float = 0.0

    strategy_id: str
    strategy_name: str
    tier: Literal["BUYABLE", "OPTIONAL", "WATCH"]
    tier_label: str
    sub_status: str = ""
    anchor_price: float = 0.0
    price_bands: PriceBands = Field(default_factory=PriceBands)
    price_levels: dict[str, float] = Field(default_factory=dict)
    sell_template: SellTemplate = Field(default_factory=SellTemplate)

    score: float = 0.0
    suggested_position: str = "观望"
    consecutive_limit_ups: int = 0
    buy_day_num: Optional[int] = None
    sector_boost: bool = False
    sector_boost_reason: str = ""

    risk_flags: list[RiskFlag] = Field(default_factory=list)
    highest_risk: Literal["HIGH", "MEDIUM", "LOW", "NONE"] = "NONE"
    reasons: list[str] = Field(default_factory=list)


class StrategySlotInfo(BaseModel):
    """Metadata descriptor for each of the 9 planned X1 strategy slots."""

    slot_num: int
    strategy_id: str
    strategy_name: str
    batch: str
    enabled: bool = False
    status_label: str = "待补齐"
    brief: str = ""


class BaseStrategyPlugin(ABC):
    """Abstract base class for pluggable X1 daily stock selection strategies."""

    slot_num: int
    strategy_id: str
    strategy_name: str
    enabled: bool = True

    @abstractmethod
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
        """Evaluate a single stock and return a standardized StrategyCandidate."""
