"""Invoke the CE-03 PR, nightly and release lanes without deploying anything."""
import argparse
from contextlib import contextmanager
from datetime import datetime, time, timedelta, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from time import perf_counter
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.evals.artifact_collector import git_metadata
from app.evals.public_evaluations import SCHEMA, read_catalog
from app.evals.run_recovery import (Incomplete, RecoveryError, RUN_TIMEOUT, check_stopped, confirm_original,
                                   initialize, inventory, lease, now, read, recover, run_child, start_attempt,
                                   write_new as write_atomic)
from app.evals.release_gate import (BaselineSeal, GateError, Policy, PromotionApproval, bounded, decide, load_run,
                                    EVIDENCE_FILES, seal, validated)


LOCAL = timezone(timedelta(hours=8), "Asia/Shanghai")
DRAFT = ROOT / "docs/enterprise-rag/evaluation/ce03_policy_draft.json"
SMOKE = (
    "tests/test_evaluation_release_gate.py",
    "tests/test_agent_evaluation.py",
    "tests/test_agent_evaluation_scoring.py",
    "tests/test_m5_claim_answer.py::test_partial_answer_discards_unproved_date_and_wrong_number",
    "tests/test_m6_observability.py::test_parallel_traces_are_local_and_use_generated_ids",
)


def write_new(path, data):
    with path.open("x", encoding="utf-8", newline="\n") as stream:
        json.dump(data, stream, ensure_ascii=False, indent=2, allow_nan=False)
        stream.write("\n")


def safe_environment():
    allowed = {key: value for key, value in os.environ.items()
               if not key.upper().startswith(("ORDERFLOW_", "LANGFUSE_", "OTEL_")) and not key.lower().endswith("_proxy")}
    allowed.update(ORDERFLOW_DB_HOST="127.0.0.1", ORDERFLOW_DB_PORT="1", ORDERFLOW_DB_NAME="ce03_unit_disabled",
                   ORDERFLOW_DB_PASSWORD="unit-test-placeholder", ORDERFLOW_QDRANT_URL="http://127.0.0.1:1",
                   ORDERFLOW_MODEL_HOST="http://127.0.0.1:1", ORDERFLOW_EMBEDDING_BASE_URL="http://127.0.0.1:1",
                   ORDERFLOW_MCP_RESOURCE_URL="http://127.0.0.1:1/mcp", PYTEST_DISABLE_PLUGIN_AUTOLOAD="1")
    return allowed


def run_job(command, directory, *, timeout=None):
    started = perf_counter()
    with (directory / "execution.log").open("xb") as stream:
        try:
            result = subprocess.run([sys.executable, "-X", "utf8", "-B", *command], cwd=ROOT, env=safe_environment(),
                                    stdout=stream, stderr=subprocess.STDOUT, timeout=timeout)
            return result.returncode, round(perf_counter() - started, 3)
        except subprocess.TimeoutExpired:
            return 124, round(perf_counter() - started, 3)
        except OSError:
            return 125, round(perf_counter() - started, 3)


def pr(args):
    build = git_metadata(ROOT)
    args.output.mkdir(parents=True, exist_ok=False)
    code, elapsed = run_job(["-m", "pytest", "-q", "-p", "no:cacheprovider",
                             "-k", "not stock_timeout_is_a_tool_stage_failure_without_publication and not workbench_checks_admin_and_catalog_pin",
                             "--junitxml", str(args.output.resolve() / "smoke.xml"), *SMOKE],
                            args.output, timeout=180)
    result = {"version": "ce03-pr-v1", "status": "PASS" if code == 0 else "BLOCKED", "exit_code": code,
              "build": build, "seconds": elapsed, "test_inputs": list(SMOKE)}
    write_new(args.output / "summary.json", result)
    return code, result


def slot_id(now, daily_at, window_minutes):
    if not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", daily_at):
        raise GateError("nightly time must be HH:MM")
    if not 1 <= window_minutes <= 120:
        raise GateError("invalid nightly window length")
    local = now.astimezone(LOCAL)
    scheduled = datetime.combine(local.date(), time.fromisoformat(daily_at), LOCAL)
    if local < scheduled:
        scheduled -= timedelta(days=1)
    if not scheduled <= local < scheduled + timedelta(minutes=window_minutes):
        raise GateError("outside the configured nightly window")
    return scheduled.strftime("ce03-%Y%m%d-%H%M")


@contextmanager
def nightly_lock(root):
    with lease(root / ".lane.lock"):
        yield


def get_policy(path, pin=None):
    raw = bounded(path, 64 * 1024)
    return Policy.model_validate_json(raw), validated(raw, pin)


