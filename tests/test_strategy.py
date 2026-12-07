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


def test_strict_limit_up_excludes_bombed_board():
    """Limit-up detection must require close == high so bombed boards (炸板回落) are excluded."""
    import pandas as pd
    from mzxstock.strategy.indicators import enrich_kline_df

    df = pd.DataFrame(
        [
            {"date": "2026-01-05", "open": 10.00, "high": 10.10, "low": 9.95, "close": 10.00, "volume": 100000, "amount": 1e6},
            # Bombed board: touched 11.00 (+10%) but closed at 10.97 (+9.7%, previously passed high*0.996)
            {"date": "2026-01-06", "open": 10.20, "high": 11.00, "low": 10.15, "close": 10.97, "volume": 180000, "amount": 1.9e6},
            # Bombed by 1 cent: touched 12.07 but closed at 12.06 -> still NOT sealed limit-up
            {"date": "2026-01-07", "open": 11.20, "high": 12.07, "low": 11.10, "close": 12.06, "volume": 190000, "amount": 2.2e6},
            # Sealed limit-up: close == high == 13.27 (+10.03%)
            {"date": "2026-01-08", "open": 12.30, "high": 13.27, "low": 12.20, "close": 13.27, "volume": 200000, "amount": 2.5e6},
        ]
    )
    enriched = enrich_kline_df(df, symbol="000001", name="平安测试")
    assert bool(enriched.iloc[1]["is_limit_up"]) is False
    assert bool(enriched.iloc[2]["is_limit_up"]) is False
    assert bool(enriched.iloc[3]["is_limit_up"]) is True


def test_b_point_amplitude_4_and_optional_below_zero():
    """Default params accept amplitude >= 4% without requiring intraday dip below 0%, while strict toggle rejects it."""
    import pandas as pd

    rows = []
    price = 10.0
    # 6 baseline quiet bars
    for i in range(6):
        rows.append(
            {
                "date": f"2026-01-{i + 1:02d}",
                "open": price,
                "high": price * 1.01,
                "low": price * 0.99,
                "close": price,
                "volume": 100000.0,
                "amount": price * 100000.0,
            }
        )
    # Origin (idx 6): first limit-up with 2.0x volume
    c1 = round(price * 1.10, 2)
    rows.append({"date": "2026-01-07", "open": 10.2, "high": c1, "low": 10.1, "close": c1, "volume": 200000.0, "amount": c1 * 200000.0})
    # Launch Day 1..3 (idx 7..9): 3 consecutive limit-ups
    prev = c1
    for d in range(8, 11):
        nxt = round(prev * 1.10, 2)
        rows.append({"date": f"2026-01-{d:02d}", "open": round(prev * 1.03, 2), "high": nxt, "low": round(prev * 1.01, 2), "close": nxt, "volume": 220000.0, "amount": nxt * 220000.0})
        prev = nxt
    # Launch Day 4 (idx 10): first non-limit-up day, amplitude ~4.5%, low stays ABOVE 0% (+0.5%), close +1.0%
    b_low = round(prev * 1.005, 2)
    b_high = round(prev * 1.050, 2)
    b_close = round(prev * 1.010, 2)
    rows.append({"date": "2026-01-11", "open": round(prev * 1.03, 2), "high": b_high, "low": b_low, "close": b_close, "volume": 260000.0, "amount": b_close * 260000.0})

    df = pd.DataFrame(rows)

    default_params = StrategyParams()
    assert default_params.min_amplitude_pct == 4.0
    assert default_params.require_intraday_below_zero is False

    res_default, _ = analyze_stock(df, symbol="000002", name="测试龙头", params=default_params, hot_rank=1)
    assert res_default.status == "BUY_SIGNAL"
    assert res_default.signal is not None
    assert res_default.signal.buy_day_num == 4

    strict_params = StrategyParams(require_intraday_below_zero=True)
    res_strict, _ = analyze_stock(df, symbol="000002", name="测试龙头", params=strict_params, hot_rank=1)
    assert res_strict.status != "BUY_SIGNAL"


