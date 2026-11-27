"""Daily-bar backtester for the desk's rule-based layer, Freqtrade style.

What it tests: fixed, written-down entry / stop / exit rules. What it can't
honestly test: the LLM's stock picking (the model has seen the future during
training). Validate the rules on a broad, fixed universe; measure the LLM
filter live.

Execution model (no look-ahead):
  * Signals are computed on day i's close and filled at day i+1's open.
  * Stops and targets are checked intraday on every bar. A gap through the
    stop fills at the open, not at the stop. Stop wins if both hit the same day.
  * Sizing uses the same caps as the live desk: risk to stop <= risk %,
    position <= position %, cost <= cash (no leverage), whole shares
    optional, fees and slippage on every fill.
  * Stops only ratchet up.
  * Optional weekly deposits; performance is TWR, so deposits don't count as
    return. Benchmark: buy & hold with the same deposits ("todo a SPY").
"""

from __future__ import annotations

import csv
import itertools
import math
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Tuple

Bars = List[dict]   # [{date: "YYYY-MM-DD", open, high, low, close, volume}], oldest first


# ── indicators (value at i uses data up to and including i) ──────────────

def sma(xs: Sequence[float], n: int) -> List[Optional[float]]:
    out, s = [], 0.0
    for i, x in enumerate(xs):
        s += x
        if i >= n:
            s -= xs[i - n]
        out.append(s / n if i >= n - 1 else None)
    return out


def ema(xs: Sequence[float], n: int) -> List[Optional[float]]:
    out: List[Optional[float]] = []
    k, prev = 2 / (n + 1), None
    for i, x in enumerate(xs):
        if i < n - 1:
            out.append(None)
            continue
        prev = (sum(xs[:n]) / n) if prev is None else x * k + prev * (1 - k)
        out.append(prev)
    return out


def atr(bars: Bars, n: int = 14) -> List[Optional[float]]:
    trs = []
    for i, b in enumerate(bars):
        pc = bars[i - 1]["close"] if i else b["close"]
        trs.append(max(b["high"] - b["low"], abs(b["high"] - pc), abs(b["low"] - pc)))
    out: List[Optional[float]] = []
    prev = None
    for i, tr in enumerate(trs):
        if i < n - 1:
            out.append(None)
        elif prev is None:
            prev = sum(trs[:n]) / n
            out.append(prev)
        else:
            prev = (prev * (n - 1) + tr) / n   # Wilder
            out.append(prev)
    return out


def rsi(xs: Sequence[float], n: int = 14) -> List[Optional[float]]:
    out: List[Optional[float]] = [None]
    gain = loss = 0.0
    for i in range(1, len(xs)):
        ch = xs[i] - xs[i - 1]
        g, l_ = max(ch, 0.0), max(-ch, 0.0)
        if i <= n:
            gain += g / n
            loss += l_ / n
            out.append(None if i < n else (100.0 if loss == 0 else 100 - 100 / (1 + gain / loss)))
        else:
            gain = (gain * (n - 1) + g) / n
            loss = (loss * (n - 1) + l_) / n
            out.append(100.0 if loss == 0 else 100 - 100 / (1 + gain / loss))
    return out


def highest(xs: Sequence[float], n: int) -> List[Optional[float]]:
    return [max(xs[i - n + 1:i + 1]) if i >= n - 1 else None for i in range(len(xs))]


def lowest(xs: Sequence[float], n: int) -> List[Optional[float]]:
    return [min(xs[i - n + 1:i + 1]) if i >= n - 1 else None for i in range(len(xs))]


# ── strategies ────────────────────────────────────────────────────────────

class Strategy:
    """Subclass and override. `ind` is whatever `indicators` returns; only
    read index <= i in entry/exit/stops (the engine fills on i+1)."""

    name = "base"
    params: Dict[str, float] = {}
    warmup = 0

    def __init__(self, **overrides):
        self.p = {**self.params, **overrides}

    def indicators(self, bars: Bars) -> dict:
        return {}

    def entry(self, i: int, bars: Bars, ind: dict) -> bool:
        return False

    def exit(self, i: int, bars: Bars, ind: dict, pos: "Position") -> bool:
        return False

    def initial_stop(self, i: int, bars: Bars, ind: dict) -> Optional[float]:
        return None

    def trail_stop(self, i: int, bars: Bars, ind: dict, pos: "Position") -> Optional[float]:
        return None

    def target(self, entry: float, stop: float) -> Optional[float]:
        r = self.p.get("target_r")
        return entry + r * (entry - stop) if r else None