def nightly_directory(directory, retry_infra):
    if retry_infra:
        initial = json.loads(bounded(directory / "nightly.json"))
        if initial["status"] != "INFRA_ERROR":
            raise GateError("only a recorded infrastructure failure can be retried")
        directory = directory / "retry-1"
    if directory.exists():
        return None
    directory.mkdir()
    return directory


def _nightly_partial(primary, journal):
    intent = journal / "runner" / "intent.json"
    for name in ("manifest.json", "summary.json"):
        path = primary / "run" / name
        if path.exists() and (not intent.is_file() or read(path)["eval_run_id"] != read(intent)["resource_run_id"]):
            raise RecoveryError("ORIGINAL_RUN_ID_MISMATCH")


def _read_nightly(path):
    receipt = read(path / "nightly.json")
    if "artifact_sha256" in receipt and receipt["artifact_sha256"] != inventory(path, {"nightly.json", "recovery-1", "retry-1"}):
        raise RecoveryError("NIGHTLY_ARTIFACT_HASH_MISMATCH")
    return receipt


def _nightly_attempt(args, policy, policy_hash, slot, primary, state, name, decision):
    directory = primary if name == "initial" else primary / name
    record, attempt_id = start_attempt(state, name, directory)
    run_id = uuid4().hex
    start = datetime.now(LOCAL)
    command = [str(ROOT / "scripts/run_agent_evaluation.py"), "--ce02", "--model-store", str(args.model_store.resolve()),
               "--output", str(directory / "run"), "--managed-run-id", run_id]
    if args.compare_to:
        command.extend(("--compare-to", str(args.compare_to.resolve())))
    result = {"version": "ce03-nightly-v1", "slot": slot, "started_at": start.isoformat(timespec="seconds"),
              "status": "BLOCKED", "policy_sha256": policy_hash, "retry": int(name == "retry-1"),
              "attempt_id": attempt_id, "attempt": name, "eval_run_id": run_id}
    if decision:
        result.update(recovery=1, source_attempt_id=decision["source_attempt_id"])
    try:
        code, elapsed = run_child(record, "runner", command, directory / "execution.log", project=ROOT,
                                  environment=safe_environment(), timeout=RUN_TIMEOUT, run_id=run_id, output=directory / "run")
        result.update(runner_exit=code, seconds=elapsed)
        summary_file = directory / "run/summary.json"
        if any(not (directory / "run" / name).is_file() for name in (*EVIDENCE_FILES, "report.md")):
            raise Incomplete("RUNNER_TERMINAL_EVIDENCE_MISSING")
        summary = read(summary_file)
        if summary["eval_run_id"] != run_id or code != (0 if summary["status"] == "PASS" else 1):
            raise GateError("runner evidence does not match exit or attempt identity")
        if code == 0:
            run = load_run(directory / "run", policy)
            result.update(status="PASS", cases=len(run.cases), complete_traces=run.metrics["complete_traces"])
        elif summary["status"] in {"FAIL", "UNSCORABLE", "INFRA_ERROR"}:
            result["status"] = summary["status"]
        else:
            raise GateError("unknown runner verdict")
        if decision:
            confirm_original(primary, decision)
    except Incomplete as error:
        exit_path = record / "runner/exit.json"
        details = read(exit_path) if exit_path.is_file() else {}
        result.update(status="INCOMPLETE", reason=str(error), runner_exit=details.get("exit_code"),
                      seconds=details.get("seconds"))
        try:
            result["recovery_resources"] = check_stopped(record)
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
            result["recovery_resources"] = "UNCONFIRMED"
        result["updated_at"] = now()
        write_atomic(record / "incomplete.json", result)
        return 1, result
    except (OSError, TypeError, ValueError, KeyError) as error:
        result.update(status="BLOCKED", reason=str(error) if isinstance(error, (GateError, RecoveryError)) else "INVALID_RUN_EVIDENCE")
    result["updated_at"] = now()
    result["artifact_sha256"] = inventory(directory)
    write_atomic(directory / "nightly.json", result)
    return (0 if result["status"] == "PASS" else 1), result


