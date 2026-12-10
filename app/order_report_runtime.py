"""L45 persistent dispatch, version-fenced execution and controlled reconciliation.

Operational locks always follow run -> dispatch. Network and workbook generation
run after the claim transaction has committed. No automatic execution takeover.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import os
from pathlib import Path
import subprocess
import sys

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import OrderItem, OrderReportDispatch, OrderReportRun, User
from app.order_report_artifacts import ArtifactError, canonical, relative_path, safe_path, validate_artifact, write_artifact
from app.order_report_service import classify_order_report_recovery, collect_order_report_rows


def now_utc():
    return datetime.now(timezone.utc)


def snapshot(row):
    return {column.name: getattr(row, column.name) for column in row.__table__.columns}


def locked_pair(session, run_id):
    run = session.scalar(select(OrderReportRun).where(OrderReportRun.id == run_id).with_for_update())
    if run is None:
        raise LookupError("REPORT_NOT_FOUND")
    dispatch = session.scalar(select(OrderReportDispatch).where(OrderReportDispatch.report_run_id == run_id).with_for_update())
    if dispatch is None:
        raise RuntimeError("REPORT_DISPATCH_MISSING")
    return run, dispatch


def append_error(row, code):
    row.error_message = ((row.error_message + "\n") if row.error_message else "") + code
    row.error_message = row.error_message[-4000:]


def authorized_scope(session, run, user_id=None):
    if user_id is not None and run["requester_id"] != user_id:
        raise LookupError("REPORT_NOT_FOUND")
    user = session.get(User, run["requester_id"])
    if user is None:
        raise PermissionError("REPORT_SCOPE_REVOKED")
    filters = run["filters"]
    if (type(filters) is not dict or set(filters) != {"user_id", "status"}
            or sha256(canonical(filters)).hexdigest() != run["request_fingerprint"]):
        raise RuntimeError("INVALID_REPORT_SCOPE")
    target, status = filters["user_id"], filters["status"]
    if (target is not None and (type(target) is not int or target <= 0)
            or status is not None and (type(status) is not str or status not in {"PENDING", "CONFIRMED", "CANCELLED"})):
        raise RuntimeError("INVALID_REPORT_SCOPE")
    if user.role != "admin" and target != user.id:
        raise PermissionError("REPORT_SCOPE_REVOKED")
    return user, filters


def read_report(engine, user_id, run_id):
    with Session(engine) as session:
        row = session.get(OrderReportRun, run_id)
        if row is None:
            raise LookupError("REPORT_NOT_FOUND")
        run = snapshot(row)
        authorized_scope(session, run, user_id)
        dispatch = session.scalar(select(OrderReportDispatch).where(OrderReportDispatch.report_run_id == run_id))
        if dispatch is None:
            raise RuntimeError("REPORT_DISPATCH_MISSING")
        return run, snapshot(dispatch)


def prepare_broker_sender():
    from app.celery_app import celery_app
    queue = os.getenv("ORDERFLOW_REPORT_QUEUE", "orderflow.reports")

    def send(run):
        # Explicit private producer connection avoids changing shared legacy task policy.
        with celery_app.connection_for_write(
            connect_timeout=3, transport_options={"socket_connect_timeout": 3, "socket_timeout": 3,
                                                  "retry_on_timeout": False, "max_retries": 0},
        ) as connection:
            with celery_app.amqp.Producer(connection, auto_declare=False) as producer:
                result = celery_app.send_task(
                    "app.report_tasks.generate_order_report", task_id=run["task_id"],
                    kwargs={"report_run_id": run["id"], "execution_version": run["execution_version"]},
                    queue=queue, producer=producer, retry=False, retry_policy={"max_retries": 0},
                    ignore_result=True,
                )
                if result.id != run["task_id"]:
                    raise RuntimeError("PUBLISH_CONFIRMATION_MISMATCH")
    return send


def publish_report(engine, run_id, *, prepare=prepare_broker_sender):
    current = now_utc()
    with Session(engine) as session, session.begin():
        run, dispatch = locked_pair(session, run_id)
        if (run.status != "PENDING" or dispatch.status != "PENDING"
                or run.attempt_count >= run.max_attempts or dispatch.attempt_count >= dispatch.max_attempts
                or dispatch.next_attempt_at is not None and dispatch.next_attempt_at > current):
            return {"claimed": False, "dispatch_status": dispatch.status}
        dispatch.status = "PUBLISHING"
        dispatch.attempt_count += 1
        dispatch.last_attempt_at = current
        claim = snapshot(run)
        attempt = dispatch.attempt_count
    # Anything after entering send may have reached the broker, including a timeout.
    try:
        send = prepare()
    except Exception as error:
        outcome, code = "PREPARE_FAILED", "PUBLISH_PREPARE_" + type(error).__name__
    else:
        try:
            send(claim)
            outcome, code = "PUBLISHED", None
        except Exception as error:
            outcome, code = "PUBLISH_UNCONFIRMED", "PUBLISH_UNCONFIRMED_" + type(error).__name__
    with Session(engine) as session, session.begin():
        run, dispatch = locked_pair(session, run_id)
        if (run.execution_version != claim["execution_version"] or dispatch.status != "PUBLISHING"
                or dispatch.attempt_count != attempt or dispatch.last_attempt_at != current):
            return {"claimed": True, "outcome": "STALE_PUBLISH_RESULT"}
        if outcome == "PREPARE_FAILED":
            dispatch.status = "FAILED" if attempt >= dispatch.max_attempts else "PENDING"
            dispatch.next_attempt_at = current + timedelta(seconds=30)
        else:
            dispatch.status = outcome
            if outcome == "PUBLISHED":
                dispatch.published_at = now_utc()
        if code:
            append_error(dispatch, code)
        return {"claimed": True, "outcome": outcome, "dispatch_status": dispatch.status,
                "execution_version": run.execution_version, "attempt": attempt}


def publish_due_reports(engine, *, run_id=None, limit=20):
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("limit must be 1..100")
    with Session(engine) as session:
        statement = select(OrderReportRun.id).join(OrderReportDispatch).where(
            OrderReportRun.status == "PENDING", OrderReportDispatch.status == "PENDING",
            OrderReportRun.attempt_count < OrderReportRun.max_attempts,
            OrderReportDispatch.attempt_count < OrderReportDispatch.max_attempts,
            (OrderReportDispatch.next_attempt_at.is_(None)) | (OrderReportDispatch.next_attempt_at <= now_utc()),
        ).order_by(OrderReportRun.id).limit(limit)
        ids = [run_id] if run_id is not None else list(session.scalars(statement))
    return [{"run_id": pk, **publish_report(engine, pk)} for pk in ids]


def execute_order_report(engine, run_id, execution_version, *, after_claim=None, after_file=None):
    if type(run_id) is not int or run_id <= 0 or type(execution_version) is not int or execution_version <= 0:
        raise ValueError("invalid report execution identity")
    with Session(engine) as session, session.begin():
        run, dispatch = locked_pair(session, run_id)
        if (run.status != "PENDING" or run.execution_version != execution_version
                or run.attempt_count >= run.max_attempts
                or dispatch.status not in {"PUBLISHING", "PUBLISHED", "PUBLISH_UNCONFIRMED"}):
            return {"status": "SKIPPED", "execution_version": execution_version}
        run.status, run.started_at = "RUNNING", now_utc()
        run.attempt_count += 1
        claim = snapshot(run)
    try:
        if after_claim:
            after_claim(claim)
        with Session(engine) as session:
            user, filters = authorized_scope(session, claim)
            rows = collect_order_report_rows(session, user, **filters)
            order_ids = [row["id"] for row in rows]
            items = (session.scalars(select(OrderItem).where(OrderItem.order_id.in_(order_ids))
                                     .order_by(OrderItem.order_id, OrderItem.id)).all() if order_ids else [])
            details = [{"order_id": item.order_id, "product_id": item.product_id,
                        "quantity": item.quantity, "unit_price": str(item.unit_price)} for item in items]

        def still_current():
            with Session(engine) as session:
                row = session.get(OrderReportRun, run_id)
                return row.status == "RUNNING" and row.execution_version == execution_version

        artifact = write_artifact(claim, rows, details=details, still_current=still_current)
        if after_file:
            after_file(claim, artifact)
        with Session(engine) as session, session.begin():
            run, dispatch = locked_pair(session, run_id)
            if run.status != "RUNNING" or run.execution_version != execution_version:
                return {"status": "STALE_EXECUTION"}
            authorized_scope(session, snapshot(run))
            run.status, run.finished_at = "SUCCESS", now_utc()
            run.file_path, run.file_sha256, run.row_count = artifact.relative, artifact.sha256, artifact.row_count
        return {"status": "SUCCESS", "row_count": artifact.row_count, "execution_version": execution_version}
    except Exception as error:
        with Session(engine) as session, session.begin():
            run, dispatch = locked_pair(session, run_id)
            if run.status == "RUNNING" and run.execution_version == execution_version:
                run.status, run.finished_at = "FAILED", now_utc()
                append_error(run, "EXECUTION_" + type(error).__name__)
                dispatch.next_attempt_at = now_utc() + timedelta(seconds=30)
        return {"status": "FAILED", "error_code": "EXECUTION_" + type(error).__name__}


_EXIT_PROOF = object()


@dataclass(frozen=True)
class StoppedExecution:
    run_id: int
    execution_version: int
    pid: int
    exit_code: int
    _proof: object


class OwnedReportExecution:
    """Local maintenance owns this exact process and confirms its exit with wait()."""

    def __init__(self, run_id, execution_version, *, failpoint=None):
        if failpoint not in {None, "after_claim", "after_file"}:
            raise ValueError("invalid controlled failpoint")
        self.run_id, self.version = run_id, execution_version
        args = [sys.executable, "-m", "app.order_report_executor", str(run_id), str(execution_version)]
        if failpoint:
            args += ["--failpoint", failpoint]
        self.process = subprocess.Popen(args, cwd=Path(__file__).resolve().parents[1],
                                        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    def wait_stopped(self, timeout=30):
        try:
            stdout, stderr = self.process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.communicate(timeout=5)
            raise
        return StoppedExecution(self.run_id, self.version, self.process.pid, self.process.returncode, _EXIT_PROOF), stdout, stderr


def stopped_for(proof, run):
    return (isinstance(proof, StoppedExecution) and proof._proof is _EXIT_PROOF
            and proof.run_id == run["id"] and proof.execution_version == run["execution_version"])


def file_marker(run):
    try:
        path = safe_path(run.get("file_path") or relative_path(run))
        info = path.stat()
        return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns
    except FileNotFoundError:
        return None
    except (ArtifactError, OSError):
        return ("UNSAFE_OR_UNREADABLE",)


def recovery_facts(run, dispatch, proof=None, *, file_check=None):
    if file_check is None:
        try:
            artifact = validate_artifact(run, require_registered=run["status"] == "SUCCESS")
            exists, valid, error = True, True, None
        except ArtifactError as exception:
            artifact, valid, error = None, False, str(exception)
            exists = error != "REPORT_FILE_MISSING"
    else:
        exists, valid, error, artifact = file_check
    facts = dict(run_status=run["status"], dispatch_status=dispatch["status"],
                 run_attempt_count=run["attempt_count"], run_max_attempts=run["max_attempts"],
                 dispatch_attempt_count=dispatch["attempt_count"], dispatch_max_attempts=dispatch["max_attempts"],
                 file_exists=exists, file_valid=valid, execution_stopped=stopped_for(proof, run),
                 retry_due=dispatch["next_attempt_at"] is None or dispatch["next_attempt_at"] <= now_utc())
    return facts, artifact, error


def reconcile_report(engine, run_id, *, stopped=None, apply=False):
    with Session(engine) as session:
        run = session.get(OrderReportRun, run_id)
        if run is None:
            raise LookupError("REPORT_NOT_FOUND")
        dispatch = session.scalar(select(OrderReportDispatch).where(OrderReportDispatch.report_run_id == run_id))
        if dispatch is None:
            raise RuntimeError("REPORT_DISPATCH_MISSING")
        observed, observed_dispatch = snapshot(run), snapshot(dispatch)
    marker = file_marker(observed)
    facts, artifact, error = recovery_facts(observed, observed_dispatch, stopped)
    if file_marker(observed) != marker:
        return dict(run_id=run_id, action="STALE_FILE_OBSERVATION", applied=False)
    action = classify_order_report_recovery(facts)["action"]
    result = dict(run_id=run_id, execution_version=observed["execution_version"], action=action, facts=facts, file_error=error, applied=False)
    if not apply or action in {"WAIT", "STOP", "MANUAL_REVIEW", "SKIP"}:
        return result
    if action == "PUBLISH":
        result["publication"] = publish_report(engine, run_id)
        result["applied"] = result["publication"]["claimed"]
        return result
    # Validate immutable file before acquiring locks, then re-read facts and fence by version.
    with Session(engine) as session, session.begin():
        run, dispatch = locked_pair(session, run_id)
        current = snapshot(run)
        if (current["execution_version"] != observed["execution_version"] or current["file_path"] != observed["file_path"]
                or current["file_sha256"] != observed["file_sha256"] or file_marker(current) != marker):
            return result | {"action": "STALE_OBSERVATION"}
        fresh, fresh_artifact, fresh_error = recovery_facts(current, snapshot(dispatch), stopped,
            file_check=(facts["file_exists"], facts["file_valid"], error, artifact))
        if classify_order_report_recovery(fresh)["action"] != action:
            return result | {"action": "STALE_OBSERVATION", "facts": fresh, "file_error": fresh_error}
        authorized_scope(session, current)
        if action == "CHECK_COMPLETION":
            run.status, run.finished_at = "SUCCESS", now_utc()
            run.file_path, run.file_sha256, run.row_count = fresh_artifact.relative, fresh_artifact.sha256, fresh_artifact.row_count
        elif action == "RETRY_EXECUTION":
            run.execution_version += 1
            run.status, run.started_at, run.finished_at = "PENDING", None, None
            run.row_count = run.file_path = run.file_sha256 = None
            dispatch.status, dispatch.next_attempt_at = "PENDING", now_utc()
            dispatch.published_at = None
            append_error(run, f"RETRY_AFTER_CONFIRMED_EXIT_v{current['execution_version']}")
        result["applied"] = True
    if action == "RETRY_EXECUTION":
        result["publication"] = publish_report(engine, run_id)
    return result
