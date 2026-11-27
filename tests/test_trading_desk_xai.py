"""desk_x_search (xAI Responses API + x_search tool) and the crew setup."""

import json

import httpx
import pytest

from src.trading_desk.x_search import XSearchError, parse_response, x_search


def test_x_search_request_and_parse():
    seen = {}

    def handler(req):
        seen["url"] = str(req.url)
        seen["auth"] = req.headers["Authorization"]
        seen["body"] = json.loads(req.content)
        return httpx.Response(200, json={
            "model": "grok-4.7",
            "output": [
                {"type": "custom_tool_call", "name": "x_keyword_search"},
                {"type": "message", "role": "assistant", "content": [
                    {"type": "output_text", "text": "NVDA: rumor de nuevo cliente [[1]](https://x.com/a/status/1)",
                     "annotations": [{"type": "url_citation", "url": "https://x.com/a/status/1"}]}]}],
            "citations": ["https://x.com/a/status/1", "https://x.com/b/status/2"],
            "usage": {"input_tokens": 10, "output_tokens": 20, "num_server_side_tools_used": 1,
                      "cost_in_usd_ticks": 250_000_000}})

    r = x_search("NVDA", handles=["@unusual_whales"], from_date="2026-11-20", max_turns=2,
                 api_key="k", transport=httpx.MockTransport(handler))
    assert seen["url"] == "https://api.x.ai/v1/responses" and seen["auth"] == "Bearer k"
    tool = seen["body"]["tools"][0]
    assert tool == {"type": "x_search", "allowed_x_handles": ["unusual_whales"], "from_date": "2026-11-20"}
    assert seen["body"]["model"] == "grok-4.7" and seen["body"]["max_turns"] == 2
    assert r["citations"] == ["https://x.com/a/status/1", "https://x.com/b/status/2"]
    assert r["cost_usd"] == pytest.approx(0.025) and r["tool_calls"] == ["x_keyword_search"]


def test_x_search_guards():
    with pytest.raises(XSearchError):
        x_search("q", api_key="")
    with pytest.raises(XSearchError):
        x_search("q", handles=["a"], exclude_handles=["b"], api_key="k")
    with pytest.raises(XSearchError):
        x_search("q", api_key="k", transport=httpx.MockTransport(lambda r: httpx.Response(401, text="bad key")))


def test_parse_response_empty():
    assert parse_response({})["text"] == ""


def test_setup_desk_creates_crew_and_tasks_idempotently():
    from core.database import CrewMember, ScheduledTask, SessionLocal
    from src.trading_desk.crew_setup import setup_desk

    db = SessionLocal()
    try:
        owner = "desk-test-owner"
        rows = setup_desk(db, owner, x_endpoint="https://api.x.ai/v1")
        assert len(rows) == 7
        x = db.query(CrewMember).filter_by(owner=owner, name="Desk · Analista X").one()
        assert x.model == "grok-4.7" and x.endpoint_url == "https://api.x.ai/v1" and x.timezone == "America/New_York"
        pm = db.query(CrewMember).filter_by(owner=owner, name="Desk · Portfolio Manager").one()
        assert pm.model is None
        t = db.query(ScheduledTask).filter_by(owner=owner, name="Desk · Analista X (diario)").one()
        assert t.crew_member_id == x.id and t.cron_expression == "30 8 * * 1-5" and t.next_run
        setup_desk(db, owner, x_endpoint="https://api.x.ai/v1", paused=True)
        assert db.query(CrewMember).filter_by(owner=owner).count() == 6
        assert db.query(ScheduledTask).filter_by(owner=owner).count() == 7
        assert {t.status for t in db.query(ScheduledTask).filter_by(owner=owner)} == {"paused"}
    finally:
        db.close()
