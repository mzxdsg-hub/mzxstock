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
    assert res_default.signal.consecutive_limit_ups == 4
    assert res_default.signal.buy_day_num == 5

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


def test_v2_sprint2_surge_and_intraday_monitor(tmp_path):
    """Sprint 2: 3-color band classification, surge detection, upgrade-only dedup & 5s sim_fill backfill."""
    import pytest
    from datetime import datetime, timedelta, timezone
    from mzxstock.accumulator.store import AccumulatorStore
    from mzxstock.intraday.monitor import IntradayMonitor, classify_price_band
    from mzxstock.intraday.notifier import WebhookConfig, WebhookNotifier
    from mzxstock.intraday.surge_detector import SurgeDetector, detect_surges_from_intraday_ticks

    # 1. Three-color classification
    assert classify_price_band(-0.2) == "RED"
    assert classify_price_band(0.5) == "RED"
    assert classify_price_band(0.8) is None
    assert classify_price_band(1.8) == "YELLOW"
    assert classify_price_band(4.2) == "GREEN"
    assert classify_price_band(6.5) is None
    assert classify_price_band(-9.9) is None  # limit-down safeguard

    # 2. Live 5s sliding-window SurgeDetector
    sd = SurgeDetector(cooldown_sec=60.0)
    # Build 5 minutes of calm baseline (100 wan/min)
    for step in range(12):
        t = 1000.0 + step * 20.0
        ev = sd.update(
            "002261",
            {
                "close": 20.00,
                "prev_close": 20.00,
                "pct_chg": 0.0,
                "amount_wan": 500.0 + step * 30.0,
                "bid3_vol_sum": 1000.0,
                "ask1_price": 20.01,
                "time": f"09:{35 + step // 3:02d}:00",
            },
            now_ts=t,
        )
        assert ev is None
    # Sudden 1-min spike +1.8% with huge turnover burst -> triggers 速拉放量
    ev_surge = sd.update(
        "002261",
        {
            "close": 20.36,
            "prev_close": 20.00,
            "pct_chg": 1.8,
            "amount_wan": 500.0 + 12 * 30.0 + 1200.0,
            "bid3_vol_sum": 1500.0,
            "ask1_price": 20.37,
            "time": "09:40:00",
        },
        now_ts=1000.0 + 12 * 20.0,
    )
    assert ev_surge is not None
    assert ev_surge["surge_type"] == "速拉放量"
    assert ev_surge["speed_1m"] >= 1.2

    # 3. 1-minute intraday replay surge detector
    ticks = [
        {"time": f"09:{30 + i:02d}", "price": 10.00, "volume": 1000.0}
        for i in range(6)
    ]
    ticks.append({"time": "09:36", "price": 10.18, "volume": 3500.0})
    replayed = detect_surges_from_intraday_ticks(ticks, prev_close=10.0)
    assert len(replayed) == 1
    assert replayed[0]["event_time"] == "09:36"
    assert replayed[0]["vol_ratio_1m"] >= 2.2

    # 4. IntradayMonitor upgrade-only dedup & 5s sim_fill_price backfill
    store = AccumulatorStore(tmp_path / "sprint2.db")
    notifier = WebhookNotifier(tmp_path / "webhook.json")
    hub_payload = {
        "regime": {"quadrant": "-+"},
        "tiers": {
            "BUYABLE": [
                {
                    "symbol": "002261",
                    "name": "拓维信息",
                    "strategy_id": "01_first_yin",
                    "strategy_name": "① 龙头首阴",
                    "tier": "BUYABLE",
                    "tier_label": "① 可买",
                    "anchor_price": 20.0,
                    "price_bands": {"red_max_pct": 0.5, "yellow_min_pct": 1.0, "yellow_max_pct": 3.0, "green_min_pct": 3.0, "green_max_pct": 5.0},
                    "price_levels": {"red_max": 20.1},
                    "risk_flags": [],
                    "highest_risk": "NONE",
                }
            ],
            "OPTIONAL": [],
        },
    }
    mon = IntradayMonitor(
        provider=None,
        store=store,
        notifier=notifier,
        pool_builder=lambda: hub_payload,
    )
    mon.freeze_pool(hub_payload=hub_payload)
    cst = timezone(timedelta(hours=8))
    dt = datetime(2026, 12, 7, 9, 35, 0, tzinfo=cst)

    # Tick 1: +4.0% -> GREEN triggers
    r1 = mon.process_batch_quotes(
        {"002261": {"close": 20.80, "prev_close": 20.0, "ask1_price": 20.82, "ask1_vol": 200, "pct_chg": 4.0, "time": "09:35:00"}},
        now_ts=100.0,
        now_cst=dt,
    )
    assert len(r1["signals"]) == 1
    assert r1["signals"][0]["color"] == "GREEN"

    # Tick 2 (+5s): still +4.2% -> NO duplicate GREEN alert, but sim_fill_price gets backfilled to ask1=20.85
    r2 = mon.process_batch_quotes(
        {"002261": {"close": 20.84, "prev_close": 20.0, "ask1_price": 20.85, "ask1_vol": 150, "pct_chg": 4.2, "time": "09:35:05"}},
        now_ts=105.0,
        now_cst=dt,
    )
    assert len(r2["signals"]) == 0
    sigs = store.get_signals_by_date("2026-12-07")
    assert len(sigs) == 1
    assert sigs[0]["sim_fill_price"] == 20.85
    assert sigs[0]["unfillable"] is False

    # Tick 3: dips to +0.2% -> UPGRADES to RED
    r3 = mon.process_batch_quotes(
        {"002261": {"close": 20.04, "prev_close": 20.0, "ask1_price": 20.05, "ask1_vol": 300, "pct_chg": 0.2, "time": "09:36:00"}},
        now_ts=160.0,
        now_cst=dt,
    )
    assert len(r3["signals"]) == 1
    assert r3["signals"][0]["color"] == "RED"

    # Tick 4: bounces to +2.0% (YELLOW) -> downgrade must NOT re-spam; also test unfillable on limit-up ask1_vol=0
    r4 = mon.process_batch_quotes(
        {"002261": {"close": 22.00, "prev_close": 20.0, "ask1_price": 0.0, "ask1_vol": 0, "pct_chg": 10.0, "time": "09:36:05"}},
        now_ts=165.0,
        now_cst=dt,
    )
    assert len(r4["signals"]) == 0
    sigs_after = store.get_signals_by_date("2026-12-07")
    red_sig = [s for s in sigs_after if s["color"] == "RED"][0]
    assert red_sig["unfillable"] is True

    # 5. WebhookNotifier config validation & persistence
    saved_cfg = notifier.save_config(WebhookConfig(enabled=True, provider="feishu", url="https://open.feishu.cn/open-apis/bot/v2/hook/demo", min_color="YELLOW"))
    assert saved_cfg.enabled is True
    assert notifier.get_config().provider == "feishu"
    with pytest.raises(ValueError):
        notifier.save_config(WebhookConfig(enabled=True, provider="feishu", url="ftp://bad-scheme.example"))


