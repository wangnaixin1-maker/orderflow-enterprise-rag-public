"""Persistent attempt receipts, exclusive ownership and bounded recovery."""

from contextlib import contextmanager
from datetime import datetime, timezone
from hashlib import file_digest
import json
import os
from pathlib import Path
import re
import subprocess
from time import monotonic
from uuid import uuid4

from app.evals import managed_process
from app.evals.environment_preflight import DOCKER_HOST, LABEL, PreflightError, docker


RUN_TIMEOUT = 300
SMOKE_TIMEOUT = 210
HEX_ID = re.compile(r"[0-9a-f]{32}")
ATTEMPT_IGNORED = frozenset({"recovery-1", "retry-1", "finalization.json", "attempt-manifest.json"})


class RecoveryError(ValueError):
    pass


class Incomplete(RecoveryError):
    pass


def now():
    return datetime.now(timezone.utc).isoformat()


@contextmanager
def lease(path):
    with path.open("a+b") as stream:
        stream.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise RecoveryError("ACTIVE_RUN_OWNER") from None
        yield


def read(path):
    return json.loads(path.read_bytes())


def write_new(path, value):
    if path.exists():
        raise FileExistsError(path)
    scratch = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    with scratch.open("xb") as handle:
        handle.write((json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode("utf-8"))
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(scratch, path)


def file_hash(path):
    with path.open("rb") as handle:
        return file_digest(handle, "sha256").hexdigest()


def inventory(root, ignored=()):
    hashes = {}
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root)
        if relative.parts[0] in ignored:
            continue
        if path.is_symlink() or not path.resolve().is_relative_to(root.resolve()):
            raise RecoveryError("ARTIFACT_OUTSIDE_ATTEMPT")
        if path.is_file():
            hashes[relative.as_posix()] = file_hash(path)
    return hashes


def initialize(state, plan):
    state.mkdir(parents=True, exist_ok=True)
    original = state / "plan.json"
    if original.exists():
        if read(original)["parameters"] != plan:
            raise RecoveryError("RECOVERY_PARAMETERS_MISMATCH")
    else:
        write_new(original, {"state": "CREATED", "created_at": now(), "parameters": plan})


def start_attempt(state, name, root):
    record = state / name
    record.mkdir()
    identity = {"attempt_id": uuid4().hex, "name": name, "state": "CREATED", "created_at": now(),
                "owner_pid": os.getpid(), "artifacts": str(root)}
    write_new(record / "attempt.json", identity)
    root.mkdir()
    write_new(record / "running.json", {"state": "RUNNING", "updated_at": now()})
    return record, identity["attempt_id"]


def _owned_resources(run_id, *, remove=False):
    if not HEX_ID.fullmatch(run_id):
        raise RecoveryError("INVALID_RECOVERY_RESOURCE_ID")
    def command(*args):
        return docker(*args, timeout=8)

    if command("context", "inspect", "desktop-linux", "--format", "{{.Endpoints.docker.Host}}") != DOCKER_HOST:
        raise RecoveryError("UNAPPROVED_DOCKER_CONTEXT")
    tag = f"{LABEL}={run_id}"
    prefix = f"orderflow-ce01-{run_id}"
    allowed_containers = {f"{prefix}-{ending}" for ending in ("mysql", "qdrant", "relay")}
    allowed_networks = {prefix, f"{prefix}-relay-edge"}

    def listed(*args):
        return dict(line.split(" ", 1) for line in command(*args, "--filter", f"label={tag}",
                                                           "--format", "{{.ID}} {{.Name}}").splitlines())

    containers = dict(line.split(" ", 1) for line in command("ps", "-a", "--no-trunc", "--filter", f"label={tag}",
                                                            "--format", "{{.ID}} {{.Names}}").splitlines())
    networks = listed("network", "ls", "--no-trunc")
    if set(containers.values()) - allowed_containers or set(networks.values()) - allowed_networks:
        raise RecoveryError("ISOLATION_OWNERSHIP_UNCONFIRMED")
    if remove:
        for identity in networks:
            data = json.loads(command("network", "inspect", identity, "--format", "{{json .}}"))
            if (data.get("Labels", {}).get(LABEL) != run_id
                    or set(data.get("Containers") or {}) - containers.keys()):
                raise RecoveryError("ISOLATION_OWNERSHIP_UNCONFIRMED")
        for identity in containers:
            if command("container", "inspect", identity, "--format", f'{{{{index .Config.Labels "{LABEL}"}}}}') != run_id:
                raise RecoveryError("ISOLATION_OWNERSHIP_UNCONFIRMED")
        for identity in containers:
            command("container", "rm", "-f", identity)
        for identity in networks:
            command("network", "rm", identity)
        if containers or networks:
            _owned_resources(run_id)
    elif containers or networks:
        raise RecoveryError("ISOLATION_RESOURCES_REMAIN")
    return {"removed_containers": len(containers), "removed_networks": len(networks), "verified_empty": True}


