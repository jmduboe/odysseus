"""
trading_desk_server.py

MCP server for the trading desk ("Grok Bot"): read a broker account
(Wallbit or InvertirOnline), place orders that must pass hard risk rules,
track stops / targets, journal deposits and trades, and compute TWR (USD)
vs the S&P 500.

Broker: TRADING_DESK_BROKER=wallbit|iol or {"broker": "iol"} in
data/trading_desk_rules.json (default wallbit).

Safety:
  * Dry-run by default. Real orders need TRADING_DESK_LIVE=1 or
    {"live": true} in data/trading_desk_rules.json.
  * No transfer / withdrawal tool exists.
  * Spot only, no leverage, mandatory stop on every buy, stops never lowered,
    capped risk and position size -- see src/trading_desk/guardrails.py.
"""

import asyncio
import json
import sys
from pathlib import Path

from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import TextContent, Tool

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.trading_desk.brokers import BrokerError  # noqa: E402
from src.trading_desk.desk import Desk, intent_from_args  # noqa: E402

server = Server("trading_desk")
_desk = None


def desk() -> Desk:
    global _desk
    if _desk is None:
        _desk = Desk()
    return _desk


ROLES = ["portfolio_manager", "macro", "x_analyst", "gems", "vigia", "cronista"]
NOTE_KINDS = ["lesson", "went_well", "went_wrong", "alert", "research", "macro", "x", "decision"]

_NUM = {"type": "number"}

