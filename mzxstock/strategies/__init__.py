"""Modular multi-strategy plugin layer (X1) for mzxstock v2."""

from mzxstock.strategies.base import (
    BaseStrategyPlugin,
    PriceBands,
    RiskFlag,
    SellTemplate,
    StrategyCandidate,
    StrategySlotInfo,
)
from mzxstock.strategies.registry import STRATEGY_SLOTS, get_active_plugins, list_strategy_slots

__all__ = [
    "BaseStrategyPlugin",
    "PriceBands",
    "RiskFlag",
    "SellTemplate",
    "StrategyCandidate",
    "StrategySlotInfo",
    "STRATEGY_SLOTS",
    "get_active_plugins",
    "list_strategy_slots",
]
