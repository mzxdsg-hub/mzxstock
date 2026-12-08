"""Data accumulation, 股/金 2x2 regime detector, X3 exit advisor, and win-rate settlement engine."""

from mzxstock.accumulator.exit_advisor import evaluate_position_exit
from mzxstock.accumulator.regime import QUADRANT_META, compute_market_regime
from mzxstock.accumulator.settler import build_winrate_analytics, settle_pending_signals
from mzxstock.accumulator.store import AccumulatorStore

__all__ = [
    "QUADRANT_META",
    "compute_market_regime",
    "AccumulatorStore",
    "evaluate_position_exit",
    "settle_pending_signals",
    "build_winrate_analytics",
]
