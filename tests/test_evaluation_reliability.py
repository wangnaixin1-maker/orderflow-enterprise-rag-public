"""Fault controls use disposable paths, contained children, and pinned history copies."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
from time import monotonic, sleep
from types import SimpleNamespace

import httpx
import pytest

from app.evals import artifact_history, http_runner, managed_process, regression_replay, run_recovery
from app.evals.agent_reporting import compare
from scripts import run_evaluation_lane as lane
from scripts.run_regression_replay import main as replay_cli


ROOT = Path(__file__).resolve().parents[1]
TIME = datetime.now(lane.LOCAL).replace(second=0, microsecond=0)
REFERENCE = ROOT / "exports/ce03_approval_20261206/run_a"
ARCHIVE = ROOT / "exports/ce04_04_regression_replay_acceptance_20261208/revision1-initial"


@pytest.fixture(autouse=True)
def isolated_docker_queries(monkeypatch):
    # Use real Docker only for the dedicated disposable-resource acceptance test.
    if os.getenv("ORDERFLOW_REMEDIATION_REAL_DOCKER") != "1":
        monkeypatch.setattr(run_recovery, "_owned_resources",
                            lambda *_, **__: {"verified_empty": True, "removed_containers": 0, "removed_networks": 0})


@pytest.mark.parametrize("entry", ["default", "replay", "nightly"])
@pytest.mark.parametrize("failed_transport", ["sync", "sse"])
def test_fault_matrix(entry, failed_transport, tmp_path, monkeypatch):
    def respond(request):
        path = request.url.path
        if path.endswith("/conversations"):
            return httpx.Response(201, json={"id": 1})
        if path.endswith("/answer") and failed_transport == "sync":
            return httpx.Response(503, text="unavailable", headers={"x-m1-trace-id": "a" * 32})
        if path.endswith("/stream") and failed_transport == "sse":
            return httpx.Response(200, headers={"content-type": "text/event-stream", "x-m1-trace-id": "b" * 32},
                                  text='event: error\ndata: {"code": "DEPENDENCY_ERROR"}\n\n')
        if path.endswith(("/answer", "/stream")):
            return httpx.Response(422, json={"detail": "VALIDATION_ERROR"})
        return httpx.Response(200, json={})

    scored = []

    def business_score(_case, _question, _binding, response, *_):
        scored.append(response.transport)
        return {"status": "FAIL", "failed_stages": ["business_contract"]}

    monkeypatch.setattr(http_runner, "score", business_score)
    binding = SimpleNamespace(organization_id=1, version_id=1, index_run_id=1, published_point_ids=(),
                              document_id=1, library_id=1)
    records = []
    metadata = {"execution_mode": "CE04_REGRESSION_REPLAY"} if entry == "replay" else {}
    artifacts = SimpleNamespace(append=records.append, metadata=metadata)
    with httpx.Client(transport=httpx.MockTransport(respond), base_url="http://127.0.0.1:10251") as client:
        http_runner.run_questions(client, SimpleNamespace(case_id="F02-PARTIAL", revision=1),
                                  "synthetic", binding, lambda: binding, {}, artifacts)
    actual = {row["transport"]: row for row in records}
    fault = actual[failed_transport]
    assert fault["status"] == "INFRA_ERROR" and fault["failed_stages"] == ["answer"]
    assert scored == [kind for kind in ("sync", "sse") if kind != failed_transport]
    assert all(row["status"] == "FAIL" for kind, row in actual.items() if kind != failed_transport)
    assert ("published_response" in fault) == (entry == "replay")
    if failed_transport == "sse":
        assert fault["sse_events"] == ["error"]
    if entry == "nightly":
        # Feed the real transport result through the Nightly terminal and retry path.
        controlled_nightly(tmp_path, monkeypatch, first=fault["status"], later="PASS")


def test_history_reasons_and_readability(tmp_path, monkeypatch, capsys):
    run_id = json.loads((ARCHIVE / "report.json").read_bytes())["regression_run_id"]
    store = tmp_path / "orderflow-golden-1"
    store.mkdir()
    history = store / run_id
    shutil.copytree(ARCHIVE, history)
    monkeypatch.setenv("ORDERFLOW_CE04_REPLAY_SCOPE", "orderflow-golden-1")
    monkeypatch.setenv("ORDERFLOW_CE04_REPLAY_ROOT", str(tmp_path))
    assert regression_replay._before_cases(store, run_id)
    report = history / "report.json"
    report.write_bytes(b"{")
    with pytest.raises(artifact_history.HistoryError, match="HISTORY_HASH_MISMATCH"):
        regression_replay._before_cases(store, run_id)
    (history / "report.sha256").write_text(sha256(b"{").hexdigest(), encoding="ascii")
    with pytest.raises(artifact_history.HistoryError, match="HISTORY_FORMAT_INVALID"):
        regression_replay._before_cases(store, run_id)
    assert replay_cli(["report", "--run-id", run_id]) == 1
    assert json.loads(capsys.readouterr().out) == {"status": "BLOCKED", "reason": "HISTORY_FORMAT_INVALID"}
    with pytest.raises(artifact_history.HistoryError, match="HISTORY_MISSING"):
        regression_replay._before_cases(store, "0" * 32)
    original = Path.read_bytes

    def forbidden(path):
        if path == report:
            raise PermissionError("controlled storage failure")
        return original(path)

    monkeypatch.setattr(Path, "read_bytes", forbidden)
    with pytest.raises(artifact_history.HistoryError, match="HISTORY_STORAGE_UNAVAILABLE") as err:
        regression_replay._before_cases(store, run_id)
    assert err.value.unavailable
    assert replay_cli(["report", "--run-id", run_id]) == 1
    assert json.loads(capsys.readouterr().out) == {"status": "INFRA_ERROR", "reason": "HISTORY_STORAGE_UNAVAILABLE"}
    result = compare("test", {}, [], {}, tmp_path / "missing")
    assert result["reason"] == "HISTORY_MISSING"


def _night_args(path):
    return lane.parse_args(["nightly", "--root", str(path / "nightly"), "--model-store", str(path / "models"),
                            "--daily-at", TIME.strftime("%H:%M"), "--window-minutes", "60"])


def _runner_args(command):
    return (Path(command[command.index("--output") + 1]), command[command.index("--managed-run-id") + 1])


def _terminal(output, run_id, state):
    output.mkdir()
    for path in REFERENCE.iterdir():
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8")
        reference_id = json.loads((REFERENCE / "manifest.json").read_bytes())["eval_run_id"]
        (output / path.name).write_text(text.replace(reference_id, run_id), encoding="utf-8")
    if state != "PASS":
        data = json.loads((output / "summary.json").read_bytes())
        data.update(status=state, end_to_end_pass=False)
        (output / "summary.json").write_text(json.dumps(data), encoding="utf-8")


def _night_path(args):
    return args.root / lane.slot_id(datetime.now(lane.LOCAL), args.daily_at, args.window_minutes)


def controlled_nightly(tmp_path, monkeypatch, first, later):
    args = _night_args(tmp_path)
    states = iter([first, later])

    def simulate(_record, _stage, command, log, **kwargs):
        status = next(states)
        _terminal(*_runner_args(command), status)
        log.write_text(f"controlled terminal {status}", encoding="utf-8")
        return (0 if status == "PASS" else 1), 0.25

    monkeypatch.setattr(lane, "run_child", simulate)
    code, result = lane.nightly(args)
    assert code == 1 and result["status"] == first
    primary = _night_path(args)
    hashes = run_recovery.inventory(primary)
    assert lane.nightly(args)[1]["status"] == "ALREADY_RECORDED"
    args.retry_infra = True
    if first == "FAIL":
        with pytest.raises(lane.GateError, match="only a recorded infrastructure failure"):
            lane.nightly(args)
        return
    assert lane.nightly(args)[1]["status"] == later
    assert run_recovery.inventory(primary, {"retry-1"}) == hashes
    assert lane.nightly(args)[1]["status"] == "ALREADY_RECORDED"


def test_nightly_business_failure_does_not_grant_retry(tmp_path, monkeypatch):
    controlled_nightly(tmp_path, monkeypatch, first="FAIL", later="PASS")


def _wait_marker(path, child=None):
    deadline = monotonic() + 30
    while not path.exists() or not path.stat().st_size:
        assert monotonic() < deadline and (child is None or child.poll() is None), path
        sleep(0.05)


@pytest.mark.parametrize("mode", ["timeout", "kill"])
def test_nightly_child_timeout_kill_and_recovery(tmp_path, monkeypatch, mode):
    args = _night_args(tmp_path)
    marker = tmp_path / "worker.pid"
    worker = ("import os,sys,time,subprocess; from pathlib import Path; "
              "p=subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)']); "
              f"Path({str(marker)!r}).write_text(str(os.getpid())+' '+str(p.pid)); time.sleep(60)")

    def interrupted(record, stage, command, log, **kwargs):
        kwargs["timeout"] = 2 if mode == "timeout" else 30
        return run_recovery.run_child(record, stage, ["-c", worker], log, **kwargs)

    monkeypatch.setattr(lane, "run_child", interrupted)
    with ThreadPoolExecutor() as pool:
        pending = pool.submit(lane.nightly, args)
        _wait_marker(marker)
        pid, descendant = map(int, marker.read_text().split())
        if mode == "kill":
            os.kill(pid, signal.SIGTERM)
        result = pending.result(timeout=25)[1]
    primary = _night_path(args)
    state = args.root / ".recovery-state" / primary.name
    event = run_recovery.read(state / "initial/runner/exit.json")
    assert result["status"] == "INCOMPLETE"
    assert event["timed_out"] is (mode == "timeout") and event["tree_stopped"]
    if os.name == "nt":
        assert managed_process.stopped(pid) and managed_process.stopped(descendant)
    assert lane.nightly(args)[1]["status"] == "INCOMPLETE"
    first = run_recovery.inventory(primary)

    def completed(_record, _stage, command, log, **kwargs):
        _terminal(*_runner_args(command), "PASS")
        log.write_text("controlled recovery", encoding="utf-8")
        return 0, 0.10

    monkeypatch.setattr(lane, "run_child", completed)
    args.recover_incomplete = True
    args.recovery_reason = "synthetic fault exercise"
    result = lane.nightly(args)[1]
    assert result["status"] == "PASS" and result["source_attempt_id"] != result["attempt_id"]
    assert run_recovery.inventory(primary, {"recovery-1"}) == first
    assert lane._read_nightly(primary / "recovery-1")["status"] == "PASS"
    assert lane.nightly(args)[1]["status"] == "RECOVERY_LIMIT_REACHED"


def _launch_python(code, env=None):
    return subprocess.Popen([sys.executable, "-X", "utf8", "-B", "-c", code], cwd=ROOT,
                            env=env or os.environ, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def test_nightly_supervisor_kill_releases_lock_and_worker(tmp_path, monkeypatch):
    args = _night_args(tmp_path)
    marker = tmp_path / "supervised.pid"
    worker = f"import time,os; from pathlib import Path; Path({str(marker)!r}).write_text(str(os.getpid())); time.sleep(45)"
    script = f"""
