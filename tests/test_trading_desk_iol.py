"""InvertirOnline broker: auth, parsing, whole-share CEDEAR orders, CCL
valuation and manual deposits, against a fake IOL API that follows the
official v2 swagger shapes."""

import json
from datetime import date
from urllib.parse import parse_qs

import httpx
import pytest

from src.trading_desk.brokers import IOLBroker
from src.trading_desk.desk import Desk
from src.trading_desk.guardrails import OrderIntent, Rules
from src.trading_desk.iol_client import IOLClient, parse_bars, parse_cash_ars
from src.trading_desk.journal import Journal


class FakeIOL:
    def __init__(self):
        self.cash = 300_000.0          # ARS
        self.margin = 1_000_000.0      # overdraft that must NOT count as cash
        self.positions = {}
        self.prices = {"NVDA": 10_000.0, "SPY": 30_000.0, "AL30": 1_200.0, "AL30C": 1.0}
        self.orders = []
        self.token_calls = []
        self.expire_next = False
        self.reject_next = False

    def handler(self, req: httpx.Request) -> httpx.Response:
        path = req.url.path
        if path == "/token":
            form = {k: v[0] for k, v in parse_qs(req.content.decode()).items()}
            self.token_calls.append(form["grant_type"])
            if form["grant_type"] == "password" and form.get("password") != "pw":
                return httpx.Response(400, json={"error": "invalid_grant"})
            return httpx.Response(200, json={"access_token": f"tok{len(self.token_calls)}",
                                             "refresh_token": "ref", "expires_in": 900, "token_type": "bearer"})
        if self.expire_next:
            self.expire_next = False
            return httpx.Response(401, json={"message": "Authorization has been denied for this request."})
        assert req.headers["Authorization"].startswith("Bearer tok")
        if path == "/api/v2/estadocuenta":
            return httpx.Response(200, json={"cuentas": [
                {"numero": "1", "tipo": "inversion_Argentina_Pesos", "moneda": "peso_Argentino",
                 "disponible": self.cash, "comprometido": 0, "saldo": self.cash, "titulosValorizados": 0,
                 "total": self.cash, "margenDescubierto": self.margin, "estado": "operable",
                 "saldos": [{"liquidacion": "inmediato", "disponibleOperar": self.cash + self.margin}]},
                {"numero": "2", "tipo": "inversion_Argentina_Dolares", "moneda": "dolar_Estadounidense",
                 "disponible": 50, "estado": "operable"}]})
        if path == "/api/v2/portafolio/argentina":
            return httpx.Response(200, json={"pais": "argentina", "activos": [
                {"cantidad": q, "ultimoPrecio": self.prices[s], "valorizado": q * self.prices[s],
                 "titulo": {"simbolo": s, "mercado": "bCBA", "tipo": "cEDEARS", "moneda": "peso_Argentino"}}
                for s, q in self.positions.items() if q > 0]})
        if path.endswith("/Cotizacion") and "/Titulos/" in path:
            sym = path.split("/")[-2]
            px = self.prices[sym]
            return httpx.Response(200, json={"ultimoPrecio": px, "descripcionTitulo": f"CEDEAR {sym}",
                                             "moneda": "peso_Argentino", "puntas": [
                {"cantidadCompra": 10, "precioCompra": px * 0.995, "precioVenta": px * 1.005,
                 "cantidadVenta": 10}]})
        if "/seriehistorica/" in path:
            return httpx.Response(200, json=[
                {"fechaHora": "2026-11-02T17:00:00", "ultimoPrecio": 101, "apertura": 100,
                 "maximo": 102, "minimo": 99, "volumenNominal": 1000},
                {"fechaHora": "2026-11-01T17:00:00", "ultimoPrecio": 100, "apertura": 98,
                 "maximo": 100, "minimo": 97, "volumenNominal": 900}])
        if path in ("/api/v2/operar/Comprar", "/api/v2/operar/Vender"):
            body = json.loads(req.content)
            if self.reject_next:
                self.reject_next = False
                return httpx.Response(200, json={"ok": False, "messages": [
                    {"title": "Saldo insuficiente", "description": "No tiene saldo"}]})
            self.orders.append((path.rsplit("/", 1)[-1], body))
            px, q, s = body["precio"], body["cantidad"], body["simbolo"]
            if path.endswith("Comprar"):
                self.cash -= px * q
                self.positions[s] = self.positions.get(s, 0) + q
            else:
                self.cash += px * q
                self.positions[s] -= q
            return httpx.Response(200, json={"ok": True, "messages": []})
        if path == "/api/v2/operaciones":
            return httpx.Response(200, json=[{"numero": 7, "estado": "iniciada", "simbolo": "NVDA"}])
        if path == "/api/v2/operaciones/7" and req.method == "DELETE":
            return httpx.Response(200, json={"ok": True, "messages": []})
        return httpx.Response(404, text=f"nope {req.method} {path}")


@pytest.fixture
def fake():
    return FakeIOL()


def client(fake, pw="pw"):
    return IOLClient("user", pw, transport=httpx.MockTransport(fake.handler))


def make_desk(fake, tmp_path, live, monkeypatch):
    monkeypatch.delenv("IOL_CCL", raising=False)
    return Desk(broker=IOLBroker(client(fake)), journal=Journal(tmp_path / "iol.db"),
                rules=Rules(), live=live)


