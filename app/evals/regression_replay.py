"""Run and preserve scope-bound replay jobs using the existing CE evaluator."""

import os
from pathlib import Path
import re
import subprocess
from uuid import uuid4
from xml.etree import ElementTree as ET

from app.evals.artifact_collector import git_metadata
from app.evals.artifact_history import HistoryError, read_bytes, read_json
from app.evals.release_gate import EVIDENCE_FILES
from app.evals.replay_binding import ReplayBindingError, bind_selection, digest, json_bytes, legacy_selection, worker_scope
from app.evals.replay_comparison import compare_replay, load_evidence, load_frozen_control
from app.evals.run_recovery import (ATTEMPT_IGNORED, Incomplete, RecoveryError, RUN_TIMEOUT, SMOKE_TIMEOUT,
                                   check_stopped, confirm_original, file_hash as _file_hash, initialize, inventory,
                                   lease, now as _now, read as _json, recover, run_child, start_attempt, write_new)


class ReplayError(ValueError):
    pass


def _write(path, data):
    with path.open("xb") as output:
        output.write(data)


def _store(project):
    configured = os.getenv("ORDERFLOW_CE04_REPLAY_ROOT")
    if not configured:
        raise ReplayError("REPLAY_STORE_NOT_CONFIGURED")
    root = Path(configured).resolve()
    if root.is_relative_to(project.resolve()):
        raise ReplayError("REPLAY_STORE_MUST_BE_OUTSIDE_WORKTREE")
    return root / worker_scope()


def _environment():
    from scripts.run_evaluation_lane import safe_environment

    env = safe_environment()
    for key in ("PYTHONPATH", "PYTHONHOME"):
        env.pop(key, None)
    for key in ("ORDERFLOW_CE04_REPLAY_SCOPE", "ORDERFLOW_CE04_REPLAY_AUTHORITY"):
        if key in os.environ:
            env[key] = os.environ[key]
    return env


def _run_case(project, directory, selected, model_store, build, journal):
    directory.mkdir()
    _write(directory / "selection.json", json_bytes(selected.model_dump()))
    output = directory / "run"
    run_id = uuid4().hex
    command = ["scripts/run_agent_evaluation.py", "--ce02", "--replay-selection", str(directory / "selection.json"),
               "--model-store", str(model_store), "--output", str(output), "--managed-run-id", run_id]
    code, _ = run_child(journal, directory.name, command, directory / "execution.log", project=project,
                        environment=_environment(), timeout=RUN_TIMEOUT, run_id=run_id, output=output)
    if any(not (output / name).is_file() for name in (*EVIDENCE_FILES, "execution_snapshot.json")):
        raise Incomplete("RUNNER_TERMINAL_EVIDENCE_MISSING")
    try:
        pins = {name: _file_hash(output / name) for name in (*EVIDENCE_FILES, "execution_snapshot.json")}
        evidence = load_evidence(output, pins)
    except (OSError, ValueError, TypeError, KeyError) as error:
        return None, {"status": "INFRA_ERROR" if isinstance(error, OSError) or
                      isinstance(error, HistoryError) and error.unavailable else "BLOCKED",
                      "problem": type(error).__name__, "evidence_sha256": {}, "exit_code": code}
    actual = evidence.manifest["git"]
    status = evidence.verdict
    problem = _json(output / "summary.json")["problem"]
    if any(actual[key] != build[key] for key in ("head", "dirty", "changed_files_sha256")):
        status, problem = "BLOCKED", "BUILD_CHANGED_DURING_REPLAY"
    if (evidence.run_id != run_id or (code == 0) != (status == "PASS")) and problem != "BUILD_CHANGED_DURING_REPLAY":
        status, problem = "BLOCKED", "EXIT_CODE_VERDICT_MISMATCH"
    return evidence, {"status": status, "problem": problem, "evidence_sha256": pins, "exit_code": code}


def _read_job(store, run_id):
    if not re.fullmatch(r"[a-f0-9]{32}", run_id):
        raise ReplayError("INVALID_REPLAY_RUN_ID")
    path = store / run_id
    report, _ = verify_replay_job(path, run_id, worker_scope())
    return path, report


def verify_replay_job(path, run_id, scope):
    try:
        if not path.is_dir():
            raise ReplayError("REPLAY_RUN_NOT_FOUND")
        return _verify_attempt(replay_report_path(path).parent, run_id, scope)
    except (HistoryError, ReplayError, RecoveryError):
        raise
    except FileNotFoundError:
        raise HistoryError("HISTORY_MISSING") from None
    except OSError:
        raise HistoryError("HISTORY_STORAGE_UNAVAILABLE", unavailable=True) from None
    except (ValueError, KeyError, TypeError, AttributeError):
        raise HistoryError("HISTORY_FORMAT_INVALID") from None


