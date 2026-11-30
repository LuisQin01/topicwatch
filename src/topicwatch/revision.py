"""Deterministic preservation contract for bounded citation repairs.

The first completed semantic review anchors the contract, even after a rejected
revision or restart. Supported text is frozen; evidence still needs fresh review.
This deliberately does not infer semantic equivalence between paraphrases.
"""


def protected_claims(candidate):
    for entry in candidate.get("note_reviews", []):
        review = entry.get("review", {})
        if review.get("stage") != "semantic" or review.get("status") not in {"failed", "passed"}:
            continue
        draft = entry["draft"]
        evidence = {item["id"]: item for item in draft["evidence"]}
        supported = {claim["claim_id"] for claim in review["claims"] if claim["verdict"] == "supported"}
        return [{"claim_id": f"{section}:{index}", "text": claim["text"],
                 "evidence_ids": list(claim["evidence_ids"]),
                 "evidence": [dict(evidence[eid]) for eid in claim["evidence_ids"]]}
                for section in ("summary", "key_points")
                for index, claim in enumerate(draft[section])
                if f"{section}:{index}" in supported]
    return []


def review_retention(candidate, note):
    """Match exact text in its original section; positions/IDs may change."""
    protected = protected_claims(candidate)
    available = {section: {claim["text"] for claim in note[section]}
                 for section in ("summary", "key_points")}
    missing = [claim["claim_id"] for claim in protected
               if claim["text"] not in available[claim["claim_id"].split(":")[0]]]
    return {"stage": "retention", "status": "failed" if missing else "passed", "passed": not missing,
            "review_type": "deterministic_text_preservation", "protected_count": len(protected),
            "retained_count": len(protected) - len(missing), "missing_claim_ids": missing,
            "diagnostics": [{"code": "protected_claim_changed", "path": [*claim_id.split(":")],
                             "message": "Restore this supported claim verbatim in its original section; "
                                        "citation repair cannot delete or paraphrase it."}
                            for claim_id in missing]}
