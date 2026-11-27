"""Free news via RSS / Atom: Google News, Yahoo Finance and SEC EDGAR filings.

No API keys, no cost. Feeds are untrusted XML: parsed with defusedxml when
installed, size-capped either way. SEC asks automated clients for a
descriptive User-Agent; set SEC_USER_AGENT (e.g. "MyDesk admin@example.com")
or a generic one is sent.
"""

from __future__ import annotations

import os
import re
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Dict, List, Optional
from urllib.parse import quote_plus

import httpx

try:
    from defusedxml.ElementTree import fromstring as _xml_fromstring
except ImportError:  # stdlib expat does not resolve external entities; size cap limits the rest
    from xml.etree.ElementTree import fromstring as _xml_fromstring

MAX_BYTES = 2_000_000
UA = "Mozilla/5.0 (compatible; OdysseusTradingDesk/1.0; RSS reader)"

SOURCES = ("google", "google_ar", "yahoo", "sec")


def feed_urls(symbol: str = "", query: str = "", sources=SOURCES) -> Dict[str, str]:
    sym = (symbol or "").upper().strip()
    q = query.strip() or (f"{sym} stock" if sym else "")
    urls: Dict[str, str] = {}
    if q and "google" in sources:
        urls["google"] = f"https://news.google.com/rss/search?q={quote_plus(q)}&hl=en-US&gl=US&ceid=US:en"
    if "google_ar" in sources and (query or sym):
        q_ar = query.strip() or f"{sym} acciones"
        urls["google_ar"] = f"https://news.google.com/rss/search?q={quote_plus(q_ar)}&hl=es-419&gl=AR&ceid=AR:es-419"
    if sym and "yahoo" in sources:
        urls["yahoo"] = f"https://feeds.finance.yahoo.com/rss/2.0/headline?s={quote_plus(sym)}&region=US&lang=en-US"
    if sym and "sec" in sources:
        urls["sec"] = ("https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany"
                       f"&CIK={quote_plus(sym)}&type=&dateb=&owner=include&count=20&output=atom")
    return urls


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _date(s: str) -> Optional[datetime]:
    s = (s or "").strip()
    if not s:
        return None
    try:
        d = parsedate_to_datetime(s)
    except (TypeError, ValueError):
        try:
            d = datetime.fromisoformat(s.replace("Z", "+00:00"))
        except ValueError:
            return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", text or "")).strip()


def _text(fields: dict, *names: str) -> str:
    # Elements without children are falsy, so test membership, not truthiness.
    for n in names:
        if n in fields and fields[n].text:
            return fields[n].text
    return ""


def parse_feed(xml_text: str, source: str) -> List[dict]:
    """RSS 2.0 <item> or Atom <entry> -> [{title, link, published, source, summary}]."""
    root = _xml_fromstring(xml_text)
    out = []
    for el in root.iter():
        kind = _local(el.tag)
        if kind not in ("item", "entry"):
            continue
        f = {_local(c.tag): c for c in el}
        link = ""
        if "link" in f:
            link = (f["link"].text or "").strip() or f["link"].attrib.get("href", "")
        pub = _date(_text(f, "pubDate", "published", "updated"))
        src = _clean(f["source"].text) if "source" in f and f["source"].text else source
        if kind == "entry" and source == "sec":
            cat = f.get("category")
            form = cat.attrib.get("term", "") if cat is not None else ""
            src = f"SEC {form}".strip()
        title = _clean(f["title"].text if "title" in f else "")
        if not title:
            continue
        summary = _clean(_text(f, "description", "summary"))
        out.append({"title": title, "link": link, "source": src or source,
                    "published": pub.isoformat() if pub else None, "summary": summary[:300]})
    return out


def fetch_news(symbol: str = "", query: str = "", *, days: float = 3, limit: int = 25,
               sources=SOURCES, transport: Optional[httpx.BaseTransport] = None,
               timeout: float = 15.0) -> dict:
    urls = feed_urls(symbol, query, sources)
    if not urls:
        return {"items": [], "errors": {"_": "give a symbol or a query"}}
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    items, errors = [], {}
    with httpx.Client(timeout=timeout, transport=transport, follow_redirects=True) as http:
        for name, url in urls.items():
            ua = os.environ.get("SEC_USER_AGENT", "OdysseusTradingDesk/1.0 (rss)") if name == "sec" else UA
            try:
                r = http.get(url, headers={"User-Agent": ua, "Accept": "application/rss+xml, application/atom+xml, */*"})
                if r.status_code >= 400:
                    errors[name] = f"HTTP {r.status_code}"
                    continue
                items += parse_feed(r.text[:MAX_BYTES], name)
            except Exception as e:  # one bad feed must not sink the others
                errors[name] = f"{type(e).__name__}: {e}"[:200]
    seen, uniq = set(), []
    for it in items:
        if it["published"] and datetime.fromisoformat(it["published"]) < cutoff:
            continue
        key = re.sub(r"\W+", "", it["title"].lower())[:80]
        if key in seen:
            continue
        seen.add(key)
        uniq.append(it)
    uniq.sort(key=lambda x: x["published"] or "", reverse=True)
    return {"symbol": symbol.upper(), "query": query, "items": uniq[:limit], "errors": errors}
