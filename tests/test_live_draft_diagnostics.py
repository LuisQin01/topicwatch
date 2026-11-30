"""Exercise malformed draft persistence via the actual live HTTP adapter."""

import json

import httpx
import pytest
from test_core import SyntheticProvider, topic
from test_providers_live import live_settings

from topicwatch.config import Settings
from topicwatch.providers.live import LiveProvider
from topicwatch.runtime import Runtime
from topicwatch.store import Store


@pytest.mark.parametrize("bad_field", ["missing_evidence_ids", "bad_limitations", "empty_note", "missing_note"])
async def test_live_invalid_draft_reaches_runtime_diagnostics(tmp_path, bad_field):
    synthetic = SyntheticProvider()
    proposal = await synthetic.action({"candidates": [{"id": "placeholder", "outcome": None,
                                                       "read_status": "read"}]})
    if bad_field == "missing_evidence_ids":
        del proposal["arguments"]["note"]["summary"][0]["evidence_ids"]
        expected_path = ["summary", 0, "evidence_ids"]
    elif bad_field == "bad_limitations":
        proposal["arguments"]["note"]["limitations"] = "not-a-list"
        expected_path = ["limitations"]
    elif bad_field == "empty_note":
        proposal["arguments"]["note"] = {}
        expected_path = ["decision"]
    else:
        proposal["arguments"]["note"] = None
        expected_path = []
    contexts = []

    def respond(request):
        context = json.loads(json.loads(request.content)["messages"][1]["content"])
        contexts.append(context)
        candidate = context["candidates"][0]
        action = ({"tool": "finish_run", "arguments": {"reason": "Recorded invalid draft"}}
                  if candidate["outcome"] else proposal)
        if action["tool"] == "propose_note":
            action["arguments"]["candidate_id"] = candidate["id"]
        return httpx.Response(200, json={"choices": [{"finish_reason": "stop",
                                                      "message": {"content": json.dumps(action)}}]})

    provider = LiveProvider(live_settings(), transport=httpx.MockTransport(respond))
    store = Store(tmp_path)
    t = topic(store)
    run = store.create_run(t["id"], "live")
    store.add_candidate(run["id"], {"url": synthetic.url}, "synthetic", synthetic.url)
    candidate = store.list_candidates(run["id"])[0]
    store.update_candidate(run["id"], candidate["id"], document=await synthetic.read(synthetic.url),
                           read_status="read")
    runtime = Runtime(store, Settings(mode="live", data_dir=tmp_path), provider)
    await runtime.start()
    try:
        result = await runtime.wait(run["id"])
        assert result["status"] == "completed_with_warnings"
        assert result["counters"]["needs_review"] == 1
        item = Store(tmp_path).get_results(run["id"])["items"][0]
        last = item["note_reviews"][-1]
        assert last["draft"] == proposal["arguments"]["note"]
        assert last["review"]["diagnostics"][0]["code"] == "schema_error"
        assert last["review"]["diagnostics"][0]["path"] == expected_path
        assert contexts[-1]["last_tool_result"]["code"] == "invalid_evidence"
        assert not store.list_documents(t["id"])
    finally:
        await runtime.close()
