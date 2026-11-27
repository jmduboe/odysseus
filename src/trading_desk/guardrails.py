"""Hard risk rules. Every order the desk sends passes through `check_order`.

The rules from the desk charter, enforced in code (not just in prompts):

* Spot only: no shorting -- a SELL can never exceed the shares held.
* No leverage: a BUY can never cost more than available cash, and leveraged /
  inverse-leveraged ETFs are refused.
* Every new position has a stop from day one: a BUY must carry a stop below
  the entry price.
* A stop is never lowered (see Journal.set_stop).
* Risk per position is capped (default 2% of equity between entry and stop)
  and so is position size (default 25% of equity).
* No money ever leaves: the client has no transfer / withdrawal call at all.
"""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import List, Optional

# Leveraged (2x/3x) long and inverse ETFs commonly listed in the US. Plain 1x
# inverse funds such as SH / PSQ / DOG stay allowed -- they're the
# "fondo que sube cuando el mercado baja" the macro analyst may use to hedge.
LEVERAGED_ETFS = {
    "SSO", "UPRO", "SPXL", "SPXU", "SDS", "SPXS", "QLD", "TQQQ", "SQQQ", "QID",
    "DDM", "UDOW", "SDOW", "DXD", "UWM", "TNA", "TZA", "TWM", "SOXL", "SOXS",
    "TECL", "TECS", "FAS", "FAZ", "LABU", "LABD", "NUGT", "DUST", "JNUG", "JDST",
    "UCO", "SCO", "BOIL", "KOLD", "ERX", "ERY", "GUSH", "DRIP", "NVDL", "NVDU",
    "TSLL", "TSLQ", "CONL", "MSTU", "MSTX", "BITX", "FNGU", "FNGD", "BULZ",
    "BERZ", "YINN", "YANG", "TMF", "TMV", "UVXY", "SVXY", "SVIX", "UVIX",
}
LEVERAGE_NAME_HINTS = ("2X", "3X", "-2X", "-3X", "ULTRA", "ULTRAPRO", "LEVERAGED", "BULL 3", "BEAR 3")


@dataclass
class Rules:
    max_risk_per_trade_pct: float = 2.0     # % of equity lost if the stop is hit
    max_position_pct: float = 25.0          # % of equity in a single symbol
    min_cash_reserve_usd: float = 0.0       # cash kept aside after any buy
    max_orders_per_day: int = 10
    allowed_buy_order_types: List[str] = field(default_factory=lambda: ["MARKET", "LIMIT"])
    blocked_symbols: List[str] = field(default_factory=list)

    @classmethod
    def load(cls, path: Optional[Path] = None) -> "Rules":
        """Rules may be tightened in data/trading_desk_rules.json. Values that
        would loosen past the hard ceilings are clamped."""
        r = cls()
        if path and path.exists():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                for k, v in data.items():
                    if hasattr(r, k):
                        setattr(r, k, v)
            except Exception:
                pass
        r.max_risk_per_trade_pct = min(float(r.max_risk_per_trade_pct), 5.0)
        r.max_position_pct = min(float(r.max_position_pct), 50.0)
        r.allowed_buy_order_types = [t for t in r.allowed_buy_order_types if t in ("MARKET", "LIMIT")] or ["MARKET"]
        return r

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class OrderIntent:
    symbol: str
    direction: str                 # BUY | SELL
    order_type: str = "MARKET"     # MARKET | LIMIT | STOP | STOP_LIMIT
    amount: Optional[float] = None  # USD (BUY)
    shares: Optional[float] = None
    limit_price: Optional[float] = None
    stop_price: Optional[float] = None       # broker stop trigger (SELL STOP orders)
    stop_loss: Optional[float] = None        # protective stop for a new BUY
    time_in_force: Optional[str] = None
    reason: str = ""


@dataclass
class AccountView:
    equity: float
    cash: float
    positions: dict                # symbol -> shares
    price: Optional[float]         # current price of intent.symbol
    orders_today: int = 0
    asset_name: str = ""


