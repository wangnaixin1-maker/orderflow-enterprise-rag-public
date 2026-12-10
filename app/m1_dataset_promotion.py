"""Publish and read content-addressed, organization-scoped CE-00 manifests."""

from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi import HTTPException
from sqlalchemy import select

from app.evals.agent_contract import Dataset, pinned_bytes
from app.m1_access import require_document
from app.m1_case_ground_truth import canonical_bytes, digest
from app.m1_case_promotion_models import DatasetAsset, DatasetVersion


ROOT = Path(__file__).resolve().parents[1]
SEED_PATH = ROOT / "docs/enterprise-rag/evaluation/dataset_manifest.json"
SEED_SHA256 = "ffeea1eb113c7d5d45587b0a222d00824d2f679963f9cce11206bf5808770ec0"
SHANGHAI = timezone(timedelta(hours=8))


def _seed():
    raw = SEED_PATH.read_bytes()
    if digest(raw) != SEED_SHA256:
        raise HTTPException(409, "DATASET_SEED_HASH_MISMATCH")
    return Dataset.model_validate_json(raw), raw


def _references(dataset):
    refs = [dataset.review_ref]
    for case in dataset.cases:
        refs.append(case.source_ref)
        refs.extend(anchor.source for anchor in case.evidence)
    return refs


def _asset(session, organization_id, expected):
    asset = session.get(DatasetAsset, (organization_id, expected))
    if asset is None or digest(asset.data) != expected:
        raise HTTPException(409, "DATASET_ASSET_HASH_MISMATCH")
    return asset.data


def _read_version(session, row):
    if digest(row.manifest_bytes) != row.manifest_sha256:
        raise HTTPException(409, "DATASET_MANIFEST_HASH_MISMATCH")
    dataset = Dataset.model_validate_json(row.manifest_bytes)
    if dataset.dataset_version != row.version:
        raise HTTPException(409, "DATASET_VERSION_MISMATCH")
    if _asset(session, row.organization_id, dataset.review_ref.sha256) != canonical_bytes(row.record):
        raise HTTPException(409, "DATASET_REVIEW_RECEIPT_MISMATCH")
    return dataset


def _authorize_version(session, org, user_id, row):
    for lineage in row.record["case_lineage"].values():
        proof = lineage["source_proof"]
        binding = require_document(session, org, user_id, proof["document_id"])
        if binding.knowledge_base_id != proof["library_id"]:
            raise HTTPException(404, "NOT_FOUND")


def read_dataset_version(session, org, user_id, version):
    row = session.scalar(select(DatasetVersion).where(DatasetVersion.organization_id == org.id,
                                                     DatasetVersion.version == version))
    if row is None:
        seed, raw = _seed()
        if version != seed.dataset_version:
            raise HTTPException(404, "NOT_FOUND")
        return seed, raw, {"dataset_id": f"orderflow-golden-{org.id}", "version": version,
                           "manifest_sha256": SEED_SHA256, "origin": "FROZEN_CE00"}
    dataset = _read_version(session, row)
    _authorize_version(session, org, user_id, row)
    return dataset, row.manifest_bytes, {**row.record, "manifest_sha256": row.manifest_sha256}


def read_dataset_asset(session, org, user_id, version, path):
    dataset, _, metadata = read_dataset_version(session, org, user_id, version)
    ref = next((ref for ref in _references(dataset) if ref.path == path), None)
    if ref is None:
        raise HTTPException(404, "NOT_FOUND")
    return (pinned_bytes(ROOT, ref) if metadata.get("origin") == "FROZEN_CE00" else _asset(session, org.id, ref.sha256))


def publish_dataset(session, org, actor, case, proof, assets, feedback_ids, approver, reason, now):
    latest = session.scalar(select(DatasetVersion).where(DatasetVersion.organization_id == org.id)
                            .order_by(DatasetVersion.id.desc()).limit(1))
    if latest is None:
        parent, _ = _seed()
        parent_hash, lineage = SEED_SHA256, {}
    else:
        parent = _read_version(session, latest)
        _authorize_version(session, org, actor, latest)
        parent_hash, lineage = latest.manifest_sha256, dict(latest.record["case_lineage"])
    previous = next((item for item in parent.cases if item.case_id == case.case_id), None)
    if previous is not None and previous.revision >= case.revision:
        raise HTTPException(409, "DATASET_CASE_REVISION_CONFLICT")
    try:
        local_date = now.replace(tzinfo=timezone.utc).astimezone(SHANGHAI).date().isoformat()
        prefix = f"ce01-{local_date}."
        sequence = int(parent.dataset_version.removeprefix(prefix)) + 1 if parent.dataset_version.startswith(prefix) else 1
    except ValueError:
        raise HTTPException(409, "DATASET_VERSION_SEQUENCE_INVALID") from None
    new_version = f"{prefix}{sequence}"
    lineage[case.case_id] = {"case_revision": case.revision, "source_feedback_ids": feedback_ids,
                            "source_proof": proof, "approval_operator": approver}
    record = {"dataset_id": f"orderflow-golden-{org.id}", "version": new_version,
              "parent_dataset_version": parent.dataset_version, "parent_manifest_sha256": parent_hash,
              "promoted_case_ids": [case.case_id], "case_revisions": {case.case_id: case.revision},
              "source_feedback_ids": feedback_ids, "case_lineage": lineage, "approval_operator": approver,
              "promotion_operator": actor, "promotion_reason": reason,
              "created_at": now.replace(tzinfo=timezone.utc).isoformat(),
              "changelog": [{"action": "REVISED" if previous else "ADDED", "case_id": case.case_id,
                             "revision": case.revision, "previous_revision": previous.revision if previous else None}]}
    review_bytes = canonical_bytes(record)
    review_hash = digest(review_bytes)
    review_path = f"ce04/assets/{review_hash}/review.json"
    assets = {**assets, review_path: review_bytes}
    reviewed = case.model_copy(update={"review_state": "REVIEWED"})
    cases = [item for item in parent.cases if item.case_id != case.case_id]
    manifest = canonical_bytes({"schema_version": parent.schema_version, "dataset_version": new_version,
                                "review_ref": {"path": review_path, "sha256": review_hash},
                                "cases": [item.model_dump(mode="json") for item in (*cases, reviewed)]})
    dataset = Dataset.model_validate_json(manifest)
    seen = {}
    for ref in _references(dataset):
        if ref.path in seen:
            if seen[ref.path] != ref.sha256:
                raise HTTPException(409, "DATASET_REFERENCE_CONFLICT")
            continue
        seen[ref.path] = ref.sha256
        if ref.path in assets:
            content = assets[ref.path]
        elif latest is None:
            content = pinned_bytes(ROOT, ref)
        else:
            content = _asset(session, org.id, ref.sha256)
        if digest(content) != ref.sha256:
            raise HTTPException(409, "DATASET_ASSET_HASH_MISMATCH")
        existing = session.get(DatasetAsset, (org.id, ref.sha256))
        if existing is None:
            session.add(DatasetAsset(organization_id=org.id, sha256=ref.sha256, data=content))
        elif digest(existing.data) != ref.sha256:
            raise HTTPException(409, "DATASET_ASSET_HASH_MISMATCH")
    row = DatasetVersion(organization_id=org.id, version=new_version, case_id=case.case_id, case_revision=case.revision,
                         manifest_sha256=digest(manifest), manifest_bytes=manifest, record=record)
    session.add(row)
    session.flush()
    return row
