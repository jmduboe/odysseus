"""Trading desk: guardrails, stop ratchet, TWR, and the desk against a fake
Wallbit API (httpx.MockTransport) in both dry-run and live mode."""

import json

import httpx
import pytest

from src.trading_desk.brokers import IOLBroker, WallbitBroker
from src.trading_desk.desk import Desk
from src.trading_desk.guardrails import AccountView, OrderIntent, Rules, check_order
from src.trading_desk.journal import Journal, StopLoweringError, compute_twr
from src.trading_desk.wallbit_client import (WallbitClient, parse_cash, parse_positions,
                                                  parse_price, parse_transactions)


def view(**kw):
    base = dict(equity=1000.0, cash=500.0, positions={"AAPL": 2.0}, price=100.0)
    base.update(kw)
    return AccountView(**base)


# ── guardrails ─────────────────────────────────────────────────────────────

def test_buy_within_rules_passes():
    i = OrderIntent("MSFT", "BUY", "MARKET", amount=200, stop_loss=92)  # risk 2 sh * 8 = $16
    assert check_order(i, view(), Rules()) == []


def test_buy_requires_stop_below_entry():
    assert any("stop_loss" in v for v in check_order(OrderIntent("MSFT", "BUY", amount=100), view(), Rules()))
    assert any("below entry" in v for v in
               check_order(OrderIntent("MSFT", "BUY", amount=100, stop_loss=101), view(), Rules()))


def test_buy_cannot_exceed_cash():
    v = check_order(OrderIntent("MSFT", "BUY", amount=600, stop_loss=99), view(), Rules(max_position_pct=100))
    assert any("no leverage" in x for x in v)


def test_risk_and_position_caps():
    v = check_order(OrderIntent("MSFT", "BUY", amount=250, stop_loss=80), view(), Rules())
    assert any("risk to stop" in x for x in v)  # 2.5 sh * 20 = $50 > $20
    v = check_order(OrderIntent("AAPL", "BUY", amount=100, stop_loss=99.5), view(), Rules())
    assert any("position cap" in x for x in v)  # $200 held + $100 > 25% of $1000


def test_leveraged_etf_blocked():
    v = check_order(OrderIntent("TQQQ", "BUY", amount=10, stop_loss=99), view(), Rules())
    assert any("leveraged" in x for x in v)
    v = check_order(OrderIntent("XYZ", "BUY", amount=10, stop_loss=99),
                    view(asset_name="Direxion Daily Semis Bull 3X"), Rules())
    assert any("leveraged" in x for x in v)
    # 1x inverse hedge is allowed
    assert check_order(OrderIntent("SH", "BUY", amount=10, stop_loss=95), view(), Rules()) == []


def test_no_short_selling():
    assert check_order(OrderIntent("MSFT", "SELL", shares=1), view(), Rules())
    assert check_order(OrderIntent("AAPL", "SELL", shares=3), view(), Rules())
    assert check_order(OrderIntent("AAPL", "SELL", shares=2), view(), Rules()) == []


def test_stop_buy_order_type_refused():
    v = check_order(OrderIntent("MSFT", "BUY", "STOP", amount=10, stop_price=101, stop_loss=95), view(), Rules())
    assert any("order_type" in x for x in v)


def test_exactly_one_size_and_daily_cap():
    assert check_order(OrderIntent("AAPL", "SELL", shares=1, amount=10), view(), Rules())
    assert check_order(OrderIntent("AAPL", "SELL", shares=1), view(orders_today=10), Rules())


def test_rules_file_cannot_loosen_past_ceiling(tmp_path):
    p = tmp_path / "r.json"
    p.write_text(json.dumps({"max_risk_per_trade_pct": 50, "max_position_pct": 100,
                             "allowed_buy_order_types": ["STOP"]}))
    r = Rules.load(p)
    assert r.max_risk_per_trade_pct == 5.0 and r.max_position_pct == 50.0
    assert r.allowed_buy_order_types == ["MARKET"]


# ── journal ────────────────────────────────────────────────────────────────

def test_stop_never_lowered(tmp_path):
    j = Journal(tmp_path / "d.db")
    j.set_stop("AAPL", 90, targets=[120])
    j.set_stop("aapl", 95)
    with pytest.raises(StopLoweringError):
        j.set_stop("AAPL", 94)
    s = j.get_stop("AAPL")
    assert s["stop"] == 95 and s["targets"] == [120] and len(s["history"]) == 2


def test_twr_ignores_deposits():
    # Start 200, grows 10% to 220, then +100 deposit, then +10% to 352.
    snaps = [{"value_before_flow": 0, "flow": 200},
             {"value_before_flow": 220, "flow": 100},
             {"value_before_flow": 352, "flow": 0}]
    assert compute_twr(snaps) == pytest.approx(0.21)


def test_deposit_dedupe(tmp_path):
    j = Journal(tmp_path / "d.db")
    assert j.record_deposit(100, external_id="t1")
    assert not j.record_deposit(100, external_id="t1")


# ── parsing ────────────────────────────────────────────────────────────────

