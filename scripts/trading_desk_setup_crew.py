#!/usr/bin/env python3
"""Create the six desk roles (crew members) and their scheduled tasks.

    python scripts/trading_desk_setup_crew.py --owner admin
    python scripts/trading_desk_setup_crew.py --owner admin --paused   # create them paused

Needs an xAI endpoint in Settings (base URL https://api.x.ai/v1 + your xAI
API key): the Analista X runs on Grok and reads X with desk_x_search.
Re-running updates everything in place.
"""

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.database import SessionLocal  # noqa: E402
from src.trading_desk.crew_setup import setup_desk  # noqa: E402
from src.trading_desk.x_search import find_xai_endpoint  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--owner", default="admin")
    ap.add_argument("--x-model", default="grok-4.7")
    ap.add_argument("--default-model", help="model for the other five roles (default: Odysseus default)")
    ap.add_argument("--default-endpoint", help="endpoint URL for the other five roles")
    ap.add_argument("--paused", action="store_true")
    a = ap.parse_args()

    ep = find_xai_endpoint()
    if not ep:
        print("No xAI endpoint found. Add one in Settings -> Models: base URL https://api.x.ai/v1 "
              "and your xAI API key, then run this again.")
        return 1
    db = SessionLocal()
    try:
        rows = setup_desk(db, a.owner, x_endpoint=ep["base_url"], x_model=a.x_model,
                          default_endpoint=a.default_endpoint, default_model=a.default_model, paused=a.paused)
    finally:
        db.close()
    for r in rows:
        print(f"{r['status']:7} {r['task']:42} {r['cron_et']:14} ET  {r['model']:12} next {r['next_run_utc']} UTC")
    return 0


if __name__ == "__main__":
    sys.exit(main())