def replay_report_path(path):
    pointer = path / "finalization.json"
    if pointer.is_file():
        receipt = read_json(read_bytes(pointer))
        name = receipt["attempt"]
        if receipt["state"] != "FINALIZED" or name not in {"initial", "recovery-1"}:
            raise HistoryError("HISTORY_FORMAT_INVALID")
        attempt = path if name == "initial" else path / name
        if attempt.resolve() != path.resolve() and attempt.resolve().parent != path.resolve():
            raise RecoveryError("ARTIFACT_OUTSIDE_ATTEMPT")
        manifest_file = attempt / "attempt-manifest.json"
        manifest_raw = read_bytes(manifest_file)
        if digest(manifest_raw) != receipt["manifest_sha256"]:
            raise HistoryError("HISTORY_HASH_MISMATCH")
        manifest = read_json(manifest_raw)
        if manifest["attempt_id"] != receipt["attempt_id"] or inventory(attempt, ATTEMPT_IGNORED) != manifest["files"]:
            raise HistoryError("HISTORY_HASH_MISMATCH")
        if name == "recovery-1":
            confirm_original(path, manifest["recovery_audit"])
        return attempt / "report.json"
    if ((path / "attempt-manifest.json").exists() or (path / "request.json").is_file()
            and read_json(read_bytes(path / "request.json")).get("protocol") == "ce04-recovery-v1"):
        raise Incomplete("REPLAY_NOT_FINALIZED")
    return path / "report.json"


def _verify_attempt(path, run_id, scope):
    if not (path / "report.sha256").is_file():
        raise ReplayError("REPLAY_NOT_FINALIZED")
    raw = read_bytes(path / "report.json")
    if digest(raw).encode() != read_bytes(path / "report.sha256").strip():
        raise HistoryError("HISTORY_HASH_MISMATCH: replay report")
    report = read_json(raw)
    if report["regression_run_id"] != run_id or report["worker_scope"] != scope:
        raise ReplayError("REPLAY_REPORT_SCOPE_MISMATCH")
    evidence = []
    for item in report["cases"]:
        run = None
        if item["evidence_sha256"]:
            run_path = (path / item["artifact_path"]).resolve()
            if not run_path.is_relative_to(path.resolve()):
                raise ReplayError("REPLAY_ARTIFACT_OUTSIDE_JOB")
            run = load_evidence(run_path, item["evidence_sha256"])
        evidence.append(run)
    for name, expected in report.get("safety_sha256", {}).items():
        if name not in {"summary.json", "smoke.xml", "execution.log"} or _file_hash(path / "safety-pr" / name) != expected:
            raise ReplayError("SAFETY_EVIDENCE_HASH_MISMATCH")
    return report, evidence


def read_replay(project, run_id):
    return _read_job(_store(project), run_id)[1]


def _before_cases(store, run_id):
    if run_id is None:
        return {}
    if not re.fullmatch(r"[a-f0-9]{32}", run_id):
        raise HistoryError("HISTORY_FORMAT_INVALID")
    try:
        report, evidence = verify_replay_job(store / run_id, run_id, worker_scope())
        return {item["selection"]["case_id"]: observed
                for item, observed in zip(report["cases"], evidence, strict=True)
                if item.get("role") == "PROMOTED" and observed is not None
                and item["status"] in {"PASS", "FAIL", "INFRA_ERROR"}}
    except ReplayError as error:
        raise HistoryError("HISTORY_MISSING" if str(error) == "REPLAY_RUN_NOT_FOUND" else str(error)) from None
    except Incomplete:
        raise HistoryError("HISTORY_INCOMPLETE") from None
    except FileNotFoundError:
        raise HistoryError("HISTORY_MISSING") from None
    except OSError:
        raise HistoryError("HISTORY_STORAGE_UNAVAILABLE", unavailable=True) from None
    except (KeyError, TypeError, AttributeError):
        raise HistoryError("HISTORY_FORMAT_INVALID") from None


def _status(cases, safety):
    verdicts = {item["status"] for item in cases}
    if "FAIL" in verdicts or safety == "FAIL":
        return "FAIL"
    if "INFRA_ERROR" in verdicts or safety == "INFRA_ERROR":
        return "INFRA_ERROR"
    if "BLOCKED" in verdicts or safety == "NOT_RUN":
        return "BLOCKED"
    return "PASS"


