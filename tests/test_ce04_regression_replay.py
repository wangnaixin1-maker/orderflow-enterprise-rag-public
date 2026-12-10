"""Replay binding, receipts and verdict rules. Comparator controls are in memory."""

from dataclasses import replace
from hashlib import sha256
import json
from pathlib import Path
import shutil
from types import SimpleNamespace

import pytest

from app.evals.regression_replay import ReplayError, _status, read_replay, run_replay
from app.evals import http_runner
from app.evals.replay_binding import ReplayBindingError, Selection, bind_selection, legacy_selection, selections_for_version
from app.evals.replay_comparison import compare_replay, load_evidence, load_frozen_control


ROOT = Path(__file__).resolve().parents[1]
CASE = "CE04-828cceadc7994e049b862d50e34e212b"
SCOPE = "orderflow-golden-1"
PINS = ("22d113a547b8f922b07a18fd04ff9b1195c35a74eabcf02c4f476e45172ffe91",
        "1a43c827224a34c74bdd550a752e127d2f4aa8bb635c8ea59c026fff2f97cc2d")
BUNDLE = ROOT / "exports/ce04_03_case_promotion_acceptance_20261208/synthetic_versions"


def selection(revision=1, **changes):
    return Selection(**{"dataset_id": SCOPE, "dataset_version": f"ce01-2026-12-08.{revision}",
                       "manifest_hash": PINS[revision - 1], "case_id": CASE, "case_revision": revision, **changes})


@pytest.fixture(autouse=True)
def scope(monkeypatch):
    monkeypatch.setenv("ORDERFLOW_CE04_REPLAY_SCOPE", SCOPE)
    monkeypatch.delenv("ORDERFLOW_CE04_REPLAY_AUTHORITY", raising=False)


def test_two_revisions_one_case_and_equal_ground_truth():
    r1 = bind_selection(ROOT, selection())
    r2 = bind_selection(ROOT, selection(2))
    assert r1.case.case_id == r2.case.case_id == CASE
    assert (r1.case.revision, r2.case.revision) == (1, 2)
    assert r1.question == r2.question and r1.case.answer == r2.case.answer and r1.case.evidence == r2.case.evidence
    assert r1.record["ground_truth_sha256"] == r2.record["ground_truth_sha256"]
    assert r1.record["manifest_hash"] != r2.record["manifest_hash"] and len(r1.record["source_feedback_ids"]) == 2
    assert selections_for_version(ROOT, SCOPE, r1.dataset.dataset_version, PINS[0]) == [selection()]
    assert bind_selection(ROOT, legacy_selection()).case.required


@pytest.mark.parametrize("changes, reason", [
    ({"manifest_hash": "a" * 64}, "DATASET_VERSION_NOT_AUTHORIZED"),
    ({"dataset_id": "orderflow-golden-2"}, "DATASET_OUTSIDE_WORKER_SCOPE"),
    ({"case_revision": 2}, "CASE_REVISION_NOT_PROMOTED"),
    ({"case_id": "CE04-" + "d" * 32}, "CASE_REVISION_NOT_PROMOTED"),
    ({"dataset_version": "ce01-2026-12-08.9"}, "DATASET_VERSION_NOT_AUTHORIZED"),
])
def test_worker_rejects_wrong_scope_version_hash_and_selection(changes, reason):
    with pytest.raises(ReplayBindingError, match=reason):
        bind_selection(ROOT, selection(**changes))


def _bundle_copy(tmp_path, monkeypatch):
    root = tmp_path / "bundle"
    shutil.copytree(BUNDLE / "first", root)
    registry = tmp_path / "authority.json"
    monkeypatch.setenv("ORDERFLOW_CE04_REPLAY_AUTHORITY", str(registry))

    def approve(pin):
        registry.write_text(json.dumps({"datasets": [{"dataset_id": SCOPE, "dataset_version": "ce01-2026-12-08.1",
                            "manifest_hash": pin, "bundle": str(root), "provenance": "TEST_ONLY"}]}), encoding="utf-8")

    approve(PINS[0])
    return root, approve


