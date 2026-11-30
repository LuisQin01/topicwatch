"""Validated user configuration and evidence-bound note schemas."""

import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator


class TopicInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str = Field(min_length=1, max_length=100)
    description: str = Field(min_length=10, max_length=2000)
    language_preference: Literal["any", "zh", "en"] = "any"
    allowed_domains: list[str] = Field(default_factory=list, max_length=50)
    max_new_items: int = Field(default=5, ge=1, le=10, strict=True)

    @field_validator("title", "description", mode="before")
    @classmethod
    def trim(cls, value):
        return value.strip() if isinstance(value, str) else value

    @field_validator("allowed_domains")
    @classmethod
    def domains(cls, values):
        result = []
        for value in values:
            host = value.strip().lower().rstrip(".")
            try:
                host = host.encode("idna").decode("ascii")
            except UnicodeError as exc:
                raise ValueError("Invalid allowed domain") from exc
            if not re.fullmatch(r"(?=.{1,253}$)[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?", host):
                raise ValueError("Allowed domains must be exact host names")
            if host not in result:
                result.append(host)
        return result


class Claim(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = Field(min_length=1, max_length=5000)
    evidence_ids: list[str] = Field(min_length=1, max_length=50)


class Evidence(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(min_length=1, max_length=100)
    paragraph_id: str = Field(min_length=1, max_length=100)
    quote: str = Field(min_length=1, max_length=4000)
    page: int | None = Field(default=None, ge=1, strict=True)


class Note(BaseModel):
    model_config = ConfigDict(extra="forbid")
    decision: Literal["include", "exclude", "needs_review"]
    reason: str = Field(min_length=1, max_length=4000)
    title: str = Field(min_length=1, max_length=500)
    summary: list[Claim] = Field(min_length=1, max_length=30)
    key_points: list[Claim] = Field(min_length=1, max_length=30)
    evidence: list[Evidence] = Field(min_length=1, max_length=100)
    limitations: list[str] = Field(default_factory=list, max_length=100)
    tags: list[str] = Field(default_factory=list, max_length=30)


class NoteValidationError(ValueError):
    """Field-level diagnostics without echoing untrusted values or quotes."""

    def __init__(self, code, path, message):
        super().__init__(message)
        self.diagnostics = [{"code": code, "path": path, "message": message}]


def validate_note(note, document):
    try:
        parsed = Note.model_validate(note).model_dump(exclude_none=True)
    except ValidationError as exc:
        error = exc.errors(include_input=False, include_url=False)[0]
        fields = set(Note.model_fields) | set(Claim.model_fields) | set(Evidence.model_fields)
        path = [part if isinstance(part, int) or part in fields else "unknown_field"
                for part in error["loc"]]
        raise NoteValidationError("schema_error", path,
                                  "Invalid note field: " + error["type"]) from None
    if parsed["decision"] != "include" or not document:
        raise NoteValidationError("missing_document", ["document"],
                                  "An include note requires a read document")
    paragraphs = {p["id"]: p for p in document["paragraphs"]}
    if len(paragraphs) != len(document["paragraphs"]):
        raise NoteValidationError("ambiguous_paragraph", ["document", "paragraphs"],
                                  "Ambiguous paragraph identifiers")
    evidence_ids = set()
    for index, evidence in enumerate(parsed["evidence"]):
        if evidence["id"] in evidence_ids:
            raise NoteValidationError("duplicate_evidence", ["evidence", index, "id"],
                                      "Duplicate evidence identifier")
        evidence_ids.add(evidence["id"])
        paragraph = paragraphs.get(evidence["paragraph_id"])
        if paragraph is None:
            raise NoteValidationError("unread_paragraph", ["evidence", index, "paragraph_id"],
                                      "Evidence references an unread paragraph")
        normalize = lambda text: " ".join(text.split())
        if not normalize(evidence["quote"]) or normalize(evidence["quote"]) not in normalize(
            paragraph["text"]
        ):
            raise NoteValidationError("quote_not_found", ["evidence", index, "quote"],
                                      "Evidence quote is not present in its paragraph")
        if paragraph.get("page") != evidence.get("page"):
            raise NoteValidationError("page_mismatch", ["evidence", index, "page"],
                                      "Evidence page does not match source paragraph")
    for section in ("summary", "key_points"):
        for index, claim in enumerate(parsed[section]):
            if not set(claim["evidence_ids"]).issubset(evidence_ids):
                raise NoteValidationError("missing_evidence", [section, index, "evidence_ids"],
                                          "Claim references missing evidence")
    for limitation in document.get("limitations", []):
        if limitation not in parsed["limitations"]:
            parsed["limitations"].append(limitation)
    return parsed


class SearchArguments(BaseModel):
    model_config = ConfigDict(extra="forbid")
    query: str = Field(min_length=1, max_length=2000)
    limit: int = Field(default=5, ge=1, le=20, strict=True)


class ReadArguments(BaseModel):
    model_config = ConfigDict(extra="forbid")
    candidate_id: str = Field(min_length=1, max_length=100)


class LookupArguments(BaseModel):
    model_config = ConfigDict(extra="forbid")
    query: str = Field(default="", max_length=2000)


class ProposalArguments(ReadArguments):
    decision: Literal["include", "exclude", "needs_review"]
    reason: str = Field(min_length=1, max_length=4000)
    note: dict | None = None


class FinishArguments(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: str = Field(min_length=1, max_length=4000)


def validate_action(action):
    tools = {
        "search_sources": SearchArguments,
        "read_source": ReadArguments,
        "lookup_library": LookupArguments,
        "propose_note": ProposalArguments,
        "finish_run": FinishArguments,
    }
    if not isinstance(action, dict) or set(action) != {"tool", "arguments"}:
        raise ValueError("Invalid action envelope")
    tool = action["tool"]
    if not isinstance(tool, str) or tool not in tools:
        raise ValueError("Tool is not allowed")
    return tool, tools[tool].model_validate(action["arguments"]).model_dump()