TOOLS = [
    Tool(name="desk_account",
         description="Account snapshot: broker, account currency (USD Wallbit / ARS IOL), mode "
                     "(live/dry_run), cash, equity (and equity_usd at CCL for IOL), positions with price, "
                     "weight, stop, targets and risk to stop, plus the active risk rules.",
         inputSchema={"type": "object", "properties": {}}),
    Tool(name="desk_asset",
         description="Current price (account currency), bid/ask when available, and name of one "
                     "stock / ETF / CEDEAR.",
         inputSchema={"type": "object", "properties": {"symbol": {"type": "string"}}, "required": ["symbol"]}),
    Tool(name="desk_search_assets",
         description="Search tradable assets. Wallbit categories: MOST_POPULAR, ETF, DIVIDENDS, TECHNOLOGY, "
                     "HEALTH, CONSUMER_GOODS, ENERGY_AND_WATER, FINANCE, REAL_ESTATE, TREASURY_BILLS, "
                     "VIDEOGAMES, ARGENTINA_ADR. IOL categories (panels): cedears (default), acciones, "
                     "aDRs, titulosPublicos, obligacionesNegociables, letras.",
         inputSchema={"type": "object", "properties": {
             "search": {"type": "string"}, "category": {"type": "string"},
             "page": {"type": "integer"}, "limit": {"type": "integer"}}}),
    Tool(name="desk_history",
         description="Daily OHLCV bars (oldest first) for a symbol between start and end (YYYY-MM-DD). "
                     "IOL only (adjusted series).",
         inputSchema={"type": "object", "properties": {
             "symbol": {"type": "string"}, "start": {"type": "string"}, "end": {"type": "string"}},
             "required": ["symbol", "start"]}),
    Tool(name="desk_backtest",
         description="Backtest a rule-based strategy (trend_pullback, donchian_breakout) on daily bars with "
                     "the desk's risk caps, optional weekly deposits, TWR and a buy & hold benchmark with the "
                     "same deposits. Data: IOL adjusted series converted to USD at CCL (source iol) or CSVs "
                     "(source csv + csv_dir). Tests the RULES, not LLM stock picks: prefer a broad, fixed "
                     "symbol list. With optimize (grid) + split it returns in- vs out-of-sample results.",
         inputSchema={"type": "object", "properties": {
             "strategy": {"type": "string", "enum": ["trend_pullback", "donchian_breakout"]},
             "symbols": {"type": "array", "items": {"type": "string"}},
             "start": {"type": "string"}, "end": {"type": "string"},
             "source": {"type": "string", "enum": ["iol", "csv"]}, "csv_dir": {"type": "string"},
             "capital": _NUM, "weekly_deposit": _NUM, "fee_pct": _NUM, "whole_shares": {"type": "boolean"},
             "params": {"type": "object"},
             "optimize": {"type": "object", "description": "grid: {param: [values]}"},
             "split": {"type": "string"}},
             "required": ["strategy", "symbols", "start"]}),
    Tool(name="desk_news",
         description="Free news from RSS: Google News (US and Argentina), Yahoo Finance headlines and SEC "
                     "EDGAR filings (8-K, 10-Q...) for a ticker, or a free-text query. Newest first, "
                     "deduplicated. No cost: use this first and desk_x_search only to confirm.",
         inputSchema={"type": "object", "properties": {
             "symbol": {"type": "string"}, "query": {"type": "string"},
             "days": {"type": "number", "description": "lookback, default 3"},
             "limit": {"type": "integer"},
             "sources": {"type": "array", "items": {"type": "string",
                                                    "enum": ["google", "google_ar", "yahoo", "sec"]}}}}),
    Tool(name="desk_x_search",
         description="Research X (Twitter) with Grok's server-side X search (xAI Responses API). Returns "
                     "Grok's answer, citation URLs and the cost in USD. Billed per post fetched: keep "
                     "queries narrow (tickers, handles, dates) and max_turns low. Verify facts against "
                     "primary sources before they reach the plan.",
         inputSchema={"type": "object", "properties": {
             "query": {"type": "string"},
             "handles": {"type": "array", "items": {"type": "string"},
                         "description": "only these accounts (max 20, no @)"},
             "exclude_handles": {"type": "array", "items": {"type": "string"}},
             "from_date": {"type": "string", "description": "YYYY-MM-DD"},
             "to_date": {"type": "string", "description": "YYYY-MM-DD, exclusive"},
             "max_turns": {"type": "integer", "description": "search rounds, default 3"}},
             "required": ["query"]}),
    Tool(name="desk_orders",
         description="Open (pending) orders at the broker. IOL only.",
         inputSchema={"type": "object", "properties": {}}),
    Tool(name="desk_cancel_order",
         description="Cancel one of the desk's own pending orders by number. IOL only.",
         inputSchema={"type": "object", "properties": {"order_id": {"type": "integer"}},
                      "required": ["order_id"]}),
    Tool(name="desk_place_order",
         description="Send an order through the risk guardrails (spot only, no leverage, BUY needs stop_loss "
                     "below entry, risk and size caps, stops never lowered). Give exactly one of amount (USD) "
                     "or shares, in the account currency (IOL rounds amount down to whole CEDEARs). BUY "
                     "order_type: MARKET or LIMIT. On Wallbit a SELL may also be STOP / STOP_LIMIT; IOL "
                     "has no stop orders. Rejected orders are journaled with the reasons. In dry_run "
                     "mode nothing reaches the broker.",
         inputSchema={"type": "object", "properties": {
             "symbol": {"type": "string"},
             "direction": {"type": "string", "enum": ["BUY", "SELL"]},
             "order_type": {"type": "string", "enum": ["MARKET", "LIMIT", "STOP", "STOP_LIMIT"]},
             "amount": _NUM, "shares": _NUM, "limit_price": _NUM, "stop_price": _NUM,
             "stop_loss": {"type": "number", "description": "Protective stop for a BUY (required)."},
             "targets": {"type": "array", "items": _NUM, "description": "Take-profit prices."},
             "time_in_force": {"type": "string", "enum": ["DAY", "GTC"]},
             "reason": {"type": "string", "description": "Why: thesis / setup. Goes to the journal."}},
             "required": ["symbol", "direction", "order_type", "reason"]}),
    Tool(name="desk_raise_stop",
         description="Raise (never lower) the stop of a position, optionally replacing its targets.",
         inputSchema={"type": "object", "properties": {
             "symbol": {"type": "string"}, "stop": _NUM,
             "targets": {"type": "array", "items": _NUM}}, "required": ["symbol", "stop"]}),
    Tool(name="desk_watch",
         description="Vigía check: alerts for stop_hit, near_stop (<3%), target_hit, missing_stop and plan "
                     "candidates inside their buy_zone.",
         inputSchema={"type": "object", "properties": {}}),
    Tool(name="desk_execute_stops",
         description="Market-sell every position at or below its stop (simulated in dry_run).",
         inputSchema={"type": "object", "properties": {}}),
    Tool(name="desk_sync_deposits",
         description="Journal new deposits (Wallbit reports them; IOL does not) and take a pre-deposit "
                     "valuation snapshot for TWR. The first call sets the starting capital.",
         inputSchema={"type": "object", "properties": {}}),
    Tool(name="desk_record_deposit",
         description="Record a deposit by hand (USD value) once the money is in the account. Needed for "
                     "IOL, which doesn't report deposits. Converts ARS deposits to USD at CCL first.",
         inputSchema={"type": "object", "properties": {
             "amount_usd": _NUM, "note": {"type": "string"}}, "required": ["amount_usd"]}),
    Tool(name="desk_snapshot",
         description="Valuation snapshot (equity + SPY benchmark) for TWR tracking.",
         inputSchema={"type": "object", "properties": {"note": {"type": "string"}}}),
    Tool(name="desk_performance",
         description="TWR since start, SPY return over the same snapshots, difference, deposits.",
         inputSchema={"type": "object", "properties": {}}),
    Tool(name="desk_save_plan",
         description="Store the Portfolio Manager's weekly plan. Shape: {summary, cash_allocation, "
                     "positions:[{symbol, action, size_usd, entry, stop, targets, thesis}], "
                     "candidates:[{symbol, buy_zone:[lo,hi], stop, targets, thesis}], hedges, risks}.",
         inputSchema={"type": "object", "properties": {
             "plan": {"type": "object"}, "week": {"type": "string"}}, "required": ["plan"]}),
    Tool(name="desk_get_plan",
         description="The latest weekly plan.",
         inputSchema={"type": "object", "properties": {}}),
    Tool(name="desk_add_note",
         description="Add a journal note from a desk role.",
         inputSchema={"type": "object", "properties": {
             "role": {"type": "string", "enum": ROLES},
             "kind": {"type": "string", "enum": NOTE_KINDS},
             "text": {"type": "string"}, "symbol": {"type": "string"}}, "required": ["role", "kind", "text"]}),
    Tool(name="desk_notes",
         description="Recent journal notes, newest first. Optional kind filter and days lookback.",
         inputSchema={"type": "object", "properties": {
             "kind": {"type": "string"}, "days": _NUM, "limit": {"type": "integer"}}}),
    Tool(name="desk_trades",
         description="Journaled orders (submitted, simulated, rejected, error) over the last N days.",
         inputSchema={"type": "object", "properties": {"days": _NUM}}),
    Tool(name="desk_weekly_report",
         description="Markdown weekly summary: TWR vs S&P 500, positions, trades, deposits, lessons.",
         inputSchema={"type": "object", "properties": {"days": {"type": "integer"}}}),
    Tool(name="desk_raw",
         description="Debug: raw broker payload, to confirm parsed cash/positions match the real account. "
                     "Wallbit: checking | stocks | asset | transactions. IOL: estadocuenta | portafolio | "
                     "cotizacion | operaciones.",
         inputSchema={"type": "object", "properties": {
             "endpoint": {"type": "string"}, "symbol": {"type": "string"}}, "required": ["endpoint"]}),
]