def test_missing_evidence_and_manifest_change_are_blocked(tmp_path, monkeypatch):
    root, _ = _bundle_copy(tmp_path, monkeypatch)
    manifest = root / "manifest.json"
    raw = manifest.read_bytes()
    manifest.write_bytes(raw + b" ")
    with pytest.raises(ReplayBindingError, match="DATASET_MANIFEST_HASH_MISMATCH"):
        bind_selection(ROOT, selection())
    manifest.write_bytes(raw)
    data = json.loads(raw)
    case = data["cases"][1]
    (root / case["evidence"][0]["source"]["path"]).unlink()
    with pytest.raises(FileNotFoundError):
        bind_selection(ROOT, selection())


def test_unreviewed_case_and_missing_lineage_even_in_test_authority(tmp_path, monkeypatch):
    root, approve = _bundle_copy(tmp_path, monkeypatch)
    manifest = root / "manifest.json"
    data = json.loads(manifest.read_bytes())
    data["cases"][1]["review_state"] = "CANDIDATE"
    raw = json.dumps(data).encode()
    manifest.write_bytes(raw)
    pin = sha256(raw).hexdigest()
    approve(pin)
    with pytest.raises(ReplayBindingError, match="PROMOTED_CASE_SHAPE_UNSUPPORTED"):
        bind_selection(ROOT, selection(manifest_hash=pin))
    data["cases"][1]["review_state"] = "REVIEWED"
    review = root / data["review_ref"]["path"]
    receipt = json.loads(review.read_bytes())
    receipt["case_lineage"] = {}
    review_bytes = json.dumps(receipt).encode()
    review.write_bytes(review_bytes)
    data["review_ref"]["sha256"] = sha256(review_bytes).hexdigest()
    raw = json.dumps(data).encode()
    manifest.write_bytes(raw)
    pin = sha256(raw).hexdigest()
    approve(pin)
    with pytest.raises(ReplayBindingError, match="CASE_REVISION_NOT_PROMOTED"):
        bind_selection(ROOT, selection(manifest_hash=pin))


@pytest.fixture
def comparison_control():
    old = load_frozen_control(ROOT)
    selection_record = bind_selection(ROOT, legacy_selection()).record
    return replace(old, manifest={**old.manifest, "replay_binding": selection_record})


@pytest.mark.parametrize("before,after,expected", [
    ("FAIL", "PASS", "IMPROVEMENT"), ("PASS", "FAIL", "REGRESSION"),
    ("PASS", "PASS", "STABLE"), ("FAIL", "FAIL", "STILL_FAILING"),
    ("PASS", "INFRA_ERROR", "NOT_COMPARABLE"), ("INFRA_ERROR", "PASS", "NOT_COMPARABLE"),
])
def test_verdict_classification_in_memory_only(comparison_control, before, after, expected):
    result = compare_replay(replace(comparison_control, verdict=before), replace(comparison_control, verdict=after))
    assert result["regression_status"] == expected
    if "INFRA_ERROR" in (before, after):
        assert result["reason"] == "INFRA_ERROR" and result["quality_deltas"] is None


def test_no_history_scope_and_configuration_comparability(comparison_control):
    run = comparison_control
    missing = compare_replay(None, run)
    assert (missing["before_status"], missing["regression_status"]) == ("UNAVAILABLE", "INITIAL_BASELINE")
    changed_gt = {**run.manifest["replay_binding"], "ground_truth_sha256": "a" * 64}
    different = compare_replay(run, replace(run, manifest={**run.manifest, "replay_binding": changed_gt}))
    assert different["reason"] == "DATASET_GROUND_TRUTH_OR_BINDING_MISMATCH"
    revision = replace(run, rows={(key[0], 2, key[2]): value for key, value in run.rows.items()})
    assert compare_replay(run, revision)["reason"] == "CASE_OR_REVISION_MISMATCH"
    scorer = replace(run, manifest={**run.manifest, "scoring_code_sha256": {"fake-test-file": "b" * 64}})
    mismatch = compare_replay(run, scorer)
    assert mismatch["reason"] == "SCORER_VERSION_MISMATCH" and mismatch["quality_deltas"] is None
    git = replace(run, manifest={**run.manifest, "git": {"head": "a" * 40}})
    assert "git" in compare_replay(run, git)["configuration_changes"]
    infra = compare_replay(None, replace(run, verdict="INFRA_ERROR"))
    assert infra["before_status"] == "UNAVAILABLE" and infra["comparability_status"] == "NOT_COMPARABLE"


