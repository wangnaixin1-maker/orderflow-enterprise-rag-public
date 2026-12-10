"""Aggregate feedback, promotion and replay at their own units and business times."""

from collections import Counter, defaultdict
from statistics import median
from typing import get_args

from app.evals.feedback_loop_sources import DATA_CLASSES, utc
from app.m1_feedback import FeedbackType
from app.m1_feedback_review import ReviewStatus, TRANSITIONS


CASE_STATES = ("DRAFT", "PENDING_REVIEW", "NEEDS_INFO", "APPROVED", "PROMOTED", "REJECTED", "BLOCKED", "DUPLICATE")
EXECUTION_STATES = ("PASS", "FAIL", "INFRA_ERROR", "BLOCKED", "NOT_RUN", "UNSCORABLE", "NOT_COMPARABLE")
COMPARISON_STATES = ("COMPARABLE", "NOT_COMPARABLE", "UNAVAILABLE")
TERMINAL_REVIEWS = frozenset({"ACCEPTED", "REJECTED", "DUPLICATE"})


def _distribution(values, known):
    counts = Counter(values)
    return {value: counts.pop(value, 0) for value in known} | {"other": dict(sorted(counts.items()))}


def rate(numerator, denominator):
    return {"numerator": numerator, "denominator": denominator, "rate": round(numerator / denominator, 6)
            if denominator else None}


def _in_period(value, query):
    timestamp = utc(value)
    return (query.start_at is None or query.start_at <= timestamp) and (query.end_at is None or timestamp < query.end_at)


def _roots(feedback, audits, candidates, events, versions, gaps):
    parents = {key: key for key in feedback}
    duplicates = set()

    def root(key):
        while parents[key] != key:
            key = parents[key]
        return key

    def link(key, target):
        if not target or key == target or key not in parents or target not in parents:
            gaps.append({"kind": "DUPLICATE_TARGET_UNAVAILABLE"})
            return
        parents[root(key)] = root(target)
        duplicates.add(key)

    for key, row in feedback.items():
        latest = audits[key][-1] if audits[key] else None
        if row["review_status"] != (latest["new_status"] if latest else "NEW"):
            gaps.append({"kind": "FEEDBACK_REVIEW_HISTORY_INCOMPLETE", "feedback_id": key})
        if latest and latest["new_status"] == "DUPLICATE":
            link(key, latest["duplicate_of_feedback_id"])
        elif row["duplicate_of_id"]:
            link(key, row["duplicate_of_id"])
    for case_id, case in candidates.items():
        if case["status"] == "DUPLICATE" and events[case_id]:
            target = candidates.get(events[case_id][-1].get("duplicate_of_case_id"))
            link(case["source_feedback_id"], target["source_feedback_id"] if target else None)
    for version in versions.values():
        case_id = version["promoted_case_id"]
        primary = candidates[case_id]["source_feedback_id"]
        for source in version["lineage"][case_id]["source_feedback_ids"]:
            if source != primary:
                link(source, primary)
    return {key: root(key) for key in feedback}, duplicates


def _case_groups(candidates, versions, roots):
    groups = defaultdict(set)
    for key, case in candidates.items():
        if case["source_feedback_id"] in roots:
            groups[roots[case["source_feedback_id"]]].add(key)
    for version in versions.values():
        for case_id, lineage in version["lineage"].items():
            for source in lineage["source_feedback_ids"]:
                groups[roots[source]].add(case_id)
    return groups


def _feedback_metrics(rows, events, roots, duplicates):
    breakdown = {}
    for source in DATA_CLASSES:
        selected = [row for row in rows if row["data_class"] == source]
        breakdown[source] = {"feedback_total": len(selected), "feedback_unique_issue_count":
                             len({roots[row["feedback_id"]] for row in selected})}
    statuses = _distribution((row["review_status"] for row in rows), get_args(ReviewStatus))
    terminal = [event for event in events if event["new_status"] in TERMINAL_REVIEWS]
    return {"feedback_total": len(rows), "feedback_unique_issue_count": len({roots[row["feedback_id"]] for row in rows}),
            "feedback_duplicate_count": sum(row["feedback_id"] in duplicates for row in rows),
            "feedback_unlinked_count": sum(row["link_status"] != "LINKED" for row in rows),
            "status": statuses, "types": _distribution((row["feedback_type"] for row in rows), get_args(FeedbackType)),
            "data_class": breakdown, "review_event_total": len(events),
            "review_events": _distribution((event["event_type"] for event in events), TRANSITIONS.values()),
            "review_approved_rate": rate(sum(event["new_status"] == "ACCEPTED" for event in terminal), len(terminal)),
            "pending_review_count": statuses["NEW"] + statuses["UNDER_REVIEW"], "needs_info_count": statuses["NEEDS_INFO"]}