class TrendPullback(Strategy):
    """Uptrend (close > slow SMA) + close crosses back above the fast SMA.
    Stop: close - atr_stop * ATR. Trailing: highest close since entry -
    atr_trail * ATR. Exit when the close loses the slow SMA."""

    name = "trend_pullback"
    params = {"fast": 20, "slow": 100, "atr_n": 14, "atr_stop": 2.0, "atr_trail": 3.0, "target_r": 0}

    @property
    def warmup(self):
        return int(max(self.p["slow"], self.p["atr_n"])) + 1

    def indicators(self, bars):
        c = [b["close"] for b in bars]
        return {"fast": sma(c, int(self.p["fast"])), "slow": sma(c, int(self.p["slow"])),
                "atr": atr(bars, int(self.p["atr_n"])), "close": c}

    def entry(self, i, bars, ind):
        f, s, c = ind["fast"], ind["slow"], ind["close"]
        if i < 1 or None in (f[i], s[i], f[i - 1]):
            return False
        return c[i] > s[i] and c[i - 1] <= f[i - 1] and c[i] > f[i]

    def exit(self, i, bars, ind, pos):
        return ind["slow"][i] is not None and ind["close"][i] < ind["slow"][i]

    def initial_stop(self, i, bars, ind):
        a = ind["atr"][i]
        return ind["close"][i] - self.p["atr_stop"] * a if a else None

    def trail_stop(self, i, bars, ind, pos):
        a = ind["atr"][i]
        return pos.highest_close - self.p["atr_trail"] * a if a else None


class DonchianBreakout(Strategy):
    """Close above the highest high of `entry_n` days. Stop: atr_stop * ATR.
    Exit: close below the lowest low of `exit_n` days."""

    name = "donchian_breakout"
    params = {"entry_n": 55, "exit_n": 20, "atr_n": 14, "atr_stop": 2.0, "target_r": 0}

    @property
    def warmup(self):
        return int(max(self.p["entry_n"], self.p["exit_n"], self.p["atr_n"])) + 1

    def indicators(self, bars):
        return {"hh": highest([b["high"] for b in bars], int(self.p["entry_n"])),
                "ll": lowest([b["low"] for b in bars], int(self.p["exit_n"])),
                "atr": atr(bars, int(self.p["atr_n"])), "close": [b["close"] for b in bars]}

    def entry(self, i, bars, ind):
        return i >= 1 and ind["hh"][i - 1] is not None and ind["close"][i] > ind["hh"][i - 1]

    def exit(self, i, bars, ind, pos):
        return i >= 1 and ind["ll"][i - 1] is not None and ind["close"][i] < ind["ll"][i - 1]

    def initial_stop(self, i, bars, ind):
        a = ind["atr"][i]
        return ind["close"][i] - self.p["atr_stop"] * a if a else None


STRATEGIES: Dict[str, type] = {s.name: s for s in (TrendPullback, DonchianBreakout)}


# ── engine ────────────────────────────────────────────────────────────────

@dataclass
class Config:
    capital: float = 200.0
    weekly_deposit: float = 0.0
    risk_pct: float = 2.0
    max_position_pct: float = 25.0
    max_positions: int = 5
    fee_pct: float = 0.0           # e.g. 0.5 for IOL (comisión + derechos), per side
    fee_fixed: float = 0.0
    slippage_pct: float = 0.05
    whole_shares: bool = False


@dataclass
class Position:
    symbol: str
    shares: float
    entry: float
    stop: float
    target: Optional[float]
    entry_date: str
    highest_close: float
    fees: float = 0.0
    stop_at_entry: float = 0.0


@dataclass
class Trade:
    symbol: str
    entry_date: str
    exit_date: str
    entry: float
    exit: float
    shares: float
    pnl: float
    r_multiple: float
    reason: str


@dataclass
class Result:
    strategy: str
    params: dict
    start: str
    end: str
    equity: List[Tuple[str, float]] = field(default_factory=list)
    flows: Dict[str, float] = field(default_factory=dict)
    trades: List[Trade] = field(default_factory=list)
    open_positions: List[Position] = field(default_factory=list)
    exposure: List[float] = field(default_factory=list)
    benchmark: Optional[dict] = None
    metrics: dict = field(default_factory=dict)