def test_parsers_tolerate_shapes():
    stocks = {"data": [{"symbol": "USD", "shares": 150.5}, {"symbol": "AAPL", "shares": "1.5"}]}
    assert parse_positions(stocks) == {"AAPL": 1.5}
    assert parse_cash(stocks) == 150.5
    assert parse_cash([{"symbol": "NVDA", "quantity": 1}], [{"currency": "USD", "balance": 42}]) == 42
    assert parse_price({"data": {"price": "187.2"}}) == 187.2
    tx = parse_transactions({"data": [{"uuid": "a", "type": "deposit", "status": "completed",
                                       "amount": 100, "currency": "USD"}]})
    assert tx[0]["id"] == "a" and tx[0]["type"] == "DEPOSIT" and tx[0]["amount"] == 100


# ── desk against a fake Wallbit ───────────────────────────────────────────

class FakeWallbit:
    def __init__(self):
        self.cash = 200.0
        self.positions = {}
        self.prices = {"NVDA": 100.0, "SPY": 500.0}
        self.deposits = []
        self.trades = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        assert request.headers["X-API-Key"] == "k"
        path = request.url.path.replace("/api/public/v1", "")
        if path == "/balance/stocks":
            rows = [{"symbol": "USD", "shares": self.cash}] + [
                {"symbol": s, "shares": q} for s, q in self.positions.items()]
            return httpx.Response(200, json={"data": rows})
        if path == "/balance/checking":
            return httpx.Response(200, json={"data": []})
        if path.startswith("/assets/"):
            sym = path.split("/")[-1]
            return httpx.Response(200, json={"data": {"symbol": sym, "price": self.prices[sym], "name": sym}})
        if path == "/transactions":
            return httpx.Response(200, json={"data": self.deposits})
        if path == "/trades" and request.method == "POST":
            body = json.loads(request.content)
            self.trades.append(body)
            px = self.prices[body["symbol"]]
            if body["direction"] == "BUY":
                sh = body.get("shares") or body["amount"] / px
                self.cash -= sh * px
                self.positions[body["symbol"]] = self.positions.get(body["symbol"], 0) + sh
            else:
                self.positions[body["symbol"]] -= body["shares"]
                self.cash += body["shares"] * px
            return httpx.Response(200, json={"data": {"status": "FILLED"}})
        return httpx.Response(404, text="nope")


@pytest.fixture
def fake():
    return FakeWallbit()


def make_desk(fake, tmp_path, live):
    client = WallbitClient(api_key="k", transport=httpx.MockTransport(fake.handler))
    return Desk(broker=WallbitBroker(client), journal=Journal(tmp_path / "d.db"), rules=Rules(), live=live)


def test_dry_run_never_posts(fake, tmp_path):
    d = make_desk(fake, tmp_path, live=False)
    r = d.place_order(OrderIntent("NVDA", "BUY", amount=40, stop_loss=92, reason="test"), targets=[120])
    assert r["ok"] and r["status"] == "simulated"
    assert fake.trades == []
    assert d.journal.get_stop("NVDA")["stop"] == 92


def test_live_flow_buy_stop_hit_sell(fake, tmp_path):
    d = make_desk(fake, tmp_path, live=True)
    assert d.sync_deposits()["starting_capital_usd"] == 200.0

    rej = d.place_order(OrderIntent("NVDA", "BUY", amount=40, reason="no stop"))
    assert not rej["ok"] and fake.trades == []

    r = d.place_order(OrderIntent("NVDA", "BUY", amount=40, stop_loss=92, reason="AI capex"), targets=[120])
    assert r["ok"] and fake.trades[-1] == {"symbol": "NVDA", "direction": "BUY", "currency": "USD",
                                           "order_type": "MARKET", "amount": 40.0}
    assert not d.raise_stop("NVDA", 90)["ok"]          # never lowered
    assert d.raise_stop("NVDA", 95)["ok"]

    fake.prices["NVDA"] = 120.0
    d._quote_cache.clear()
    kinds = {a["kind"] for a in d.watch()["alerts"]}
    assert "target_hit" in kinds

    fake.prices["NVDA"] = 94.0
    d._quote_cache.clear()
    out = d.execute_stops()
    assert out["executed"][0]["ok"]
    assert fake.trades[-1]["direction"] == "SELL" and fake.positions["NVDA"] == pytest.approx(0)
    assert d.journal.get_stop("NVDA") is None

    # weekly $100 deposit is a flow, not performance
    fake.cash += 100
    fake.deposits.append({"id": "dep1", "type": "DEPOSIT", "status": "COMPLETED", "amount": 100, "currency": "USD"})
    res = d.sync_deposits()
    assert res["total_usd"] == 100
    perf = d.performance()
    assert perf["total_deposited"] == 300
    # lost 40 * (1 - 94/100) = 2.40 on 200 -> -1.2%
    assert perf["twr"] == pytest.approx(-0.012, abs=1e-6)
    assert "TWR since start" in d.weekly_report()


def test_client_has_no_transfer_methods():
    names = set(dir(WallbitClient))
    assert not any(w in n for n in names for w in ("transfer", "withdraw", "operation", "internal"))