def test_v2_sprint2_api_endpoints():
    """Sprint 2 REST endpoints: intraday state, chart with 3-color bands + surge replay, and webhook config."""
    client = TestClient(app)

    r_state = client.get("/api/v2/intraday/state")
    assert r_state.status_code == 200
    st = r_state.json()
    assert "phase" in st
    assert "signals" in st
    assert "surges" in st

    r_chart = client.get("/api/v2/intraday/chart/600611?source=sample")
    assert r_chart.status_code == 200
    ch = r_chart.json()
    assert ch["symbol"] == "600611"
    assert len(ch["ticks"]) >= 30
    assert "price_levels" in ch
    assert ch["price_levels"]["red_max"] > 0
    assert isinstance(ch["surges"], list)

    r_wh_get = client.get("/api/v2/webhook/config")
    assert r_wh_get.status_code == 200
    orig_cfg = r_wh_get.json()

    r_wh_bad = client.post(
        "/api/v2/webhook/config",
        json={"enabled": True, "provider": "feishu", "url": "invalid-url", "min_color": "YELLOW"},
    )
    assert r_wh_bad.status_code == 400

    # Save disabled config cleanly and restore
    r_wh_ok = client.post("/api/v2/webhook/config", json=orig_cfg)
    assert r_wh_ok.status_code == 200


def test_v2_sprint3_exit_advisor_and_settlement(tmp_path):
    """Sprint 3: X3 post-buy exit rules (with T+1 lock), T+1/3/5 settlement & 4D win-rate analytics."""
    import pandas as pd
    from mzxstock.accumulator.exit_advisor import evaluate_position_exit
    from mzxstock.accumulator.settler import build_winrate_analytics, settle_pending_signals
    from mzxstock.accumulator.store import AccumulatorStore

    # 1. X3 Exit Advisor rule coverage
    kdf = pd.DataFrame(
        [
            {"date": "2026-12-01", "open": 10.0, "high": 10.2, "low": 9.8, "close": 10.0},
            {"date": "2026-12-02", "open": 10.1, "high": 10.5, "low": 10.0, "close": 10.2},
            {"date": "2026-12-03", "open": 10.2, "high": 10.4, "low": 10.0, "close": 10.1},
            {"date": "2026-12-04", "open": 10.1, "high": 10.3, "low": 9.9, "close": 10.1},
            {"date": "2026-12-05", "open": 10.1, "high": 10.3, "low": 10.0, "close": 10.2},
            {"date": "2026-12-08", "open": 10.2, "high": 10.3, "low": 9.9, "close": 10.1},
        ]
    )
    base_pos = {"symbol": "002261", "name": "拓维信息", "buy_date": "2026-12-01", "buy_price": 10.0, "stop_loss_pct": -7.5, "max_hold_days": 5, "peak_price": 10.0}

    # HARD_STOP (-8.0% <= -7.5%)
    adv_sl = evaluate_position_exit(base_pos, kdf, live_quote={"close": 9.2, "high": 9.9, "prev_close": 10.0}, today_str="2026-12-08")
    assert adv_sl["action_code"] == "HARD_STOP"
    assert adv_sl["severity"] == "HIGH"

    # BOMBED_LIMIT_UP (intraday hit +10% limit up at 11.11, faded to 10.40 -> >3.5% drop from high)
    adv_bomb = evaluate_position_exit(base_pos, kdf.iloc[:2], live_quote={"close": 10.40, "high": 11.11, "prev_close": 10.10}, today_str="2026-12-03")
    assert adv_bomb["action_code"] == "BOMBED_LIMIT_UP"

    # TRAILING_PROFIT (peak 11.50 = +15%, now 10.80 -> -6.09% from peak)
    adv_trail = evaluate_position_exit({**base_pos, "peak_price": 11.50}, kdf.iloc[:2], live_quote={"close": 10.80, "high": 11.00, "prev_close": 11.20}, today_str="2026-12-03")
    assert adv_trail["action_code"] == "TRAILING_PROFIT"

    # NEXT_DAY_SURGE_TRIM (T+1, +7%)
    adv_trim = evaluate_position_exit(base_pos, kdf.iloc[:2], live_quote={"close": 10.70, "high": 10.75, "prev_close": 10.0}, today_str="2026-12-03")
    assert adv_trim["action_code"] == "NEXT_DAY_SURGE_TRIM"

    # TIME_STOP (held 5 trading days, +1%)
    adv_time = evaluate_position_exit(base_pos, kdf, live_quote={"close": 10.10, "high": 10.20, "prev_close": 10.20}, today_str="2026-12-08")
    assert adv_time["action_code"] == "TIME_STOP"

    # A-share T+1 lock when bought today
    adv_t0 = evaluate_position_exit({**base_pos, "buy_date": "2026-12-08"}, kdf, live_quote={"close": 10.80, "high": 10.90, "prev_close": 10.10}, today_str="2026-12-08")
    assert adv_t0["is_t0_locked"] is True
    assert "T+1锁仓" in adv_t0["action_label"]

    # 2. Settlement engine (uses 5s sim_fill_price & excludes unfillable)
    store = AccumulatorStore(tmp_path / "sprint3.db")
    s1 = store.insert_intraday_signal(
        date="2026-12-01", trigger_time="09:45:00", symbol="002261", name="拓维信息",
        strategy_id="01_first_yin", tier="BUYABLE", color="RED", trigger_price=10.00,
        has_surge=True, quadrant="-+",
    )
    store.update_signal_sim_fill(s1, 10.20, unfillable=False)

    s2 = store.insert_intraday_signal(
        date="2026-12-01", trigger_time="10:05:00", symbol="002261", name="拓维信息",
        strategy_id="01_first_yin", tier="BUYABLE", color="GREEN", trigger_price=10.50,
        has_surge=False, quadrant="--",
    )
    store.update_signal_sim_fill(s2, 11.00, unfillable=True)

    settle_df = pd.DataFrame(
        [
            {"date": "2026-12-01", "high": 10.5, "low": 9.9, "close": 10.1},
            {"date": "2026-12-02", "high": 11.2, "low": 10.1, "close": 11.22},  # T+1: (11.22-10.20)/10.20 = +10.0%
            {"date": "2026-12-03", "high": 11.8, "low": 10.5, "close": 11.00},
            {"date": "2026-12-04", "high": 12.24, "low": 10.6, "close": 11.73},  # T+3: +15.0%
            {"date": "2026-12-05", "high": 11.9, "low": 10.0, "close": 11.20},
            {"date": "2026-12-08", "high": 11.5, "low": 9.69, "close": 10.71},  # T+5: +5.0%, max_hi=12.24(+20%), min_lo=9.69(-5%)
        ]
    )
    res = settle_pending_signals(store, lambda _sym: settle_df)
    assert res["checked"] == 2
    assert res["updated"] == 1
    assert res["unfillable_skipped"] == 1
    assert res["fully_settled"] == 2

    all_sigs = store.get_all_signals(days=365)
    sig_ok = [s for s in all_sigs if s["id"] == s1][0]
    sig_unfill = [s for s in all_sigs if s["id"] == s2][0]
    assert sig_ok["ret_t1"] == 10.0
    assert sig_ok["ret_t3"] == 15.0
    assert sig_ok["ret_t5"] == 5.0
    assert sig_ok["max_gain_t5"] == 20.0
    assert sig_ok["max_dd_t5"] == -5.0
    assert sig_ok["settled"] is True
    assert sig_unfill["settled"] is True
    assert sig_unfill["ret_t1"] is None

    # 3. 4D win-rate analytics & tuning advice
    an = build_winrate_analytics(all_sigs, horizon="t3")
    assert an["overall"]["count"] == 1
    assert an["overall"]["unfillable_count"] == 1
    assert an["overall"]["win_rate_pct"] == 100.0
    assert an["tuning_advice"][0]["level"] == "INFO"  # < 10 samples -> accumulation notice

    # Synthetic 12-sample batch triggers statistical RED vs GREEN & surge advice
    synth = []
    for i in range(6):
        synth.append({"color": "RED", "has_surge": True, "quadrant": "-+", "tier": "BUYABLE", "unfillable": False, "ret_t3": 8.0, "max_gain_t5": 12.0, "max_dd_t5": -2.0})
    for i in range(6):
        synth.append({"color": "GREEN", "has_surge": False, "quadrant": "--", "tier": "OPTIONAL", "unfillable": False, "ret_t3": -4.0, "max_gain_t5": 2.0, "max_dd_t5": -7.0})
    an_full = build_winrate_analytics(synth, horizon="t3")
    assert an_full["overall"]["win_rate_pct"] == 50.0
    titles = [a["title"] for a in an_full["tuning_advice"]]
    assert any("红档胜率" in t for t in titles)
    assert any("资金猛拉" in t for t in titles)
    assert any("退潮冰点" in t for t in titles)


