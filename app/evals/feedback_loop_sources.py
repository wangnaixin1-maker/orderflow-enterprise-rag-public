"""Read organization-owned review records and verify sealed evaluation evidence."""

from collections import defaultdict
from datetime import datetime, timezone
from json import loads
import re

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import load_only

from app.document_models import DocumentVersion
from app.evals.regression_replay import replay_report_path, verify_replay_job
from app.evals.replay_binding import Selection, digest, json_bytes, legacy_selection
from app.evals.replay_comparison import compare_replay, load_frozen_control
from app.m1_case_promotion_models import CandidateCase, CandidateEvent, CandidateRevision, DatasetVersion
from app.m1_dataset_promotion import _asset, _references, read_dataset_version
from app.m1_feedback_models import FeedbackReport, FeedbackReviewEvent


RUN_ID = re.compile(r"[a-f0-9]{32}")
DATA_CLASSES = ("REAL_BUSINESS", "SYNTHETIC", "TEST", "UNKNOWN")
READ_ERRORS = (OSError, ValueError, KeyError, TypeError, AttributeError)


def utc(value):
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def _feedback(session, organization_id, business_class):
    model = FeedbackReport
    fields = (model.feedback_id, model.source, model.created_at, model.feedback_type, model.review_status,
              model.link_status, model.duplicate_of_id, model.trace_id, model.request_id)
    rows = session.execute(select(*fields).where(model.organization_id == organization_id)
                           .order_by(model.created_at, model.feedback_id))
    items = {row.feedback_id: {**row._mapping, "created_at": utc(row.created_at).isoformat(),
                              "data_class": business_class if row.source == "BUSINESS" else
                              "TEST" if row.source == "MANUAL_TEST" else "UNKNOWN"} for row in rows}
    event = FeedbackReviewEvent
    fields = (event.audit_event_id, event.feedback_id, event.version, event.event_type, event.new_status,
              event.reviewer_id, event.duplicate_of_feedback_id, event.created_at)
    history = defaultdict(list)
    for row in session.execute(select(*fields).where(event.organization_id == organization_id)
                               .order_by(event.feedback_id, event.version)):
        if row.feedback_id in items:
            history[row.feedback_id].append({**row._mapping, "created_at": utc(row.created_at).isoformat()})
    return items, history


def _candidates(session, organization_id):
    model = CandidateCase
    fields = (model.case_id, model.source_feedback_id, model.status, model.revision, model.created_at)
    rows = session.execute(select(*fields).where(model.organization_id == organization_id).order_by(model.case_id))
    items = {row.case_id: {**row._mapping, "created_at": utc(row.created_at).isoformat()} for row in rows}
    events = defaultdict(list)
    for row in session.scalars(select(CandidateEvent).join(model, model.case_id == CandidateEvent.case_id)
                               .where(model.organization_id == organization_id)
                               .options(load_only(CandidateEvent.case_id, CandidateEvent.event_version,
                                                  CandidateEvent.revision, CandidateEvent.actor_id, CandidateEvent.status,
                                                  CandidateEvent.created_at, CandidateEvent.evidence))
                               .order_by(CandidateEvent.case_id, CandidateEvent.event_version)):
        event = {"revision": row.revision, "status": row.status, "event_version": row.event_version,
                 "operator_id": row.actor_id, "created_at": utc(row.created_at).isoformat()}
        if row.status == "DUPLICATE":
            event["duplicate_of_case_id"] = (row.evidence or {}).get("duplicate_of_case_id")
        if row.status == "PROMOTED":
            event["dataset_version"] = (row.evidence or {}).get("dataset_version")
            event["manifest_hash"] = (row.evidence or {}).get("manifest_sha256")
        events[row.case_id].append(event)
    revision = CandidateRevision
    for row in session.execute(select(revision.case_id, revision.revision, revision.assessment["quality_issue"].as_string())
                               .join(model, model.case_id == revision.case_id)
                               .where(model.organization_id == organization_id, model.revision == revision.revision)):
        reason = row[2]
        if isinstance(reason, str) and re.fullmatch(r"[A-Z_]{2,100}", reason):
            items[row.case_id]["quality_issue"] = reason
    return items, events