def run_child(record, stage, command, log, *, project, environment, timeout, run_id=None, output=None):
    worker = record / stage
    worker.mkdir()
    group = uuid4().hex
    write_new(worker / "intent.json", {"stage": stage, "resource_run_id": run_id, "group": group, "created_at": now()})
    started = monotonic()

    def launch(pid):
        write_new(worker / "launch.json", {"pid": pid, "platform": os.name, "started_at": now()})

    with log.open("xb") as stream:
        try:
            code, timed_out, empty = managed_process.execute(command, project=project, environment=environment,
                                                            stream=stream, timeout=timeout, group=group,
                                                            record_start=launch)
        except OSError:
            code, timed_out, empty = 125, False, not (worker / "launch.json").exists()
    # A clean Runner supplies terminal evidence separately. Abrupt exit and deadlines use
    # the recorded resource identity, including when the Runner never wrote a manifest.
    resources = None
    if run_id and empty and (timed_out or code not in {0, 1}):
        try:
            resources = _owned_resources(run_id, remove=True)
        except (OSError, PreflightError, subprocess.SubprocessError, ValueError):
            resources = {"verified_empty": False}
    elapsed = round(monotonic() - started, 3)
    pins = {}
    if empty:
        root = Path(read(record / "attempt.json")["artifacts"])
        pins[log.relative_to(root).as_posix()] = file_hash(log)
        if output is not None:
            prefix = output.relative_to(root).as_posix()
            pins.update({f"{prefix}/{name}": sha for name, sha in inventory(output).items()})
    write_new(worker / "exit.json", {"exit_code": code, "timed_out": timed_out, "tree_stopped": empty,
                                     "resources": resources, "seconds": elapsed, "updated_at": now(), "files": pins})
    if timed_out or not empty or (code not in {0, 1} and run_id):
        raise Incomplete("WORKER_TIMEOUT" if timed_out else "WORKER_INTERRUPTED")
    return code, elapsed


def check_stopped(record):
    root = Path(read(record / "attempt.json")["artifacts"]).resolve()
    run_ids = []
    for stage in sorted(path for path in record.iterdir() if path.is_dir()):
        intent = read(stage / "intent.json") if (stage / "intent.json").exists() else None
        if intent is None and (stage / "launch.json").exists():
            raise RecoveryError("WORKER_STATE_UNVERIFIED")
        if not (stage / "launch.json").exists():
            continue  # no release of the bootstrap pipe was possible
        launch = read(stage / "launch.json")
        if (launch["platform"] != os.name or type(launch["pid"]) is not int or launch["pid"] < 1
                or not HEX_ID.fullmatch(intent["group"]) or not managed_process.stopped(launch["pid"], intent["group"])):
            raise RecoveryError("WORKER_STILL_ACTIVE_OR_UNVERIFIED")
        run_id = intent["resource_run_id"]
        if run_id:
            run_ids.append(run_id)
        exit_file = stage / "exit.json"
        if exit_file.is_file():
            for relative, wanted in read(exit_file)["files"].items():
                candidate = (root / relative).resolve()
                if not candidate.is_relative_to(root) or file_hash(candidate) != wanted:
                    raise RecoveryError("ORIGINAL_STAGE_HASH_MISMATCH")
    return [{"run_id": run_id, **_owned_resources(run_id, remove=True)} for run_id in run_ids]


def recover(state, initial, root, reason, verify_partial):
    if not reason or not reason.strip() or len(reason) > 300:
        raise RecoveryError("RECOVERY_REASON_REQUIRED")
    if (state / "recovery-1").exists() or (root / "recovery-1").exists():
        raise RecoveryError("RECOVERY_LIMIT_REACHED")
    origin = read(initial / "attempt.json")
    cleanup = check_stopped(initial)
    verify_partial()
    hashes = inventory(root, ignored={"recovery-1", "retry-1"})
    decision = {"state": "INCOMPLETE", "source_attempt_id": origin["attempt_id"], "reason": reason.strip(),
                "created_at": now(), "recovery_number": 1, "original_sha256": hashes, "cleanup": cleanup,
                "source_journal_sha256": inventory(initial)}
    intent = state / "recovery.json"
    if intent.exists():
        raise RecoveryError("RECOVERY_LIMIT_REACHED")
    write_new(intent, decision)
    return decision


def confirm_original(root, decision):
    if inventory(root, ignored={"recovery-1", "retry-1", "finalization.json"}) != decision["original_sha256"]:
        raise RecoveryError("ORIGINAL_ATTEMPT_CHANGED")