def nightly(args):
    policy, policy_hash = get_policy(args.policy)
    slot = slot_id(datetime.now(LOCAL), args.daily_at, args.window_minutes)
    args.root.mkdir(parents=True, exist_ok=True)
    with nightly_lock(args.root):
        primary = args.root.resolve() / slot
        state = args.root.resolve() / ".recovery-state" / slot
        journal = state / "initial"
        terminal = primary / "nightly.json"
        additional = next((name for name in ("recovery-1", "retry-1") if (primary / name).exists()
                           or (state / name).exists() or (state / "recovery.json").exists()), None)
        if args.status_only:
            selected = additional or "initial"
            active = primary if selected == "initial" else primary / selected
            found = active / "nightly.json"
            if found.is_file():
                return 0, _read_nightly(active)
            interrupted = state / selected / "incomplete.json"
            if interrupted.is_file():
                return 1, read(interrupted)
            return 1, {"status": "INCOMPLETE" if primary.exists() or journal.exists() else "NOT_RUN", "slot": slot}
        if not (args.retry_infra or args.recover_incomplete) and (primary.exists() or journal.exists()):
            return 2, {"status": "ALREADY_RECORDED" if terminal.is_file() or additional and
                       (primary / additional / "nightly.json").is_file() else "INCOMPLETE", "slot": slot}
        if additional:
            return 2, {"status": "RECOVERY_LIMIT_REACHED" if args.recover_incomplete else "ALREADY_RECORDED", "slot": slot}
        plan = {"slot": slot, "policy_sha256": policy_hash, "window_minutes": args.window_minutes,
                "model_store_sha256": sha256(str(args.model_store.resolve()).encode()).hexdigest(),
                "comparison_source": str(args.compare_to.resolve()) if args.compare_to else None,
                "runner_timeout_seconds": RUN_TIMEOUT}
        name, decision = "initial", None
        if args.recover_incomplete:
            if terminal.exists():
                raise RecoveryError("WINDOW_ALREADY_FINALIZED")
            if not (state / "plan.json").is_file() or not (journal / "attempt.json").is_file():
                raise RecoveryError("ORIGINAL_NIGHTLY_IDENTITY_UNAVAILABLE")
            initialize(state, plan)
            decision = recover(state, journal, primary, args.recovery_reason, lambda: _nightly_partial(primary, journal))
            primary.mkdir(exist_ok=True)
            name = "recovery-1"
        elif args.retry_infra:
            if not terminal.is_file() or _read_nightly(primary)["status"] != "INFRA_ERROR":
                raise GateError("only a recorded infrastructure failure can be retried")
            if journal.exists():
                check_stopped(journal)
            name = "retry-1"
        initialize(state, plan)
        return _nightly_attempt(args, policy, policy_hash, slot, primary, state, name, decision)


def freeze_baseline(args):
    policy, policy_hash = get_policy(args.policy, args.policy_sha256)
    run = load_run(args.run, policy)
    approval = approval_hash = None
    if args.approval:
        if policy.state != "APPROVED" or not args.policy_sha256 or not args.approval_sha256:
            raise GateError("promotion requires separately pinned policy and approval")
        raw = bounded(args.approval)
        approval_hash = validated(raw, args.approval_sha256)
        approval = PromotionApproval.model_validate_json(raw)
    frozen = seal(run, policy_hash, approval, approval_hash)
    write_new(args.output, frozen.model_dump())
    return 0, {"status": frozen.state, "baseline": run.id, "sha256": sha256(args.output.read_bytes()).hexdigest()}


def release(args):
    try:
        policy, policy_hash = get_policy(args.policy, args.policy_sha256)
        raw = bounded(args.baseline_seal)
        sealed = BaselineSeal.model_validate_json(raw)
        if not args.rehearsal:
            if not all((args.policy_sha256, args.seal_sha256, args.smoke, args.smoke_sha256, args.candidate_commit)):
                raise GateError("official gate requires trusted policy, baseline, smoke evidence and candidate commit")
            if policy.state != "APPROVED" or sealed.state != "APPROVED":
                raise GateError("approved policy and baseline are required")
            smoke_bytes = bounded(args.smoke)
            validated(smoke_bytes, args.smoke_sha256)
            smoke = json.loads(smoke_bytes)
            if (smoke["version"] != "ce03-pr-v1" or smoke["status"] != "PASS" or smoke["exit_code"] != 0
                    or smoke["build"]["head"] != args.candidate_commit or smoke["build"]["dirty"] is not False):
                raise GateError("candidate PR evidence is missing, dirty, or from another build")
        validated(raw, args.seal_sha256)
        baseline = load_run(args.baseline_run, policy)
        candidates = [load_run(source, policy) for source in args.candidate]
        if not args.rehearsal and any(run.manifest["git"]["head"] != args.candidate_commit for run in candidates):
            raise GateError("candidate commit differs from CI input")
        result = decide(policy, policy_hash, baseline, sealed, candidates, rehearsal=args.rehearsal)
        result["policy_sha256"] = policy_hash
        result["baseline_seal_sha256"] = sha256(raw).hexdigest()
        result["candidate_artifacts"] = {run.id: run.digests for run in candidates}
    except (OSError, KeyError, TypeError, ValueError) as err:
        result = {"status": "BLOCKED", "reason": str(err) if isinstance(err, GateError) else "INVALID_GATE_INPUT"}
    result["mode"] = "REHEARSAL" if args.rehearsal else "OFFICIAL"
    write_new(args.output, result)
    return (0 if result["status"] in {"PASS", "REHEARSAL_PASS"} else 1), result


