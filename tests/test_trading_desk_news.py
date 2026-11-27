"""desk_news: RSS / Atom parsing, cutoff, dedupe, per-feed errors."""

from datetime import datetime, timedelta, timezone
from email.utils import format_datetime

import httpx

from src.trading_desk.news import feed_urls, fetch_news, parse_feed

NOW = datetime.now(timezone.utc)
RECENT, OLD = format_datetime(NOW - timedelta(hours=5)), format_datetime(NOW - timedelta(days=30))

RSS = f"""<?xml version="1.0"?><rss version="2.0"><channel>
<item><title>Nvidia beats estimates - Reuters</title><link>https://news.example/a</link>
<pubDate>{RECENT}</pubDate><source url="https://reuters.com">Reuters</source>
<description>&lt;b&gt;Strong&lt;/b&gt; data center sales</description></item>
<item><title>Old story</title><link>https://news.example/old</link><pubDate>{OLD}</pubDate></item>
</channel></rss>"""

YAHOO = f"""<rss><channel><item><title>Nvidia beats estimates  - Reuters</title>
<link>https://yahoo.example/dup</link><pubDate>{RECENT}</pubDate></item></channel></rss>"""

ATOM = f"""<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom">
<entry><title>8-K - NVIDIA CORP</title><link href="https://www.sec.gov/x"/>
<updated>{(NOW - timedelta(days=1)).isoformat()}</updated><category term="8-K"/></entry></feed>"""


def test_parse_rss_and_atom():
    rss = parse_feed(RSS, "google")
    assert rss[0]["source"] == "Reuters" and rss[0]["summary"] == "Strong data center sales"
    atom = parse_feed(ATOM, "sec")
    assert atom[0]["link"] == "https://www.sec.gov/x" and atom[0]["source"] == "SEC 8-K"


def test_feed_urls():
    u = feed_urls("nvda")
    assert set(u) == {"google", "google_ar", "yahoo", "sec"} and "NVDA" in u["yahoo"]
    assert set(feed_urls(query="Fed rate decision")) == {"google", "google_ar"}


def test_fetch_news_cutoff_dedupe_and_errors():
    def handler(req):
        host = req.url.host
        if host == "news.google.com":
            return httpx.Response(200, text=RSS if "gl=US" in str(req.url) else "<rss><channel></channel></rss>")
        if host == "feeds.finance.yahoo.com":
            return httpx.Response(200, text=YAHOO)
        if host == "www.sec.gov":
            assert "OdysseusTradingDesk" in req.headers["User-Agent"]
            return httpx.Response(403, text="no")
        return httpx.Response(404)

    r = fetch_news("NVDA", days=3, transport=httpx.MockTransport(handler))
    titles = [i["title"] for i in r["items"]]
    assert titles == ["Nvidia beats estimates - Reuters"]          # old dropped, Yahoo dup removed
    assert r["errors"] == {"sec": "HTTP 403"}


def test_malicious_xml_is_contained():
    bomb = ('<?xml version="1.0"?><!DOCTYPE lolz [<!ENTITY lol "lol">'
            '<!ENTITY lol2 "&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;">]><rss><channel><item>'
            '<title>&lol2;</title></item></channel></rss>')
    r = fetch_news("NVDA", sources=("yahoo",), transport=httpx.MockTransport(lambda q: httpx.Response(200, text=bomb)))
    assert r["items"] == [] and "yahoo" in r["errors"]
