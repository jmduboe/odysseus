"""Minimal client for Wallbit's public API.

Endpoints and request fields follow Wallbit's own OpenClaw plugin
(github.com/Wallbit/openclaw-plugin). Response bodies are not documented
there, so the parsing helpers below accept the common field-name variants and
`raw()` exists so the first run can be checked against the real payloads.

Scope is intentionally narrow: read balances / positions / assets /
transactions and submit trades. There is NO method for internal transfers,
withdrawals or key management -- the desk must never move money out, and the
API key should be created with read + trade scopes only.

API key resolution order:
    1. WALLBIT_API_KEY environment variable
    2. data/wallbit.json  {"api_key": "enc:..."}  written by
       scripts/wallbit_set_key.py (encrypted with the app key)
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Dict, List, Optional

import httpx

DEFAULT_BASE_URL = "https://api.wallbit.io/api/public/v1"

ORDER_TYPES = {"MARKET", "LIMIT", "STOP", "STOP_LIMIT"}
DIRECTIONS = {"BUY", "SELL"}
TIME_IN_FORCE = {"DAY", "GTC"}


class WallbitError(RuntimeError):
    def __init__(self, status: int, body: str):
        self.status = status
        self.body = body
        super().__init__(f"Wallbit API error {status}: {_describe(status)} {body[:300]}")


def _describe(status: int) -> str:
    return {
        400: "(bad request / insufficient funds)",
        401: "(invalid or missing API key)",
        403: "(key lacks permission -- needs read + trade scopes)",
        404: "(not found)",
        412: "(investment-account KYC required)",
        422: "(validation error)",
        429: "(rate limited)",
    }.get(status, "")


def _data_dir() -> Path:
    try:
        from src.constants import DATA_DIR
        return Path(DATA_DIR)
    except Exception:
        return Path(os.environ.get("ODYSSEUS_DATA_DIR", "data"))


def key_file() -> Path:
    return _data_dir() / "wallbit.json"


def load_api_key() -> str:
    env = os.environ.get("WALLBIT_API_KEY", "").strip()
    if env:
        return env
    path = key_file()
    if not path.exists():
        return ""
    try:
        stored = json.loads(path.read_text(encoding="utf-8")).get("api_key", "")
    except Exception:
        return ""
    if not stored:
        return ""
    from src.secret_storage import decrypt
    return decrypt(stored)


def save_api_key(api_key: str) -> Path:
    """Persist the key encrypted at rest (data/wallbit.json, mode 0600)."""
    from src.secret_storage import encrypt
    from core.atomic_io import atomic_write_json
    from core.platform_compat import safe_chmod

    path = key_file()
    atomic_write_json(str(path), {"api_key": encrypt(api_key.strip())}, indent=2)
    safe_chmod(str(path), 0o600)
    return path


class WallbitClient:
    def __init__(self, api_key: Optional[str] = None, base_url: Optional[str] = None,
                 timeout: float = 20.0, transport: Optional[httpx.BaseTransport] = None):
        self.api_key = api_key if api_key is not None else load_api_key()
        self.base_url = (base_url or os.environ.get("WALLBIT_BASE_URL") or DEFAULT_BASE_URL).rstrip("/")
        self._http = httpx.Client(timeout=timeout, transport=transport)

    @property
    def configured(self) -> bool:
        return bool(self.api_key)

    def _request(self, method: str, path: str, *, params: Optional[dict] = None,
                 body: Optional[dict] = None) -> Any:
        if not self.api_key:
            raise WallbitError(401, "no API key configured -- run scripts/wallbit_set_key.py")
        headers = {"X-API-Key": self.api_key, "Accept": "application/json"}
        if body is not None:
            headers["Content-Type"] = "application/json"
        clean = {k: v for k, v in (params or {}).items() if v not in (None, "")}
        resp = self._http.request(method, f"{self.base_url}{path}", headers=headers,
                                  params=clean or None,
                                  content=json.dumps(body) if body is not None else None)
        if resp.status_code >= 400:
            raise WallbitError(resp.status_code, resp.text)
        if not resp.content:
            return {}
        try:
            return resp.json()
        except ValueError:
            return {"raw": resp.text}

    # ── read ────────────────────────────────────────────────────────────
    def checking_balance(self) -> Any:
        return self._request("GET", "/balance/checking")

    def stocks_balance(self) -> Any:
        return self._request("GET", "/balance/stocks")

    def asset(self, symbol: str) -> Any:
        from urllib.parse import quote
        return self._request("GET", f"/assets/{quote(symbol.upper(), safe='')}")

    def search_assets(self, search: str = "", category: str = "", page: int = 1, limit: int = 10) -> Any:
        return self._request("GET", "/assets", params={
            "search": search, "category": category, "page": page, "limit": min(int(limit), 50)})

    def transactions(self, *, page: int = 1, limit: int = 50, type: str = "", status: str = "",
                     from_date: str = "", to_date: str = "") -> Any:
        return self._request("GET", "/transactions", params={
            "page": page, "limit": limit if limit in (10, 20, 50) else 50, "type": type,
            "status": status, "from_date": from_date, "to_date": to_date})

    def trade_fees(self) -> Any:
        return self._request("POST", "/fees", body={"type": "TRADE"})

    # ── trade ───────────────────────────────────────────────────────────
    def submit_trade(self, *, symbol: str, direction: str, order_type: str,
                     amount: Optional[float] = None, shares: Optional[float] = None,
                     limit_price: Optional[float] = None, stop_price: Optional[float] = None,
                     time_in_force: Optional[str] = None) -> Any:
        body: Dict[str, Any] = {
            "symbol": symbol.upper(),
            "direction": direction,
            "currency": "USD",
            "order_type": order_type,
        }
        if amount is not None:
            body["amount"] = round(float(amount), 2)
        if shares is not None:
            body["shares"] = float(shares)
        if limit_price is not None:
            body["limit_price"] = float(limit_price)
        if stop_price is not None:
            body["stop_price"] = float(stop_price)
        if time_in_force:
            body["time_in_force"] = time_in_force
        return self._request("POST", "/trades", body=body)


# ── tolerant response parsing ──────────────────────────────────────────────

def _items(payload: Any) -> List[dict]:
    """Unwrap list payloads that may come as {data: [...]}, {items: [...]}..."""
    if isinstance(payload, list):
        return [x for x in payload if isinstance(x, dict)]
    if isinstance(payload, dict):
        for key in ("data", "items", "results", "balances", "stocks", "positions", "transactions", "assets"):
            inner = payload.get(key)
            if isinstance(inner, list):
                return [x for x in inner if isinstance(x, dict)]
            if isinstance(inner, dict):
                nested = _items(inner)
                if nested:
                    return nested
    return []


def _num(d: dict, *keys: str) -> Optional[float]:
    for k in keys:
        v = d.get(k)
        if v is None or isinstance(v, bool):
            continue
        try:
            return float(v)
        except (TypeError, ValueError):
            continue
    return None


def _str(d: dict, *keys: str) -> str:
    for k in keys:
        v = d.get(k)
        if isinstance(v, str) and v.strip():
            return v.strip()
        if isinstance(v, dict):  # e.g. {"asset": {"symbol": "AAPL"}}
            inner = _str(v, "symbol", "ticker", "code")
            if inner:
                return inner
    return ""


CASH_SYMBOLS = {"USD", "CASH", "USDC", "USDT"}


def parse_positions(stocks_payload: Any) -> Dict[str, float]:
    """symbol -> shares, excluding cash lines."""
    out: Dict[str, float] = {}
    for row in _items(stocks_payload):
        sym = _str(row, "symbol", "ticker", "asset").upper()
        if not sym or sym in CASH_SYMBOLS:
            continue
        qty = _num(row, "shares", "quantity", "qty", "units", "balance")
        if qty:
            out[sym] = out.get(sym, 0.0) + qty
    return out


def parse_cash(stocks_payload: Any, checking_payload: Any = None) -> float:
    """USD buying power. Prefers a USD line inside the investment balance;
    falls back to the checking account's USD balance."""
    for row in _items(stocks_payload):
        if _str(row, "symbol", "ticker", "currency", "asset").upper() == "USD":
            v = _num(row, "available", "balance", "amount", "shares", "quantity", "value")
            if v is not None:
                return v
    if isinstance(stocks_payload, dict):
        v = _num(stocks_payload, "cash", "buying_power", "available_cash", "usd")
        if v is not None:
            return v
    rows = _items(checking_payload)
    if not rows and isinstance(checking_payload, dict):
        # {"USD": 123.4, "EUR": ...} shape
        v = _num(checking_payload, "USD", "usd")
        if v is not None:
            return v
    for row in rows:
        if _str(row, "currency", "symbol", "code").upper() == "USD":
            v = _num(row, "available", "balance", "amount", "value")
            if v is not None:
                return v
    return 0.0


def parse_price(asset_payload: Any) -> Optional[float]:
    d = asset_payload
    if isinstance(d, dict) and isinstance(d.get("data"), dict):
        d = d["data"]
    if not isinstance(d, dict):
        return None
    p = _num(d, "price", "current_price", "last_price", "lastPrice", "market_price", "close", "ask")
    if p is None and isinstance(d.get("quote"), dict):
        p = _num(d["quote"], "price", "last", "close")
    return p


def parse_transactions(payload: Any) -> List[dict]:
    """Normalize to [{id, type, status, amount, currency, date, symbol}]."""
    out = []
    for row in _items(payload):
        out.append({
            "id": _str(row, "id", "uuid", "transaction_id", "reference") or json.dumps(row, sort_keys=True)[:200],
            "type": _str(row, "type", "transaction_type", "kind").upper(),
            "status": _str(row, "status", "state").upper(),
            "amount": _num(row, "amount", "dest_amount", "source_amount", "value") or 0.0,
            "currency": _str(row, "currency", "dest_currency", "source_currency").upper() or "USD",
            "date": _str(row, "created_at", "date", "createdAt", "timestamp"),
            "symbol": _str(row, "symbol", "asset", "ticker").upper(),
        })
    return out
