"""Trading desk: a small multi-role investment desk that trades a real
Wallbit account under hard-coded risk rules.

Modules:
    wallbit_client  -- thin HTTP client for Wallbit's public API (read + trade
                       only; there is deliberately no transfer/withdraw call)
    guardrails      -- pure rule checks every order must pass
    journal         -- SQLite ledger: deposits, trades, stops, snapshots, TWR
    desk            -- glue: reads the account, applies guardrails, sends
                       orders (or simulates them in dry-run), journals
"""