def _fill(px: float, side: str, cfg: Config) -> float:
    s = cfg.slippage_pct / 100
    return px * (1 + s) if side == "buy" else px * (1 - s)


def _fee(notional: float, cfg: Config) -> float:
    return notional * cfg.fee_pct / 100 + (cfg.fee_fixed if notional > 0 else 0.0)


def _week(d: str) -> Tuple[int, int]:
    return date.fromisoformat(d).isocalendar()[:2]


def run(strategy: Strategy, data: Dict[str, Bars], cfg: Optional[Config] = None,
        start: Optional[str] = None, end: Optional[str] = None,
        benchmark: Optional[Bars] = None) -> Result:
    cfg = cfg or Config()
    data = {s: b for s, b in data.items() if b}
    ind = {s: strategy.indicators(b) for s, b in data.items()}
    idx = {s: {b["date"]: i for i, b in enumerate(b_)} for s, b_ in data.items()}
    calendar = sorted({b["date"] for bars in data.values() for b in bars
                       if (not start or b["date"] >= start) and (not end or b["date"] <= end)})
    res = Result(strategy.name, dict(strategy.p), calendar[0] if calendar else "", calendar[-1] if calendar else "")
    if not calendar:
        res.metrics = metrics(res)
        return res

    cash = cfg.capital
    positions: Dict[str, Position] = {}
    pending: Dict[str, Tuple[str, Optional[float]]] = {}   # sym -> ("buy", stop) | ("sell", None)
    last_close: Dict[str, float] = {}
    prev_week = None

    def close_pos(sym, px, d, reason):
        nonlocal cash
        p = positions.pop(sym)
        fill = _fill(px, "sell", cfg)
        fee = _fee(fill * p.shares, cfg)
        cash += fill * p.shares - fee
        pnl = (fill - p.entry) * p.shares - fee - p.fees
        risk = (p.entry - p.stop_at_entry) * p.shares
        res.trades.append(Trade(sym, p.entry_date, d, round(p.entry, 4), round(fill, 4), p.shares,
                                round(pnl, 2), round(pnl / risk, 2) if risk > 0 else 0.0, reason))

    for d in calendar:
        # deposits land at the start of the first trading day of each week
        wk = _week(d)
        if cfg.weekly_deposit and prev_week is not None and wk != prev_week:
            cash += cfg.weekly_deposit
            res.flows[d] = res.flows.get(d, 0.0) + cfg.weekly_deposit
        prev_week = wk

        # 1. fills at the open
        for sym, (side, stop) in list(pending.items()):
            i = idx[sym].get(d)
            if i is None:
                continue
            bar = data[sym][i]
            del pending[sym]
            if side == "sell" and sym in positions:
                close_pos(sym, bar["open"], d, "exit_signal")
            elif side == "buy" and sym not in positions and len(positions) < cfg.max_positions:
                px = _fill(bar["open"], "buy", cfg)
                if stop is None or px <= stop:
                    continue
                equity = cash + sum(p.shares * last_close.get(s, p.entry) for s, p in positions.items())
                by_risk = equity * cfg.risk_pct / 100 / (px - stop)
                by_size = equity * cfg.max_position_pct / 100 / px
                by_cash = max(cash - cfg.fee_fixed, 0) / (px * (1 + cfg.fee_pct / 100))
                shares = min(by_risk, by_size, by_cash)
                shares = math.floor(shares) if cfg.whole_shares else math.floor(shares * 1e6) / 1e6
                if shares <= 0:
                    continue
                fee = _fee(px * shares, cfg)
                cash -= px * shares + fee
                positions[sym] = Position(sym, shares, px, stop, strategy.target(px, stop), d,
                                          bar["close"], fee, stop_at_entry=stop)

        # 2. intraday stops / targets
        for sym, p in list(positions.items()):
            i = idx[sym].get(d)
            if i is None:
                continue
            bar = data[sym][i]
            if bar["low"] <= p.stop:
                close_pos(sym, min(bar["open"], p.stop), d,
                          "trailing_stop" if p.stop > p.stop_at_entry else "stop")
            elif p.target and bar["high"] >= p.target:
                close_pos(sym, max(bar["open"], p.target), d, "target")

        # 3. signals on the close
        for sym, bars in data.items():
            i = idx[sym].get(d)
            if i is None:
                continue
            last_close[sym] = bars[i]["close"]
            if i < strategy.warmup:
                continue
            if sym in positions:
                p = positions[sym]
                p.highest_close = max(p.highest_close, bars[i]["close"])
                new = strategy.trail_stop(i, bars, ind[sym], p)
                if new is not None and new > p.stop:
                    p.stop = new            # ratchet: never lowered
                if strategy.exit(i, bars, ind[sym], p):
                    pending[sym] = ("sell", None)
            elif sym not in pending and strategy.entry(i, bars, ind[sym]):
                stop = strategy.initial_stop(i, bars, ind[sym])
                if stop and stop < bars[i]["close"]:
                    pending[sym] = ("buy", stop)

        invested = sum(p.shares * last_close.get(s, p.entry) for s, p in positions.items())
        eq = cash + invested
        res.equity.append((d, round(eq, 6)))
        res.exposure.append(invested / eq if eq > 0 else 0.0)

    res.open_positions = list(positions.values())
    if benchmark:
        res.benchmark = buy_and_hold(benchmark, calendar, cfg, res.flows)
    res.metrics = metrics(res)
    return res


