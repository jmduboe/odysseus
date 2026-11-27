"""Minimal client for the InvertirOnline (IOL) API v2.

Paths, bodies and enums follow IOL's own swagger
(https://api.invertironline.com/v2/swagger, /v1/swagger for /token).

Scope is read + trade only: estado de cuenta, portafolio, cotizaciones,
series históricas, Comprar / Vender, and list / cancel own orders. There is
deliberately NO call for FCI rescates/suscripciones, MEP "operatoria
simplificada", CPD, or anything else that moves money.

Credentials (IOL has no scoped API keys -- it uses the account login):
    1. IOL_USERNAME / IOL_PASSWORD environment variables
    2. data/iol.json {"username": "enc:...", "password": "enc:..."} written by
       scripts/iol_set_credentials.py (encrypted with the app key)
"""

from __future__ import annotations

import json
import os
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote

import httpx

DEFAULT_BASE_URL = "https://api.invertironline.com"
MERCADOS = {"bCBA", "nYSE", "nASDAQ", "aMEX", "bCS", "rOFX"}
PLAZOS = {"t0", "t1", "t2", "t3"}
ESTADOS_PENDIENTES = {"iniciada", "en_Proceso", "parcialmente_Terminada", "en_Modificacion",
                      "pendiente_Cancelacion", "parcialmente_Terminada_Con_Pedido_Cancelacion"}


class IOLError(RuntimeError):
    def __init__(self, status: int, body: str):
        self.status = status
        self.body = body
        hint = {401: "(credenciales inválidas o token vencido)", 403: "(sin permiso)",
                404: "(no encontrado)", 429: "(límite de llamadas)"}.get(status, "")
        super().__init__(f"IOL API error {status} {hint} {body[:300]}".strip())


def _data_dir() -> Path:
    try:
        from src.constants import DATA_DIR
        return Path(DATA_DIR)
    except Exception:
        return Path(os.environ.get("ODYSSEUS_DATA_DIR", "data"))


def credentials_file() -> Path:
    return _data_dir() / "iol.json"


def load_credentials() -> Tuple[str, str]:
    user = os.environ.get("IOL_USERNAME", "").strip()
    pwd = os.environ.get("IOL_PASSWORD", "")
    if user and pwd:
        return user, pwd
    path = credentials_file()
    if not path.exists():
        return "", ""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return "", ""
    from src.secret_storage import decrypt
    return decrypt(data.get("username", "")), decrypt(data.get("password", ""))


def save_credentials(username: str, password: str) -> Path:
    from src.secret_storage import encrypt
    from core.atomic_io import atomic_write_json
    from core.platform_compat import safe_chmod

    path = credentials_file()
    atomic_write_json(str(path), {"username": encrypt(username.strip()), "password": encrypt(password)}, indent=2)
    safe_chmod(str(path), 0o600)
    return path


