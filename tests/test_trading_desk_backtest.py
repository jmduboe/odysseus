"""Backtester: execution timing, stops, sizing caps, deposits/TWR,
benchmark, optimiser and data helpers -- on synthetic bars."""

from datetime import date, timedelta

import pytest

from src.trading_desk import backtest as bt


def days(n, start=date(2024, 1, 1)):
    out, d = [], start
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d.isoformat())
        d += timedelta(days=1)
    return out


def bars_from(closes, gap=None):
    """OHLC around each close; gap={i: open_price} forces an open."""
    out = []
    for i, (d, c) in enumerate(zip(days(len(closes)), closes)):
        o = (gap or {}).get(i, c)
        out.append({"date": d, "open": o, "high": max(o, c) * 1.001, "low": min(o, c) * 0.999,
                    "close": c, "volume": 1})
    return out


class OnDay(bt.Strategy):
    """Enter on the close of day `on`, stop `stop_pct` below, exit on day `off`."""
    name = "on_day"
    params = {"on": 5, "off": 10**9, "stop_pct": 10.0, "target_r": 0}

    def entry(self, i, bars, ind):
        return i == self.p["on"]

    def exit(self, i, bars, ind, pos):
        return i == self.p["off"]

    def initial_stop(self, i, bars, ind):
        return bars[i]["close"] * (1 - self.p["stop_pct"] / 100)


CFG = bt.Config(capital=1000, risk_pct=100, max_position_pct=100, slippage_pct=0)


def test_indicators_basic():
    assert bt.sma([1, 2, 3, 4], 2) == [None, 1.5, 2.5, 3.5]
    assert bt.highest([1, 3, 2], 2) == [None, 3, 3]
    r = bt.rsi([float(i) for i in range(30)], 14)
    assert r[13] is None and r[20] == 100.0


def test_signal_on_close_fills_next_open():
    closes = [100.0] * 5 + [100.0, 110.0, 110.0, 110.0, 110.0]
    res = bt.run(OnDay(on=5, off=8), {"X": bars_from(closes, gap={6: 105.0})}, CFG)
    t = res.trades[0]
    assert t.entry_date == days(10)[6] and t.entry == pytest.approx(105.0)   # day 6 open, not day 5 close
    assert t.exit_date == days(10)[9] and t.reason == "exit_signal"


def test_gap_through_stop_fills_at_open():
    closes = [100.0] * 6 + [100.0, 80.0, 80.0]
    res = bt.run(OnDay(on=5, stop_pct=10), {"X": bars_from(closes, gap={7: 70.0})}, CFG)
    t = res.trades[0]
    assert t.reason == "stop" and t.exit == pytest.approx(70.0)   # gapped below the 90 stop
    assert t.r_multiple < -1                                      # worse than 1R


def test_risk_cap_sizes_position():
    cfg = bt.Config(capital=1000, risk_pct=2, max_position_pct=100, slippage_pct=0)
    res = bt.run(OnDay(on=5, stop_pct=10), {"X": bars_from([100.0] * 12)}, cfg)
    p = res.open_positions[0]
    assert (p.entry - p.stop) * p.shares == pytest.approx(20, rel=1e-3)   # 2% of 1000


def test_position_cap_and_whole_shares():
    cfg = bt.Config(capital=1000, risk_pct=100, max_position_pct=25, slippage_pct=0, whole_shares=True)
    res = bt.run(OnDay(on=5), {"X": bars_from([30.0] * 12)}, cfg)
    assert res.open_positions[0].shares == 8          # floor(250 / 30)


def test_never_spends_more_than_cash():
    cfg = bt.Config(capital=100, risk_pct=100, max_position_pct=100, slippage_pct=0, fee_pct=1, max_positions=3)
    data = {s: bars_from([50.0] * 12) for s in ("A", "B", "C")}
    res = bt.run(OnDay(on=5), data, cfg)
    assert all(eq >= 0 for _, eq in res.equity)
    assert min(eq for _, eq in res.equity) == pytest.approx(99.0, abs=0.01)   # only the 1% fee lost