def buy_and_hold(bars: Bars, calendar: List[str], cfg: Config, flows: Dict[str, float]) -> dict:
    """Same capital and the same deposits, all into one instrument at the open."""
    by_date = {b["date"]: b for b in bars}
    shares, cash, curve = 0.0, cfg.capital, []
    last = None
    for d in calendar:
        cash += flows.get(d, 0.0)
        b = by_date.get(d)
        if b:
            if cash > 0:
                px = _fill(b["open"], "buy", cfg)
                q = cash / (px * (1 + cfg.fee_pct / 100))
                q = math.floor(q) if cfg.whole_shares else q
                if q > 0:
                    cash -= px * q + _fee(px * q, cfg)
                    shares += q
            last = b["close"]
        if last is not None:
            curve.append((d, shares * last + cash))
    return {"final_value": round(curve[-1][1], 2) if curve else None,
            "twr": twr(curve, flows)}


# ── metrics ───────────────────────────────────────────────────────────────

def twr(curve: List[Tuple[str, float]], flows: Dict[str, float]) -> Optional[float]:
    """Chain daily returns; a flow at day d is added to the previous close."""
    if len(curve) < 2:
        return None
    g = 1.0
    for (_, prev), (d, cur) in zip(curve, curve[1:]):
        base = prev + flows.get(d, 0.0)
        if base > 0:
            g *= cur / base
    return g - 1.0


def metrics(res: Result) -> dict:
    curve, flows = res.equity, res.flows
    out: dict = {"days": len(curve), "trades": len(res.trades)}
    if len(curve) < 2:
        return out
    rets = []
    for (_, prev), (d, cur) in zip(curve, curve[1:]):
        base = prev + flows.get(d, 0.0)
        rets.append(cur / base - 1 if base > 0 else 0.0)
    total = twr(curve, flows)
    years = len(rets) / 252
    idx_curve, g, peak, mdd = [], 1.0, 1.0, 0.0
    for r in rets:
        g *= 1 + r
        peak = max(peak, g)
        mdd = max(mdd, 1 - g / peak)
        idx_curve.append(g)
    mean = sum(rets) / len(rets)
    sd = math.sqrt(sum((r - mean) ** 2 for r in rets) / max(len(rets) - 1, 1))
    wins = [t for t in res.trades if t.pnl > 0]
    losses = [t for t in res.trades if t.pnl <= 0]
    gross_win, gross_loss = sum(t.pnl for t in wins), -sum(t.pnl for t in losses)
    out.update({
        "twr": total,
        "cagr": (1 + total) ** (1 / years) - 1 if years > 0 and total > -1 else None,
        "max_drawdown": mdd,
        "sharpe": mean / sd * math.sqrt(252) if sd > 0 else None,
        "win_rate": len(wins) / len(res.trades) if res.trades else None,
        "profit_factor": gross_win / gross_loss if gross_loss > 0 else None,
        "avg_r": sum(t.r_multiple for t in res.trades) / len(res.trades) if res.trades else None,
        "exposure": sum(res.exposure) / len(res.exposure) if res.exposure else None,
        "final_value": curve[-1][1],
        "deposited": sum(flows.values()),
        "open_positions": len(res.open_positions),
    })
    if out["cagr"] is not None and mdd > 0:
        out["calmar"] = out["cagr"] / mdd
    if res.benchmark:
        out["benchmark_twr"] = res.benchmark["twr"]
        out["benchmark_final_value"] = res.benchmark["final_value"]
        if total is not None and res.benchmark["twr"] is not None:
            out["vs_benchmark"] = total - res.benchmark["twr"]
    return out