def test_v2_sprint3_api_endpoints():
    """Sprint 3 REST API lifecycle: open/list/close/delete position, run settlement, and fetch analytics."""
    client = TestClient(app)

    # Open position
    r_open = client.post(
        "/api/v2/positions",
        json={"symbol": "600611", "name": "大众交通", "buy_price": 10.5, "buy_date": "2026-12-01", "stop_loss_pct": -7.5},
    )
    assert r_open.status_code == 200
    pos_id = r_open.json()["id"]

    try:
        # List positions with sample source -> includes evaluated exit_advice
        r_list = client.get("/api/v2/positions?source=sample")
        assert r_list.status_code == 200
        plist = r_list.json()
        found = [p for p in plist["open_positions"] if p["id"] == pos_id]
        assert len(found) == 1
        assert "exit_advice" in found[0]
        assert "action_code" in found[0]["exit_advice"]

        # Close position
        r_close = client.post(
            f"/api/v2/positions/{pos_id}/close",
            json={"close_price": 11.55, "close_reason": "测试止盈"},
        )
        assert r_close.status_code == 200

        # Analytics & settlement endpoints
        r_an = client.get("/api/v2/analytics?horizon=t3&days=90")
        assert r_an.status_code == 200
        an = r_an.json()
        assert "overall" in an
        assert "slices" in an
        assert "by_color" in an["slices"]
        assert "tuning_advice" in an

        r_set = client.post("/api/v2/settlement/run")
        assert r_set.status_code == 200
        assert "checked" in r_set.json()
    finally:
        # Clean up test record from local DB
        client.delete(f"/api/v2/positions/{pos_id}")


def test_ths_primary_kline_intraday_profile_and_fallback(tmp_path, monkeypatch):
    """THS (10jqka) primary parsers for qfq K-line, 1m intraday, and F10 profile + automatic fallback."""
    from mzxstock.data.tencent_provider import TencentProvider

    p = TencentProvider(cache_dir=tmp_path / "ths_primary")

    class _FakeResp:
        def __init__(self, text: str, status_code: int = 200):
            self.text = text
            self.status_code = status_code
            self.encoding = "utf-8"

        def json(self):
            import json
            return json.loads(self.text)

    def _fake_get(url, timeout=8, extra_headers=None):
        if "/v6/line/hs_002261/01/last.js" in url:
            return _FakeResp(
                'quotebridge_v6_line_hs_002261_01_last({"data":"'
                "20261208,30.00,31.00,29.50,30.50,100000000,3050000000,12.50,,;"
                "20261209,30.50,33.55,30.20,33.55,150000000,4800000000,18.20,,;"
                '20261210,33.00,34.50,31.20,32.01,200000000,6400000000,22.10,,"})'
            )
        if "/v6/line/hs_002261/01/today.js" in url:
            return _FakeResp(
                'quotebridge_v6_line_hs_002261_01_today({"hs_002261":{"1":"20261211","7":"31.29","8":"31.58","9":"28.81","11":"28.81","13":243000000,"1968584":"21.27"}})'
            )
        if "/v6/time/hs_002261/last.js" in url:
            return _FakeResp(
                'quotebridge_v6_time_hs_002261_last({"hs_002261":{"date":"20261211","pre":"32.01","data":"0930,31.29,102964407,31.290,3290600;0931,30.69,226875160,31.179,7288200"}})'
            )
        if "/002261/company.html" in url:
            return _FakeResp("<span>所属地域：</span><span>湖南省</span><span>所属申万行业：</span><span>计算机 — 软件开发</span>")
        if "/002261/concept.html" in url:
            return _FakeResp('<td class="gnName"><a href="#">华为昇腾</a></td><td class="gnName">人工智能</td>')
        if "qt.gtimg.cn" in url:
            return _FakeResp("")
        raise RuntimeError(f"unexpected url {url}")

    monkeypatch.setattr(p, "_gentle_get", _fake_get)

    # 1. THS primary daily K-line + today.js overlay
    df = p.get_kline("002261", days=30)
    assert len(df) == 4
    assert df.iloc[-1]["date"] == "2026-12-11"
    assert df.iloc[-1]["close"] == 28.81
    assert df.iloc[-1]["volume"] == 2430000.0  # shares / 100 -> hands
    assert df.iloc[-1]["turnover_rate"] == 21.27
    assert df.iloc[-1]["pct_chg"] == -10.0

    # 2. THS primary 1-min intraday
    intra = p.get_intraday("002261")
    assert intra["data_source"] == "同花顺分时"
    assert intra["date"] == "2026-12-11"
    assert intra["prev_close"] == 32.01
    assert len(intra["ticks"]) == 2
    assert intra["ticks"][0]["time"] == "09:30"
    assert intra["ticks"][0]["volume"] == 32906  # hands

    # 3. THS primary F10 profile & concepts
    prof = p.get_stock_profile("002261")
    assert prof["f10_source"] == "同花顺F10"
    assert prof["region"] == "湖南省"
    assert prof["industry"] == "计算机"
    assert prof["sub_industry"] == "软件开发"
    assert prof["concepts"] == ["华为昇腾", "人工智能"]