def _published_case(session, org, case, lineage, feedback):
    if case.revision != lineage["case_revision"] or case.review_state != "REVIEWED":
        raise ValueError("case identity mismatch")
    proof = lineage["source_proof"]
    version = session.get(DocumentVersion, proof["version_id"])
    if version is None or (version.document_id, version.version_number) != (proof["document_id"], proof["version_number"]):
        raise ValueError("original document version unavailable")
    source_ids = lineage["source_feedback_ids"]
    valid_ids = sorted(set(source_ids).intersection(feedback))
    anchors = [{"key": ref.key, "page": ref.page, "printed_row": ref.printed_row, "row": ref.row,
                "column": ref.column, "sha256": ref.source.sha256} for ref in case.evidence]
    if not any(anchor["key"] == proof["evidence_key"] and anchor["sha256"] == proof["source_sha256"]
               for anchor in anchors):
        raise ValueError("promotion evidence mismatch")
    refs = {"document_id": version.document_id, "document_version_id": version.id,
            "version_number": version.version_number, "library_id": proof["library_id"], "anchors": anchors}
    question_data = _asset(session, org.id, case.source_ref.sha256)
    question, = (row["question"] for row in loads(question_data)["cases"] if row["id"] == case.source_case_id)
    contract = case.model_dump(mode="json", exclude={"case_id", "revision", "review_state", "required"})
    truth = {"sha256": digest(json_bytes({"question": question, "contract": contract})),
             "publication_status": case.answer.status, "claim_fields": [claim.field for claim in case.answer.claims],
             "missing_fields": case.answer.missing_fields, "scoring_rule": case.scoring_rule}
    return {"case_revision": case.revision, "source_feedback_ids": valid_ids,
            "missing_source_feedback_count": len(set(source_ids)) - len(valid_ids),
            "ground_truth": truth, "evidence": refs, "approval_operator": lineage["approval_operator"]}


def _versions(session, org, actor, feedback, candidates, events, gaps):
    model = DatasetVersion
    versions = {}
    query = select(model.version, model.case_id, model.case_revision).where(model.organization_id == org.id)
    for version_name, case_id, revision in session.execute(query.order_by(model.version)).all():
        try:
            dataset, _, receipt = read_dataset_version(session, org, actor, version_name)
            cases = {item.case_id: item for item in dataset.cases}
            manifest_hash = receipt["manifest_sha256"]
            if (receipt["dataset_id"] != f"orderflow-golden-{org.id}" or case_id not in candidates
                    or receipt["case_revisions"].get(case_id) != revision
                    or session.get(CandidateRevision, (case_id, revision)) is None
                    or not any(event["status"] == "PROMOTED" and event["revision"] == revision
                               and event["manifest_hash"] == manifest_hash and event["dataset_version"] == version_name
                               for event in events[case_id])):
                raise ValueError("promotion lineage mismatch")
            for sha256 in {ref.sha256 for ref in _references(dataset)}:
                _asset(session, org.id, sha256)
            lineage = {key: _published_case(session, org, cases[key], lineage, feedback)
                       for key, lineage in receipt["case_lineage"].items()}
            primary = candidates[case_id]["source_feedback_id"]
            if primary not in lineage[case_id]["source_feedback_ids"] or not any(
                event["status"] == "APPROVED" and event["revision"] == revision
                and event["operator_id"] == lineage[case_id]["approval_operator"] for event in events[case_id]
            ):
                raise ValueError("primary feedback unavailable")
            versions[version_name] = {"dataset_version": version_name, "dataset_id": receipt["dataset_id"],
                                      "manifest_hash": manifest_hash, "promoted_case_id": case_id,
                                      "promoted_case_revision": revision, "promoted_at": utc(receipt["created_at"]).isoformat(),
                                      "data_class": feedback[primary]["data_class"], "lineage": lineage}
        except HTTPException as error:
            gaps.append({"kind": "DATASET_NOT_VISIBLE" if error.status_code in {403, 404} else "DATASET_INVALID"})
        except READ_ERRORS:
            gaps.append({"kind": "DATASET_INCOMPLETE"})
    return versions


def database_snapshot(session, org, actor, business_class, gaps):
    feedback, audits = _feedback(session, org.id, business_class)
    candidates, events = _candidates(session, org.id)
    versions = _versions(session, org, actor, feedback, candidates, events, gaps)
    return feedback, audits, candidates, events, versions


def _case_ref(entry, scope):
    selector = Selection.model_validate(entry["selection"])
    frozen = entry["role"] == "FROZEN_CONTROL"
    if frozen and selector == legacy_selection():
        return selector
    if entry["role"] == "PROMOTED" and selector.dataset_id == scope and selector.case_id != legacy_selection().case_id:
        return selector
    raise ValueError("replay selection outside scope")