# ── optimisation with an out-of-sample check ──────────────────────────────

def optimize(strategy_cls: type, grid: Dict[str, Iterable], data: Dict[str, Bars], split: str,
             cfg: Optional[Config] = None, objective: str = "calmar", top: int = 5,
             start: Optional[str] = None, end: Optional[str] = None,
             benchmark: Optional[Bars] = None) -> List[dict]:
    """Grid search on [start, split), then re-run the best `top` on
    [split, end]. Trust the out-of-sample column, not the in-sample one."""
    keys = list(grid)
    rows = []
    for combo in itertools.product(*(list(grid[k]) for k in keys)):
        params = dict(zip(keys, combo))
        r = run(strategy_cls(**params), data, cfg, start=start, end=_day_before(split))
        score = r.metrics.get(objective)
        rows.append((score if score is not None else float("-inf"), params, r.metrics))
    rows.sort(key=lambda x: x[0], reverse=True)
    out = []
    for score, params, m_in in rows[:top]:
        r_out = run(strategy_cls(**params), data, cfg, start=split, end=end, benchmark=benchmark)
        out.append({"params": params, "in_sample": _brief(m_in), "out_of_sample": _brief(r_out.metrics)})
    return out


def _day_before(d: str) -> str:
    from datetime import timedelta
    return (date.fromisoformat(d) - timedelta(days=1)).isoformat()


def _brief(m: dict) -> dict:
    keys = ("twr", "cagr", "max_drawdown", "sharpe", "calmar", "trades", "win_rate", "profit_factor",
            "benchmark_twr", "vs_benchmark")
    return {k: (round(m[k], 4) if isinstance(m.get(k), float) else m.get(k)) for k in keys if k in m}


# ── data ──────────────────────────────────────────────────────────────────

def load_csv(path: Path) -> Bars:
    """Generic OHLCV CSV (date,open,high,low,close[,adj close][,volume]).
    With an 'Adj Close' column (Yahoo), OHLC are scaled by adj/close."""
    with open(path, newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    out = []
    for r in rows:
        k = {key.strip().lower().replace("_", " "): v for key, v in r.items() if key}
        try:
            close = float(k["close"])
            adj = float(k.get("adj close") or close)
            f_ = adj / close if close else 1.0
            out.append({"date": str(k["date"])[:10], "open": float(k["open"]) * f_,
                        "high": float(k["high"]) * f_, "low": float(k["low"]) * f_, "close": adj,
                        "volume": float(k.get("volume") or 0)})
        except (KeyError, ValueError, TypeError):
            continue
    out.sort(key=lambda b: b["date"])
    return out


def save_csv(path: Path, bars: Bars) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=["date", "open", "high", "low", "close", "volume"])
        w.writeheader()
        w.writerows(bars)


def to_usd(bars: Bars, rate_by_date: Dict[str, float]) -> Bars:
    """Divide ARS prices by the CCL of the same day (carrying the last known
    rate over gaps). Days before the first known rate are dropped."""
    out, last = [], None
    for b in bars:
        last = rate_by_date.get(b["date"], last)
        if not last:
            continue
        out.append({**b, **{k: b[k] / last for k in ("open", "high", "low", "close")}})
    return out


def ccl_series(ars_bars: Bars, usd_bars: Bars) -> Dict[str, float]:
    usd = {b["date"]: b["close"] for b in usd_bars}
    return {b["date"]: b["close"] / usd[b["date"]] for b in ars_bars if usd.get(b["date"])}


def fetch_history(broker, symbols: List[str], start: date, end: date,
                  cache_dir: Optional[Path] = None) -> Dict[str, Bars]:
    """History from the broker (IOL), cached as CSV so re-runs are free."""
    out = {}
    for sym in symbols:
        path = cache_dir / f"{broker.name}_{sym}_{start}_{end}.csv" if cache_dir else None
        if path and path.exists():
            out[sym] = load_csv(path)
            continue
        bars = broker.history(sym, start, end)
        if path and bars:
            save_csv(path, bars)
        out[sym] = bars
    return out