from scripts import run_evaluation_lane as lane
from app.evals.run_recovery import run_child
def controlled(record, stage, command, log, **kw):
    return run_child(record, stage, ['-c', {worker!r}], log, **kw)
lane.run_child = controlled
lane.main(['nightly','--root',{str(args.root)!r},'--model-store',{str(args.model_store)!r},'--daily-at',{args.daily_at!r}])
"""
    with _launch_python(script) as supervisor:
        _wait_marker(marker, supervisor)
        args.recover_incomplete = True
        args.recovery_reason = "test supervisor interruption"
        with pytest.raises(run_recovery.RecoveryError, match="ACTIVE_RUN_OWNER"):
            lane.nightly(args)
        supervisor.kill()
        supervisor.wait(timeout=8)
    pid = int(marker.read_text())
    if os.name != "nt":
        os.killpg(pid, signal.SIGKILL)
    deadline = monotonic() + 12
    while not managed_process.stopped(pid) and monotonic() < deadline:
        sleep(0.05)
    assert managed_process.stopped(pid)
    monkeypatch.setattr(lane, "run_child", lambda *_, **__: (_ for _ in ()).throw(run_recovery.Incomplete("INJECTED_AGAIN")))
    assert lane.nightly(args)[1]["status"] == "INCOMPLETE"
    assert lane.nightly(args)[1]["status"] == "RECOVERY_LIMIT_REACHED"


@pytest.mark.parametrize("cut", ["mkdir", "partial", "hashing", "before_manifest", "after_manifest", "partial_final_pointer"])
def test_replay_crash_cutpoints_preserve_first_and_commit_once(tmp_path, monkeypatch, cut):
    scope = "orderflow-golden-1"
    monkeypatch.setenv("ORDERFLOW_CE04_REPLAY_SCOPE", scope)
    monkeypatch.setenv("ORDERFLOW_CE04_REPLAY_ROOT", str(tmp_path))
    crash = f"""