def test_kline_trainer_integration():
    """Integrated K线双盲训练 v2.3 tab, /trainer SAMEORIGIN framing, universe bundle, and proxy validation."""
    client = TestClient(app)

    # 1. Left-nav tab & iframe container present in main index
    home = client.get("/")
    assert home.status_code == 200
    assert home.headers.get("x-frame-options") == "DENY"
    assert 'id="tab-trainer"' in home.text
    assert 'id="panel-trainer"' in home.text
    assert 'data-src="/trainer"' in home.text

    # 2. /trainer page serves SAMEORIGIN and wires backend proxy endpoints
    tr = client.get("/trainer")
    assert tr.status_code == 200
    assert tr.headers.get("x-frame-options") == "SAMEORIGIN"
    assert "/api/trainer/universe.js" in tr.text
    assert "/api/trainer/daily/" in tr.text
    assert "/api/trainer/intraday/" in tr.text

    # 3. Universe bundle serves valid JS with 5,580 stocks
    u = client.get("/api/trainer/universe.js")
    assert u.status_code == 200
    assert u.text.startswith("window.__TRAINER_RAW__ = {")
    assert '"bj920000"' in u.text

    # 4. Strict symbol/day validation rejects invalid inputs
    assert client.get("/api/trainer/daily/badcode").status_code == 400
    assert client.get("/api/trainer/intraday/sz002261?day=bad-date&period=61").status_code == 400
    assert client.get("/api/trainer/sina-min/badcode?scale=1").status_code == 400


def test_rate_limit_exemptions_and_bucket_isolation(monkeypatch):
    """5s intraday state polling and trainer bursts must never trigger HTTP 429 on main APIs."""
    from mzxstock.web.app import _rate_buckets

    _rate_buckets.clear()
    monkeypatch.setenv("MZXSTOCK_RATE_LIMIT_PER_MIN", "3")
    client = TestClient(app)

    # Zero-upstream polling endpoints never consume rate-limit quota
    for _ in range(10):
        assert client.get("/api/v2/intraday/state").status_code == 200
        assert client.get("/api/cache/status").status_code == 200

    # Trainer requests use isolated bucket and do not exhaust main bucket
    for _ in range(10):
        assert client.get("/api/trainer/daily/badcode").status_code == 400

    # Main endpoint still has its full quota (3 requests)
    for _ in range(3):
        assert client.post("/api/scan", json={"source": "sample"}).status_code == 200
    assert client.post("/api/scan", json={"source": "sample"}).status_code == 429
    _rate_buckets.clear()


def test_package_a_board_regex_mini_and_historical_intraday():
    """Package A: concept board regex accepts alphanumeric codes, /mini & /intraday-day work."""
    from mzxstock.web.app import BOARD_CODE_RE

    assert BOARD_CODE_RE.fullmatch("pt020101")
    assert BOARD_CODE_RE.fullmatch("bk0912345")
    assert BOARD_CODE_RE.fullmatch("gn88551234")
    assert not BOARD_CODE_RE.fullmatch("../../etc")

    client = TestClient(app)
    r_mini = client.get("/api/stock/600611/mini?source=sample")
    assert r_mini.status_code == 200
    mini = r_mini.json()
    assert mini["symbol"] == "600611"
    assert len(mini["kline5"]) == 5
    assert "ticks" in mini["intraday"]

    r_day = client.get("/api/stock/600611/intraday-day?date=2026-12-01&source=sample")
    assert r_day.status_code == 200
    day_data = r_day.json()
    assert day_data["date"] == "2026-12-01"
    assert day_data["is_historical"] is True
    assert client.get("/api/stock/600611/intraday-day?date=bad-date&source=sample").status_code == 400


def test_package_b_search_enriched_holdings_and_backtest_tasks():
    """Package B: stock autocomplete search, enriched holdings view, and persisted backtest tasks."""
    client = TestClient(app)

    # 1. Stock search by Chinese name & code
    r_s = client.get("/api/stocks/search?q=拓维")
    assert r_s.status_code == 200
    items = r_s.json()["items"]
    assert any(x["symbol"] == "002261" for x in items)

    # 2. Enriched holdings view
    r_h = client.get("/api/holdings/enriched?source=sample")
    assert r_h.status_code == 200
    hd = r_h.json()
    assert "open_positions" in hd and "closed_positions" in hd

    # 3. Persisted backtest task lifecycle
    r_bt = client.post(
        "/api/backtest/tasks",
        json={"source": "sample", "strategy_id": "01_first_yin", "strategy_name": "① 龙头首阴"},
    )
    assert r_bt.status_code == 200
    task = r_bt.json()
    assert task["status"] == "DONE"
    assert task["progress_pct"] == 100
    assert task["summary"]["pool_size"] >= 1

    r_list = client.get("/api/backtest/tasks")
    assert r_list.status_code == 200
    assert any(t["id"] == task["id"] for t in r_list.json()["items"])

    r_det = client.get(f"/api/backtest/tasks/{task['id']}")
    assert r_det.status_code == 200
    assert "report" in r_det.json()["result"]