def test_auth_token_reuse_and_401_relogin(fake):
    c = client(fake)
    c.estado_cuenta()
    c.estado_cuenta()
    assert fake.token_calls == ["password"]          # token reused
    fake.expire_next = True
    c.estado_cuenta()                                # 401 -> drop token, fetch again
    assert fake.token_calls[-1] in ("refresh_token", "password") and len(fake.token_calls) == 2


def test_bad_credentials_raise(fake):
    from src.trading_desk.iol_client import IOLError
    with pytest.raises(IOLError):
        client(fake, pw="wrong").estado_cuenta()


def test_cash_excludes_overdraft(fake):
    assert parse_cash_ars(client(fake).estado_cuenta()) == 300_000.0


def test_history_sorted_oldest_first():
    bars = parse_bars([{"fechaHora": "2026-11-02T17:00:00", "ultimoPrecio": 2},
                       {"fechaHora": "2026-11-01T17:00:00", "ultimoPrecio": 1}])
    assert [b["date"] for b in bars] == ["2026-11-01", "2026-11-02"]


def test_broker_history_and_orders(fake, tmp_path, monkeypatch):
    d = make_desk(fake, tmp_path, False, monkeypatch)
    bars = d.broker.history("NVDA", date(2026, 11, 1), date(2026, 11, 2))
    assert bars[0]["close"] == 100 and bars[-1]["close"] == 101
    assert d.broker.open_orders()[0]["numero"] == 7
    assert d.broker.cancel(7)["ok"] is True


def test_equity_in_usd_at_ccl(fake, tmp_path, monkeypatch):
    acct = make_desk(fake, tmp_path, False, monkeypatch).account()
    assert acct["currency"] == "ARS" and acct["usd_rate"] == 1200
    assert acct["equity_usd"] == 250.0


def test_live_buy_whole_cedears_and_body(fake, tmp_path, monkeypatch):
    d = make_desk(fake, tmp_path, True, monkeypatch)
    # 60k ARS at ask 10,050 -> 5 CEDEARs; risk 5 * (10050-9300) = 3,750 < 2% of 300k
    r = d.place_order(OrderIntent("NVDA", "BUY", "MARKET", amount=60_000, stop_loss=9_300,
                                  reason="AI capex"), targets=[12_000])
    assert r["ok"] and r["shares"] == 5
    kind, body = fake.orders[-1]
    assert kind == "Comprar"
    assert body["cantidad"] == 5 and body["mercado"] == "bCBA" and body["plazo"] == "t1"
    assert body["tipoOrden"] == "precioMercado" and body["validez"].endswith("T17:00:00")
    assert d.journal.get_stop("NVDA")["stop"] == 9_300
    assert d.journal.trades()[-1]["currency"] == "ARS"


def test_iol_rejections(fake, tmp_path, monkeypatch):
    d = make_desk(fake, tmp_path, True, monkeypatch)
    tiny = d.place_order(OrderIntent("NVDA", "BUY", amount=5_000, stop_loss=9_500, reason="x"))
    assert not tiny["ok"] and "less than 1 unit" in tiny["violations"][0]
    stop_sell = d.place_order(OrderIntent("NVDA", "SELL", "STOP", shares=1, stop_price=9_000, reason="x"))
    assert not stop_sell["ok"] and "does not support STOP" in stop_sell["violations"][0]
    # the 1M ARS overdraft is not buying power
    big = d.place_order(OrderIntent("NVDA", "BUY", amount=400_000, stop_loss=9_999, reason="x"))
    assert not big["ok"] and any("no leverage" in v for v in big["violations"])
    assert fake.orders == []


def test_broker_ok_false_is_an_error(fake, tmp_path, monkeypatch):
    d = make_desk(fake, tmp_path, True, monkeypatch)
    fake.reject_next = True
    r = d.place_order(OrderIntent("NVDA", "BUY", amount=30_000, stop_loss=9_300, reason="x"))
    assert not r["ok"] and "Saldo insuficiente" in r["error"]
    assert d.journal.trades()[-1]["status"] == "error"
    assert d.journal.get_stop("NVDA") is None


def test_manual_deposits_twr_in_usd(fake, tmp_path, monkeypatch):
    d = make_desk(fake, tmp_path, True, monkeypatch)
    assert d.sync_deposits()["starting_capital_usd"] == 250.0
    d.place_order(OrderIntent("NVDA", "BUY", "LIMIT", shares=5, limit_price=10_000, stop_loss=9_300,
                              reason="x"))
    fake.prices["NVDA"] = 11_000.0           # +5,000 ARS = +4.1667 USD
    d._quote_cache.clear()
    fake.cash += 120_000                     # deposit USD 100 at CCL 1200 lands
    r = d.record_deposit(100, "semana 2")
    assert r["ok"]
    perf = d.performance()
    assert perf["total_deposited"] == pytest.approx(350.0)
    assert perf["twr"] == pytest.approx(5_000 / 1200 / 250, abs=1e-4)  # equity rounded to cents


def test_iol_client_has_no_money_moving_calls():
    names = {n.lower() for n in dir(IOLClient)}
    for bad in ("rescate", "suscripcion", "mep", "cpd", "retiro", "transfer", "withdraw", "simplificada"):
        assert not any(bad in n for n in names)