@server.list_tools()
async def list_tools():
    return TOOLS


def _text(obj) -> list:
    if isinstance(obj, str):
        return [TextContent(type="text", text=obj)]
    return [TextContent(type="text", text=json.dumps(obj, indent=2, default=str))]


def _dispatch(name: str, a: dict):
    import time
    d = desk()
    if name == "desk_account":
        return d.account()
    if name == "desk_asset":
        return d.asset_info(a["symbol"])
    if name == "desk_search_assets":
        return d.broker.search(a.get("search", ""), a.get("category", ""), int(a.get("limit") or 20))
    if name == "desk_history":
        from datetime import date
        start = date.fromisoformat(a["start"])
        end = date.fromisoformat(a["end"]) if a.get("end") else date.today()
        return d.broker.history(a["symbol"], start, end)
    if name == "desk_backtest":
        return _backtest(d, a)
    if name == "desk_news":
        from src.trading_desk.news import SOURCES, fetch_news
        return fetch_news(a.get("symbol", ""), a.get("query", ""), days=float(a.get("days") or 3),
                          limit=int(a.get("limit") or 25), sources=tuple(a.get("sources") or SOURCES))
    if name == "desk_x_search":
        from src.trading_desk.x_search import x_search
        res = x_search(a["query"], handles=a.get("handles"), exclude_handles=a.get("exclude_handles"),
                       from_date=a.get("from_date"), to_date=a.get("to_date"),
                       max_turns=int(a.get("max_turns") or 3))
        d.journal.add_note("x_analyst", "x", f"[x_search] {a['query']} -> {len(res['citations'])} fuentes,"
                                              f" costo USD {res['cost_usd']}")
        return res
    if name == "desk_orders":
        return d.broker.open_orders()
    if name == "desk_cancel_order":
        return d.broker.cancel(int(a["order_id"]))
    if name == "desk_record_deposit":
        return d.record_deposit(float(a["amount_usd"]), a.get("note", ""))
    if name == "desk_place_order":
        targets = [float(t) for t in (a.get("targets") or [])]
        return d.place_order(intent_from_args(a), targets=targets or None)
    if name == "desk_raise_stop":
        targets = a.get("targets")
        return d.raise_stop(a["symbol"], float(a["stop"]),
                            targets=[float(t) for t in targets] if targets is not None else None)
    if name == "desk_watch":
        return d.watch()
    if name == "desk_execute_stops":
        return d.execute_stops()
    if name == "desk_sync_deposits":
        return d.sync_deposits()
    if name == "desk_snapshot":
        return d.snapshot(a.get("note", ""))
    if name == "desk_performance":
        return d.performance()
    if name == "desk_save_plan":
        plan = a["plan"]
        if isinstance(plan, str):
            plan = json.loads(plan)
        return {"saved_week": d.journal.save_plan(plan, a.get("week") or None)}
    if name == "desk_get_plan":
        return d.journal.latest_plan() or {"plan": None}
    if name == "desk_add_note":
        return {"note_id": d.journal.add_note(a["role"], a["kind"], a["text"], a.get("symbol", ""))}
    if name == "desk_notes":
        days = a.get("days")
        since = time.time() - float(days) * 86400 if days else None
        return d.journal.notes(since, a.get("kind", ""), int(a.get("limit") or 50))
    if name == "desk_trades":
        days = float(a.get("days") or 7)
        return d.journal.trades(time.time() - days * 86400)
    if name == "desk_weekly_report":
        return d.weekly_report(int(a.get("days") or 7))
    if name == "desk_raw":
        return d.broker.raw(a["endpoint"], a.get("symbol", ""))
    return {"error": f"unknown tool {name}"}