def test_package_c_voting_paper_trading_and_catalog():
    """Package C: 10-model parallel voting Top 5, AI virtual paper trading, and 43-strategy catalog."""
    client = TestClient(app)

    # 1. 10-model voting
    r_v = client.post("/api/v2/voting/run", json={"source": "sample"})
    assert r_v.status_code == 200
    vd = r_v.json()
    assert len(vd["models"]) == 10
    assert len(vd["top5"]) >= 1
    assert "/10" in vd["top5"][0]["votes_label"]

    r_vl = client.get("/api/v2/voting/latest")
    assert r_vl.status_code == 200
    assert r_vl.json()["latest"] is not None

    # 2. AI virtual paper trading cycle & reports
    r_p = client.post("/api/v2/paper/run", json={"source": "sample"})
    assert r_p.status_code == 200
    pd = r_p.json()
    assert len(pd["report"]["scoreboard"]) == 10

    r_pr = client.get("/api/v2/paper/reports")
    assert r_pr.status_code == 200
    assert r_pr.json()["latest"] is not None

    # 3. Complete strategy knowledge catalog
    r_cat = client.get("/api/strategies/catalog")
    assert r_cat.status_code == 200
    cat = r_cat.json()
    assert cat["total"] >= 36
    assert len(cat["items"]) == cat["total"]


def test_package_d_news_engine_and_daily_review(tmp_path):
    """Package D: 4-layer news engine (match/grade/dedup/cooldown/noise) + daily review + UI tabs."""
    from mzxstock.news import NewsEngine, NewsPrefs

    eng = NewsEngine(tmp_path / "news_cache")
    eng.save_prefs(NewsPrefs(enable_chain=True, custom_keywords=["华为", "算力"]))
    raw = [
        {
            "id": "n1",
            "source": "同花顺快讯",
            "title": "拓维信息签署重大合同，业绩预增超预期",
            "digest": "拓维信息公告签署重大合同",
            "time": "2026-12-14 09:30:00",
            "url": "https://example.com/1",
            "stock_codes": ["002261"],
            "is_important_src": True,
        },
        {
            "id": "n1_dup",
            "source": "新浪财经",
            "title": "拓维信息签署重大合同，业绩预增超预期！",
            "digest": "重复快讯应被去重合并",
            "time": "2026-12-14 09:31:00",
            "url": "",
            "stock_codes": ["002261"],
            "is_important_src": False,
        },
        {
            "id": "n2_p0_2nd",
            "source": "同花顺快讯",
            "title": "拓维信息核心技术突破发布新一代昇腾产品",
            "digest": "同股第二条P0应触发24h频控标记",
            "time": "2026-12-14 10:00:00",
            "url": "",
            "stock_codes": ["002261"],
            "is_important_src": True,
        },
        {
            "id": "n3_noise",
            "source": "广告",
            "title": "限时优惠点击领取免费诊股",
            "digest": "广告推广免责声明",
            "time": "2026-12-14 10:05:00",
            "url": "",
            "stock_codes": [],
            "is_important_src": False,
        },
        {
            "id": "n4_chain",
            "source": "同花顺快讯",
            "title": "海外光模块CPO需求持续放量，行业研报看好",
            "digest": "CPO光模块受益算力产业链",
            "time": "2026-12-14 10:20:00",
            "url": "",
            "stock_codes": [],
            "is_important_src": False,
        },
    ]
    feed = eng.build_news_feed(
        holdings=[{"symbol": "002261", "name": "拓维信息"}],
        hot_stocks=[{"symbol": "600611", "name": "大众交通", "sector": "算力"}],
        hot_industries=["算力"],
        raw_override=raw,
    )
    # Noise filtered & duplicate merged -> 3 items remain
    assert feed["counts"]["total"] == 3
    assert feed["counts"]["p0"] == 2
    by_id = {x["id"]: x for x in feed["items"]}
    assert by_id["n1"]["is_holding_hit"] is True
    assert by_id["n1"]["level"] == "P0"
    assert by_id["n1"]["sentiment"] == "利好"
    assert by_id["n1"]["merged_count"] == 2
    assert by_id["n2_p0_2nd"]["cooled_down"] is True
    assert any("CPO" in c for c in by_id["n4_chain"]["matched_chains"])

    # API routes & UI wiring
    client = TestClient(app)
    r_nf = client.get("/api/news/feed?source=sample")
    assert r_nf.status_code == 200
    assert r_nf.json()["counts"]["total"] >= 1
    assert len(r_nf.json()["ticker"]) >= 1

    r_np = client.get("/api/news/prefs")
    assert r_np.status_code == 200
    r_save = client.post("/api/news/prefs", json=r_np.json())
    assert r_save.status_code == 200 and r_save.json()["ok"] is True

    r_rev = client.get("/api/review/daily?source=sample")
    assert r_rev.status_code == 200
    rev = r_rev.json()
    assert "strategy_review" in rev and "market_review" in rev

    html = client.get("/").text
    assert 'id="home-news-ticker"' in html
    assert 'id="tab-news"' in html and 'id="panel-news"' in html
    assert 'id="tab-review"' in html and 'id="panel-review"' in html
    assert 'id="tab-holdings"' in html and 'id="panel-holdings"' in html