def test_batch_does_not_hide_frozen_failure_or_real_infra():
    frozen_failure = {"role": "FROZEN_CONTROL", "status": "FAIL"}
    promoted_pass = {"role": "PROMOTED", "status": "PASS"}
    promoted_failure = {"role": "PROMOTED", "status": "FAIL"}
    assert _status([promoted_pass, frozen_failure], "PASS") == "FAIL"
    assert _status([promoted_failure, frozen_failure], "PASS") == "FAIL"
    assert _status([promoted_pass, {"role": "FROZEN_CONTROL", "status": "INFRA_ERROR"}], "PASS") == "INFRA_ERROR"


def test_protected_history_rejects_altered_trace(tmp_path, comparison_control):
    where = tmp_path / "copy"
    shutil.copytree(comparison_control.path, where)
    freeze = json.loads((ROOT / "exports/ce03_technical_baseline_20261206/freeze.json").read_bytes())
    pins = freeze["published_evidence_sha256"]
    load_evidence(where, pins)
    trace = where / "traces.jsonl"
    trace.write_bytes(trace.read_bytes() + b" ")
    with pytest.raises(ValueError, match="digest mismatch"):
        load_evidence(where, pins)


def test_replay_reservation_is_idempotent_and_history_is_read_only(tmp_path, monkeypatch):
    monkeypatch.setenv("ORDERFLOW_CE04_REPLAY_ROOT", str(tmp_path))
    monkeypatch.setattr("app.evals.regression_replay.git_metadata", lambda _: {"head": "a" * 40})
    # Build mismatch is an actual blocked preflight, so this test starts no service.
    first, folder, reused = run_replay(ROOT, [selection()], "once", tmp_path / "models", expected_commit="b" * 40)
    assert not reused and first["status"] == "BLOCKED"
    assert all(item["status"] == "NOT_RUN" for item in first["cases"])
    before = {file.name: file.read_bytes() for file in folder.iterdir()}
    assert read_replay(ROOT, first["regression_run_id"]) == first
    assert run_replay(ROOT, [selection()], "once", tmp_path / "models", expected_commit="b" * 40) == (first, folder, True)
    assert before == {file.name: file.read_bytes() for file in folder.iterdir()}
    with pytest.raises(ReplayError, match="IDEMPOTENCY_KEY_CONFLICT"):
        run_replay(ROOT, [selection(2)], "once", tmp_path / "models", expected_commit="b" * 40)
    other, _, _ = run_replay(ROOT, [selection()], "again", tmp_path / "models", expected_commit="b" * 40)
    assert other["regression_run_id"] != first["regression_run_id"]
    monkeypatch.setenv("ORDERFLOW_CE04_REPLAY_SCOPE", "orderflow-golden-2")
    with pytest.raises(ReplayError, match="REPLAY_RUN_NOT_FOUND"):
        read_replay(ROOT, first["regression_run_id"])


def test_dependency_failure_preserves_diagnostic_trace_without_making_a_score(monkeypatch):
    trace_id = "b" * 32
    monkeypatch.setattr(http_runner, "call_answer", lambda *args: http_runner.Answer(
        args[-1], 503, trace_id, {"detail": "DEPENDENCY_ERROR"}, 5))
    client = SimpleNamespace(post=lambda *args, **kwargs: SimpleNamespace(status_code=201, json=lambda: {"id": 1}))
    binding = SimpleNamespace(organization_id=1, version_id=1, index_run_id=1, library_id=1, document_id=1,
                              published_point_ids=())
    collected = []
    artifacts = SimpleNamespace(metadata={"execution_mode": "CE04_REGRESSION_REPLAY"}, append=collected.append,
                                observe=lambda _: pytest.fail("dependency failure cannot generate a quality score"))
    trace = {"trace_id": trace_id, "response_complete": True, "reason": "DEPENDENCY_ERROR", "stages": {}}
    telemetry = SimpleNamespace(collect=lambda _: trace)
    bound = bind_selection(ROOT, selection())
    http_runner.run_questions(client, bound.case, bound.question, binding, lambda: binding, {}, artifacts, telemetry=telemetry)
    assert len(collected) == 2 and all(row["status"] == "INFRA_ERROR" for row in collected)
    assert all(row["diagnostic_trace"] == trace for row in collected)