class IOLClient:
    def __init__(self, username: Optional[str] = None, password: Optional[str] = None,
                 base_url: Optional[str] = None, timeout: float = 20.0,
                 transport: Optional[httpx.BaseTransport] = None):
        if username is None or password is None:
            username, password = load_credentials()
        self.username, self.password = username, password
        self.base_url = (base_url or os.environ.get("IOL_BASE_URL") or DEFAULT_BASE_URL).rstrip("/")
        self._http = httpx.Client(timeout=timeout, transport=transport)
        self._token: Optional[str] = None
        self._refresh: Optional[str] = None
        self._expires_at = 0.0

    @property
    def configured(self) -> bool:
        return bool(self.username and self.password)

    # ── auth ────────────────────────────────────────────────────────────
    def _token_request(self, form: dict) -> None:
        resp = self._http.post(f"{self.base_url}/token", data=form)
        if resp.status_code >= 400:
            raise IOLError(resp.status_code, resp.text)
        tok = resp.json()
        self._token = tok.get("access_token")
        self._refresh = tok.get("refresh_token")
        self._expires_at = time.time() + float(tok.get("expires_in") or 900) - 30
        if not self._token:
            raise IOLError(401, "token response without access_token")

    def _ensure_token(self) -> str:
        if self._token and time.time() < self._expires_at:
            return self._token
        if not self.configured:
            raise IOLError(401, "no IOL credentials configured -- run scripts/iol_set_credentials.py")
        if self._refresh:
            try:
                self._token_request({"refresh_token": self._refresh, "grant_type": "refresh_token"})
                return self._token
            except IOLError:
                self._refresh = None
        self._token_request({"username": self.username, "password": self.password, "grant_type": "password"})
        return self._token

    def _request(self, method: str, path: str, *, params: Optional[dict] = None,
                 body: Optional[dict] = None, _retry: bool = True) -> Any:
        headers = {"Authorization": f"Bearer {self._ensure_token()}", "Accept": "application/json"}
        if body is not None:
            headers["Content-Type"] = "application/json"
        resp = self._http.request(method, f"{self.base_url}{path}", headers=headers, params=params,
                                  content=json.dumps(body) if body is not None else None)
        if resp.status_code == 401 and _retry:
            self._token, self._expires_at = None, 0.0
            return self._request(method, path, params=params, body=body, _retry=False)
        if resp.status_code >= 400:
            raise IOLError(resp.status_code, resp.text)
        if not resp.content:
            return {}
        try:
            return resp.json()
        except ValueError:
            return {"raw": resp.text}

    # ── read ────────────────────────────────────────────────────────────
    def estado_cuenta(self) -> dict:
        return self._request("GET", "/api/v2/estadocuenta")

    def portafolio(self, pais: str = "argentina") -> dict:
        return self._request("GET", f"/api/v2/portafolio/{pais}")

    def cotizacion(self, simbolo: str, mercado: str = "bCBA", plazo: str = "t1") -> dict:
        sym = simbolo.upper()
        return self._request("GET", f"/api/v2/{mercado}/Titulos/{quote(sym, safe='')}/Cotizacion", params={
            "mercado": mercado, "simbolo": sym,
            "model.mercado": mercado, "model.simbolo": sym, "model.plazo": plazo})

    def titulo(self, simbolo: str, mercado: str = "bCBA") -> dict:
        return self._request("GET", f"/api/v2/{mercado}/Titulos/{quote(simbolo.upper(), safe='')}")

    def serie_historica(self, simbolo: str, desde: date, hasta: date, mercado: str = "bCBA",
                        ajustada: bool = True) -> list:
        path = (f"/api/v2/{mercado}/Titulos/{quote(simbolo.upper(), safe='')}/Cotizacion/seriehistorica/"
                f"{desde.isoformat()}/{hasta.isoformat()}/{'ajustada' if ajustada else 'sinAjustar'}")
        data = self._request("GET", path)
        return data if isinstance(data, list) else []

    def panel(self, instrumento: str = "cedears", pais: str = "argentina") -> list:
        data = self._request("GET", f"/api/v2/Cotizaciones/{instrumento}/{pais}/Todos", params={
            "cotizacionInstrumentoModel.instrumento": instrumento,
            "cotizacionInstrumentoModel.pais": pais})
        return (data or {}).get("titulos", []) if isinstance(data, dict) else []

    def operaciones(self, estado: str = "pendientes", pais: str = "argentina",
                    desde: Optional[str] = None, hasta: Optional[str] = None) -> list:
        params = {"filtro.estado": estado, "filtro.pais": pais}
        if desde:
            params["filtro.fechaDesde"] = desde
        if hasta:
            params["filtro.fechaHasta"] = hasta
        data = self._request("GET", "/api/v2/operaciones", params=params)
        return data if isinstance(data, list) else []

    def operacion(self, numero: int) -> dict:
        return self._request("GET", f"/api/v2/operaciones/{int(numero)}")

    # ── trade ───────────────────────────────────────────────────────────
    def cancelar(self, numero: int) -> dict:
        return _check_ok(self._request("DELETE", f"/api/v2/operaciones/{int(numero)}"))

    def comprar(self, *, simbolo: str, cantidad: int, precio: float, mercado: str = "bCBA",
                plazo: str = "t1", tipo_orden: str = "precioLimite", validez: Optional[str] = None) -> dict:
        return _check_ok(self._request("POST", "/api/v2/operar/Comprar", body=_order_body(
            simbolo, cantidad, precio, mercado, plazo, tipo_orden, validez)))

    def vender(self, *, simbolo: str, cantidad: int, precio: float, mercado: str = "bCBA",
               plazo: str = "t1", tipo_orden: str = "precioLimite", validez: Optional[str] = None) -> dict:
        return _check_ok(self._request("POST", "/api/v2/operar/Vender", body=_order_body(
            simbolo, cantidad, precio, mercado, plazo, tipo_orden, validez)))


