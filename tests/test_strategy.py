"""Unit and API tests for mzxstock 龙头首阴 screener and backtester."""

from fastapi.testclient import TestClient

from mzxstock.backtest.engine import run_backtest, run_param_grid
from mzxstock.config import BacktestParams, StrategyParams
from mzxstock.data.sample_data import SampleDataProvider
from mzxstock.strategy.first_yin import analyze_stock
from mzxstock.web.app import app


def test_dongfang_haiyang_classic_first_yin():
    """东方海洋 (002086) should trigger BUY_SIGNAL on exact Day 6, and EXPIRED_BUY 4 days later."""
    provider = SampleDataProvider()
    df = provider.get_kline("002086")

    # On the exact B-point trading day (idx 21 -> slice [:22]): fresh BUY_SIGNAL
    res_today, _ = analyze_stock(df.iloc[:22], symbol="002086", name="东方海洋", params=StrategyParams(), hot_rank=2)
    assert res_today.status == "BUY_SIGNAL"
    assert res_today.signal is not None
    assert res_today.signal.days_since_buy == 0
    assert 1.5 <= res_today.signal.origin_vol_ratio <= 3.0
    assert res_today.signal.consecutive_limit_ups == 4
    assert res_today.signal.buy_day_num == 6
    assert res_today.signal.suggested_position == "1/2仓"

    # 4 trading days after B-point (full slice): marked EXPIRED_BUY under default valid_days=1
    res_stale, _ = analyze_stock(df, symbol="002086", name="东方海洋", params=StrategyParams(), hot_rank=2)
    assert res_stale.status == "EXPIRED_BUY"
    assert res_stale.signal is not None
    assert res_stale.signal.days_since_buy == 4
    assert res_stale.signal.suggested_position == "已过买点"


def test_xinhua_chuanmei_one_word_filtered():
    """新华传媒 (600825) pure one-word boards should be filtered out."""
    provider = SampleDataProvider()
    df = provider.get_kline("600825")
    res, _ = analyze_stock(df, symbol="600825", name="新华传媒", params=StrategyParams(), hot_rank=6)
    assert res.status == "FILTERED"
    assert "一字" in (res.filter_reason or "")


def test_over_3x_volume_origin_filtered():
    """中公教育 (002607) >3x volume at first limit-up should be filtered out."""
    provider = SampleDataProvider()
    df = provider.get_kline("002607")
    res, _ = analyze_stock(df, symbol="002607", name="中公教育", params=StrategyParams(), hot_rank=21)
    assert res.status == "FILTERED"
    assert "爆量" in (res.filter_reason or "")


def test_backtest_and_grid():
    provider = SampleDataProvider()
    pool = [
        (s.symbol, s.name, s.sector, s.hot_rank, provider.get_kline(s.symbol))
        for s in provider.get_hot_stocks(30)
    ]
    report = run_backtest(pool, StrategyParams(), BacktestParams())
    assert report.total_trades >= 5
    assert report.win_rate_pct > 50.0
    assert len(report.by_buy_day) >= 3
    assert len(report.equity_curve) == report.total_trades + 1

    grid = run_param_grid(pool, StrategyParams(), BacktestParams())
    assert len(grid) == 27


def test_fastapi_endpoints():
    client = TestClient(app)
    r_health = client.get("/api/health")
    assert r_health.status_code == 200

    r_scan = client.post("/api/scan", json={"source": "sample"})
    assert r_scan.status_code == 200
    scan_data = r_scan.json()
    assert scan_data["total"] == 12
    assert (scan_data["counts"]["BUY_SIGNAL"] + scan_data["counts"]["EXPIRED_BUY"]) >= 5

    r_detail = client.post("/api/stock/002086", json={"source": "sample"})
    assert r_detail.status_code == 200
    detail = r_detail.json()
    assert detail["analysis"]["status"] == "EXPIRED_BUY"
    assert detail["profile"]["region"] == "山东"
    assert detail["profile"]["float_mcap"] > 0
    assert len(detail["bars"]) > 20
    assert len(detail["intraday"]["ticks"]) > 50

    r_bt = client.post("/api/backtest", json={"source": "sample", "include_grid": True})
    assert r_bt.status_code == 200
    bt_data = r_bt.json()
    assert bt_data["report"]["total_trades"] >= 5
    assert len(bt_data["grid"]) == 27


def test_security_hardening(monkeypatch):
    client = TestClient(app)

    # OpenAPI docs disabled by default
    assert client.get("/docs").status_code == 404

    # Invalid symbol and invalid board_code rejected with 400
    bad = client.post("/api/stock/abc123", json={"source": "sample"})
    assert bad.status_code == 400
    bad_board = client.get("/api/sectors/invalid_board/stocks")
    assert bad_board.status_code == 400

    # Security headers present
    r_ok = client.get("/api/health")
    assert r_ok.headers.get("x-content-type-options") == "nosniff"
    assert r_ok.headers.get("x-frame-options") == "DENY"

    # Basic Auth enforced when MZXSTOCK_PASSWORD is set
    monkeypatch.setenv("MZXSTOCK_USER", "trader")
    monkeypatch.setenv("MZXSTOCK_PASSWORD", "s3cr3t!")
    assert client.post("/api/scan", json={"source": "sample"}).status_code == 401
    assert client.post("/api/scan", json={"source": "sample"}, auth=("trader", "wrong")).status_code == 401
    assert client.post("/api/scan", json={"source": "sample"}, auth=("trader", "s3cr3t!")).status_code == 200
    # /api/health remains accessible for health checks
    assert client.get("/api/health").status_code == 200


def test_anomaly_and_multi_board():
    from mzxstock.strategy.anomaly import detect_recent_multi_board, evaluate_stock_anomaly

    provider = SampleDataProvider()
    df = provider.get_kline("002086")
    # Slice right at the 4-day consecutive limit-up end (idx 20) -> 3d cumulative > 30% -> regulatory triggered!
    sub = df.iloc[:21].copy()
    rep = evaluate_stock_anomaly(sub, None, symbol="002086", name="东方海洋")
    assert rep.lhb.triggered is True
    assert rep.regulatory.triggered is True
    assert rep.is_consecutive_lu is True
    assert rep.consecutive_lu_days == 4

    # Recent multi-board (5 days, >=3 limit-ups)
    mb = detect_recent_multi_board(sub, symbol="002086", name="东方海洋", window_days=5, min_boards=3)
    assert mb is not None
    assert mb["boards_in_window"] == 4
    assert mb["is_consecutive"] is True


def test_multi_wave_second_b_point_not_blocked():
    """大众交通 (600611) has Wave 1 expired B-point + Wave 2 fresh B-point within 30 days; must detect Wave 2 today!"""
    provider = SampleDataProvider()
    df = provider.get_kline("600611")
    res, _ = analyze_stock(df, symbol="600611", name="大众交通", params=StrategyParams(), hot_rank=5)
    assert res.status == "BUY_SIGNAL"
    assert res.signal is not None
    assert res.signal.days_since_buy == 0
    assert res.signal.buy_idx == len(df) - 1
    assert res.signal.origin_idx >= 28  # Wave 2 origin, NOT stuck on Wave 1 origin (idx 10)