def test_kline_history_store_and_cache_status(tmp_path):
    """SQLite KlineHistoryStore persists closed historical bars and skips unclosed future bars."""
    import pandas as pd
    from mzxstock.data.cache_store import KlineHistoryStore

    store = KlineHistoryStore(tmp_path / "history.db")
    df = pd.DataFrame(
        [
            {"date": "2026-01-05", "open": 10.0, "high": 10.5, "low": 9.9, "close": 10.4, "volume": 1000, "pct_chg": 4.0, "turnover_rate": 3.2},
            {"date": "2026-01-06", "open": 10.4, "high": 11.44, "low": 10.3, "close": 11.44, "volume": 2000, "pct_chg": 10.0, "turnover_rate": 6.5},
            {"date": "2099-12-31", "open": 12.0, "high": 12.5, "low": 11.8, "close": 12.2, "volume": 1500, "pct_chg": 1.0, "turnover_rate": 2.0},
        ]
    )
    saved = store.upsert_final_bars("002086", df)
    assert saved == 2  # future date is not final

    loaded = store.get_final_bars("002086", limit=10)
    assert len(loaded) == 2
    assert list(loaded["date"]) == ["2026-01-05", "2026-01-06"]

    stats = store.get_persisted_stats()
    assert stats["persisted_symbols"] == 1
    assert stats["persisted_bars"] == 2
    assert stats["latest_persisted_date"] == "2026-01-06"

    client = TestClient(app)
    r_cache = client.get("/api/cache/status")
    assert r_cache.status_code == 200
    c_data = r_cache.json()
    assert "persisted_symbols" in c_data
    assert c_data["interval_min"] == 10

    r_home = client.get("/")
    assert r_home.status_code == 200
    html = r_home.text
    assert "选股大盘" in html
    assert "资金与监管异动" in html
    assert 'id="param-help-popover"' in html
    assert "no-inner-scroll" in html
    assert 'data-tab="sentiment"' not in html


def test_intraday_turnover_progress_curve():
    """Intraday turnover progress should estimate U-shaped volume share during trading and return 1.0 after close."""
    from datetime import datetime, timedelta, timezone
    from mzxstock.data.tencent_provider import TencentProvider

    cst = timezone(timedelta(hours=8))
    # 2026-12-03 is a Thursday
    is_intra, prog = TencentProvider._compute_intraday_turnover_progress(
        "2026-12-03", datetime(2026, 12, 3, 10, 0, 0, tzinfo=cst)
    )
    assert is_intra is True
    assert abs(prog - 0.24) < 1e-4

    # Lunch break (12:00) -> 60% of daily turnover
    is_intra_noon, prog_noon = TencentProvider._compute_intraday_turnover_progress(
        "2026-12-03", datetime(2026, 12, 3, 12, 0, 0, tzinfo=cst)
    )
    assert is_intra_noon is True
    assert abs(prog_noon - 0.60) < 1e-4

    # After 15:00 close -> actual full day (not intraday)
    is_intra_close, prog_close = TencentProvider._compute_intraday_turnover_progress(
        "2026-12-03", datetime(2026, 12, 3, 15, 5, 0, tzinfo=cst)
    )
    assert is_intra_close is False
    assert prog_close == 1.0

    # Prior trading day -> not intraday
    is_intra_prev, prog_prev = TencentProvider._compute_intraday_turnover_progress(
        "2026-12-02", datetime(2026, 12, 3, 10, 30, 0, tzinfo=cst)
    )
    assert is_intra_prev is False
    assert prog_prev == 1.0


