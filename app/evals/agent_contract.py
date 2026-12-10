"""Versioned evaluation inputs. Runtime database identifiers belong in bindings."""
from hashlib import sha256
import json
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class SourceRef(Contract):
    path: str
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class HistoryTurn(Contract):
    role: Literal["user", "assistant"]
    content: str = Field(min_length=1)


class Request(Contract):
    actor: str
    organization: str
    library: str
    library_role: Literal["OWNER", "MANAGER", "EDITOR", "VIEWER"]
    history: list[HistoryTurn] = Field(default_factory=list)


class ToolExpectation(Contract):
    name: str
    arguments: dict


class PdfAnchor(Contract):
    key: str
    document: str
    source: SourceRef
    page: int = Field(gt=0)
    printed_row: str
    row: int = Field(ge=0)
    column: int = Field(ge=0)
    row_values: list[str] = Field(min_length=1)

    @model_validator(mode="after")
    def cell_exists(self):
        if self.row_values[0] != self.printed_row or self.column >= len(self.row_values):
            raise ValueError("anchor must identify a cell in the specified printed row")
        return self


class Claim(Contract):
    field: str
    value: str
    evidence: list[str] = Field(min_length=1)


class ExpectedAnswer(Contract):
    status: Literal["ANSWERED", "PARTIAL", "INSUFFICIENT", "CONFLICTING"]
    claims: list[Claim]
    missing_fields: list[str]


class Publication(Contract):
    http_status: int = Field(ge=100, le=599)
    stream_events: list[str]
    history_visible: bool


class Case(Contract):
    case_id: str
    revision: int = Field(gt=0)
    split: Literal["dev", "regression", "holdout"]
    family: str
    review_state: Literal["CANDIDATE", "REVIEWED"]
    required: bool
    source_ref: SourceRef
    source_case_id: str
    request: Request
    route: Literal["RAG", "MCP", "Hybrid"]
    tools: list[ToolExpectation]
    evidence: list[PdfAnchor]
    answer: ExpectedAnswer
    publication: Publication
    scoring_rule: str

    @model_validator(mode="after")
    def linked_evidence(self):
        keys = {item.key for item in self.evidence}
        if len(keys) != len(self.evidence) or any(set(c.evidence) - keys for c in self.answer.claims):
            raise ValueError("claims must refer to unique evidence keys")
        if self.required and self.review_state != "REVIEWED":
            raise ValueError("required case lacks review")
        return self


class Dataset(Contract):
    schema_version: Literal["1.0.0"]
    dataset_version: str
    review_ref: SourceRef
    cases: list[Case] = Field(min_length=1)

    @model_validator(mode="after")
    def unique_cases(self):
        if len({case.case_id for case in self.cases}) != len(self.cases):
            raise ValueError("duplicate case ID")
        splits = {}
        for case in self.cases:
            if splits.setdefault(case.family, case.split) != case.split:
                raise ValueError("case family leaks across splits")
        return self


def pinned_bytes(root: Path, ref: SourceRef) -> bytes:
    root = root.resolve()
    path = (root / ref.path).resolve()
    if not path.is_relative_to(root) or Path(ref.path).is_absolute():
        raise ValueError("source reference escapes repository")
    data = path.read_bytes()
    if sha256(data).hexdigest() != ref.sha256:
        raise ValueError("source SHA-256 mismatch")
    return data


def load_case(root: Path, manifest: Path):
    raw = manifest.read_bytes()
    dataset = Dataset.model_validate_json(raw)
    pinned_bytes(root, dataset.review_ref)
    case, = (item for item in dataset.cases if item.required)
    original = json.loads(pinned_bytes(root, case.source_ref))
    original_case, = (item for item in original["cases"] if item["id"] == case.source_case_id)
    question = original_case["question"]
    if not isinstance(question, str) or not question.strip():
        raise ValueError("missing original question")
    return dataset, case, question, sha256(raw).hexdigest()