def _job(root, path, scope, cutoff):
    if path.is_symlink() or path.resolve().parent != root:
        raise ValueError("job outside scope")
    report, original_runs = verify_replay_job(path, path.name, scope)
    started = utc(report["started_at"])
    if utc(report["completed_at"]) > cutoff:
        return None
    inputs = []
    for recorded, run in zip(report["cases"], original_runs, strict=True):
        entry = dict(recorded)
        if entry["status"] == "NOT_RUN":
            entry.setdefault("role", "FROZEN_CONTROL" if entry["selection"] == legacy_selection().model_dump() else "PROMOTED")
            entry.setdefault("after_eval_run_id", None)
            entry.setdefault("before_eval_run_id", None)
        selector = _case_ref(entry, scope)
        if run:
            binding = run.manifest["replay_binding"]
            if (any(binding.get(key) != value for key, value in selector.model_dump().items())
                    or binding.get("worker_scope") != scope or run.run_id != entry["after_eval_run_id"]
                    or binding.get("source_feedback_ids", []) != entry["source_feedback_ids"]):
                raise ValueError("replay binding disagrees with run evidence")
        elif entry["after_eval_run_id"] is not None or entry["status"] in {"PASS", "FAIL"}:
            raise ValueError("replay result missing original run evidence")
        inputs.append((entry, run))
    return {"regression_run_id": path.name, "status": report["status"], "started_at": started.isoformat(),
            "completed_at": utc(report["completed_at"]).isoformat(), "safety_status": report["safety_status"],
            "sha256": digest(replay_report_path(path).read_bytes())}, inputs


def _comparison(entry, before, after):
    if entry["status"] == "NOT_RUN":
        return {"comparability_status": "UNAVAILABLE", "regression_status": "NOT_RUN", "reason": "AFTER_NOT_RUN"}
    frozen = entry["role"] == "FROZEN_CONTROL"
    declared = entry["comparison"]
    usable = after if after is not None and after.verdict == entry["status"] else None
    fresh = compare_replay(before, usable, frozen=frozen)
    fields = ("comparability_status", "regression_status", "before_status", "reason", "quality_deltas",
              "ranking_deltas", "configuration_changes")
    matches = all(fresh[key] == declared.get(key) for key in fields)
    present = entry["before_eval_run_id"] is None or before is not None
    if not matches or not present:
        return {"comparability_status": "NOT_COMPARABLE", "regression_status": "NOT_COMPARABLE",
                "reason": "BEFORE_EVIDENCE_UNAVAILABLE" if not present else "COMPARISON_EVIDENCE_MISMATCH"}
    return {key: fresh[key] for key in fields if key != "configuration_changes"} | {
        "configuration_changes": {key: {side: digest(json_bytes(value)) for side, value in sides.items()}
                                  for key, sides in fresh["configuration_changes"].items()},
    }


def replay_snapshot(project, location, organization_id, cutoff, gaps):
    scope = f"orderflow-golden-{organization_id}"
    folder = location / scope
    if not folder.is_dir() or folder.is_symlink() or folder.resolve().parent != location:
        gaps.append({"kind": "REPLAY_SCOPE_UNAVAILABLE"})
        return {}, []
    jobs, entries, history, repeated = {}, [], {}, set()
    for path in sorted(folder.iterdir()):
        if not RUN_ID.fullmatch(path.name):
            continue
        try:
            loaded = _job(folder, path, scope, cutoff)
            if loaded is None:
                continue
            job, inputs = loaded
            jobs[path.name] = job
            for entry, run in inputs:
                entries.append((path.name, entry, run))
                if run is not None:
                    if run.run_id in history:
                        repeated.add(run.run_id)
                    history[run.run_id] = run
        except READ_ERRORS:
            gaps.append({"kind": "REPLAY_UNSEALED_OR_INVALID", "regression_run_id": path.name})
    try:
        frozen = load_frozen_control(project)
    except READ_ERRORS:
        frozen = None
        gaps.append({"kind": "FROZEN_CONTROL_UNAVAILABLE"})
    rows = []
    for job_id, entry, run in entries:
        if run is not None and run.run_id in repeated:
            gaps.append({"kind": "DUPLICATE_EVAL_RUN_ID", "regression_run_id": job_id})
            continue
        before_id = entry["before_eval_run_id"]
        before = (frozen if frozen and frozen.run_id == before_id and entry["role"] == "FROZEN_CONTROL"
                  else history.get(before_id) if before_id not in repeated else None)
        if before_id is not None and before is not None and utc(before.manifest["finished_at"]) > utc(jobs[job_id]["started_at"]):
            before = None
        comparison = _comparison(entry, before, run)
        bindings = run.manifest.get("replay_binding", {}) if run else {}
        rows.append({"regression_run_id": job_id, **{key: entry[key] for key in (
            "selection", "role", "status", "before_eval_run_id", "after_eval_run_id")},
            "before_verified": bool(before and before.complete and before.verdict in {"PASS", "FAIL"}),
            "before_status": before.verdict if before else "UNAVAILABLE",
            "comparison": comparison, "checkpoint": bindings.get("ground_truth_sha256"),
            "origin": bindings.get("origin"), "source_feedback_ids": bindings.get("source_feedback_ids", []),
            "before_trace_ids": sorted(row["trace_id"] for row in before.rows.values() if row.get("trace_id")) if before else [],
            "after_trace_ids": sorted(row["trace_id"] for row in run.rows.values() if row.get("trace_id")) if run else [],
            "before_git_commit": before.manifest["git"]["head"] if before else None,
            "after_git_commit": run.manifest["git"]["head"] if run else None})
    return jobs, rows