import os
from pathlib import Path
from app.evals import regression_replay as r
from app.evals.replay_binding import legacy_selection
cut = {cut!r}
begin, execute, publish, hash_all = r.start_attempt, r._execute_attempt, r.write_new, r.inventory
def start(*args):
    value = begin(*args)
    if cut == 'mkdir': os._exit(61)
    return value
def stages(*args):
    if cut == 'partial':
        (args[2] / 'partial.log').write_bytes(b'first attempt data')
        os._exit(61)
    return execute(*args)
def save(path, data):
    if cut == 'partial_final_pointer' and path.name == 'finalization.json':
        (path.parent / ('.finalization.json.' + 'f'*32 + '.tmp')).write_bytes(b'partial commit receipt')
        os._exit(61)
    if (cut == 'before_manifest' and path.name == 'attempt-manifest.json') or (cut == 'after_manifest' and path.name == 'finalization.json'):
        os._exit(61)
    return publish(path, data)
def pins(path, ignored=()):
    if cut == 'hashing' and (path / 'report.json').exists():
        (path / 'partial-sha.log').write_text(r._file_hash(path / 'report.json'))
        os._exit(61)
    return hash_all(path, ignored)
r.start_attempt, r._execute_attempt, r.write_new, r.inventory = start, stages, save, pins
r.run_replay(Path.cwd(), [], 'cutpoint', Path({str(tmp_path / 'models')!r}), expected_commit='b'*40)
"""
    with _launch_python(crash) as child:
        assert child.wait(timeout=30) == 61
    root = tmp_path / scope
    original, = [path for path in root.iterdir() if not path.name.startswith(".")]
    before = run_recovery.inventory(original)
    args = (ROOT, [], "cutpoint", tmp_path / "models", None, "b" * 40)
    with pytest.raises(run_recovery.Incomplete, match="REPLAY_NOT_FINALIZED"):
        regression_replay.run_replay(*args)
    first, path, reused = regression_replay.run_replay(*args, recovery_reason="injected crash")
    assert path == original and first["attempt"] == "recovery-1" and not reused
    assert regression_replay.replay_report_path(original).parent.name == "recovery-1"
    assert regression_replay.read_replay(ROOT, original.name) == first
    assert regression_replay.run_replay(*args)[2]
    assert run_recovery.inventory(original, {"recovery-1", "finalization.json"}) == before
    with pytest.raises(regression_replay.ReplayError, match="REPLAY_ALREADY_FINALIZED"):
        regression_replay.run_replay(*args, recovery_reason="second request")


def test_replay_active_lock_and_damaged_original_refuse_recovery(tmp_path, monkeypatch):
    scope = "orderflow-golden-1"
    marker = tmp_path / "first-ready"
    monkeypatch.setenv("ORDERFLOW_CE04_REPLAY_SCOPE", scope)
    monkeypatch.setenv("ORDERFLOW_CE04_REPLAY_ROOT", str(tmp_path))
    command = f"""