def test_ths_hot_list_primary_and_fallback(tmp_path, monkeypatch):
    """get_hot_stocks uses THS hot list as primary (filtering ST/N/C) and falls back to Tencent on error."""
    from mzxstock.data.tencent_provider import TencentProvider

    p = TencentProvider(cache_dir=tmp_path)

    sample_ths = [
        {
            "symbol": "600839",
            "name": "四川长虹",
            "order": 1,
            "rate": 1167590.0,
            "hot_rank_chg": 0,
            "popularity_tag": "持续上榜",
            "concept_tags": ["华为欧拉", "财税数字化"],
            "analyse_title": "华为欧拉+算力",
            "analyse": "详细说明",
        },
        {
            "symbol": "000001",
            "name": "*ST测试",
            "order": 2,
            "rate": 900000.0,
            "hot_rank_chg": 0,
            "popularity_tag": "3天3板",
            "concept_tags": [],
            "analyse_title": "",
            "analyse": "",
        },
        {
            "symbol": "000536",
            "name": "华映科技",
            "order": 3,
            "rate": 594618.0,
            "hot_rank_chg": 2,
            "popularity_tag": "4天4板",
            "concept_tags": ["华为概念", "福建自贸区"],
            "analyse_title": "显示面板+华为概念",
            "analyse": "详细说明",
        },
    ]
    monkeypatch.setattr(p, "get_ths_hot_list", lambda list_type="hour": sample_ths)
    hot = p.get_hot_stocks(top_n=10)
    assert [h.symbol for h in hot] == ["600839", "000536"]
    assert hot[0].hot_rank == 1
    assert "同花顺热榜·持续上榜" == hot[0].sector
    assert hot[1].hot_rank == 3
    assert hot[1].note == "显示面板+华为概念"

    # Fallback check when THS raises
    p2 = TencentProvider(cache_dir=tmp_path / "fb")
    monkeypatch.setattr(p2, "get_ths_hot_list", lambda list_type="hour": (_ for _ in ()).throw(RuntimeError("blocked")))
    monkeypatch.setattr(
        p2,
        "_fetch_board_rank",
        lambda sort_type, count: [{"code": "sh600410", "name": "华胜天成"}] if sort_type == "priceRatio" else [{"code": "sz002261", "name": "拓维信息"}],
    )
    fb = p2.get_hot_stocks(top_n=5)
    assert [h.symbol for h in fb] == ["600410", "002261"]
    assert fb[0].sector.startswith("腾讯·")


def test_lookup_prev_minute_curve():
    """Minute curve lookup finds exact minute or nearest earlier minute for 较上一日此时 comparison."""
    from mzxstock.data.tencent_provider import TencentProvider

    curve = {"0930": 171.8, "1000": 5200.5, "1130": 12976.1, "1309": 13729.2, "1500": 21500.0}
    assert TencentProvider._lookup_curve_at_hhmm(curve, "1130") == 12976.1
    assert TencentProvider._lookup_curve_at_hhmm(curve, "1135") == 12976.1  # nearest earlier
    assert TencentProvider._lookup_curve_at_hhmm(curve, "1309") == 13729.2
    assert TencentProvider._lookup_curve_at_hhmm(curve, "0925") == 171.8
    assert TencentProvider._lookup_curve_at_hhmm({}, "1130") is None


