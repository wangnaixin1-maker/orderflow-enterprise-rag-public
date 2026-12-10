"""Check reporting rules against prior real artifacts and explicit in-memory transitions."""

from collections import defaultdict
from datetime import datetime, timezone
import json
from pathlib import Path
import shutil

import pytest

from app.evals.feedback_loop_metrics import _regression_metrics, build_metrics
from app.evals.feedback_loop_sources import _comparison, replay_snapshot
from app.evals.replay_binding import digest
from app.evals.replay_comparison import load_frozen_control
from app.m1_feedback_loop import ReportFilters, ReportQuery


ROOT = Path(__file__).resolve().parents[1]
ARCHIVE = ROOT / "exports/ce04_04_regression_replay_acceptance_20261208"


@pytest.fixture
def archived_scope(tmp_path):
    target = tmp_path / "orderflow-golden-1"
    target.mkdir()
    index = json.loads((ARCHIVE / "verification.json").read_bytes())
    for folder, metadata in index["phases"].items():
        shutil.copytree(ARCHIVE / folder, target / metadata["replay_run_id"])
    return target


def test_history_from_actual_sealed_archive_without_inventing_old_feedback(archived_scope):
    gaps = []
    replay = replay_snapshot(ROOT, archived_scope.parent, 1, datetime.now(timezone.utc), gaps)
    report, _ = build_metrics(ReportQuery(organization_id=1), ({}, defaultdict(list), {}, defaultdict(list), {}), replay, gaps)
    runs = report["traceability"]["replay_cases"]
    promoted = [row for row in runs if row["role"] == "PROMOTED"]
    assert len({_row["selection"]["case_id"] for _row in promoted}) == 1
    assert {row["selection"]["case_revision"] for row in promoted} == {1, 2}
    assert all(row["data_class"] == "SYNTHETIC" and row["link_status"] == "INCOMPLETE" for row in promoted)
    assert all(row["link_status"] == "FROZEN_CONTROL" for row in runs if row["role"] == "FROZEN_CONTROL")
    regression = report["regression"]
    assert (regression["regression_run_total"], regression["regression_case_total"], regression["regression_case_run_total"]) == (4, 2, 8)
    assert regression["regression_pass_count"] == 6 and regression["regression_infra_error_count"] == 2
    assert regression["regression_fail_count"] == regression["verified_repair_count"] == 0
    assert regression["regression_not_comparable_count"] == 3
    assert regression["comparable_count"] == 4
    assert regression["transitions"]["PASS_TO_PASS"] == 4
    assert report["feedback"]["feedback_total"] == 0
    assert report["promotion"]["dataset_revision_total"] == 0
    assert "REPLAY_DATASET_NOT_LINKED" in {gap["kind"] for gap in report["data_gaps"]}


def test_scope_corruption_and_expected_not_run(archived_scope):
    target = next(archived_scope.iterdir()) / "report.json"
    target.write_bytes(target.read_bytes() + b" ")
    blocked = archived_scope / ("a" * 32)
    blocked.mkdir()
    raw = json.dumps({"regression_run_id": blocked.name, "worker_scope": "orderflow-golden-1", "status": "BLOCKED",
                      "safety_status": "NOT_RUN", "started_at": "2026-12-08T01:00:00+00:00", "completed_at": "2026-12-08T01:00:01+00:00",
                      "cases": [{"selection": {"dataset_id": "orderflow-ce00", "dataset_version": "ce01-2026-12-06.1",
                                               "case_id": "F02-PARTIAL", "case_revision": 1,
                                               "manifest_hash": "ffeea1eb113c7d5d45587b0a222d00824d2f679963f9cce11206bf5808770ec0"},
                                 "status": "NOT_RUN", "comparison": {"regression_status": "NOT_RUN"}, "evidence_sha256": {}}]}).encode()
    (blocked / "report.json").write_bytes(raw)
    (blocked / "report.sha256").write_text(digest(raw), encoding="ascii")
    cutoff = datetime.now(timezone.utc)
    jobs, rows = replay_snapshot(ROOT, archived_scope.parent, 1, cutoff, gaps := [])
    assert target.parent.name not in jobs and len(jobs) == 4
    assert any(gap["kind"] == "REPLAY_UNSEALED_OR_INVALID" for gap in gaps)
    planned, = [row for row in rows if row["regression_run_id"] == blocked.name]
    assert planned["status"] == "NOT_RUN" and planned["after_eval_run_id"] is None
    assert replay_snapshot(ROOT, archived_scope.parent, 2, cutoff, []) == ({}, [])


def test_explicit_transitions_use_business_denominators_and_distinct_repairs():
    def row(case, begin, end, comparison, result, role="PROMOTED", link="LINKED"):
        return {"selection": {"case_id": case}, "before_status": begin, "status": end, "before_verified": begin in {"PASS", "FAIL"},
                "after_eval_run_id": "stub", "after_trace_ids": [] if end == "INFRA_ERROR" else ["trace-stub"],
                "role": role, "link_status": link, "data_class": "TEST",
                "comparison": {"comparability_status": comparison, "regression_status": result}}

    inputs = [row("one", "FAIL", "PASS", "COMPARABLE", "IMPROVEMENT"),
              row("one", "FAIL", "PASS", "COMPARABLE", "IMPROVEMENT"),
              row("two", "PASS", "FAIL", "COMPARABLE", "REGRESSION", "FROZEN_CONTROL", "FROZEN_CONTROL"),
              row("three", "PASS", "INFRA_ERROR", "NOT_COMPARABLE", "NOT_COMPARABLE"),
              row("four", "UNAVAILABLE", "PASS", "UNAVAILABLE", "INITIAL_BASELINE"),
              row("five", "FAIL", "PASS", "NOT_COMPARABLE", "NOT_COMPARABLE")]
    stats = _regression_metrics(inputs, [{"status": "PASS"}])
    assert stats["verified_repair_count"] == stats["regression_detected_count"] == stats["old_case_regression_count"] == 1
    assert stats["regression_case_total"] == 5 and stats["regression_case_run_total"] == 6
    assert stats["executed_eval_run_total"] == 6 and stats["runner_independent_case_count"] == 4
    assert stats["transitions"]["FAIL_TO_PASS"] == 2 and stats["transitions"]["PASS_TO_FAIL"] == 1
    assert stats["pass_rate"] == {"numerator": 4, "denominator": 5, "rate": 0.8}
    assert stats["regression_infra_error_count"] == stats["regression_fail_count"] == 1


def test_replay_summary_cannot_turn_frozen_pass_into_repair_and_dates_require_timezone():
    frozen = load_frozen_control(ROOT)
    entry = {"role": "FROZEN_CONTROL", "status": "PASS", "before_eval_run_id": frozen.run_id,
             "comparison": {"regression_status": "IMPROVEMENT", "before_status": "FAIL", "comparability_status": "COMPARABLE"}}
    assert _comparison(entry, frozen, frozen)["reason"] == "COMPARISON_EVIDENCE_MISMATCH"
    with pytest.raises(ValueError):
        ReportFilters(start_at="2026-12-08T10:01:00")
