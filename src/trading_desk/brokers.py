"""Broker adapters. The desk talks to one of these; guardrails, journal and
stops don't care which.

Every broker reports positions, cash and prices in its *account currency*
(USD for Wallbit, ARS for IOL) and exposes `usd_rate()` -- account-currency
units per USD -- so the journal keeps TWR and deposits in USD.

Select with TRADING_DESK_BROKER=wallbit|iol or {"broker": "..."} in
data/trading_desk_rules.json (default: wallbit).
"""

from __future__ import annotations

import json
import math
import os
import time
from datetime import date
from typing import Any, Dict, List, Optional

from .guardrails import OrderIntent, rules_path


class BrokerError(RuntimeError):
    pass


class Broker:
    name = "base"
    currency = "USD"
    whole_shares = False
    order_types = {"MARKET", "LIMIT", "STOP", "STOP_LIMIT"}
    supports_orders = False      # list / cancel open orders
    benchmark_symbol = "SPY"

    def positions(self) -> Dict[str, float]: ...
    def cash(self) -> float: ...
    def quote(self, symbol: str) -> dict: ...  # {symbol, price, name, bid?, ask?}
    def submit(self, intent: OrderIntent, price: Optional[float]) -> Any: ...

    def usd_rate(self) -> float:
        return 1.0

    def benchmark_usd(self) -> Optional[float]:
        q = self.quote(self.benchmark_symbol)
        return q["price"] / self.usd_rate() if q.get("price") else None

    def deposits(self) -> Optional[List[dict]]:
        """[{id, amount_usd, date}] or None if the broker can't report them."""
        return None

    def search(self, text: str = "", category: str = "", limit: int = 20) -> Any:
        raise BrokerError(f"{self.name}: asset search not supported")

    def history(self, symbol: str, start: date, end: date) -> List[dict]:
        raise BrokerError(f"{self.name}: historical data not supported")

    def open_orders(self) -> List[dict]:
        raise BrokerError(f"{self.name}: listing orders not supported")

    def cancel(self, order_id: int) -> Any:
        raise BrokerError(f"{self.name}: cancelling orders not supported")

    def raw(self, endpoint: str, symbol: str = "") -> Any:
        raise BrokerError(f"{self.name}: unknown raw endpoint {endpoint}")


# ── Wallbit ───────────────────────────────────────────────────────────────

class WallbitBroker(Broker):
    name = "wallbit"
    currency = "USD"

    def __init__(self, client=None):
        from .wallbit_client import WallbitClient
        self.client = client or WallbitClient()

    def _call(self, fn, *a, **kw):
        from .wallbit_client import WallbitError
        try:
            return fn(*a, **kw)
        except WallbitError as e:
            raise BrokerError(str(e)) from e

    def positions(self):
        from .wallbit_client import parse_positions
        return parse_positions(self._call(self.client.stocks_balance))

    def cash(self):
        from .wallbit_client import parse_cash
        stocks = self._call(self.client.stocks_balance)
        try:
            checking = self._call(self.client.checking_balance)
        except BrokerError:
            checking = None
        return parse_cash(stocks, checking)

    def quote(self, symbol):
        from .wallbit_client import parse_price
        raw = self._call(self.client.asset, symbol)
        d = raw.get("data") if isinstance(raw, dict) and isinstance(raw.get("data"), dict) else raw
        name = (d.get("name") or d.get("description") or "") if isinstance(d, dict) else ""
        return {"symbol": symbol.upper(), "price": parse_price(raw), "name": name}

    def submit(self, intent, price):
        return self._call(self.client.submit_trade, symbol=intent.symbol, direction=intent.direction,
                          order_type=intent.order_type, amount=intent.amount, shares=intent.shares,
                          limit_price=intent.limit_price, stop_price=intent.stop_price,
                          time_in_force=intent.time_in_force)

    def deposits(self):
        from .wallbit_client import parse_transactions
        txs = parse_transactions(self._call(self.client.transactions, type="DEPOSIT", limit=50))
        return [{"id": t["id"], "amount_usd": t["amount"], "date": t["date"]} for t in txs
                if t["type"] in ("DEPOSIT", "") and t["status"] in ("COMPLETED", "")
                and t["currency"] in ("USD", "USDC", "USDT") and t["amount"] > 0]

    def search(self, text="", category="", limit=20):
        return self._call(self.client.search_assets, text, category, 1, limit)

    def raw(self, endpoint, symbol=""):
        if endpoint == "checking":
            return self._call(self.client.checking_balance)
        if endpoint == "stocks":
            return self._call(self.client.stocks_balance)
        if endpoint == "asset":
            return self._call(self.client.asset, symbol or "SPY")
        if endpoint == "transactions":
            return self._call(self.client.transactions)
        return super().raw(endpoint, symbol)


