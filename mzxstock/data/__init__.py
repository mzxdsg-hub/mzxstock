"""Data providers (Tencent live data, AKShare live data, and built-in sample dataset)."""

from .akshare_provider import AKShareProvider, HotStockInfo
from .sample_data import SampleDataProvider
from .tencent_provider import TencentProvider

__all__ = ["AKShareProvider", "HotStockInfo", "SampleDataProvider", "TencentProvider"]