def check_order(intent: OrderIntent, acct: AccountView, rules: Rules) -> List[str]:
    """Return a list of violations; empty means the order is allowed."""
    v: List[str] = []
    sym = (intent.symbol or "").upper().strip()
    direction = (intent.direction or "").upper()
    otype = (intent.order_type or "").upper()

    if not sym:
        return ["symbol is required"]
    if direction not in ("BUY", "SELL"):
        return [f"direction must be BUY or SELL, got {intent.direction!r}"]
    if otype not in ("MARKET", "LIMIT", "STOP", "STOP_LIMIT"):
        return [f"unknown order_type {intent.order_type!r}"]
    if (intent.amount is None) == (intent.shares is None):
        v.append("give exactly one of amount (USD) or shares")
    for name in ("amount", "shares", "limit_price", "stop_price", "stop_loss"):
        val = getattr(intent, name)
        if val is not None and (not isinstance(val, (int, float)) or val <= 0):
            v.append(f"{name} must be a positive number")
    if otype in ("LIMIT", "STOP_LIMIT") and intent.limit_price is None:
        v.append(f"{otype} needs limit_price")
    if otype in ("STOP", "STOP_LIMIT") and intent.stop_price is None:
        v.append(f"{otype} needs stop_price")
    if acct.orders_today >= rules.max_orders_per_day:
        v.append(f"daily order cap reached ({rules.max_orders_per_day})")
    if v:
        return v

    if direction == "SELL":
        held = float(acct.positions.get(sym, 0.0))
        if held <= 0:
            return [f"no {sym} position: short selling is not allowed (spot only)"]
        px = intent.limit_price or acct.price
        want = intent.shares if intent.shares is not None else (
            intent.amount / px if px else float("inf"))
        if want > held * 1.0001:
            v.append(f"sell of {want:.6g} {sym} exceeds the {held:.6g} held (no shorting)")
        return v

    # ── BUY ──
    if sym in {s.upper() for s in rules.blocked_symbols}:
        v.append(f"{sym} is on the blocked list")
    name = (acct.asset_name or "").upper()
    if sym in LEVERAGED_ETFS or any(h in name for h in LEVERAGE_NAME_HINTS):
        v.append(f"{sym} is a leveraged product: no leverage allowed")
    if otype not in rules.allowed_buy_order_types:
        v.append(f"BUY order_type must be one of {rules.allowed_buy_order_types}")
    entry = intent.limit_price if otype == "LIMIT" else acct.price
    if not entry:
        v.append(f"no current price for {sym}; cannot size the risk")
        return v
    if intent.stop_loss is None:
        v.append("every BUY needs a stop_loss from day one")
        return v
    if intent.stop_loss >= entry:
        v.append(f"stop_loss {intent.stop_loss} must be below entry {entry}")
        return v

    cost = intent.amount if intent.amount is not None else intent.shares * entry
    shares = intent.shares if intent.shares is not None else intent.amount / entry
    if cost > acct.cash - rules.min_cash_reserve_usd + 1e-9:
        v.append(f"cost ${cost:,.2f} exceeds available cash ${acct.cash:,.2f}"
                 f" (reserve ${rules.min_cash_reserve_usd:,.2f}): no leverage")
    equity = max(acct.equity, 1e-9)
    risk = (entry - intent.stop_loss) * shares
    max_risk = equity * rules.max_risk_per_trade_pct / 100.0
    if risk > max_risk + 1e-9:
        v.append(f"risk to stop ${risk:,.2f} exceeds {rules.max_risk_per_trade_pct}% of equity"
                 f" (${max_risk:,.2f}); size down or tighten the stop")
    held_value = float(acct.positions.get(sym, 0.0)) * entry
    max_pos = equity * rules.max_position_pct / 100.0
    if held_value + cost > max_pos + 1e-9:
        v.append(f"{sym} would be ${held_value + cost:,.2f}, above the {rules.max_position_pct}%"
                 f" position cap (${max_pos:,.2f})")
    return v


def rules_path() -> Path:
    try:
        from src.constants import DATA_DIR
        base = Path(DATA_DIR)
    except Exception:
        base = Path(os.environ.get("ODYSSEUS_DATA_DIR", "data"))
    return base / "trading_desk_rules.json"
