"""Search X (Twitter) through xAI's server-side `x_search` tool.

Grok used as a plain chat model does not read X by itself; X search has to
be requested as a server-side tool on xAI's Responses API
(https://docs.x.ai/developers/tools/x-search):

    POST https://api.x.ai/v1/responses
    {"model": "grok-4.7", "input": [...], "tools": [{"type": "x_search", ...}],
     "max_turns": N}

Billing: tokens + $5 per 1k posts fetched + $10 per 1k profiles fetched, so
the call caps `max_turns` and reports the cost xAI returns.

API key: XAI_API_KEY, else the key of the xAI endpoint configured in
Odysseus Settings (any ModelEndpoint whose host is x.ai).
"""

from __future__ import annotations

import json
import os
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

import httpx

XAI_BASE_URL = "https://api.x.ai/v1"
DEFAULT_MODEL = os.environ.get("XAI_X_SEARCH_MODEL", "grok-4.7")
TICKS_PER_USD = 10_000_000_000


class XSearchError(RuntimeError):
    pass


def _is_xai(url: str) -> bool:
    host = (urlparse(url or "").hostname or "").lower()
    return host == "x.ai" or host.endswith(".x.ai")


def find_xai_endpoint() -> Optional[dict]:
    """The xAI endpoint saved in Odysseus Settings, if any: {base_url, api_key, id}."""
    try:
        from core.database import ModelEndpoint, SessionLocal
    except Exception:
        return None
    db = SessionLocal()
    try:
        for ep in db.query(ModelEndpoint).all():
            if getattr(ep, "is_enabled", True) and _is_xai(ep.base_url):
                return {"id": ep.id, "base_url": ep.base_url.rstrip("/"), "api_key": ep.api_key}
    finally:
        db.close()
    return None


def load_api_key() -> str:
    key = os.environ.get("XAI_API_KEY", "").strip()
    if key:
        return key
    ep = find_xai_endpoint()
    return (ep or {}).get("api_key") or ""


def x_search(query: str, *, handles: Optional[List[str]] = None, exclude_handles: Optional[List[str]] = None,
             from_date: Optional[str] = None, to_date: Optional[str] = None, max_turns: int = 3,
             model: Optional[str] = None, api_key: Optional[str] = None,
             transport: Optional[httpx.BaseTransport] = None, timeout: float = 120.0) -> Dict[str, Any]:
    """Ask Grok to research `query` on X. Returns {text, citations, cost_usd, usage, model}."""
    key = api_key if api_key is not None else load_api_key()
    if not key:
        raise XSearchError("no xAI API key: add an xAI endpoint in Settings or set XAI_API_KEY")
    if handles and exclude_handles:
        raise XSearchError("handles and exclude_handles cannot be combined (xAI rule)")
    tool: Dict[str, Any] = {"type": "x_search"}
    if handles:
        tool["allowed_x_handles"] = [h.lstrip("@") for h in handles][:20]
    if exclude_handles:
        tool["excluded_x_handles"] = [h.lstrip("@") for h in exclude_handles][:20]
    if from_date:
        tool["from_date"] = from_date[:10]
    if to_date:
        tool["to_date"] = to_date[:10]
    body = {
        "model": model or DEFAULT_MODEL,
        "input": [
            {"role": "system", "content": (
                "Sos el Analista X de un desk de inversión. Buscá en X y respondé en español. "
                "Separá HECHOS con fuente (link al post y, si existe, a la fuente primaria) de "
                "RUMORES sin fuente. No inventes posts ni cifras.")},
            {"role": "user", "content": query},
        ],
        "tools": [tool],
        "max_turns": max(1, min(int(max_turns), 10)),
    }
    with httpx.Client(timeout=timeout, transport=transport) as http:
        resp = http.post(f"{XAI_BASE_URL}/responses", headers={
            "Authorization": f"Bearer {key}", "Content-Type": "application/json"}, content=json.dumps(body))
    if resp.status_code >= 400:
        raise XSearchError(f"xAI API error {resp.status_code}: {resp.text[:300]}")
    return parse_response(resp.json())


def parse_response(data: dict) -> Dict[str, Any]:
    texts, cites = [], []
    for item in data.get("output") or []:
        if item.get("type") != "message":
            continue
        for c in item.get("content") or []:
            if c.get("type") == "output_text":
                texts.append(c.get("text") or "")
                for a in c.get("annotations") or []:
                    if isinstance(a, dict) and a.get("url"):
                        cites.append(a["url"])
    for u in data.get("citations") or []:
        url = u if isinstance(u, str) else (u or {}).get("url")
        if url:
            cites.append(url)
    usage = data.get("usage") or {}
    cost = None
    if usage.get("cost_in_usd_ticks") is not None:
        cost = usage["cost_in_usd_ticks"] / TICKS_PER_USD
    elif usage.get("cost_in_nano_usd") is not None:
        cost = usage["cost_in_nano_usd"] / 1e9
    tool_calls = [i.get("name") for i in data.get("output") or [] if i.get("type") == "custom_tool_call"]
    return {"text": "\n".join(texts).strip(), "citations": list(dict.fromkeys(cites)),
            "cost_usd": cost, "tool_calls": tool_calls, "model": data.get("model"),
            "usage": {k: usage.get(k) for k in ("input_tokens", "output_tokens", "num_server_side_tools_used")}}