def catalog(args):
    policy, policy_hash = get_policy(args.policy)
    entries = []
    for source in args.nightly:
        summary = _read_nightly(source)
        run = load_run(source / "run", policy)
        if (summary["version"] != "ce03-nightly-v1" or summary["status"] != "PASS" or summary["eval_run_id"] != run.id
                or summary["policy_sha256"] != policy_hash):
            raise GateError("nightly metadata does not match the validated run")

        final = run.metrics["ranking_metrics"]["final"]
        metrics = {"cases": len(run.cases), "quality_pass": len(run.cases), "complete_traces": run.metrics["complete_traces"],
                   "scope_violations": run.metrics["security"]["raw_points_outside_scope"],
                   "real_model_calls": run.metrics["usage"]["generation"]["calls"]["sum"],
                   "http_p95_ms": run.metrics["latency_ms"]["client_duration_ms"]["p95"],
                   **{name: final[name] for name in ("ndcg@10", "recall@10", "mrr@10")}}
        entries.append({"id": summary["slot"], "metrics": metrics})
    write_new(args.output, {"schema": SCHEMA, "entries": entries})
    pin = sha256(args.output.read_bytes()).hexdigest()
    if len(read_catalog(args.output, pin)) != len(entries):
        raise GateError("public catalog did not pass schema verification")
    return 0, {"status": "READY_FOR_REVIEW", "entries": len(entries), "sha256": pin}


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(required=True)
    smoke = sub.add_parser("pr")
    smoke.add_argument("--output", type=Path, required=True)
    smoke.set_defaults(handler=pr)
    night = sub.add_parser("nightly")
    night.add_argument("--root", type=Path, required=True)
    night.add_argument("--model-store", type=Path, required=True)
    night.add_argument("--daily-at", required=True)
    night.add_argument("--window-minutes", type=int, default=60)
    night.add_argument("--compare-to", type=Path)
    operation = night.add_mutually_exclusive_group()
    operation.add_argument("--retry-infra", action="store_true", help="keep the initial failure and retry infra once")
    operation.add_argument("--recover-incomplete", action="store_true", help="recover a stopped incomplete attempt once")
    operation.add_argument("--status-only", action="store_true", help="inspect the current window without running")
    night.add_argument("--recovery-reason")
    night.add_argument("--policy", type=Path, default=DRAFT)
    night.set_defaults(handler=nightly)
    freeze = sub.add_parser("freeze")
    freeze.add_argument("--run", type=Path, required=True)
    freeze.add_argument("--output", type=Path, required=True)
    freeze.add_argument("--policy", type=Path, default=DRAFT)
    freeze.add_argument("--policy-sha256")
    freeze.add_argument("--approval", type=Path)
    freeze.add_argument("--approval-sha256")
    freeze.set_defaults(handler=freeze_baseline)
    prod = sub.add_parser("release")
    prod.add_argument("--candidate", type=Path, nargs="+", required=True)
    prod.add_argument("--candidate-commit")
    prod.add_argument("--baseline-run", type=Path, required=True)
    prod.add_argument("--baseline-seal", type=Path, required=True)
    prod.add_argument("--seal-sha256")
    prod.add_argument("--policy", type=Path, default=DRAFT)
    prod.add_argument("--policy-sha256")
    prod.add_argument("--smoke", type=Path)
    prod.add_argument("--smoke-sha256")
    prod.add_argument("--output", type=Path, required=True)
    prod.add_argument("--rehearsal", action="store_true")
    prod.set_defaults(handler=release)
    public = sub.add_parser("catalog")
    public.add_argument("--nightly", type=Path, nargs="+", required=True)
    public.add_argument("--output", type=Path, required=True)
    public.add_argument("--policy", type=Path, default=DRAFT)
    public.set_defaults(handler=catalog)
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    try:
        code, result = args.handler(args)
    except (OSError, TypeError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError) as err:
        code = 1
        result = {"status": "INCOMPLETE" if isinstance(err, Incomplete) else "BLOCKED",
                  "reason": str(err) if isinstance(err, (GateError, RecoveryError)) else type(err).__name__}
    print(json.dumps(result, ensure_ascii=False, allow_nan=False))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