def report(res: Result, currency: str = "") -> str:
    m = res.metrics

    def pct(x):
        return "n/a" if x is None else f"{x * 100:+.2f}%"

    def share(x):
        return "n/a" if x is None else f"{x * 100:.1f}%"

    def num(x, nd=2):
        return "n/a" if x is None else f"{x:,.{nd}f}"

    cur = f" {currency}" if currency else ""
    lines = [f"# Backtest — {res.strategy} {res.params}", f"{res.start} → {res.end} · {m.get('days')} días", "",
             "| Métrica | Estrategia | Benchmark |", "|---|---|---|",
             f"| TWR | {pct(m.get('twr'))} | {pct(m.get('benchmark_twr'))} |",
             f"| Valor final{cur} | {num(m.get('final_value'))} | {num(m.get('benchmark_final_value'))} |",
             f"| CAGR | {pct(m.get('cagr'))} | |",
             f"| Máx. drawdown | {pct(-(m.get('max_drawdown') or 0))} | |",
             f"| Sharpe | {num(m.get('sharpe'))} | |",
             f"| Trades | {m.get('trades')} | |",
             f"| Win rate | {share(m.get('win_rate'))} | |",
             f"| Profit factor | {num(m.get('profit_factor'))} | |",
             f"| R promedio | {num(m.get('avg_r'))} | |",
             f"| Exposición media | {share(m.get('exposure'))} | |",
             "", f"Depositado aparte del capital: {num(m.get('deposited'))}{cur}"]
    if res.trades:
        lines += ["", "## Últimos trades", "| Ticker | Entrada | Salida | P&L | R | Motivo |", "|---|---|---|---|---|---|"]
        for t in res.trades[-15:]:
            lines.append(f"| {t.symbol} | {t.entry_date} @ {t.entry:.2f} | {t.exit_date} @ {t.exit:.2f} | "
                         f"{t.pnl:+.2f} | {t.r_multiple:+.2f} | {t.reason} |")
    lines += ["", "> Ojo: si los tickers los eligió hoy un LLM o vos, el resultado tiene sesgo de "
                  "supervivencia. Validá las reglas sobre un universo amplio y fijo."]
    return "\n".join(lines)


def load_data(symbols: List[str], start: date, end: date, *, source: str = "iol",
              csv_dir: Optional[Path] = None, benchmark: Optional[str] = "SPY", usd: bool = True,
              ccl_pair: Tuple[str, str] = ("AL30", "AL30C")) -> Tuple[Dict[str, Bars], Optional[Bars], str]:
    """Load bars for `symbols` (+ benchmark). Returns (data, benchmark_bars, currency).

    source="iol": IOL adjusted daily series (needs IOL credentials). With
        usd=True, CEDEAR prices are converted to USD at the daily CCL implied
        by AL30/AL30C, so devaluation doesn't show up as return.
    source="csv": files <csv_dir>/<SYMBOL>.csv (e.g. Yahoo Finance exports),
        taken as-is.
    """
    want = list(dict.fromkeys([s.upper() for s in symbols] + ([benchmark.upper()] if benchmark else [])))
    if source == "csv":
        if not csv_dir:
            raise ValueError("csv source needs csv_dir")
        data = {s: load_csv(Path(csv_dir) / f"{s}.csv") for s in want}
        currency = ""
    elif source == "iol":
        from .brokers import IOLBroker
        try:
            from src.constants import DATA_DIR
            cache = Path(DATA_DIR) / "backtest_cache"
        except Exception:
            cache = None
        broker = IOLBroker()
        data = fetch_history(broker, want, start, end, cache)
        currency = "ARS"
        if usd:
            pair = fetch_history(broker, list(ccl_pair), start, end, cache)
            rates = ccl_series(pair[ccl_pair[0]], pair[ccl_pair[1]])
            if not rates:
                raise ValueError(f"no CCL history from {ccl_pair}")
            data = {s: to_usd(b, rates) for s, b in data.items()}
            currency = "USD (CCL)"
    else:
        raise ValueError(f"unknown source {source!r}")
    missing = [s for s, b in data.items() if not b]
    if missing:
        raise ValueError(f"no data for {missing}")
    bench = data.pop(benchmark.upper()) if benchmark and benchmark.upper() not in [s.upper() for s in symbols] \
        else (data.get(benchmark.upper()) if benchmark else None)
    return data, bench, currency
