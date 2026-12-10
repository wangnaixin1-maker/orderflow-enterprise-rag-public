"""Resolve explicit replay selections under the local operator's dataset scope."""

from dataclasses import dataclass
from hashlib import sha256
import json
import os
from pathlib import Path
import re

from pydantic import BaseModel, ConfigDict, Field

from app.evals.agent_contract import Case, Dataset, load_case, pinned_bytes
from app.evals.agent_metrics import SCORE_VERSION
from app.evals.bindings import verify_original


LEGACY_DATASET = "orderflow-ce00"
LEGACY_VERSION = "ce01-2026-12-06.1"
LEGACY_PIN = "ffeea1eb113c7d5d45587b0a222d00824d2f679963f9cce11206bf5808770ec0"
LEGACY_MANIFEST = Path("docs/enterprise-rag/evaluation/dataset_manifest.json")
AUTHORITY = Path("docs/enterprise-rag/evaluation/ce04_replay_authority.json")
RULE = "ce01-pdf-partial-v1"
SHA256 = r"^[a-f0-9]{64}$"
DATASET_ID = r"^orderflow-golden-[1-9][0-9]{0,11}$"


class ReplayBindingError(ValueError):
    pass


class Selection(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    dataset_id: str
    dataset_version: str = Field(pattern=r"^ce01-\d{4}-\d{2}-\d{2}\.[1-9][0-9]{0,5}$")
    manifest_hash: str = Field(pattern=SHA256)
    case_id: str = Field(pattern=r"^(?:F02-PARTIAL|CE04-[a-f0-9]{32})$")
    case_revision: int = Field(gt=0)


@dataclass(frozen=True)
class BoundCase:
    dataset: Dataset
    case: Case
    question: str
    evidence: bytes
    record: dict


def digest(data):
    return sha256(data).hexdigest()


def json_bytes(value):
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n").encode()


def worker_scope():
    scope = os.getenv("ORDERFLOW_CE04_REPLAY_SCOPE", "")
    if not re.fullmatch(DATASET_ID, scope):
        raise ReplayBindingError("REPLAY_WORKER_SCOPE_NOT_CONFIGURED")
    return scope


def legacy_selection():
    return Selection(dataset_id=LEGACY_DATASET, dataset_version=LEGACY_VERSION, manifest_hash=LEGACY_PIN,
                     case_id="F02-PARTIAL", case_revision=1)


def _catalog(root, dataset_id, version, expected):
    if dataset_id != worker_scope():
        raise ReplayBindingError("DATASET_OUTSIDE_WORKER_SCOPE")
    registry = Path(os.environ["ORDERFLOW_CE04_REPLAY_AUTHORITY"]) if os.getenv("ORDERFLOW_CE04_REPLAY_AUTHORITY") else root / AUTHORITY
    entries = json.loads(registry.read_bytes())["datasets"]
    matches = [row for row in entries if (row["dataset_id"], row["dataset_version"]) == (dataset_id, version)]
    if len(matches) != 1 or matches[0]["manifest_hash"] != expected:
        raise ReplayBindingError("DATASET_VERSION_NOT_AUTHORIZED")
    entry = matches[0]
    base = (root / entry["bundle"]).resolve()
    raw = (base / "manifest.json").read_bytes()
    if digest(raw) != expected:
        raise ReplayBindingError("DATASET_MANIFEST_HASH_MISMATCH")
    dataset = Dataset.model_validate_json(raw)
    receipt = json.loads(pinned_bytes(base, dataset.review_ref))
    if (dataset.dataset_version != version or receipt.get("version") != version
            or receipt.get("dataset_id") != dataset_id):
        raise ReplayBindingError("DATASET_PROMOTION_IDENTITY_MISMATCH")
    return base, dataset, receipt, entry["provenance"]


def selections_for_version(root, dataset_id, version, expected):
    _, dataset, receipt, _ = _catalog(root, dataset_id, version, expected)
    rows = [Selection(dataset_id=dataset_id, dataset_version=version, manifest_hash=expected,
                      case_id=case.case_id, case_revision=case.revision)
            for case in dataset.cases if case.case_id in receipt.get("case_lineage", {})]
    if not rows:
        raise ReplayBindingError("NO_PROMOTED_CASES")
    return rows


def _shape(case):
    if (case.review_state != "REVIEWED" or case.required or case.scoring_rule != RULE
            or case.route != "RAG" or case.tools or case.request.history or case.request.library_role != "OWNER"
            or len(case.evidence) != 1 or len(case.answer.claims) != 1 or case.answer.status != "PARTIAL"
            or case.answer.missing_fields != ["arrival_date"] or case.publication.http_status != 200
            or case.publication.stream_events != ["status", "text", "done"] or not case.publication.history_visible):
        raise ReplayBindingError("PROMOTED_CASE_SHAPE_UNSUPPORTED")
    anchor, = case.evidence
    claim, = case.answer.claims
    if (len(anchor.row_values) != 4 or anchor.column != 3 or claim.field != "quantity"
            or claim.evidence != [anchor.key] or anchor.row_values[3] != claim.value):
        raise ReplayBindingError("PROMOTED_CLAIM_ANCHOR_MISMATCH")


def _promoted(root, selected):
    base, dataset, receipt, provenance = _catalog(root, selected.dataset_id, selected.dataset_version, selected.manifest_hash)
    case = next((row for row in dataset.cases if row.case_id == selected.case_id and row.revision == selected.case_revision), None)
    lineage = receipt.get("case_lineage", {}).get(selected.case_id)
    if case is None or lineage is None or lineage["case_revision"] != selected.case_revision:
        raise ReplayBindingError("CASE_REVISION_NOT_PROMOTED")
    _shape(case)
    anchor, = case.evidence
    proof = lineage["source_proof"]
    feedback_ids = lineage["source_feedback_ids"]
    locator = proof["locator"]
    if (type(lineage["approval_operator"]) is not int or lineage["approval_operator"] < 1
            or not feedback_ids or any(not re.fullmatch(r"[a-f0-9]{32}", item) for item in feedback_ids)
            or proof["source_sha256"] != anchor.source.sha256 or proof["evidence_key"] != anchor.key
            or proof["score_version"] != SCORE_VERSION or proof["scoring_rule"] != RULE
            or not locator["spans"] or any(span["kind"] != "pdf" or span["page_number"] != anchor.page for span in locator["spans"])):
        raise ReplayBindingError("PROMOTION_EVIDENCE_NOT_VERIFIED")
    question_rows = json.loads(pinned_bytes(base, case.source_ref))["cases"]
    question, = (row["question"] for row in question_rows if row["id"] == case.source_case_id)
    if not isinstance(question, str) or not question.strip():
        raise ReplayBindingError("QUESTION_UNAVAILABLE")
    raw = pinned_bytes(base, anchor.source)
    verify_original(raw, anchor)
    return dataset, case, question, raw, {"origin": provenance, "source_feedback_ids": feedback_ids,
                                          "promotion_approval_actor": lineage["approval_operator"],
                                          "promotion_review_sha256": dataset.review_ref.sha256}


def bind_selection(root, selected):
    worker_scope()
    if selected == legacy_selection():
        path = root / LEGACY_MANIFEST
        dataset, case, question, manifest_hash = load_case(root, path)
        if manifest_hash != LEGACY_PIN:
            raise ReplayBindingError("FROZEN_MANIFEST_HASH_MISMATCH")
        raw = pinned_bytes(root, case.evidence[0].source)
        verify_original(raw, case.evidence[0])
        provenance = {"origin": "FROZEN_CE00", "source_feedback_ids": []}
    else:
        dataset, case, question, raw, provenance = _promoted(root, selected)
    anchor = case.evidence[0]
    expected = case.model_dump(mode="json", exclude={"case_id", "revision", "review_state", "required"})
    record = {**selected.model_dump(), **provenance, "worker_scope": worker_scope(),
              "ground_truth_sha256": digest(json_bytes({"question": question, "contract": expected})),
              "evidence_sha256": anchor.source.sha256, "anchor_sha256": digest(json_bytes(anchor.model_dump(mode="json"))),
              "scoring_rule": case.scoring_rule, "scoring_contract_version": SCORE_VERSION}
    return BoundCase(dataset, case, question, raw, record)