def test_stop_only_ratchets_up():
    class Trail(OnDay):
        def trail_stop(self, i, bars, ind, pos):
            return bars[i]["close"] * 0.5        # always far below -> must be ignored
    res = bt.run(Trail(on=5, stop_pct=10), {"X": bars_from([100.0] * 12)}, CFG)
    assert res.open_positions[0].stop == pytest.approx(90.0)


def test_deposits_are_not_return():
    cfg = bt.Config(capital=200, weekly_deposit=100, slippage_pct=0)
    res = bt.run(bt.Strategy(), {"X": bars_from([100.0] * 40)}, cfg)   # never trades
    assert res.metrics["twr"] == pytest.approx(0.0)
    assert res.metrics["final_value"] == pytest.approx(200 + res.metrics["deposited"])
    assert res.metrics["deposited"] == 100 * 7                          # 8 weeks -> 7 new-week deposits


def test_benchmark_gets_same_deposits():
    closes = [100.0 + i for i in range(40)]
    cfg = bt.Config(capital=200, weekly_deposit=100, slippage_pct=0)
    res = bt.run(bt.Strategy(), {"X": bars_from([100.0] * 40)}, cfg, benchmark=bars_from(closes))
    m = res.metrics
    assert m["benchmark_final_value"] > 200 + m["deposited"]
    assert m["vs_benchmark"] < 0


def test_trend_pullback_trades_an_uptrend_with_dips():
    closes = []
    for k in range(260):
        base = 100 * (1.003 ** k)
        closes.append(base * (0.96 if k % 25 in (10, 11, 12) else 1.0))
    res = bt.run(bt.TrendPullback(slow=50), {"X": bars_from(closes)}, bt.Config(capital=1000))
    assert res.metrics["trades"] + len(res.open_positions) >= 1
    assert res.metrics["twr"] > 0


def test_optimize_reports_out_of_sample():
    closes = [100 * (1.002 ** k) * (0.97 if k % 20 in (5, 6) else 1) for k in range(300)]
    data = {"X": bars_from(closes)}
    split = data["X"][200]["date"]
    rows = bt.optimize(bt.TrendPullback, {"fast": [10, 20], "slow": [50, 100]}, data, split,
                       bt.Config(capital=1000), objective="twr", top=2)
    assert len(rows) == 2 and "out_of_sample" in rows[0] and "in_sample" in rows[0]


def test_csv_roundtrip_and_adj_close(tmp_path):
    p = tmp_path / "X.csv"
    p.write_text("Date,Open,High,Low,Close,Adj Close,Volume\n"
                 "2024-01-03,10,12,9,11,5.5,100\n2024-01-02,8,9,7,8,4,50\n")
    b = bt.load_csv(p)
    assert b[0]["date"] == "2024-01-02" and b[1]["close"] == 5.5 and b[1]["open"] == pytest.approx(5.0)
    bt.save_csv(tmp_path / "Y.csv", b)
    assert bt.load_csv(tmp_path / "Y.csv") == b


def test_ccl_conversion():
    ars = [{"date": "2024-01-02", "close": 1000.0}, {"date": "2024-01-03", "close": 1100.0}]
    usd = [{"date": "2024-01-02", "close": 1.0}, {"date": "2024-01-03", "close": 1.0}]
    rates = bt.ccl_series(ars, usd)
    cedear = [{"date": d, "open": 2000.0, "high": 2000.0, "low": 2000.0, "close": 2000.0, "volume": 0}
              for d in ("2024-01-01", "2024-01-02", "2024-01-03", "2024-01-04")]
    out = bt.to_usd(cedear, rates)
    assert [b["date"] for b in out] == ["2024-01-02", "2024-01-03", "2024-01-04"]  # no rate before 01-02
    assert out[0]["close"] == 2.0 and out[2]["close"] == pytest.approx(2000 / 1100)   # carried forward


def test_report_renders():
    res = bt.run(OnDay(on=5, off=8), {"X": bars_from([100.0] * 12)}, CFG, benchmark=bars_from([100.0] * 12))
    md = bt.report(res, "USD")
    assert "TWR" in md and "sesgo de supervivencia" in md