from pathlib import Path
import time
from app.evals import regression_replay as r
def pending(*args):
    journal = args[-1]
    stage = journal / 'case-001'
    stage.mkdir()
    data = args[2] / 'original.log'
    data.write_text('preserve me')
    r.write_new(stage / 'intent.json', {{'group':'a'*32, 'resource_run_id':None}})
    r.write_new(stage / 'launch.json', {{'platform':__import__('os').name,'pid':__import__('os').getpid()}})
    r.write_new(stage / 'exit.json', {{'files':{{'original.log':r._file_hash(data)}}}})
    Path({str(marker)!r}).write_text(str(data))
    time.sleep(60)
r._execute_attempt = pending
r.run_replay(Path.cwd(), [], 'held', Path({str(tmp_path / 'models')!r}))
"""
    args = (ROOT, [], "held", tmp_path / "models")
    with _launch_python(command) as child:
        _wait_marker(marker, child)
        with pytest.raises(run_recovery.RecoveryError, match="ACTIVE_RUN_OWNER"):
            regression_replay.run_replay(*args, recovery_reason="must refuse")
        child.kill()
        child.wait(timeout=8)
    Path(marker.read_text()).write_text("changed test fixture")
    with pytest.raises(run_recovery.RecoveryError, match="ORIGINAL_STAGE_HASH_MISMATCH"):
        regression_replay.run_replay(*args, recovery_reason="must still refuse")


@pytest.mark.skipif(os.getenv("ORDERFLOW_REMEDIATION_REAL_DOCKER") != "1", reason="disposable Docker fault acceptance")
def test_real_tagged_resources_are_reaped_after_deadline(tmp_path):
    root = tmp_path / "attempt"
    state = tmp_path / "state"
    state.mkdir()
    record, identity = run_recovery.start_attempt(state, "initial", root)
    code = ("from app.evals.environment_preflight import isolated_services; from time import sleep\n"
            f"with isolated_services({identity!r}):\n    print('owned resources started', flush=True)\n    sleep(90)")
    with pytest.raises(run_recovery.Incomplete, match="WORKER_TIMEOUT"):
        run_recovery.run_child(record, "runner", ["-c", code], root / "execution.log", project=ROOT,
                               environment=lane.safe_environment(), timeout=22, run_id=identity)
    exit_data = run_recovery.read(record / "runner/exit.json")
    assert exit_data["timed_out"] and exit_data["tree_stopped"]
    assert exit_data["resources"] == {"removed_containers": 3, "removed_networks": 2, "verified_empty": True}
