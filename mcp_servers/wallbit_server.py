"""
wallbit_server.py

MCP server for the trading desk ("Grok Bot"): read a Wallbit account, place
orders that must pass hard risk rules, track stops / targets, journal
deposits and trades, and compute TWR vs the S&P 500.

Safety:
  * Dry-run by default. Real orders need WALLBIT_LIVE=1 or {"live": true}
    in data/trading_desk_rules.json.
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

from src.trading_desk.desk import Desk, intent_from_args  # noqa: E402
from src.trading_desk.wallbit_client import WallbitError  # noqa: E402

server = Server("wallbit")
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
         description="Wallbit account snapshot: mode (live/dry_run), cash, equity, positions with price, "
                     "weight, stop, targets and risk to stop, plus the active risk rules.",
         inputSchema={"type": "object", "properties": {}}),
    Tool(name="desk_asset",
         description="Current price and details of one stock/ETF on Wallbit.",
         inputSchema={"type": "object", "properties": {"symbol": {"type": "string"}}, "required": ["symbol"]}),
    Tool(name="desk_search_assets",
         description="Search Wallbit's tradable assets by text and/or category (MOST_POPULAR, ETF, DIVIDENDS, "
                     "TECHNOLOGY, HEALTH, CONSUMER_GOODS, ENERGY_AND_WATER, FINANCE, REAL_ESTATE, "
                     "TREASURY_BILLS, VIDEOGAMES, ARGENTINA_ADR).",
         inputSchema={"type": "object", "properties": {
             "search": {"type": "string"}, "category": {"type": "string"},
             "page": {"type": "integer"}, "limit": {"type": "integer"}}}),
    Tool(name="desk_transactions",
         description="Wallbit transactions (raw). Optional type (TRADE, DEPOSIT, WITHDRAWAL), status, "
                     "from_date/to_date YYYY-MM-DD.",
         inputSchema={"type": "object", "properties": {
             "type": {"type": "string"}, "status": {"type": "string"},
             "from_date": {"type": "string"}, "to_date": {"type": "string"}, "page": {"type": "integer"}}}),
    Tool(name="desk_place_order",
         description="Send an order through the risk guardrails (spot only, no leverage, BUY needs stop_loss "
                     "below entry, risk and size caps, stops never lowered). Give exactly one of amount (USD) "
                     "or shares. BUY order_type: MARKET or LIMIT. SELL may also be STOP / STOP_LIMIT. "
                     "Rejected orders are journaled with the reasons. In dry_run mode nothing reaches Wallbit.",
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
         description="Journal new Wallbit deposits and take a pre-deposit valuation snapshot for TWR. "
                     "The first call sets the starting capital.",
         inputSchema={"type": "object", "properties": {}}),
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
         description="Debug: raw Wallbit payload for checking | stocks | asset (needs symbol). Use it to "
                     "confirm the parsed cash/positions match the real account.",
         inputSchema={"type": "object", "properties": {
             "endpoint": {"type": "string", "enum": ["checking", "stocks", "asset"]},
             "symbol": {"type": "string"}}, "required": ["endpoint"]}),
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
        info = d.asset_info(a["symbol"])
        return info
    if name == "desk_search_assets":
        return d.client.search_assets(a.get("search", ""), a.get("category", ""),
                                      int(a.get("page") or 1), int(a.get("limit") or 10))
    if name == "desk_transactions":
        return d.client.transactions(page=int(a.get("page") or 1), type=a.get("type", ""),
                                     status=a.get("status", ""), from_date=a.get("from_date", ""),
                                     to_date=a.get("to_date", ""))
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
        ep = a["endpoint"]
        if ep == "checking":
            return d.client.checking_balance()
        if ep == "stocks":
            return d.client.stocks_balance()
        return d.client.asset(a.get("symbol") or "SPY")
    return {"error": f"unknown tool {name}"}


@server.call_tool()
async def call_tool(name: str, arguments: dict):
    try:
        result = await asyncio.to_thread(_dispatch, name, arguments or {})
    except WallbitError as e:
        result = {"error": str(e)}
    except (KeyError, ValueError, TypeError) as e:
        result = {"error": f"bad arguments: {e}"}
    return _text(result)


async def run():
    async with stdio_server() as (read_stream, write_stream):
        await server.run(read_stream, write_stream, server.create_initialization_options())


if __name__ == "__main__":
    asyncio.run(run())