def test_v2_regime_2x2_quadrants():
    """compute_market_regime classifies all four 股/金 2x2 quadrants accurately."""
    from mzxstock.accumulator.regime import compute_market_regime

    # ++: broad up + volume expanding + net inflow
    r_pp = compute_market_regime(
        {
            "date": "2026-12-07",
            "breadth": {"up_count": 4000, "down_count": 1200},
            "turnover": {"is_intraday": False, "today_yi": 22000, "avg_5d_yi": 18000, "diff_yi": 3000, "diff_pct": 15.8, "up_days_5d": 4},
            "capital_flow": {"inflow_top20": [{"main_net_inflow_yi": 150.0}], "outflow_top20": [{"main_net_inflow_yi": -30.0}]},
        },
        window_days=5,
    )
    assert r_pp["quadrant"] == "++"

    # -+: broad down (分歧) + volume expanding (金流入) -> 龙头首阴温床
    r_mp = compute_market_regime(
        {
            "date": "2026-12-07",
            "breadth": {"up_count": 1500, "down_count": 3800},
            "turnover": {"is_intraday": False, "today_yi": 21500, "avg_5d_yi": 18000, "diff_yi": 2500, "diff_pct": 13.0, "up_days_5d": 1},
            "capital_flow": {"inflow_top20": [{"main_net_inflow_yi": 100.0}], "outflow_top20": [{"main_net_inflow_yi": -40.0}]},
        },
        window_days=5,
    )
    assert r_mp["quadrant"] == "-+"

    # +-: broad up + shrinking volume (缩量轮动)
    r_pm = compute_market_regime(
        {
            "date": "2026-12-07",
            "breadth": {"up_count": 3800, "down_count": 1400},
            "turnover": {"is_intraday": False, "today_yi": 13000, "avg_5d_yi": 18000, "diff_yi": -3500, "diff_pct": -21.0, "up_days_5d": 4},
            "capital_flow": {"inflow_top20": [{"main_net_inflow_yi": 20.0}], "outflow_top20": [{"main_net_inflow_yi": -120.0}]},
        },
        window_days=5,
    )
    assert r_pm["quadrant"] == "+-"

    # --: broad down + shrinking volume (退潮冰点)
    r_mm = compute_market_regime(
        {
            "date": "2026-12-07",
            "breadth": {"up_count": 1100, "down_count": 4200},
            "turnover": {"is_intraday": False, "today_yi": 12500, "avg_3d_yi": 18000, "diff_yi": -4000, "diff_pct": -24.0, "up_days_3d": 0},
            "capital_flow": {"inflow_top20": [{"main_net_inflow_yi": 10.0}], "outflow_top20": [{"main_net_inflow_yi": -180.0}]},
        },
        window_days=3,
    )
    assert r_mm["quadrant"] == "--"


def test_v2_accumulator_and_hub_endpoint(tmp_path):
    """Sprint 1 AccumulatorStore and POST /api/v2/hub work end-to-end without affecting homepage."""
    from mzxstock.accumulator.store import AccumulatorStore

    store = AccumulatorStore(tmp_path / "v2_acc.db")
    store.log_daily_regime(
        {
            "date": "2026-12-07",
            "window_days": 5,
            "stock_sign": "-",
            "capital_sign": "+",
            "quadrant": "-+",
            "stock_score": -24.5,
            "capital_score": 31.2,
            "metrics": {"up_ratio_pct": 38.0},
        }
    )
    saved = store.log_daily_pool(
        "2026-12-07",
        "-+",
        [
            {"symbol": "600611", "strategy_id": "01_first_yin", "tier": "BUYABLE", "score": 88.5, "highest_risk": "NONE"},
        ],
    )
    assert saved == 1
    st = store.get_stats()
    assert st["regime_days"] == 1
    assert st["pool_snapshots"] == 1

    client = TestClient(app)
    r = client.post("/api/v2/hub", json={"source": "sample", "regime_days": 5})
    assert r.status_code == 200
    data = r.json()
    assert len(data["strategies"]) == 9
    assert sum(1 for s in data["strategies"] if s["enabled"]) == 1
    assert data["strategies"][0]["strategy_id"] == "01_first_yin"
    assert data["counts"]["BUYABLE"] >= 1
    assert data["counts"]["TOTAL"] == 12
    # Every candidate has computed 3-color price levels
    first_buy = data["tiers"]["BUYABLE"][0]
    assert first_buy["price_levels"]["red_max"] > 0
    assert first_buy["price_levels"]["green_max"] > first_buy["price_levels"]["red_max"]

    # Check independent v2 tab present in HTML without removing screener
    html = client.get("/").text
    assert 'id="tab-v2hub"' in html
    assert 'id="panel-v2hub"' in html
    assert 'id="panel-screener"' in html