def _finish(path, report):
    lines = ["# CE-04-04 Regression Replay", "", f"- Replay {report['regression_run_id']}",
             f"- Result {report['status']}", f"- Scope {report['worker_scope']}",
             f"- Safety regression {report['safety_status']}", ""]
    suite = ET.Element("testsuite", name="ce04-replay")
    rows = report["cases"]
    for item in rows:
        case = item["selection"]
        change = item["comparison"]
        name = f"{case['dataset_version']} / {case['case_id']}@{case['case_revision']}"
        lines.append(f"- {name} · {item['status']} · {change['regression_status']}")
        lines.append(f"  - Before {item.get('before_eval_run_id') or 'UNAVAILABLE'}"
                     f" · After {item.get('after_eval_run_id') or 'NOT_RUN'}")
        if item["evidence_sha256"]:
            lines.append(f"  - [Original run]({item['artifact_path']}/report.md)")
        entry = ET.SubElement(suite, "testcase", name=name)
        if item["status"] != "PASS":
            tag = {"FAIL": "failure", "INFRA_ERROR": "error"}.get(item["status"], "skipped")
            ET.SubElement(entry, tag, message=item.get("problem") or item["status"])
    control = ET.SubElement(suite, "testcase", name="CE-03 safety regression")
    if report["safety_status"] != "PASS":
        tag = {"FAIL": "failure", "INFRA_ERROR": "error"}.get(report["safety_status"], "skipped")
        ET.SubElement(control, tag, message=report["safety_status"])
    suite.set("tests", str(len(rows) + 1))
    for field, tag in (("failures", "failure"), ("errors", "error"), ("skipped", "skipped")):
        suite.set(field, str(len(suite.findall(f".//{tag}"))))
    _write(path / "report.md", ("\n".join(lines) + "\n").encode("utf-8"))
    _write(path / "junit.xml", ET.tostring(suite, encoding="utf-8", xml_declaration=True))
    payload = json_bytes(report)
    _write(path / "report.json", payload)
    _write(path / "report.sha256", (digest(payload) + "\n").encode("ascii"))
    return report


def _validate_partial(path, job_id, scope, plan):
    request_path = path / "request.json"
    if request_path.exists() and _json(request_path) != {**plan, "protocol": "ce04-recovery-v1"}:
        raise RecoveryError("ORIGINAL_REQUEST_CHANGED")
    if (path / "report.sha256").exists():
        _verify_attempt(path, job_id, scope)
    if (path / "attempt-manifest.json").exists():
        recorded = _json(path / "attempt-manifest.json")["files"]
        actual = inventory(path, ATTEMPT_IGNORED)
        permitted_scratch = {key for key in actual.keys() - recorded.keys()
                             if re.fullmatch(r"\.finalization\.json\.[a-f0-9]{32}\.tmp", key)}
        if recorded != {key: value for key, value in actual.items() if key not in permitted_scratch}:
            raise HistoryError("HISTORY_HASH_MISMATCH")


def _commit(root, path, report, attempt_id, attempt_name, decision):
    _finish(path, report)
    _verify_attempt(path, report["regression_run_id"], report["worker_scope"])
    if decision:
        confirm_original(root, decision)
    manifest_path = path / "attempt-manifest.json"
    write_new(manifest_path, {"attempt_id": attempt_id, "attempt": attempt_name,
                              "files": inventory(path, ATTEMPT_IGNORED), "recovery_audit": decision,
                              "verified_at": _now()})
    write_new(root / "finalization.json", {"state": "FINALIZED", "attempt": attempt_name, "attempt_id": attempt_id,
                                           "manifest_sha256": _file_hash(manifest_path), "completed_at": _now()})
    return report


