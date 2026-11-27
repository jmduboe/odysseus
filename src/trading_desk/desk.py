"""Desk glue: account view, guarded order placement, stop watch, deposit sync
and the weekly report. Used by mcp_servers/wallbit_server.py.

Dry-run is the default. Orders only reach Wallbit when live mode is on:
    WALLBIT_LIVE=1                      (environment), or
    {"live": true}                      in data/trading_desk_rules.json
In dry-run, orders pass the same guardrails and are journaled as
"simulated", so the desk can be rehearsed against the real account first.
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import asdict
from typing import Dict, List, Optional

from .guardrails import AccountView, OrderIntent, Rules, check_order, rules_path
from .journal import Journal, StopLoweringError, iso_week
from .wallbit_client import (WallbitClient, WallbitError, parse_cash, parse_positions,
                             parse_price, parse_transactions)

BENCHMARK_SYMBOL = "SPY"
NEAR_STOP_PCT = 3.0


def live_enabled() -> bool:
    if os.environ.get("WALLBIT_LIVE", "").strip().lower() in ("1", "true", "yes"):
        return True
    p = rules_path()
    if p.exists():
        try:
            return bool(json.loads(p.read_text(encoding="utf-8")).get("live"))
        except Exception:
            return False
    return False


class Desk:
    def __init__(self, client: Optional[WallbitClient] = None, journal: Optional[Journal] = None,
                 rules: Optional[Rules] = None, live: Optional[bool] = None):
        self.client = client or WallbitClient()
        self.journal = journal or Journal()
        self.rules = rules or Rules.load(rules_path())
        self.live = live_enabled() if live is None else bool(live)
        self._price_cache: Dict[str, tuple] = {}

    @property
    def mode(self) -> str:
        return "live" if self.live else "dry_run"

    # ── market data ─────────────────────────────────────────────────────
    def asset_info(self, symbol: str) -> dict:
        sym = symbol.upper()
        hit = self._price_cache.get(sym)
        if hit and time.time() - hit[0] < 30:
            return hit[1]
        raw = self.client.asset(sym)
        d = raw.get("data") if isinstance(raw, dict) and isinstance(raw.get("data"), dict) else raw
        info = {
            "symbol": sym,
            "price": parse_price(raw),
            "name": (d.get("name") or d.get("description") or "") if isinstance(d, dict) else "",
            "raw": raw,
        }
        self._price_cache[sym] = (time.time(), info)
        return info

    def price(self, symbol: str) -> Optional[float]:
        return self.asset_info(symbol)["price"]

    # ── account ─────────────────────────────────────────────────────────
    def account(self) -> dict:
        stocks = self.client.stocks_balance()
        try:
            checking = self.client.checking_balance()
        except WallbitError:
            checking = None
        positions = parse_positions(stocks)
        cash = parse_cash(stocks, checking)
        rows, invested = [], 0.0
        for sym, shares in sorted(positions.items()):
            px = self.price(sym)
            value = shares * px if px else 0.0
            invested += value
            stop = self.journal.get_stop(sym)
            rows.append({
                "symbol": sym, "shares": shares, "price": px, "value": round(value, 2),
                "stop": stop["stop"] if stop else None,
                "targets": stop["targets"] if stop else [],
                "entry": stop["entry"] if stop else None,
            })
        equity = cash + invested
        for r in rows:
            r["weight_pct"] = round(100 * r["value"] / equity, 2) if equity else 0.0
            if r["stop"] and r["price"]:
                r["risk_to_stop"] = round(max(r["price"] - r["stop"], 0) * r["shares"], 2)
        return {"mode": self.mode, "cash": round(cash, 2), "invested": round(invested, 2),
                "equity": round(equity, 2), "positions": rows, "rules": self.rules.to_dict()}

    # ── orders ──────────────────────────────────────────────────────────
    def place_order(self, intent: OrderIntent, targets: Optional[List[float]] = None) -> dict:
        intent.symbol = intent.symbol.upper().strip()
        intent.direction = intent.direction.upper()
        intent.order_type = (intent.order_type or "MARKET").upper()
        if intent.time_in_force:
            intent.time_in_force = intent.time_in_force.upper()
        elif intent.order_type in ("LIMIT", "STOP_LIMIT"):
            intent.time_in_force = "DAY"

        acct = self.account()
        positions = {p["symbol"]: p["shares"] for p in acct["positions"]}
        info = self.asset_info(intent.symbol)
        view = AccountView(equity=acct["equity"], cash=acct["cash"], positions=positions,
                           price=info["price"], orders_today=self.journal.orders_today(),
                           asset_name=info["name"])
        violations = check_order(intent, view, self.rules)
        if intent.direction == "BUY" and intent.stop_loss is not None:
            cur = self.journal.get_stop(intent.symbol)
            if cur and intent.stop_loss < cur["stop"]:
                violations.append(f"stop_loss {intent.stop_loss} is below the existing {intent.symbol} stop"
                                  f" {cur['stop']}; stops are never lowered")

        base = dict(symbol=intent.symbol, direction=intent.direction, order_type=intent.order_type,
                    amount=intent.amount, shares=intent.shares, price=info["price"],
                    limit_price=intent.limit_price, stop_price=intent.stop_price,
                    stop_loss=intent.stop_loss, mode=self.mode, reason=intent.reason)
        if violations:
            tid = self.journal.record_trade(status="rejected", response={"violations": violations}, **base)
            return {"ok": False, "trade_id": tid, "violations": violations}

        response = {"simulated": True}
        status = "simulated"
        if self.live:
            try:
                response = self.client.submit_trade(
                    symbol=intent.symbol, direction=intent.direction, order_type=intent.order_type,
                    amount=intent.amount, shares=intent.shares, limit_price=intent.limit_price,
                    stop_price=intent.stop_price, time_in_force=intent.time_in_force)
                status = "submitted"
            except WallbitError as e:
                tid = self.journal.record_trade(status="error", response={"error": str(e)}, **base)
                return {"ok": False, "trade_id": tid, "error": str(e)}

        tid = self.journal.record_trade(status=status, response=response, **base)
        out = {"ok": True, "trade_id": tid, "mode": self.mode, "status": status, "response": response}
        if intent.direction == "BUY":
            entry = intent.limit_price if intent.order_type == "LIMIT" else info["price"]
            out["stop"] = self.journal.set_stop(intent.symbol, intent.stop_loss, targets=targets, entry=entry)
        elif self.live:
            held = positions.get(intent.symbol, 0.0)
            if intent.shares is not None and intent.shares >= held * 0.9999:
                self.journal.clear_stop(intent.symbol)
                out["stop_cleared"] = True
        return out

    def raise_stop(self, symbol: str, new_stop: float, targets: Optional[List[float]] = None) -> dict:
        sym = symbol.upper()
        cur = self.journal.get_stop(sym)
        if cur is None:
            positions = parse_positions(self.client.stocks_balance())
            if sym not in positions:
                return {"ok": False, "error": f"no {sym} position or stop on record"}
        px = self.price(sym)
        if px and new_stop >= px:
            return {"ok": False, "error": f"stop {new_stop} is at/above the current price {px}; sell instead"}
        try:
            return {"ok": True, "stop": self.journal.set_stop(sym, new_stop, targets=targets)}
        except StopLoweringError as e:
            return {"ok": False, "error": str(e)}

    # ── watch (Vigía) ───────────────────────────────────────────────────
    def watch(self) -> dict:
        acct = self.account()
        alerts = []
        for p in acct["positions"]:
            sym, px, stop = p["symbol"], p["price"], p["stop"]
            if px is None:
                alerts.append({"symbol": sym, "kind": "no_price"})
                continue
            if stop is None:
                alerts.append({"symbol": sym, "kind": "missing_stop", "price": px,
                               "msg": "position without a stop -- set one now"})
                continue
            if px <= stop:
                alerts.append({"symbol": sym, "kind": "stop_hit", "price": px, "stop": stop})
            elif (px - stop) / px * 100 <= NEAR_STOP_PCT:
                alerts.append({"symbol": sym, "kind": "near_stop", "price": px, "stop": stop,
                               "distance_pct": round((px - stop) / px * 100, 2)})
            for t in p["targets"]:
                if px >= t:
                    alerts.append({"symbol": sym, "kind": "target_hit", "price": px, "target": t})
        plan = self.journal.latest_plan()
        held = {p["symbol"] for p in acct["positions"]}
        for c in ((plan or {}).get("plan") or {}).get("candidates", []) or []:
            sym = str(c.get("symbol", "")).upper()
            zone = c.get("buy_zone") or []
            if not sym or sym in held or len(zone) != 2:
                continue
            try:
                px = self.price(sym)
            except WallbitError:
                continue
            lo, hi = sorted(float(z) for z in zone)
            if px is not None and lo <= px <= hi:
                alerts.append({"symbol": sym, "kind": "in_buy_zone", "price": px, "buy_zone": [lo, hi]})
        return {"mode": self.mode, "equity": acct["equity"], "cash": acct["cash"],
                "alerts": alerts, "positions": acct["positions"]}

    def execute_stops(self) -> dict:
        """Sell every position whose price is at/below its stop."""
        results = []
        for a in self.watch()["alerts"]:
            if a["kind"] != "stop_hit":
                continue
            positions = parse_positions(self.client.stocks_balance())
            shares = positions.get(a["symbol"], 0.0)
            if shares <= 0:
                continue
            r = self.place_order(OrderIntent(symbol=a["symbol"], direction="SELL", order_type="MARKET",
                                             shares=shares, reason=f"stop hit at {a['price']} (stop {a['stop']})"))
            results.append({"symbol": a["symbol"], **r})
        return {"mode": self.mode, "executed": results}

    # ── deposits & snapshots (Cronista) ────────────────────────────────
    def _benchmark(self) -> Optional[float]:
        try:
            return self.price(BENCHMARK_SYMBOL)
        except WallbitError:
            return None

    def sync_deposits(self) -> dict:
        txs = parse_transactions(self.client.transactions(type="DEPOSIT", limit=50))
        deposits = [t for t in txs if (t["type"] in ("DEPOSIT", "") and t["status"] in ("COMPLETED", "")
                                       and t["currency"] in ("USD", "USDC", "USDT") and t["amount"] > 0)]
        known = self.journal.known_deposit_ids()
        new = [t for t in deposits if t["id"] not in known]
        equity = self.account()["equity"]
        bench = self._benchmark()

        if not self.journal.snapshots():
            # First run: everything already in the account is starting capital.
            for t in deposits:
                self.journal.record_deposit(t["amount"], external_id=t["id"], note="pre-start")
            self.journal.add_snapshot(0.0, equity, benchmark=bench, note="start")
            return {"started": True, "starting_capital": equity, "benchmark": bench}

        if not new:
            return {"new_deposits": [], "equity": equity}
        total = sum(t["amount"] for t in new)
        for t in new:
            self.journal.record_deposit(t["amount"], external_id=t["id"], note=t["date"])
        # Value just before the flow = current equity minus the fresh cash.
        self.journal.add_snapshot(max(equity - total, 0.0), total, benchmark=bench,
                                  note=f"deposit {total:.2f}")
        return {"new_deposits": new, "total": total, "equity": equity}

    def snapshot(self, note: str = "") -> dict:
        if not self.journal.snapshots():
            return self.sync_deposits()
        equity = self.account()["equity"]
        sid = self.journal.add_snapshot(equity, 0.0, benchmark=self._benchmark(), note=note or "valuation")
        return {"snapshot_id": sid, "equity": equity, **self.performance()}

    def performance(self) -> dict:
        perf = self.journal.performance()
        snaps = self.journal.snapshots()
        if snaps:
            perf["starting_capital"] = snaps[0]["flow"]
        perf["total_deposited"] = (perf.get("starting_capital") or 0.0) + sum(
            d["amount"] for d in self.journal.deposits() if d["note"] != "pre-start")
        return perf

    def weekly_report(self, days: int = 7) -> str:
        since = time.time() - days * 86400
        perf = self.performance()
        acct = self.account()

        def pct(x):
            return "n/a" if x is None else f"{x * 100:+.2f}%"

        lines = [f"# Grok Bot desk — weekly report {iso_week()}",
                 f"_mode: {self.mode}_", "",
                 "## Performance",
                 f"- Equity: ${acct['equity']:,.2f} (cash ${acct['cash']:,.2f})",
                 f"- Total deposited: ${perf['total_deposited']:,.2f}",
                 f"- TWR since start: {pct(perf['twr'])}",
                 f"- S&P 500 (SPY) since start: {pct(perf['benchmark_return'])}",
                 f"- vs S&P 500: {pct(perf.get('alpha_vs_benchmark'))}", "",
                 "## Positions"]
        if not acct["positions"]:
            lines.append("- (none)")
        for p in acct["positions"]:
            lines.append(f"- {p['symbol']}: {p['shares']:.4g} sh @ {p['price']} = ${p['value']:,.2f}"
                         f" ({p['weight_pct']}%) · stop {p['stop']} · targets {p['targets']}")
        lines += ["", "## Trades this week"]
        week_trades = [t for t in self.journal.trades(since) if t["status"] != "rejected"]
        if not week_trades:
            lines.append("- (none)")
        for t in week_trades:
            size = f"${t['amount']:.2f}" if t["amount"] else f"{t['shares']} sh"
            lines.append(f"- {time.strftime('%Y-%m-%d', time.gmtime(t['ts']))} {t['direction']} {t['symbol']}"
                         f" {size} {t['order_type']} @~{t['price']} [{t['status']}] — {t['reason']}")
        deps = [d for d in self.journal.deposits() if d["ts"] >= since and d["note"] != "pre-start"]
        lines += ["", "## Deposits this week"] + ([f"- ${d['amount']:,.2f}" for d in deps] or ["- (none)"])
        for kind, title in (("went_well", "What went well"), ("went_wrong", "What went wrong"),
                            ("lesson", "Lessons")):
            notes = self.journal.notes(since, kind)
            lines += ["", f"## {title}"] + ([f"- {n['text']}" for n in reversed(notes)] or ["- (none)"])
        return "\n".join(lines)


def intent_from_args(args: dict) -> OrderIntent:
    fields = OrderIntent.__dataclass_fields__.keys()
    clean = {k: args[k] for k in fields if k in args and args[k] not in (None, "")}
    for k in ("amount", "shares", "limit_price", "stop_price", "stop_loss"):
        if k in clean:
            clean[k] = float(clean[k])
    return OrderIntent(**clean)


__all__ = ["Desk", "OrderIntent", "intent_from_args", "live_enabled", "asdict"]
