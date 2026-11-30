import json

import pytest
from test_core import SyntheticProvider

from topicwatch.schemas import validate_note


async def draft_and_document():
    provider = SyntheticProvider()
    document = await provider.read(provider.url)
    action = await provider.action({"candidates": [{"id": "c", "outcome": None, "read_status": "read"}]})
    return action["arguments"]["note"], document


def test_redaction_covers_untrusted_draft_field_names():
    from topicwatch.providers.protocol import redact

    secret = "synthetic-secret-in-field"
    draft = {"summary": [{secret: secret}]}
    assert secret not in json.dumps(redact(draft, (secret,)))


async def test_quote_failure_identifies_field_without_echoing_content():
    note, document = await draft_and_document()
    note["evidence"][0]["quote"] = "private-input-must-not-appear-in-diagnostic"
    with pytest.raises(ValueError) as caught:
        validate_note(note, document)
    diagnostics = getattr(caught.value, "diagnostics", [])
    assert diagnostics == [{"code": "quote_not_found", "path": ["evidence", 0, "quote"],
                            "message": "Evidence quote is not present in its paragraph"}]
    assert "private-input" not in json.dumps(diagnostics)


@pytest.mark.parametrize("kind,code,path", [
    ("unread", "unread_paragraph", ["evidence", 0, "paragraph_id"]),
    ("duplicate", "duplicate_evidence", ["evidence", 1, "id"]),
    ("page", "page_mismatch", ["evidence", 0, "page"]),
    ("claim", "missing_evidence", ["summary", 0, "evidence_ids"]),
    ("document", "missing_document", ["document"]),
    ("paragraphs", "ambiguous_paragraph", ["document", "paragraphs"]),
    ("schema", "schema_error", ["summary"]),
])
async def test_validation_failures_have_safe_stable_locations(kind, code, path):
    note, document = await draft_and_document()
    if kind == "unread":
        note["evidence"][0]["paragraph_id"] = "private-identifier"
    elif kind == "duplicate":
        note["evidence"].append(note["evidence"][0].copy())
    elif kind == "page":
        note["evidence"][0]["page"] = 2
    elif kind == "claim":
        note["summary"][0]["evidence_ids"] = ["private-identifier"]
    elif kind == "document":
        document = None
    elif kind == "paragraphs":
        document["paragraphs"].append(document["paragraphs"][0].copy())
    elif kind == "schema":
        note["summary"] = "private-value"
    with pytest.raises(ValueError) as caught:
        validate_note(note, document)
    diagnostics = getattr(caught.value, "diagnostics", [])
    assert diagnostics and diagnostics[0]["code"] == code
    assert diagnostics[0]["path"] == path
    assert "private-" not in json.dumps(diagnostics)