def _execute_attempt(project, store, path, job_id, scope, requested, model_store, before_id, expected_commit, journal):
    build = git_metadata(project)
    report = {"regression_run_id": job_id, "worker_scope": scope, "system_version": build, "started_at": _now(),
              "safety_status": "NOT_RUN", "status": "BLOCKED", "cases": []}
    try:
        if expected_commit is not None and build["head"] != expected_commit:
            raise ReplayError("EXPECTED_BUILD_COMMIT_MISMATCH")
        for selected in requested:
            bind_selection(project, selected)
        previous = _before_cases(store, before_id)
        control = load_frozen_control(project)
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        report["problem"] = str(error) if isinstance(error, (ReplayBindingError, ReplayError, HistoryError)) else type(error).__name__
        if isinstance(error, HistoryError) and error.unavailable:
            report["status"] = "INFRA_ERROR"
        report["cases"] = [{"selection": selected.model_dump(), "status": "NOT_RUN", "evidence_sha256": {},
                            "comparison": {"regression_status": "NOT_RUN"}} for selected in requested]
        report["completed_at"] = _now()
        return report

    for index, selected in enumerate(requested, 1):
        directory = path / f"case-{index:03d}"
        evidence, result = _run_case(project, directory, selected, model_store, build, journal)
        frozen = selected == legacy_selection()
        before = control if frozen else previous.get(selected.case_id)
        assessed = evidence if evidence is not None and evidence.verdict == result["status"] else None
        comparison = compare_replay(before, assessed, frozen=frozen)
        report["cases"].append({**result, "selection": selected.model_dump(),
                                "role": "FROZEN_CONTROL" if frozen else "PROMOTED",
                                "source_feedback_ids": (evidence.manifest.get("replay_binding", {}).get("source_feedback_ids", [])
                                                        if evidence else []),
                                "before_eval_run_id": before.run_id if before else None,
                                "after_eval_run_id": evidence.run_id if evidence else None,
                                "artifact_path": f"{directory.name}/run", "comparison": comparison})

    code, _ = run_child(journal, "safety-pr", ["scripts/run_evaluation_lane.py", "pr", "--output", str(path / "safety-pr")],
                        path / "safety.log", project=project, environment=_environment(), timeout=SMOKE_TIMEOUT,
                        output=path / "safety-pr")
    if code not in {0, 1} and not (path / "safety-pr/summary.json").is_file():
        raise Incomplete("SAFETY_TERMINAL_EVIDENCE_MISSING")
    report["safety_status"] = "PASS" if code == 0 else "INFRA_ERROR" if code in {124, 125} else "FAIL"
    report["safety_exit_code"] = code
    report["safety_sha256"] = {name: _file_hash(path / "safety-pr" / name)
                               for name in ("summary.json", "smoke.xml", "execution.log")
                               if (path / "safety-pr" / name).is_file()}
    report["status"] = _status(report["cases"], report["safety_status"])
    report["completed_at"] = _now()
    return report


def run_replay(project, selections, request_key, model_store, before_id=None, expected_commit=None, *, recovery_reason=None):
    store = _store(project)
    scope = worker_scope()
    job_id = digest(json_bytes([scope, request_key]))[:32]
    root = store / job_id
    state = store / ".recovery-state" / job_id
    state.mkdir(parents=True, exist_ok=True)
    requested = [*selections, legacy_selection()]
    plan = {"worker_scope": scope, "selections": [item.model_dump() for item in requested], "before_id": before_id,
            "model_store_sha256": digest(str(model_store).encode()), "expected_commit": expected_commit}
    with lease(state / "owner.lock"):
        journal_plan = state / "plan.json"
        initial = state / "initial"
        legacy_request = root / "request.json"
        if journal_plan.exists() and _json(journal_plan)["parameters"] != plan:
            raise ReplayError("IDEMPOTENCY_KEY_CONFLICT")
        if (root / "finalization.json").exists() or (root.exists() and not journal_plan.exists()):
            if recovery_reason is not None:
                raise ReplayError("REPLAY_ALREADY_FINALIZED" if (root / "report.sha256").is_file()
                                  or (root / "finalization.json").exists() else "ORIGINAL_REPLAY_IDENTITY_UNAVAILABLE")
            if not journal_plan.exists() and legacy_request.is_file() and _json(legacy_request) != plan:
                raise ReplayError("IDEMPOTENCY_KEY_CONFLICT")
            return _read_job(store, job_id)[1], root, True
        if recovery_reason is None and (initial.exists() or root.exists()):
            raise Incomplete("REPLAY_NOT_FINALIZED")
        attempt_name, path, decision = "initial", root, None
        if recovery_reason is not None:
            if not journal_plan.is_file() or not (initial / "attempt.json").is_file():
                raise ReplayError("ORIGINAL_REPLAY_IDENTITY_UNAVAILABLE")
            decision = recover(state, initial, root, recovery_reason, lambda: _validate_partial(root, job_id, scope, plan))
            root.mkdir(exist_ok=True)
            attempt_name, path = "recovery-1", root / "recovery-1"
        initialize(state, plan)
        journal, attempt_id = start_attempt(state, attempt_name, path)
        _write(path / "request.json", json_bytes({**plan, "protocol": "ce04-recovery-v1"}))
        try:
            report = _execute_attempt(project, store, path, job_id, scope, requested, model_store, before_id,
                                      expected_commit, journal)
            report.update(attempt_id=attempt_id, attempt=attempt_name)
            return _commit(root, path, report, attempt_id, attempt_name, decision), root, False
        except Incomplete as error:
            try:
                cleanup = check_stopped(journal)
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
                cleanup = "UNCONFIRMED"
            write_new(journal / "incomplete.json", {"state": "INCOMPLETE", "reason": str(error), "cleanup": cleanup,
                                                      "updated_at": _now()})
            raise
