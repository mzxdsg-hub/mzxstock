"""Command-line interface for daily 龙头首阴 screening, backtesting, and launching the web UI."""

from __future__ import annotations

import argparse
import sys

from mzxstock.backtest.engine import run_backtest
from mzxstock.config import BacktestParams, StrategyParams
from mzxstock.data.akshare_provider import AKShareProvider
from mzxstock.data.sample_data import SampleDataProvider
from mzxstock.data.tencent_provider import TencentProvider
from mzxstock.strategy.first_yin import analyze_stock


def _load_pool(source: str, top_n: int):
    if source == "live":
        provider = TencentProvider()
        try:
            hot = provider.get_hot_stocks(top_n=top_n)
        except Exception as exc:
            print(f"[提示] 腾讯财经拉取失败({exc})，切换至 AKShare...", file=sys.stderr)
            provider = AKShareProvider()
            hot = provider.get_hot_stocks(top_n=top_n)
        pool = []
        for s in hot:
            try:
                df = provider.get_kline(s.symbol, days=90)
                if not df.empty:
                    pool.append((s.symbol, s.name, s.sector, s.hot_rank, df))
            except Exception as exc:
                print(f"[警告] 拉取 {s.symbol} {s.name} K线失败: {exc}", file=sys.stderr)
        return pool
    else:
        provider = SampleDataProvider()
        hot = provider.get_hot_stocks(top_n=top_n)
        return [(s.symbol, s.name, s.sector, s.hot_rank, provider.get_kline(s.symbol)) for s in hot]


def cmd_scan(args: argparse.Namespace) -> None:
    params = StrategyParams(
        hot_rank_top_n=args.top_n,
        min_origin_vol_ratio=args.min_vol,
        max_origin_vol_ratio=args.max_vol,
        buy_window_start=args.buy_start,
        buy_window_end=args.buy_end,
        min_amplitude_pct=args.min_amp,
    )
    pool = _load_pool(args.source, params.hot_rank_top_n)
    results = []
    for symbol, name, sector, hot_rank, df in pool:
        res, _ = analyze_stock(df, symbol=symbol, name=name, params=params, sector=sector, hot_rank=hot_rank)
        results.append(res)

    order = {"BUY_SIGNAL": 0, "STRONG_CANDIDATE": 1, "CANDIDATE": 2, "EXPIRED_BUY": 3, "WATCH": 4, "FILTERED": 5}
    results.sort(key=lambda r: (order.get(r.status, 9), -(r.signal.score if r.signal else 0)))

    print(f"\n=== mzxstock 龙头首阴扫描结果 (数据源: {args.source}, 标的数: {len(results)}) ===")
    print(f"{'人气':<4} {'代码':<8} {'名称':<8} {'状态':<14} {'连板':<4} {'B点日':<6} {'评分':<6} {'建议仓位':<6} 摘要")
    print("-" * 105)
    for r in results:
        sig = r.signal
        consec = f"{sig.consecutive_limit_ups}板" if sig and sig.consecutive_limit_ups else "-"
        bday = f"第{sig.buy_day_num}日" if sig and sig.buy_day_num else "-"
        score = f"{sig.score:.1f}" if sig and sig.score else "-"
        pos = sig.suggested_position if sig else "-"
        print(
            f"#{r.hot_rank or '-':<3} {r.symbol:<8} {r.name:<8} {r.status_label:<14} "
            f"{consec:<4} {bday:<6} {score:<6} {pos:<6} {r.summary}"
        )


def cmd_backtest(args: argparse.Namespace) -> None:
    sp = StrategyParams(
        hot_rank_top_n=args.top_n,
        min_origin_vol_ratio=args.min_vol,
        max_origin_vol_ratio=args.max_vol,
        buy_window_start=args.buy_start,
        buy_window_end=args.buy_end,
        min_amplitude_pct=args.min_amp,
    )
    bp = BacktestParams(
        hold_days=args.hold_days,
        take_profit_pct=args.take_profit,
        stop_loss_pct=args.stop_loss,
        position_fraction=args.position,
    )
    pool = _load_pool(args.source, sp.hot_rank_top_n)
    report = run_backtest(pool, sp, bp)
    print(f"\n=== mzxstock 龙头首阴历史回测报告 (数据源: {args.source}) ===")
    print(
        f"总交易: {report.total_trades} 笔 | 胜率: {report.win_rate_pct}% | "
        f"盈亏比: {report.profit_loss_ratio} | 平均单笔: {report.avg_return_pct:+.2f}%"
    )
    print(
        f"累计收益: {report.total_return_pct:+.2f}% | 期末资金: {report.final_capital:,.2f} | "
        f"最大回撤: {report.max_drawdown_pct:.2f}%"
    )
    if report.by_buy_day:
        print("\n按买点出现日拆分（验证：越靠后风险越小）：")
        for s in report.by_buy_day:
            print(f"  启动第{s.buy_day_num}日: {s.trades}笔 | 胜率 {s.win_rate_pct}% | 均收益 {s.avg_return_pct:+.2f}%")
    if report.trades:
        print("\n交易明细：")
        for t in report.trades:
            print(
                f"  {t.buy_date} 买入 {t.symbol} {t.name}(第{t.buy_day_num}日/{t.consecutive_limit_ups}板) "
                f"@ {t.entry_price:.2f} -> {t.exit_date} @ {t.exit_price:.2f} "
                f"({t.return_pct:+.2f}%, {t.exit_reason})"
            )


def cmd_serve(args: argparse.Namespace) -> None:
    import uvicorn

    uvicorn.run("mzxstock.web.app:app", host=args.host, port=args.port, reload=args.reload)


def main() -> None:
    parser = argparse.ArgumentParser(prog="mzxstock", description="A股龙头首阴量化选股与回测工具")
    sub = parser.add_subparsers(dest="command", required=True)

    for name, fn in (("scan", cmd_scan), ("backtest", cmd_backtest)):
        p = sub.add_parser(name)
        p.add_argument("--source", choices=["sample", "live"], default="sample", help="数据源：sample(内置样本) 或 live(AKShare实时)")
        p.add_argument("--top-n", type=int, default=30, help="人气排行前N名")
        p.add_argument("--min-vol", type=float, default=1.5, help="起点最低量比")
        p.add_argument("--max-vol", type=float, default=3.0, help="起点最高量比")
        p.add_argument("--buy-start", type=int, default=4, help="B点最早日")
        p.add_argument("--buy-end", type=int, default=7, help="B点最晚日")
        p.add_argument("--min-amp", type=float, default=4.0, help="B点最低振幅(%)")
        if name == "backtest":
            p.add_argument("--hold-days", type=int, default=4, help="持有交易日数")
            p.add_argument("--take-profit", type=float, default=20.0, help="止盈(%)")
            p.add_argument("--stop-loss", type=float, default=8.0, help="止损(%)")
            p.add_argument("--position", choices=["auto", "1/2", "1/3"], default="auto", help="仓位模式")
        p.set_defaults(func=fn)

    ps = sub.add_parser("serve", help="启动 Web 可视化看板")
    ps.add_argument("--host", default="127.0.0.1")
    ps.add_argument("--port", type=int, default=8000)
    ps.add_argument("--reload", action="store_true")
    ps.set_defaults(func=cmd_serve)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
