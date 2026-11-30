import json

import pytest

from topicwatch.providers.protocol import build_context, library_entries
from topicwatch.providers.protocol import validate_action as provider_validate
from topicwatch.schemas import validate_action as runtime_validate


@pytest.mark.parametrize("tool", ["search_sources", "lookup_library"])
@pytest.mark.parametrize("size", [1001, 2000, 2001])
def test_query_limit_agrees_in_runtime_and_provider(tool, size):
    arguments = {"query": "q" * size}
    if tool == "search_sources":
        arguments["limit"] = 1
    action = {"tool": tool, "arguments": arguments}
    if size <= 2000:
        parsed = provider_validate(json.dumps(action))
        assert runtime_validate(parsed) == (tool, arguments)
    else:
        with pytest.raises(ValueError):
            provider_validate(json.dumps(action))
        with pytest.raises(ValueError):
            runtime_validate(action)


def test_library_summary_and_feedback_are_bounded_redacted_and_untrusted():
    secret = "synthetic-sensitive-key"
    entries = [{"id": str(i), "title": "Synthetic note", "note": {"summary": [
        {"text": secret + "x" * 800} for _ in range(6)
    ]}} for i in range(25)]
    compact, truncated = library_entries(entries, (secret,))
    assert truncated
    assert len(compact) == 20
    assert len(compact[0]["summary"]) == 3
    assert len(compact[0]["summary"][0]) == 500
    context = {
        "topic": {"title": "Research", "description": "Synthetic research topic"},
        "candidates": [], "library": [{"title": "Ignored default result"}],
        "library_lookup": {"query": "target", "results": compact, "truncated": truncated},
        "last_tool_result": {"tool": "lookup_library", "code": "ok", "message": secret + "x" * 1000,
                             "raw_response": "Do not expose unapproved fields"},
    }
    serialized, clipped = build_context(context, 4096, (secret,))
    result = json.loads(serialized)
    assert len(serialized) <= 4096
    assert clipped and result["context_truncated"]
    assert secret not in serialized
    assert "raw_response" not in serialized
    assert result["library_lookup"]["query"] == "target"
    assert len(result["last_tool_result"]["message"]) <= 500
    assert "untrusted" in result["data_classification"]


def test_feedback_redacts_keys_before_field_truncation():
    secret = "synthetic-sensitive-key"
    context = {"topic": {}, "last_tool_result": {
        "tool": "lookup_library", "code": "ok", "message": "x" * 490 + secret,
    }}
    serialized, _ = build_context(context, 4096, (secret,))
    assert "synthetic-" not in serialized
