#!/usr/bin/env python3
"""Backtest the desk's rule-based strategies on daily bars.

Examples:
    # CEDEARs from IOL, valued in USD at CCL, $200 + $100/week, IOL-like costs
    python scripts/backtest.py --strategy trend_pullback --symbols NVDA,MSFT,VST,CEG \\
        --start 2021-01-01 --capital 200 --weekly-deposit 100 --fee-pct 0.6 --whole-shares

    # Yahoo CSVs in ./csv (NVDA.csv, SPY.csv, ...)
    python scripts/backtest.py --source csv --csv-dir csv --symbols NVDA,MSFT --start 2019-01-01

    # Grid search on 2019-2023, judged on 2024+ (out of sample)
    python scripts/backtest.py --symbols NVDA,MSFT --start 2019-01-01 --split 2024-01-01 \\
        --optimize "fast=10,20,30;slow=50,100,200;atr_stop=1.5,2,3"
"""

import argparse
import json
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.trading_desk.backtest import STRATEGIES, Config, load_data, optimize, report, run  # noqa: E402


def _parse_value(v: str):
    try:
        return int(v)
    except ValueError:
        try:
            return float(v)
        except ValueError:
            return v


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--strategy", default="trend_pullback", choices=sorted(STRATEGIES))
    ap.add_argument("--symbols", required=True, help="comma separated, or @file (one per line, # comments)")
    ap.add_argument("--start", required=True)
    ap.add_argument("--end", default=date.today().isoformat())
    ap.add_argument("--source", default="iol", choices=["iol", "csv"])
    ap.add_argument("--csv-dir")
    ap.add_argument("--no-usd", action="store_true", help="IOL: keep ARS prices (not recommended)")
    ap.add_argument("--benchmark", default="SPY")
    ap.add_argument("--capital", type=float, default=200)
    ap.add_argument("--weekly-deposit", type=float, default=0)
    ap.add_argument("--risk-pct", type=float, default=2)
    ap.add_argument("--max-position-pct", type=float, default=25)
    ap.add_argument("--max-positions", type=int, default=5)
    ap.add_argument("--fee-pct", type=float, default=0)
    ap.add_argument("--fee-fixed", type=float, default=0)
    ap.add_argument("--slippage-pct", type=float, default=0.05)
    ap.add_argument("--whole-shares", action="store_true")
    ap.add_argument("--param", action="append", default=[], help="k=v strategy parameter (repeatable)")
    ap.add_argument("--optimize", help='grid, e.g. "fast=10,20;slow=50,100"')
    ap.add_argument("--split", help="out-of-sample start date for --optimize")
    ap.add_argument("--objective", default="calmar", choices=["calmar", "sharpe", "twr", "cagr"])
    ap.add_argument("--out", help="write the markdown report here")
    a = ap.parse_args()

    if a.symbols.startswith("@"):
        lines = Path(a.symbols[1:]).read_text(encoding="utf-8").splitlines()
        symbols = [x.split("#")[0].strip().upper() for x in lines if x.split("#")[0].strip()]
    else:
        symbols = [s.strip().upper() for s in a.symbols.split(",") if s.strip()]
    data, bench, currency = load_data(symbols, date.fromisoformat(a.start), date.fromisoformat(a.end),
                                      source=a.source, csv_dir=a.csv_dir, benchmark=a.benchmark or None,
                                      usd=not a.no_usd)
    cfg = Config(capital=a.capital, weekly_deposit=a.weekly_deposit, risk_pct=a.risk_pct,
                 max_position_pct=a.max_position_pct, max_positions=a.max_positions, fee_pct=a.fee_pct,
                 fee_fixed=a.fee_fixed, slippage_pct=a.slippage_pct, whole_shares=a.whole_shares)
    cls = STRATEGIES[a.strategy]
    params = dict(kv.split("=", 1) for kv in a.param)
    params = {k: _parse_value(v) for k, v in params.items()}

    if a.optimize:
        if not a.split:
            ap.error("--optimize needs --split (out-of-sample start)")
        grid = {}
        for part in a.optimize.split(";"):
            k, vs = part.split("=", 1)
            grid[k.strip()] = [_parse_value(v) for v in vs.split(",")]
        rows = optimize(cls, grid, data, a.split, cfg, a.objective, start=a.start, end=a.end, benchmark=bench)
        print(json.dumps(rows, indent=2))
        return 0

    res = run(cls(**params), data, cfg, start=a.start, end=a.end, benchmark=bench)
    md = report(res, currency)
    print(md)
    if a.out:
        Path(a.out).write_text(md, encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