def default_validez() -> str:
    """End of the current trading day, Buenos Aires time (UTC-3)."""
    now_ar = datetime.now(timezone.utc) - timedelta(hours=3)
    return now_ar.strftime("%Y-%m-%dT17:00:00")


def _order_body(simbolo, cantidad, precio, mercado, plazo, tipo_orden, validez) -> dict:
    if mercado not in MERCADOS:
        raise ValueError(f"mercado must be one of {sorted(MERCADOS)}")
    if plazo not in PLAZOS:
        raise ValueError(f"plazo must be one of {sorted(PLAZOS)}")
    if tipo_orden not in ("precioLimite", "precioMercado"):
        raise ValueError("tipoOrden must be precioLimite or precioMercado")
    if int(cantidad) != cantidad or cantidad <= 0:
        raise ValueError("IOL needs a whole, positive cantidad")
    return {"mercado": mercado, "simbolo": simbolo.upper(), "cantidad": int(cantidad),
            "precio": round(float(precio), 2), "plazo": plazo,
            "validez": validez or default_validez(), "tipoOrden": tipo_orden}


def _check_ok(resp: Any) -> dict:
    """IOL answers 200 with {ok: false, messages: [...]} on business errors."""
    if isinstance(resp, dict) and resp.get("ok") is False:
        msgs = "; ".join(f"{m.get('title', '')}: {m.get('description', '')}".strip(": ")
                         for m in resp.get("messages") or [] if isinstance(m, dict))
        raise IOLError(422, msgs or json.dumps(resp)[:300])
    return resp if isinstance(resp, dict) else {"response": resp}


# ── parsing (shapes from the swagger) ─────────────────────────────────────

def parse_cash_ars(estado: dict) -> float:
    """Operable ARS in the investment account. Uses `disponible`, which does
    not include `margenDescubierto` (overdraft) -- no leverage."""
    for c in (estado or {}).get("cuentas") or []:
        if c.get("tipo") == "inversion_Argentina_Pesos" and c.get("estado", "operable") == "operable":
            return float(c.get("disponible") or 0.0)
    return 0.0


def parse_positions(portafolio: dict) -> Dict[str, float]:
    out: Dict[str, float] = {}
    for a in (portafolio or {}).get("activos") or []:
        t = a.get("titulo") or {}
        sym = str(t.get("simbolo") or "").upper()
        qty = float(a.get("cantidad") or 0)
        if sym and qty > 0:
            out[sym] = out.get(sym, 0.0) + qty
    return out


def parse_quote(cot: dict) -> Dict[str, Any]:
    puntas = (cot or {}).get("puntas") or []
    best = puntas[0] if puntas and isinstance(puntas[0], dict) else {}
    return {
        "price": _pos(cot.get("ultimoPrecio")) or _pos(cot.get("cierreAnterior")),
        "bid": _pos(best.get("precioCompra")),
        "ask": _pos(best.get("precioVenta")),
        "name": cot.get("descripcionTitulo") or "",
        "currency": cot.get("moneda") or "",
        "lot": cot.get("lote"),
        "time": cot.get("fechaHora"),
    }


def parse_bars(rows: List[dict]) -> List[dict]:
    """Daily bars, oldest first: {date, open, high, low, close, volume}."""
    out = []
    for r in rows or []:
        close = _pos(r.get("ultimoPrecio"))
        if not close or not r.get("fechaHora"):
            continue
        out.append({"date": str(r["fechaHora"])[:10], "open": _pos(r.get("apertura")) or close,
                    "high": _pos(r.get("maximo")) or close, "low": _pos(r.get("minimo")) or close,
                    "close": close, "volume": float(r.get("volumenNominal") or 0)})
    out.sort(key=lambda b: b["date"])
    dedup = {}
    for b in out:  # IOL may return several prints per day; keep the last
        dedup[b["date"]] = b
    return list(dedup.values())


def _pos(v) -> Optional[float]:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if f > 0 else None