# ── InvertirOnline ────────────────────────────────────────────────────────

class IOLBroker(Broker):
    """CEDEARs (and local stocks) on BYMA, traded in ARS. Valued in USD at
    the CCL implied by AL30 / AL30C, unless IOL_CCL pins a rate."""

    name = "iol"
    currency = "ARS"
    whole_shares = True
    order_types = {"MARKET", "LIMIT"}   # IOL has no stop orders: the desk manages stops
    supports_orders = True

    def __init__(self, client=None, mercado: str = "bCBA", plazo: str = "t1",
                 ccl_pair=("AL30", "AL30C")):
        from .iol_client import IOLClient
        self.client = client or IOLClient()
        self.mercado = os.environ.get("IOL_MERCADO", mercado)
        self.plazo = os.environ.get("IOL_PLAZO", plazo)
        self.ccl_pair = tuple(ccl_pair)
        self._ccl: Optional[tuple] = None

    def _call(self, fn, *a, **kw):
        from .iol_client import IOLError
        try:
            return fn(*a, **kw)
        except IOLError as e:
            raise BrokerError(str(e)) from e

    def positions(self):
        from .iol_client import parse_positions
        return parse_positions(self._call(self.client.portafolio, "argentina"))

    def cash(self):
        from .iol_client import parse_cash_ars
        return parse_cash_ars(self._call(self.client.estado_cuenta))

    def quote(self, symbol):
        from .iol_client import parse_quote
        q = parse_quote(self._call(self.client.cotizacion, symbol, self.mercado, self.plazo))
        return {"symbol": symbol.upper(), **q}

    def usd_rate(self) -> float:
        pinned = os.environ.get("IOL_CCL", "").strip()
        if pinned:
            return float(pinned)
        if self._ccl and time.time() - self._ccl[0] < 300:
            return self._ccl[1]
        ars, usd = (self.quote(s)["price"] for s in self.ccl_pair)
        if not ars or not usd:
            raise BrokerError(f"cannot price CCL from {self.ccl_pair}; set IOL_CCL")
        rate = ars / usd
        self._ccl = (time.time(), rate)
        return rate

    def submit(self, intent, price):
        from .iol_client import default_validez
        if intent.shares is None or intent.shares != math.floor(intent.shares):
            raise BrokerError("IOL orders need a whole number of shares")
        market = intent.order_type == "MARKET"
        px = intent.limit_price if not market else price
        if not px:
            raise BrokerError("no price for the order")
        fn = self.client.comprar if intent.direction == "BUY" else self.client.vender
        validez = default_validez()
        return self._call(fn, simbolo=intent.symbol, cantidad=int(intent.shares), precio=px,
                          mercado=self.mercado, plazo=self.plazo,
                          tipo_orden="precioMercado" if market else "precioLimite", validez=validez)

    def search(self, text="", category="cedears", limit=20):
        rows = self._call(self.client.panel, category or "cedears", "argentina")
        t = (text or "").upper()
        hits = [r for r in rows if not t or t in str(r.get("simbolo", "")).upper()
                or t in str(r.get("descripcion", "")).upper()]
        return [{"symbol": r.get("simbolo"), "name": r.get("descripcion"), "price": r.get("ultimoPrecio"),
                 "change_pct": r.get("variacionPorcentual")} for r in hits[:limit]]

    def history(self, symbol, start, end):
        from .iol_client import parse_bars
        return parse_bars(self._call(self.client.serie_historica, symbol, start, end, self.mercado, True))

    def open_orders(self):
        return self._call(self.client.operaciones, "pendientes", "argentina")

    def cancel(self, order_id):
        return self._call(self.client.cancelar, order_id)

    def raw(self, endpoint, symbol=""):
        if endpoint == "estadocuenta":
            return self._call(self.client.estado_cuenta)
        if endpoint == "portafolio":
            return self._call(self.client.portafolio, "argentina")
        if endpoint in ("asset", "cotizacion"):
            return self._call(self.client.cotizacion, symbol or "SPY", self.mercado, self.plazo)
        if endpoint == "operaciones":
            return self._call(self.client.operaciones, "todas", "argentina")
        return super().raw(endpoint, symbol)


BROKERS = {"wallbit": WallbitBroker, "iol": IOLBroker}


def selected_broker_name() -> str:
    name = os.environ.get("TRADING_DESK_BROKER", "").strip().lower()
    if not name:
        p = rules_path()
        if p.exists():
            try:
                name = str(json.loads(p.read_text(encoding="utf-8")).get("broker") or "").lower()
            except Exception:
                name = ""
    name = name or "wallbit"
    if name not in BROKERS:
        raise BrokerError(f"unknown broker {name!r}; use one of {sorted(BROKERS)}")
    return name


def make_broker(name: Optional[str] = None) -> Broker:
    return BROKERS[name or selected_broker_name()]()
