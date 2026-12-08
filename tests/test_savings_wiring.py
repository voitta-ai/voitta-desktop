"""End to end through the proxy's middleware: tracker → optimizer pipeline → (response) → ledger.

Checks the wiring, not the arithmetic: the ledger gets the body the client
sent and the body forwarded, the billed usage from the streamed response, who
answered, and which optimizer replaced which message.
"""

import asyncio
import json
from pathlib import Path

from middleware.base import ProxyRequest, ProxyResponse
from middleware.tracker import ConversationTracker
from middleware.transcripts import TranscriptStore
from optimizers import OptimizerPipeline
from optimizers.tool_result import ToolResultOptimizer
from pricing import prices
from pricing.prices import PriceBook
from savings import Ledger

SID = "11111111-2222-3333-4444-555555555555"
VT_TOOLS = [{"name": "mcp__voitta__get_vt_object", "description": "", "input_schema": {"type": "object"}}]


def _sse(usage: dict, model="claude-opus-5-5") -> bytes:
    events = [
        {"type": "message_start", "message": {"model": model, "usage": usage}},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "ok"}},
        {"type": "content_block_stop", "index": 0},
        {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 7}},
        {"type": "message_stop"},
    ]
    return "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events).encode()


def _conversation(turns: int) -> list:
    msgs = [{"role": "user", "content": "start"}]
    for i in range(turns):
        msgs.append({"role": "assistant", "content": [
            {"type": "tool_use", "id": f"t{i}", "name": "Bash", "input": {"command": f"ls {i}"}}]})
        msgs.append({"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": f"t{i}", "content": "x" * 3000}]})
        msgs.append({"role": "user", "content": f"next {i}"})
    return msgs


async def _one_request(tracker, pipeline, body, answered_by="api.anthropic.com"):
    req = ProxyRequest(method="POST", path="/v1/messages", headers={"X-Claude-Code-Session-Id": SID},
                       body=json.dumps(body).encode())
    req = await tracker.on_request(req)
    req = await pipeline.on_request(req)
    req.answered_by = answered_by
    resp = ProxyResponse(status=200, headers={"content-type": "text/event-stream"})
    await tracker.on_response_started(req, resp)
    await tracker.on_response_chunk(req, _sse({"input_tokens": 3, "cache_read_input_tokens": 0,
                                                "cache_creation_input_tokens": 5000,
                                                "cache_creation": {"ephemeral_1h_input_tokens": 5000,
                                                                   "ephemeral_5m_input_tokens": 0}}))
    await tracker.on_response_done(req, resp)
    return req


def test_the_ledger_gets_both_bodies_usage_and_changes(tmp_path):
    tracker = ConversationTracker(TranscriptStore(projects_dir=tmp_path))
    ledger = Ledger(PriceBook(cache_path=Path("/nonexistent"), snapshot_path=prices.SNAPSHOT_PATH),
                    path=tmp_path / "savings.db")
    tracker.ledger = ledger
    pipeline = OptimizerPipeline([ToolResultOptimizer(keep_turns=2)], tracker=tracker)
    body = {"model": "claude-opus-5-5", "tools": VT_TOOLS, "messages": _conversation(6)}
    try:
        req = asyncio.run(_one_request(tracker, pipeline, body))
        assert req._optimizer_changes.get("ToolResultOptimizer"), "the optimizer should have trimmed old results"
        assert ledger.flush()
        rows = ledger.store.all_rows()
        assert len(rows) == 1
        r = rows[0]
        assert r["kind"] == "start" and r["priced"] == 1 and r["model"] == "claude-opus-5-5"
        assert r["w1h"] == 5000 and r["output"] == 7
        # On a segment's first request every message is new, so what was trimmed
        # counts as removed before its first send (dn_), not after (do_).
        assert r["do_chars"] == 0 and r["dn_chars"] > 3000
        assert "ToolResultOptimizer" in r["attrib"]
    finally:
        ledger.close()


def test_a_request_answered_elsewhere_is_recorded_unpriced(tmp_path):
    tracker = ConversationTracker(TranscriptStore(projects_dir=tmp_path))
    ledger = Ledger(PriceBook(cache_path=Path("/nonexistent"), snapshot_path=prices.SNAPSHOT_PATH),
                    path=tmp_path / "savings.db")
    tracker.ledger = ledger
    pipeline = OptimizerPipeline([ToolResultOptimizer(keep_turns=2)], tracker=tracker)
    try:
        asyncio.run(_one_request(tracker, pipeline, {"model": "claude-opus-5-5", "messages": _conversation(1)},
                                 answered_by="api.venice.ai"))
        assert ledger.flush()
        assert ledger.store.all_rows()[0]["priced"] == 0
    finally:
        ledger.close()


def test_a_failing_ledger_never_breaks_the_request(tmp_path):
    class Broken:
        def submit(self, **kw):
            raise RuntimeError("boom")
    tracker = ConversationTracker(TranscriptStore(projects_dir=tmp_path))
    tracker.ledger = Broken()
    pipeline = OptimizerPipeline([ToolResultOptimizer(keep_turns=2)], tracker=tracker)
    asyncio.run(_one_request(tracker, pipeline, {"model": "claude-opus-5-5", "messages": _conversation(1)}))
    assert tracker.conversations[SID].turns                 # the tracker still did its own work
