"""Data accumulation, 股/金 2x2 regime detector, and win-rate evaluation foundation."""

from mzxstock.accumulator.regime import QUADRANT_META, compute_market_regime
from mzxstock.accumulator.store import AccumulatorStore

__all__ = ["QUADRANT_META", "compute_market_regime", "AccumulatorStore"]
