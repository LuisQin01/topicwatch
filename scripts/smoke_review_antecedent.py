"""Paired live review probe over a preserved real source; labels never enter requests.

Variants are controlled edits to an existing generated note, not new model outputs.
Expected labels are automated test expectations, not independent human ratings.
"""

import argparse
import asyncio
import copy
import hashlib
import json
import sqlite3
from pathlib import Path

from topicwatch.config import Settings
from topicwatch.providers.live import LiveProvider, ProviderError
from topicwatch.providers.review import REVIEW_SYSTEM_PROMPT
from topicwatch.schemas import validate_note


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=Path("data/semantic-gate-live"))
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    db_path = args.source.resolve() / "topicwatch.sqlite3"
    with sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True) as db:
        member = json.loads(db.execute(
            "SELECT payload FROM topic_documents WHERE document_id=?",
            ("449d9e69-11b6-480e-be98-6956832a876e",),
        ).fetchone()[0])
        version = json.loads(db.execute("SELECT payload FROM document_versions WHERE id=?",
                                       (member["current_version_id"],)).fetchone()[0])
    original = validate_note(member["note"], version)
    expanded = copy.deepcopy(original)
    evidence = next(e for e in expanded["evidence"] if e["id"] == "e10")
    evidence["quote"] = next(p["text"] for p in version["paragraphs"] if p["id"] == evidence["paragraph_id"])
    contradicted = copy.deepcopy(expanded)
    contradicted["key_points"][3]["text"] = "该文明确建议不要报告 SWE-bench Pro 的结果。"
    cases = [("original_missing_antecedent", original, {"partial", "unsupported"}),
             ("full_paragraph_control", expanded, {"supported"}),
             ("contradicted_claim_control", contradicted, {"partial", "unsupported"})]
    settings = Settings.from_env()
    settings.validate_live()
    provider = LiveProvider(settings)
    report = {"mode": "controlled_live_semantic_review", "source_document_id": member["document_id"],
              "source_version_id": member["current_version_id"], "human_reviewed": False,
              "variants": "original_note_plus_controlled_quote_and_claim_edits",
              "prompt_sha256": hashlib.sha256(REVIEW_SYSTEM_PROMPT.encode()).hexdigest(),
              "case_count": len(cases), "cases": [], "general_accuracy": None}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    try:
        for name, note, expected in cases:
            validate_note(note, version)
            entry = {"name": name, "target_claim_id": "key_points:3", "input_note": note,
                     "expected_target_verdicts": sorted(expected)}
            try:
                review = await provider.review_note(note)
                target = next(c for c in review["claims"] if c["claim_id"] == "key_points:3")
                entry.update(review=review, target_verdict=target["verdict"],
                             expectation_met=target["verdict"] in expected)
            except ProviderError as exc:
                entry.update(error=type(exc).__name__, expectation_met=False)
            report["cases"].append(entry)
            args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
            print(json.dumps({"name": name, "target_verdict": entry.get("target_verdict"),
                              "expectation_met": entry["expectation_met"]}), flush=True)
    finally:
        await provider.aclose()
    report["all_expectations_met"] = all(c["expectation_met"] for c in report["cases"])
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    return 0 if report["all_expectations_met"] else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