def test_multi_board_full_market_ths_pool_and_touched_mode(monkeypatch):
    """Multi-board scan supports touched (含炸板), eq/gte, ST/BJ filtering, and THS daily pool aggregation."""
    import pandas as pd
    from mzxstock.strategy.anomaly import detect_recent_multi_board
    from mzxstock.web.app import _tencent_provider

    # 1. Unit check: touched vs limit_up and eq vs gte
    df = pd.DataFrame(
        [
            {"date": "2026-12-01", "open": 10.0, "high": 10.2, "low": 9.9, "close": 10.0, "volume": 1000},
            {"date": "2026-12-02", "open": 10.0, "high": 11.0, "low": 10.0, "close": 11.0, "volume": 2000},  # sealed LU
            {"date": "2026-12-03", "open": 11.0, "high": 12.1, "low": 10.8, "close": 11.2, "volume": 3000},  # bombed board!
            {"date": "2026-12-04", "open": 11.1, "high": 11.4, "low": 10.9, "close": 11.0, "volume": 1500},
            {"date": "2026-12-05", "open": 11.0, "high": 11.3, "low": 10.8, "close": 11.1, "volume": 1200},
        ]
    )
    assert detect_recent_multi_board(df, "600001", "测试股", window_days=5, min_boards=2, mode="limit_up") is None
    res_t = detect_recent_multi_board(df, "600001", "测试股", window_days=5, min_boards=2, mode="touched", match_op="eq")
    assert res_t is not None and res_t["boards_in_window"] == 2
    assert detect_recent_multi_board(df, "600001", "测试股", window_days=5, min_boards=3, mode="touched", match_op="eq") is None

    # 2. API check: THS daily pool aggregation counts full market without top-35 truncation
    monkeypatch.setattr(_tencent_provider, "get_recent_trading_dates", lambda n=10: ["20261211", "20261214", "20261215"][:n])
    monkeypatch.setattr(
        _tencent_provider,
        "get_market_snapshot",
        lambda: [
            {"symbol": "600343", "name": "航天动力", "close": 14.84, "pct_chg": -1.2, "speed": 0.0, "amplitude_pct": 4.2, "turnover_rate": 6.5, "float_mcap": 94.0, "main_net_inflow_yi": -0.2, "pct_5d": -3.0, "pct_10d": 12.0, "pct_20d": 18.0},
            {"symbol": "000001", "name": "ST测试", "close": 5.0, "pct_chg": 5.0, "speed": 0.0, "amplitude_pct": 5.0, "turnover_rate": 3.0, "float_mcap": 20.0, "main_net_inflow_yi": 0.1, "pct_5d": 10.0, "pct_10d": 15.0, "pct_20d": 15.0},
            {"symbol": "600171", "name": "上海贝岭", "close": 25.54, "pct_chg": 9.9, "speed": 0.0, "amplitude_pct": 8.0, "turnover_rate": 11.0, "float_mcap": 180.0, "main_net_inflow_yi": 1.2, "pct_5d": 22.0, "pct_10d": 32.0, "pct_20d": 35.0},
        ],
    )
    fake_pools = {
        "20261211": {
            "date": "20261211",
            "limit_up": [{"symbol": "600171", "name": "上海贝岭", "reason": "半导体芯片", "is_new": 0}, {"symbol": "000001", "name": "ST测试", "reason": "ST", "is_new": 0}],
            "open_limit": [{"symbol": "600343", "name": "航天动力", "reason": "商业航天", "is_new": 0}],
        },
        "20261214": {
            "date": "20261214",
            "limit_up": [{"symbol": "600343", "name": "航天动力", "reason": "液体火箭", "is_new": 0}, {"symbol": "600171", "name": "上海贝岭", "reason": "半导体芯片", "is_new": 0}, {"symbol": "000001", "name": "ST测试", "reason": "ST", "is_new": 0}],
            "open_limit": [],
        },
        "20261215": {
            "date": "20261215",
            "limit_up": [{"symbol": "600171", "name": "上海贝岭", "reason": "半导体芯片", "is_new": 0}],
            "open_limit": [],
        },
    }
    monkeypatch.setattr(_tencent_provider, "get_ths_daily_limit_pools", lambda d8: fake_pools[d8])
    monkeypatch.setattr(_tencent_provider, "get_ths_hot_meta_map", lambda: {})
    monkeypatch.setattr(_tencent_provider, "get_kline", lambda sym, days=35: df)

    client = TestClient(app)
    # touched + eq 2 + exclude ST -> only 600343 (1 bombed + 1 sealed = 2; 600171 has 3; 000001 is ST)
    r = client.get("/api/multi-board?window_days=3&min_boards=2&mode=touched&match_op=eq&exclude_st_bj=true")
    assert r.status_code == 200
    data = r.json()
    assert data["total"] == 1
    assert data["items"][0]["symbol"] == "600343"
    assert data["items"][0]["reason_placeholder"] == "液体火箭"
    assert data["items"][0]["board_dates"] == ["12-11(炸)", "12-14(封)"]

    # touched + gte 2 + exclude ST -> both 600171 (3 boards) and 600343 (2 boards)
    r2 = client.get("/api/multi-board?window_days=3&min_boards=2&mode=touched&match_op=gte&exclude_st_bj=true")
    assert r2.status_code == 200
    assert [x["symbol"] for x in r2.json()["items"]] == ["600171", "600343"]


def test_all_historical_b_points_preserved_and_archived(tmp_path):
    """All multi-wave historical B-points are preserved on K-line detail AND permanently archived in SQLite."""
    from mzxstock.accumulator.store import AccumulatorStore
    from mzxstock.web.app import _accumulator_store

    # 1. Multi-wave stock 600611 (大众交通) preserves BOTH Wave 1 and Wave 2 B-points
    sp = SampleDataProvider()
    df = sp.get_kline("600611")
    res, _ = analyze_stock(df, symbol="600611", name="大众交通", params=StrategyParams(), hot_rank=5)
    assert len(res.all_b_points) == 2
    assert [bp["buy_date"] for bp in res.all_b_points] == ["2025-02-20", "2025-03-21"]
    assert res.all_b_points[0]["ret_t3"] is not None
    assert res.all_b_points[0]["max_gain_t5"] is not None

    # 2. SQLite archive preserves ancient B-points forever without overwriting earlier dates
    store = AccumulatorStore(tmp_path / "bp_hist.db")
    store.upsert_b_points(
        [{"symbol": "600611", "name": "大众交通", "buy_date": "2024-11-08", "buy_day_num": 5, "buy_close": 9.5, "score": 88.0, "max_gain_t5": 12.4}],
        source="sample",
    )
    store.upsert_b_points(res.all_b_points, source="sample")
    archived = store.list_b_point_history(source="sample", symbol="600611")
    assert [x["buy_date"] for x in archived] == ["2025-03-21", "2025-02-20", "2024-11-08"]
    summary = store.get_b_point_history_summary(source="sample")
    assert summary["total"] == 3 and summary["distinct_symbols"] == 1

    # 3. API end-to-end: /api/scan archives all B-points, /api/b-points/history lists them,
    #    and /api/stock/600611 merges SQLite older B-points into b_point_history
    _accumulator_store.upsert_b_points(
        [{"symbol": "600611", "name": "大众交通", "buy_date": "2024-10-15", "buy_day_num": 4, "buy_close": 8.8, "score": 84.0}],
        source="sample",
    )
    client = TestClient(app)
    r_scan = client.post("/api/scan", json={"source": "sample"})
    assert r_scan.status_code == 200
    sd = r_scan.json()
    assert sd["b_point_archive_count"] >= 8

    r_hist = client.get("/api/b-points/history?source=sample")
    assert r_hist.status_code == 200
    hd = r_hist.json()
    assert hd["total"] >= 8

    r_det = client.post("/api/stock/600611", json={"source": "sample"})
    assert r_det.status_code == 200
    bph = r_det.json()["b_point_history"]
    bp_dates = [x["buy_date"] for x in bph]
    assert "2025-03-21" in bp_dates
    assert "2025-02-20" in bp_dates
    assert "2024-10-15" in bp_dates  # older archived B-point beyond current K-line window is still preserved!

    html = client.get("/").text
    assert 'id="pill-b-archive"' in html
    assert 'id="stock-bpoint-history"' in html


