#!/usr/bin/env python3
"""Store InvertirOnline credentials without them ever touching a chat.

    python scripts/iol_set_credentials.py          # prompts (password hidden)
    python scripts/iol_set_credentials.py --check  # verify login + read the account

IOL has no scoped API keys: the API logs in with your account user and
password. They are encrypted with the app key and written to data/iol.json
(mode 0600). The desk only calls read and trade endpoints -- no withdrawals,
FCI rescates or MEP operations. Enable API access first from your IOL
account (Mi cuenta -> API).
"""

import argparse
import getpass
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.trading_desk.iol_client import (IOLClient, IOLError, load_credentials,  # noqa: E402
                                         parse_cash_ars, save_credentials)


def check() -> int:
    user, pwd = load_credentials()
    if not (user and pwd):
        print("No IOL credentials stored.")
        return 1
    try:
        cash = parse_cash_ars(IOLClient(user, pwd).estado_cuenta())
    except IOLError as e:
        print(f"Credentials stored but the API call failed: {e}")
        return 1
    print(f"IOL login OK. Available ARS in the investment account: {cash:,.2f}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true")
    args = ap.parse_args()
    if args.check:
        return check()
    user = input("IOL username: ").strip()
    pwd = getpass.getpass("IOL password (hidden): ")
    if not (user and pwd):
        print("Nothing entered.")
        return 1
    path = save_credentials(user, pwd)
    print(f"Saved (encrypted) to {path}. Restart Odysseus so the trading desk picks them up.")
    return check()


if __name__ == "__main__":
    sys.exit(main())