def _promotion_metrics(rows, events, versions, feedback, accepted, quality, known_promoted):
    promoted = {row["promoted_case_id"] for row in versions}
    revisions = {(row["promoted_case_id"], row["promoted_case_revision"]) for row in versions}
    sources = {key for row in versions for key in row["lineage"][row["promoted_case_id"]]["source_feedback_ids"]}
    statuses = _distribution((row["status"] for row in rows), CASE_STATES)
    approved = {row["case_id"] for row in rows if any(event["status"] == "APPROVED" and event["revision"] == row["revision"]
                                                     for event in events[row["case_id"]])}
    unpromoted = Counter(row.get("quality_issue", row["status"]) for row in rows if row["case_id"] not in known_promoted)
    cohorts = {row["feedback_id"] for row in feedback}
    confirmed = cohorts & accepted
    related = {key: quality[key] for key in confirmed}
    created = {key for key, cases in related.items() if cases}
    audited = {key for key in created if any(event["status"] == "APPROVED" for case in related[key] for event in events[case])}
    published = {key for key in audited if related[key] & promoted}
    funnel = {key: rate(len(current), len(previous)) for key, current, previous in (
        ("feedback", cohorts, cohorts), ("accepted", confirmed, cohorts), ("candidate", created, confirmed),
        ("approved", audited, created), ("promoted", published, audited))}
    return {"candidate_case_total": len(rows), "candidate_case_approved": len(approved),
            "candidate_case_rejected": statuses["REJECTED"], "candidate_case_blocked": statuses["BLOCKED"],
            "candidate_status": statuses, "promoted_case_total": len(promoted), "promoted_case_revision_total": len(revisions),
            "source_feedback_total": len(sources), "dataset_revision_total": len(versions),
            "data_class_dataset_revisions": _distribution((row["data_class"] for row in versions), DATA_CLASSES),
            "unpromoted_reasons": dict(sorted(unpromoted.items())), "funnel": funnel}


def _case_key(row):
    return row["selection"]["case_id"]


def _regression_metrics(rows, jobs):
    known = _distribution((row["status"] for row in rows), EXECUTION_STATES)
    comparable = [row for row in rows if row["comparison"]["comparability_status"] == "COMPARABLE"]
    transitions = Counter(f"{row['before_status']}_TO_{row['status']}" for row in comparable)
    improved = {_case_key(row) for row in comparable if row["comparison"]["regression_status"] == "IMPROVEMENT"
                and row["link_status"] in {"LINKED", "FROZEN_CONTROL"}}
    regressions = [row for row in comparable if row["comparison"]["regression_status"] == "REGRESSION"]
    controls = {_case_key(row) for row in regressions if row["role"] == "FROZEN_CONTROL"}
    return {"regression_run_total": len(jobs), "regression_case_total": len({_case_key(row) for row in rows}),
            "regression_case_run_total": len(rows), "executed_eval_run_total": sum(bool(row["after_eval_run_id"]) for row in rows),
            "runner_independent_case_count": len({_case_key(row) for row in rows if row["after_trace_ids"]}),
            "regression_pass_count": known["PASS"], "regression_fail_count": known["FAIL"],
            "regression_infra_error_count": known["INFRA_ERROR"], "regression_blocked_count": known["BLOCKED"],
            "regression_not_comparable_count": sum(row["comparison"]["comparability_status"] == "NOT_COMPARABLE" for row in rows),
            "regression_detected_count": len(regressions), "regression_detected_case_count": len({_case_key(row) for row in regressions}),
            "old_case_regression_count": len(controls), "verified_repair_count": len(improved),
            "valid_before_count": sum(row["before_verified"] and row["before_status"] in {"PASS", "FAIL"} for row in rows),
            "after_record_count": sum(bool(row["after_eval_run_id"]) for row in rows), "comparable_count": len(comparable),
            "initial_baseline_count": sum(row["comparison"]["regression_status"] == "INITIAL_BASELINE" for row in rows),
            "execution_status": known, "batch_status": _distribution((job["status"] for job in jobs), EXECUTION_STATES),
            "comparison_status": _distribution((row["comparison"]["comparability_status"] for row in rows), COMPARISON_STATES),
            "transitions": _distribution(transitions.elements(), ("FAIL_TO_PASS", "PASS_TO_FAIL", "FAIL_TO_FAIL", "PASS_TO_PASS")),
            "data_class_case_runs": _distribution((row["data_class"] for row in rows), DATA_CLASSES),
            "pass_rate": rate(known["PASS"], known["PASS"] + known["FAIL"])}


