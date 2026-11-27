"""The Cronista's ledger: deposits, trades, stops, targets, plans, notes and
equity snapshots in one SQLite file, plus the TWR maths.

TWR (time-weighted return) chains the sub-period returns between cash flows
so the weekly $100 deposits do not count as performance:

    r_i  = V_i / (V_{i-1} + F_{i-1}) - 1
    TWR  = prod(1 + r_i) - 1

where V_i is the portfolio value measured just *before* the flow F_i that
happens at snapshot i.
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, List, Optional

SCHEMA = """
CREATE TABLE IF NOT EXISTS deposits (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    amount REAL NOT NULL,
    external_id TEXT UNIQUE,
    note TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS trades (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    symbol TEXT NOT NULL,
    direction TEXT NOT NULL,
    order_type TEXT NOT NULL,
    amount REAL,
    shares REAL,
    price REAL,
    limit_price REAL,
    stop_price REAL,
    stop_loss REAL,
    currency TEXT DEFAULT 'USD',   -- account currency of amount/price
    mode TEXT NOT NULL,            -- live | dry_run
    status TEXT NOT NULL,          -- submitted | simulated | rejected | error
    reason TEXT DEFAULT '',
    response TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS stops (
    symbol TEXT PRIMARY KEY,
    stop REAL NOT NULL,
    targets TEXT DEFAULT '[]',     -- JSON list of take-profit prices
    entry REAL,
    updated_ts REAL NOT NULL,
    history TEXT DEFAULT '[]'      -- JSON list of [ts, stop]
);
CREATE TABLE IF NOT EXISTS snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    value_before_flow REAL NOT NULL,
    flow REAL NOT NULL DEFAULT 0,
    benchmark REAL,                -- S&P 500 proxy price (SPY) at ts
    note TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS plans (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    week TEXT NOT NULL,
    ts REAL NOT NULL,
    plan TEXT NOT NULL             -- JSON
);
CREATE TABLE IF NOT EXISTS notes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    role TEXT NOT NULL,
    kind TEXT NOT NULL,            -- lesson | went_well | went_wrong | alert | research | macro | x
    symbol TEXT DEFAULT '',
    text TEXT NOT NULL
);
"""


class StopLoweringError(ValueError):
    pass


def default_db_path(broker: str = "wallbit") -> Path:
    """One ledger per broker: trading_desk.db (Wallbit), trading_desk_iol.db..."""
    try:
        from src.constants import DATA_DIR
        base = Path(DATA_DIR)
    except Exception:
        base = Path(os.environ.get("ODYSSEUS_DATA_DIR", "data"))
    return base / ("trading_desk.db" if broker == "wallbit" else f"trading_desk_{broker}.db")


def iso_week(ts: Optional[float] = None) -> str:
    d = datetime.fromtimestamp(ts if ts is not None else time.time(), tz=timezone.utc)
    y, w, _ = d.isocalendar()
    return f"{y}-W{w:02d}"


def compute_twr(snapshots: Iterable[dict]) -> Optional[float]:
    """snapshots: dicts with value_before_flow and flow, in time order."""
    rows = list(snapshots)
    if len(rows) < 2:
        return None
    growth = 1.0
    for prev, cur in zip(rows, rows[1:]):
        base = prev["value_before_flow"] + prev["flow"]
        if base <= 0:
            continue
        growth *= cur["value_before_flow"] / base
    return growth - 1.0


class Journal:
    def __init__(self, path: Optional[Path] = None, broker: str = "wallbit"):
        self.path = Path(path) if path else default_db_path(broker)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._conn() as c:
            c.executescript(SCHEMA)
            cols = {r[1] for r in c.execute("PRAGMA table_info(trades)")}
            if "currency" not in cols:
                c.execute("ALTER TABLE trades ADD COLUMN currency TEXT DEFAULT 'USD'")

    @contextmanager
    def _conn(self):
        conn = sqlite3.connect(str(self.path), timeout=10)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    # ── deposits ────────────────────────────────────────────────────────
    def record_deposit(self, amount: float, *, ts: Optional[float] = None,
                       external_id: Optional[str] = None, note: str = "") -> bool:
        """Returns False if this external_id was already journaled."""
        with self._conn() as c:
            try:
                c.execute("INSERT INTO deposits(ts, amount, external_id, note) VALUES (?,?,?,?)",
                          (ts or time.time(), float(amount), external_id, note))
            except sqlite3.IntegrityError:
                return False
        return True

    def known_deposit_ids(self) -> set:
        with self._conn() as c:
            return {r[0] for r in c.execute("SELECT external_id FROM deposits WHERE external_id IS NOT NULL")}

    def deposits(self) -> List[dict]:
        with self._conn() as c:
            return [dict(r) for r in c.execute("SELECT * FROM deposits ORDER BY ts")]

    # ── trades ──────────────────────────────────────────────────────────
    def record_trade(self, **kw) -> int:
        cols = ["ts", "symbol", "direction", "order_type", "amount", "shares", "price",
                "limit_price", "stop_price", "stop_loss", "currency", "mode", "status", "reason", "response"]
        kw.setdefault("ts", time.time())
        kw.setdefault("currency", "USD")
        if not isinstance(kw.get("response", ""), str):
            kw["response"] = json.dumps(kw["response"])[:4000]
        vals = [kw.get(k) for k in cols]
        with self._conn() as c:
            cur = c.execute(f"INSERT INTO trades({','.join(cols)}) VALUES ({','.join('?' * len(cols))})", vals)
            return int(cur.lastrowid)

    def trades(self, since: Optional[float] = None) -> List[dict]:
        with self._conn() as c:
            q, args = "SELECT * FROM trades", ()
            if since is not None:
                q, args = q + " WHERE ts >= ?", (since,)
            return [dict(r) for r in c.execute(q + " ORDER BY ts", args)]

    def orders_today(self) -> int:
        start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        with self._conn() as c:
            return c.execute("SELECT COUNT(*) FROM trades WHERE ts >= ? AND status IN ('submitted','simulated')",
                             (start,)).fetchone()[0]

    # ── stops & targets ─────────────────────────────────────────────────
    def get_stop(self, symbol: str) -> Optional[dict]:
        with self._conn() as c:
            r = c.execute("SELECT * FROM stops WHERE symbol = ?", (symbol.upper(),)).fetchone()
        if not r:
            return None
        d = dict(r)
        d["targets"] = json.loads(d.get("targets") or "[]")
        d["history"] = json.loads(d.get("history") or "[]")
        return d

    def stops(self) -> List[dict]:
        with self._conn() as c:
            syms = [r[0] for r in c.execute("SELECT symbol FROM stops ORDER BY symbol")]
        return [self.get_stop(s) for s in syms]

    def set_stop(self, symbol: str, stop: float, *, targets: Optional[List[float]] = None,
                 entry: Optional[float] = None) -> dict:
        """Create or raise a stop. Lowering an existing stop raises
        StopLoweringError -- the stop is never lowered."""
        sym = symbol.upper()
        stop = float(stop)
        if stop <= 0:
            raise ValueError("stop must be positive")
        now = time.time()
        cur = self.get_stop(sym)
        with self._conn() as c:
            if cur is None:
                c.execute("INSERT INTO stops(symbol, stop, targets, entry, updated_ts, history) VALUES (?,?,?,?,?,?)",
                          (sym, stop, json.dumps(targets or []), entry, now, json.dumps([[now, stop]])))
            else:
                if stop < cur["stop"] - 1e-9:
                    raise StopLoweringError(
                        f"{sym}: stop {stop} is below the current stop {cur['stop']}; stops are never lowered")
                hist = cur["history"] + ([[now, stop]] if stop != cur["stop"] else [])
                c.execute("UPDATE stops SET stop=?, targets=?, entry=COALESCE(entry, ?), updated_ts=?, history=? WHERE symbol=?",
                          (stop, json.dumps(targets if targets is not None else cur["targets"]), entry, now,
                           json.dumps(hist), sym))
        return self.get_stop(sym)

    def clear_stop(self, symbol: str) -> None:
        """Only for a fully closed position."""
        with self._conn() as c:
            c.execute("DELETE FROM stops WHERE symbol = ?", (symbol.upper(),))

    # ── snapshots / TWR ─────────────────────────────────────────────────
    def add_snapshot(self, value_before_flow: float, flow: float = 0.0, *,
                     benchmark: Optional[float] = None, note: str = "", ts: Optional[float] = None) -> int:
        with self._conn() as c:
            cur = c.execute("INSERT INTO snapshots(ts, value_before_flow, flow, benchmark, note) VALUES (?,?,?,?,?)",
                            (ts or time.time(), float(value_before_flow), float(flow), benchmark, note))
            return int(cur.lastrowid)

    def snapshots(self) -> List[dict]:
        with self._conn() as c:
            return [dict(r) for r in c.execute("SELECT * FROM snapshots ORDER BY ts, id")]

    def performance(self) -> dict:
        snaps = self.snapshots()
        out = {
            "twr": compute_twr(snaps),
            "benchmark_return": None,
            "snapshots": len(snaps),
            "total_deposited": sum(d["amount"] for d in self.deposits()),
            "last_value": snaps[-1]["value_before_flow"] + snaps[-1]["flow"] if snaps else None,
        }
        bench = [s["benchmark"] for s in snaps if s.get("benchmark")]
        if len(bench) >= 2:
            out["benchmark_return"] = bench[-1] / bench[0] - 1.0
        if out["twr"] is not None and out["benchmark_return"] is not None:
            out["alpha_vs_benchmark"] = out["twr"] - out["benchmark_return"]
        return out

    # ── plans & notes ───────────────────────────────────────────────────
    def save_plan(self, plan: dict, week: Optional[str] = None) -> str:
        wk = week or iso_week()
        with self._conn() as c:
            c.execute("INSERT INTO plans(week, ts, plan) VALUES (?,?,?)", (wk, time.time(), json.dumps(plan)))
        return wk

    def latest_plan(self) -> Optional[dict]:
        with self._conn() as c:
            r = c.execute("SELECT * FROM plans ORDER BY ts DESC, id DESC LIMIT 1").fetchone()
        if not r:
            return None
        return {"week": r["week"], "ts": r["ts"], "plan": json.loads(r["plan"])}

    def add_note(self, role: str, kind: str, text: str, symbol: str = "") -> int:
        with self._conn() as c:
            cur = c.execute("INSERT INTO notes(ts, role, kind, symbol, text) VALUES (?,?,?,?,?)",
                            (time.time(), role, kind, symbol.upper(), text))
            return int(cur.lastrowid)

    def notes(self, since: Optional[float] = None, kind: str = "", limit: int = 200) -> List[dict]:
        q, args = "SELECT * FROM notes WHERE 1=1", []
        if since is not None:
            q += " AND ts >= ?"
            args.append(since)
        if kind:
            q += " AND kind = ?"
            args.append(kind)
        q += " ORDER BY ts DESC LIMIT ?"
        args.append(int(limit))
        with self._conn() as c:
            return [dict(r) for r in c.execute(q, args)]
