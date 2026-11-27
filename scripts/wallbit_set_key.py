#!/usr/bin/env python3
"""Store the Wallbit agent API key without it ever touching a chat.

    python scripts/wallbit_set_key.py          # prompts (input hidden)
    python scripts/wallbit_set_key.py --check  # verify the stored key works

The key is encrypted with the app key and written to data/wallbit.json
(mode 0600). Create it at Wallbit developer -> Agents -> Create agent with
READ and TRADE permissions only -- never transfers.
"""

import argparse
import getpass
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.trading_desk.wallbit_client import (WallbitClient, WallbitError,  # noqa: E402
                                                  load_api_key, save_api_key)


def check() -> int:
    key = load_api_key()
    if not key:
        print("No Wallbit key stored.")
        return 1
    try:
        WallbitClient(api_key=key).stocks_balance()
    except WallbitError as e:
        print(f"Key stored but the API call failed: {e}")
        return 1
    print("Wallbit key OK (balance readable).")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true")
    args = ap.parse_args()
    if args.check:
        return check()
    key = getpass.getpass("Wallbit API key (hidden): ").strip()
    if not key:
        print("Nothing entered.")
        return 1
    path = save_api_key(key)
    print(f"Saved (encrypted) to {path}. Restart Odysseus so the Wallbit MCP server picks it up.")
    return check()


if __name__ == "__main__":
    sys.exit(main())