def _bind_replays(rows, versions, feedback, gaps):
    for row in rows:
        if row["role"] == "FROZEN_CONTROL":
            row.update(link_status="FROZEN_CONTROL", data_class="TEST")
            continue
        selected = row["selection"]
        version = versions.get(selected["dataset_version"])
        lineage = version["lineage"].get(selected["case_id"]) if version else None
        same = (lineage is not None and lineage["case_revision"] == selected["case_revision"]
                and version["manifest_hash"] == selected["manifest_hash"])
        # Keep isolated historical results when their former database is unavailable.
        if not same:
            row.update(link_status="INCOMPLETE", source_feedback_ids=[])
            gaps.append({"kind": "REPLAY_DATASET_NOT_LINKED", "regression_run_id": row["regression_run_id"]})
        else:
            known_ids = lineage["source_feedback_ids"]
            references_match = set(row["source_feedback_ids"]) == set(known_ids)
            row["source_feedback_ids"] = known_ids
            proof_ok = row["checkpoint"] == lineage["ground_truth"]["sha256"]
            if not (proof_ok and references_match) and row["status"] in {"PASS", "FAIL"}:
                row["comparison"] = {"comparability_status": "NOT_COMPARABLE", "regression_status": "NOT_COMPARABLE",
                                     "reason": "PROMOTION_PROOF_MISMATCH"}
            row["link_status"] = ("LINKED" if proof_ok and references_match and known_ids
                                  and not lineage["missing_source_feedback_count"] else "INCOMPLETE")
            if row["link_status"] == "INCOMPLETE":
                gaps.append({"kind": "REPLAY_LINEAGE_INCOMPLETE", "regression_run_id": row["regression_run_id"]})
        provenance = row.pop("origin")
        known_classes = {feedback[key]["data_class"] for key in row["source_feedback_ids"]}
        row["data_class"] = ({"SYNTHETIC_CE04_03": "SYNTHETIC", "SYNTHETIC": "SYNTHETIC", "TEST": "TEST"}.get(provenance)
                             or (next(iter(known_classes)) if len(known_classes) == 1 else "UNKNOWN"))