def test_sanxing_xincai_direct_3board_first_yin_and_leader_pool(tmp_path, monkeypatch):
    """Direct 3-board streak from origin_idx triggers Day-4 B-point (三星新材 603578) and merges into live pool."""
    import pandas as pd
    from mzxstock.data.tencent_provider import TencentProvider

    # 1. Exact 三星新材 (603578) K-line structure: quiet base -> 3 direct boards (1.78x origin) -> Day-4 first yin (-4.57%, amp 14.11%)
    rows = [
        {"date": "2026-12-10", "open": 7.77, "high": 7.97, "low": 7.71, "close": 7.90, "volume": 67000},
        {"date": "2026-12-11", "open": 7.80, "high": 8.03, "low": 7.72, "close": 8.03, "volume": 84000},
        {"date": "2026-12-14", "open": 8.05, "high": 8.16, "low": 7.92, "close": 8.00, "volume": 70000},
        {"date": "2026-12-15", "open": 7.92, "high": 8.05, "low": 7.76, "close": 7.76, "volume": 113000},
        {"date": "2026-12-16", "open": 7.68, "high": 7.76, "low": 7.40, "close": 7.40, "volume": 162000},
        {"date": "2026-12-17", "open": 7.56, "high": 8.14, "low": 7.53, "close": 8.14, "volume": 177000},  # Board 1 (origin ~1.78x)
        {"date": "2026-12-18", "open": 8.45, "high": 8.95, "low": 8.16, "close": 8.95, "volume": 500000},  # Board 2
        {"date": "2026-12-21", "open": 9.10, "high": 9.85, "low": 9.10, "close": 9.85, "volume": 520000},  # Board 3
        {"date": "2026-12-22", "open": 9.50, "high": 10.78, "low": 9.39, "close": 9.40, "volume": 313800}, # Day 4 First Yin!
    ]
    df = pd.DataFrame(rows)
    res, _ = analyze_stock(df, symbol="603578", name="三星新材", params=StrategyParams())
    assert res.status == "BUY_SIGNAL"
    assert res.signal is not None
    assert res.signal.consecutive_limit_ups == 3
    assert res.signal.buy_day_num == 4
    assert res.signal.buy_date == "2026-12-22"

    # Next day rebound (+8.51%, intraday limit-up 10.34): archived as 1-day-ago historical B-point with T+1 & max_gain_t5
    df_rebound = pd.concat(
        [df, pd.DataFrame([{"date": "2026-12-23", "open": 9.41, "high": 10.34, "low": 9.38, "close": 10.20, "volume": 262700}])],
        ignore_index=True,
    )
    res2, _ = analyze_stock(df_rebound, symbol="603578", name="三星新材", params=StrategyParams())
    assert res2.status == "EXPIRED_BUY"
    assert len(res2.all_b_points) == 1
    assert res2.all_b_points[0]["buy_date"] == "2026-12-22"
    assert res2.all_b_points[0]["ret_t1"] == 8.51
    assert res2.all_b_points[0]["max_gain_t5"] == 10.0

    # 2. get_recent_consecutive_leaders collects >=2 consecutive sealed limit-ups and skips ST/BJ/isolated 1-board
    tp = TencentProvider(cache_dir=tmp_path / "tp_cache")
    monkeypatch.setattr(tp, "get_recent_trading_dates", lambda n=10: ["20261217", "20261218", "20261221", "20261222"])
    pools = {
        "20261217": {"date": "20261217", "limit_up": [{"symbol": "603578", "name": "三星新材", "reason": "光伏玻璃", "is_new": 0}, {"symbol": "600001", "name": "单板股", "reason": "测试", "is_new": 0}]},
        "20261218": {"date": "20261218", "limit_up": [{"symbol": "603578", "name": "三星新材", "reason": "光伏玻璃", "is_new": 0}, {"symbol": "000002", "name": "ST测试", "reason": "ST", "is_new": 0}]},
        "20261221": {"date": "20261221", "limit_up": [{"symbol": "603578", "name": "三星新材", "reason": "光伏玻璃+低温玻璃", "is_new": 0}, {"symbol": "000002", "name": "ST测试", "reason": "ST", "is_new": 0}]},
        "20261222": {"date": "20261222", "limit_up": [{"symbol": "600001", "name": "单板股", "reason": "隔日单板非连板", "is_new": 0}]},
    }
    monkeypatch.setattr(tp, "get_ths_daily_limit_pools", lambda d8: pools[d8])
    leaders = tp.get_recent_consecutive_leaders(window_days=4, min_consec=2, limit=20)
    assert [x.symbol for x in leaders] == ["603578"]
    assert leaders[0].sector == "连板龙池·3连板"
    assert tp.get_consec_leader_reason_map()["603578"] == "光伏玻璃+低温玻璃"