def _backtest(d: Desk, a: dict):
    from datetime import date
    from src.trading_desk import backtest as bt

    start = date.fromisoformat(a["start"])
    end = date.fromisoformat(a["end"]) if a.get("end") else date.today()
    data, bench, currency = bt.load_data(a["symbols"], start, end, source=a.get("source") or "iol",
                                         csv_dir=a.get("csv_dir"))
    r = d.rules
    cfg = bt.Config(capital=float(a.get("capital") or 200), weekly_deposit=float(a.get("weekly_deposit") or 0),
                    risk_pct=r.max_risk_per_trade_pct, max_position_pct=r.max_position_pct,
                    fee_pct=float(a.get("fee_pct") or 0),
                    whole_shares=bool(a.get("whole_shares", d.broker.whole_shares)))
    cls = bt.STRATEGIES[a["strategy"]]
    if a.get("optimize"):
        if not a.get("split"):
            return {"error": "optimize needs split (out-of-sample start date)"}
        return bt.optimize(cls, a["optimize"], data, a["split"], cfg, start=a["start"], end=end.isoformat(),
                           benchmark=bench)
    res = bt.run(cls(**(a.get("params") or {})), data, cfg, start=a["start"], end=end.isoformat(),
                 benchmark=bench)
    return bt.report(res, currency)


@server.call_tool()
async def call_tool(name: str, arguments: dict):
    try:
        result = await asyncio.to_thread(_dispatch, name, arguments or {})
    except BrokerError as e:
        result = {"error": str(e)}
    except RuntimeError as e:  # XSearchError and friends
        result = {"error": str(e)}
    except (KeyError, ValueError, TypeError) as e:
        result = {"error": f"bad arguments: {e}"}
    return _text(result)


async def run():
    async with stdio_server() as (read_stream, write_stream):
        await server.run(read_stream, write_stream, server.create_initialization_options())


if __name__ == "__main__":
    asyncio.run(run())