def build_metrics(query, database, replay, gaps):
    feedback, audits, candidates, events, versions = database
    jobs, replay_rows = replay
    roots, duplicates = _roots(feedback, audits, candidates, events, versions, gaps)
    groups = _case_groups(candidates, versions, roots)
    _bind_replays(replay_rows, versions, feedback, gaps)
    case_ids = None
    if query.case_id:
        case_ids = {query.case_id}
    if query.dataset_version:
        version = versions.get(query.dataset_version)
        matching = set(version["lineage"]) if version else set()
        matching.update(_case_key(row) for row in replay_rows if row["selection"]["dataset_version"] == query.dataset_version)
        case_ids = matching if case_ids is None else case_ids & matching
    if query.feedback_id:
        issue_cases = groups[roots[query.feedback_id]]
        case_ids = set(issue_cases) if case_ids is None else case_ids & issue_cases
    direct_feedback = query.feedback_id is not None and query.case_id is None and query.dataset_version is None
    feedback_ids = {key for key, root in roots.items() if (case_ids is None or bool(groups[root] & case_ids) or direct_feedback)
                    and (query.feedback_id is None or root == roots[query.feedback_id])}
    visible_cases = {key: row for key, row in candidates.items() if case_ids is None or key in case_ids}
    visible_versions = {key: row for key, row in versions.items() if (query.dataset_version is None or key == query.dataset_version)
                        and (case_ids is None or row["promoted_case_id"] in case_ids or bool(row["lineage"].keys() & case_ids))}
    period_feedback = [feedback[key] for key in sorted(feedback_ids) if _in_period(feedback[key]["created_at"], query)]
    period_audits = [row for key in sorted(feedback_ids) for row in audits[key] if _in_period(row["created_at"], query)]
    period_candidates = [row for row in visible_cases.values() if _in_period(row["created_at"], query)]
    promoted_versions = [row for row in visible_versions.values() if _in_period(row["promoted_at"], query)
                         and (case_ids is None or row["promoted_case_id"] in case_ids)]
    selected_replays = [row for row in replay_rows if (case_ids is None or _case_key(row) in case_ids)
                        and (query.dataset_version is None or row["selection"]["dataset_version"] == query.dataset_version)
                        and _in_period(jobs[row["regression_run_id"]]["started_at"], query)]
    selected_jobs = ([job for job in jobs.values() if _in_period(job["started_at"], query)] if case_ids is None else
                     [jobs[key] for key in sorted({row["regression_run_id"] for row in selected_replays})])
    selected_replays.sort(key=lambda row: (jobs[row["regression_run_id"]]["started_at"], row["regression_run_id"], _case_key(row)))
    review = _feedback_metrics(period_feedback, period_audits, roots, duplicates)
    seconds = [(utc(event["created_at"]) - utc(feedback[event["feedback_id"]]["created_at"])).total_seconds()
               for event in period_audits if event["new_status"] in TERMINAL_REVIEWS]
    valid_seconds = [value for value in seconds if value >= 0]
    review["review_duration_seconds"] = {"n": len(valid_seconds), "median": median(valid_seconds) if valid_seconds else None}
    accepted = {key for key in feedback_ids if feedback[key]["review_status"] == "ACCEPTED" and audits[key]
                and audits[key][-1]["new_status"] == "ACCEPTED"}
    quality = {key: groups[roots[key]] & visible_cases.keys() for key in feedback_ids}
    all_promoted = {row["promoted_case_id"] for row in visible_versions.values()}
    promotion = _promotion_metrics(period_candidates, events, promoted_versions, period_feedback, accepted, quality, all_promoted)
    regression = _regression_metrics(selected_replays, selected_jobs)
    base = f"/m1/organizations/{query.organization_id}"
    feedback_trace = []
    for key in sorted(feedback_ids):
        row = feedback[key]
        linked_cases = quality[key]
        last = next((run for run in reversed(selected_replays) if _case_key(run) in linked_cases and run["link_status"] == "LINKED"), None)
        feedback_trace.append({key_: row[key_] for key_ in ("feedback_id", "created_at", "feedback_type", "data_class",
                                                               "review_status", "link_status", "request_id", "trace_id")}
                              | {"issue_id": roots[key], "case_ids": sorted(linked_cases), "audit_events": audits[key],
                                 "trace_link_status": "LINKED" if row["link_status"] == "LINKED" else "UNLINKED",
                                 "review_history_url": f"{base}/feedback/{key}/history", "trace_context_url": f"{base}/feedback/{key}",
                                 "dataset_versions": sorted(version for version, record in visible_versions.items()
                                                            if linked_cases & record["lineage"].keys()),
                                 "latest_replay": {"regression_run_id": last["regression_run_id"], "status": last["status"]} if last else None})
    candidate_trace = [{**row, "events": events[key], "candidate_url": f"{base}/case-candidates/{key}",
                        "data_class": feedback.get(row["source_feedback_id"], {}).get("data_class", "UNKNOWN")}
                       for key, row in visible_cases.items()]
    version_trace = []
    trusted_documents = set()
    for key, version in visible_versions.items():
        lineage = {case_id: info for case_id, info in version["lineage"].items() if case_ids is None or case_id in case_ids}
        for case_id, info in lineage.items():
            trusted_documents.add(info["evidence"]["document_id"])
            info["revision_url"] = f"{base}/case-candidates/{case_id}/revisions/{info['case_revision']}"
        version_trace.append({**version, "lineage": lineage, "manifest_url": f"{base}/dataset-versions/{key}/manifest"})
    scoped_jobs = {job["regression_run_id"] for job in selected_jobs}
    scoped_gaps = [gap for gap in gaps if gap.get("regression_run_id", "") in scoped_jobs
                   or "regression_run_id" not in gap or gap["kind"] == "REPLAY_UNSEALED_OR_INVALID"]
    scoped_gaps = [gap for gap in scoped_gaps if "feedback_id" not in gap or gap["feedback_id"] in feedback_ids]
    return {"feedback": review, "promotion": promotion, "regression": regression,
            "traceability": {"feedback": feedback_trace, "candidates": candidate_trace, "dataset_versions": version_trace,
                             "replay_batches": selected_jobs, "replay_cases": selected_replays},
            "data_gaps": scoped_gaps}, sorted(trusted_documents)