def test_broker_style_realtime_quote_ttl_kline_overlay_and_tick_api(tmp_path, monkeypatch):
    """
    Regression test for 太极股份 (002368) -4.92% stale intraday display & broker-style live synthesis:
    1) Live quote TTL is 5s in market hours while historical/hot-list cache remains 10m (0 THS spam).
    2) Tier-1 get_kline overlays fresh live quote onto today's cached bar during market hours.
    3) POST /api/quotes/tick synthesizes live daily K-line bar + promotes intraday B-point + is rate-limit exempt.
    """
    import time
    import pandas as pd
    from mzxstock.data.tencent_provider import TencentProvider
    from mzxstock.web import app as web_app

    tp = TencentProvider(cache_dir=tmp_path / "live_tick_cache")
    monkeypatch.setattr(tp, "_is_market_hours", lambda now_cst=None: True)

    # 1. Tiered TTL isolation during market hours
    now_ts = time.time()
    assert tp._is_cache_fresh(now_ts - 3.0, intraday=True) is True
    assert tp._is_cache_fresh(now_ts - 6.5, intraday=True) is False
    assert tp._is_cache_fresh(now_ts - 22.0, intraday=True, ttl_seconds=30.0) is True
    assert tp._is_cache_fresh(now_ts - 35.0, intraday=True, ttl_seconds=30.0) is False
    assert tp._is_cache_fresh(now_ts - 500.0, intraday=False) is True  # 10m history/hot-list unaffected

    # 2. Tier-1 cached K-line stuck at -4.92% gets overlaid by fresh <5s live quote (-6.41%) with 0 THS calls
    stale_bars = [
        {"date": "2026-12-21", "open": 18.0, "high": 18.5, "low": 17.8, "close": 18.20, "volume": 500000, "pct_chg": 1.1, "turnover_rate": 8.1},
        {"date": "2026-12-22", "open": 18.3, "high": 19.2, "low": 18.2, "close": 19.02, "volume": 620000, "pct_chg": 4.51, "turnover_rate": 9.9},
        {"date": "2026-12-23", "open": 18.5, "high": 18.6, "low": 18.05, "close": 18.08, "volume": 410000, "pct_chg": -4.92, "turnover_rate": 6.6},
    ]
    tp._write_cache("kline_ths_sz002368", stale_bars)
    monkeypatch.setattr(
        tp,
        "get_realtime_quote",
        lambda sym, bypass_cache=False: {
            "symbol": "002368",
            "name": "太极股份",
            "date": "2026-12-23",
            "time": "14:12:08",
            "open": 18.50,
            "high": 18.60,
            "low": 17.65,
            "close": 17.80,
            "prev_close": 19.02,
            "volume": 850000.0,
            "pct_chg": -6.41,
            "turnover_rate": 13.68,
        },
    )
    monkeypatch.setattr(
        tp,
        "_get_kline_ths",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("Must not re-fetch THS history on Tier-1 hit")),
    )
    df_live = tp.get_kline("002368", days=30)
    assert float(df_live.iloc[-1]["pct_chg"]) == -6.41
    assert float(df_live.iloc[-1]["close"]) == 17.80
    assert float(df_live.iloc[-1]["low"]) == 17.65

    # 3. POST /api/quotes/tick synthesizes live daily bar & promotes intraday B-point when amplitude crosses 4%
    base_rows = [
        {"date": "2026-12-10", "open": 7.77, "high": 7.97, "low": 7.71, "close": 7.90, "volume": 67000, "pct_chg": 0.5, "turnover_rate": 3.0},
        {"date": "2026-12-11", "open": 7.80, "high": 8.03, "low": 7.72, "close": 8.03, "volume": 84000, "pct_chg": 1.65, "turnover_rate": 3.5},
        {"date": "2026-12-14", "open": 8.05, "high": 8.16, "low": 7.92, "close": 8.00, "volume": 70000, "pct_chg": -0.37, "turnover_rate": 3.1},
        {"date": "2026-12-15", "open": 7.92, "high": 8.05, "low": 7.76, "close": 7.76, "volume": 113000, "pct_chg": -3.0, "turnover_rate": 4.2},
        {"date": "2026-12-16", "open": 7.68, "high": 7.76, "low": 7.40, "close": 7.40, "volume": 162000, "pct_chg": -4.64, "turnover_rate": 5.5},
        {"date": "2026-12-17", "open": 7.56, "high": 8.14, "low": 7.53, "close": 8.14, "volume": 177000, "pct_chg": 10.0, "turnover_rate": 6.1},
        {"date": "2026-12-18", "open": 8.45, "high": 8.95, "low": 8.16, "close": 8.95, "volume": 500000, "pct_chg": 9.95, "turnover_rate": 14.2},
        {"date": "2026-12-21", "open": 9.10, "high": 9.85, "low": 9.10, "close": 9.85, "volume": 520000, "pct_chg": 10.06, "turnover_rate": 15.0},
        # Initially morning narrow dip (-1.2%, amp 1.8% < 4.0% -> not yet B-point)
        {"date": "2026-12-22", "open": 9.80, "high": 9.86, "low": 9.68, "close": 9.73, "volume": 120000, "pct_chg": -1.22, "turnover_rate": 5.0},
    ]
    tp._write_cache("kline_ths_sh603578", base_rows)
    monkeypatch.setattr(
        tp,
        "get_realtime_quotes_batch",
        lambda syms, bypass_cache=False: {
            "603578": {
                "symbol": "603578",
                "name": "三星新材",
                "date": "2026-12-22",
                "time": "10:36:15",
                "open": 9.80,
                "high": 10.12,
                "low": 9.35,
                "close": 9.42,
                "prev_close": 9.85,
                "volume": 315000.0,
                "pct_chg": -4.37,
                "turnover_rate": 12.8,
                "float_mcap": 17.5,
                "total_mcap": 17.5,
            }
        },
    )
    monkeypatch.setattr(web_app, "_tencent_provider", tp)

    web_app._rate_buckets.clear()
    monkeypatch.setenv("MZXSTOCK_RATE_LIMIT_PER_MIN", "3")
    client = TestClient(app)

    tick_req = {
        "source": "live",
        "items": [{"symbol": "603578", "name": "三星新材", "sector": "连板龙池·3连板"}],
        "selected_symbol": "603578",
        "selected_name": "三星新材",
        "selected_sector": "连板龙池·3连板",
        "include_intraday": False,
    }
    # Exempt from rate limit even across 6 rapid ticks under limit=3
    last_resp = None
    for _ in range(6):
        r = client.post("/api/quotes/tick", json=tick_req)
        assert r.status_code == 200
        last_resp = r.json()
    web_app._rate_buckets.clear()

    assert last_resp["counts"]["BUY_SIGNAL"] == 1
    assert last_resp["items"][0]["latest_pct_chg"] == -4.37
    assert last_resp["items"][0]["status"] == "BUY_SIGNAL"
    sel = last_resp["selected"]
    assert sel["symbol"] == "603578"
    assert sel["last_bar"]["close"] == 9.42
    assert sel["last_bar"]["low"] == 9.35
    assert sel["last_bar"]["pct_chg"] == -4.37
    assert sel["last_bar"]["ma5"] > 0
    assert sel["analysis"]["status"] == "BUY_SIGNAL"
