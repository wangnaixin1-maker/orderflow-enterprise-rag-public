"""Local, request-scoped timings for the M1 answer endpoints."""

from contextlib import nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import partial
import json
import logging
import re
from time import monotonic
from uuid import uuid4

from starlette._utils import get_route_path

from app.observability import observe_operation


LOGGER = logging.getLogger(__name__)
HEADER = "x-m1-trace-id"
EVENT = "m1_answer_trace"
ANSWER_PATH = re.compile(r"/m1/conversations/[^/]+/(?P<mode>answer|stream)")
STAGES = frozenset({"access", "retrieval", "draft", "model", "tool", "validation", "commit"})
ANSWER_OUTCOMES = {
    "ANSWERED": None,
    "INSUFFICIENT": "NO_VERIFIED_CLAIM",
    "PARTIAL": "MISSING_FIELDS",
    "CONFLICTING": "CONFLICTING_EVIDENCE",
}
REJECTIONS = frozenset({"SOURCE_CHANGED", "NOT_FOUND", "REQUEST_KEY_CONFLICT", "UNAUTHORIZED"})
REASONS = REJECTIONS | frozenset({
    "UNSUPPORTED_QUESTION", "NO_EVIDENCE", "CLARIFICATION_REQUIRED", "CACHED_RESULT",
    "NO_VERIFIED_CLAIM", "MISSING_FIELDS", "CONFLICTING_EVIDENCE", "TIMEOUT", "DEPENDENCY_ERROR",
    "INVALID_EVIDENCE_PACKAGE", "INVALID_SOURCE_POSITION", "MODEL_CONTEXT_MISMATCH",
    "CITATION_NOT_IN_CONTEXT", "INVALID_MODEL_REPLY", "REQUEST_REJECTED", "STREAM_CLOSED",
})


@dataclass
class AnswerTrace:
    transport: str
    trace_id: str = field(default_factory=lambda: uuid4().hex)
    started: float = field(default_factory=monotonic)
    stages: dict = field(default_factory=dict)
    http_status: int | None = None
    outcome: str | None = None
    reason: str | None = None
    response_complete: bool = False

    def record_stage(self, name, event):
        stage = self.stages.setdefault(name, {"duration_ms": 0.0, "calls": 0, "failures": 0})
        stage["duration_ms"] += event["duration_ms"]
        stage["calls"] += 1
        if event["outcome"] != "SUCCESS":
            stage["failures"] += 1
            if event.get("error_code") == "TIMEOUT":
                self.reason = "TIMEOUT"

    def emit(self):
        outcome, reason = self.outcome, self.reason
        if not self.response_complete and outcome not in {"REJECTED", "ERROR"}:
            outcome, reason = "CANCELLED", "STREAM_CLOSED"
        elif outcome is None:
            if self.http_status == 401:
                outcome, reason = "REJECTED", "UNAUTHORIZED"
            elif self.http_status == 404:
                outcome, reason = "REJECTED", "NOT_FOUND"
            elif self.http_status is not None and self.http_status < 500:
                outcome, reason = "REJECTED", "REQUEST_REJECTED"
            else:
                outcome, reason = "ERROR", "DEPENDENCY_ERROR"
        event = {"trace_id": self.trace_id, "transport": self.transport, "http_status": self.http_status,
                 "outcome": outcome, "reason": reason, "response_complete": self.response_complete,
                 "duration_ms": round((monotonic() - self.started) * 1000, 3),
                 "stages": {name: {**stage, "duration_ms": round(stage["duration_ms"], 3)}
                            for name, stage in self.stages.items()}}
        LOGGER.info("%s %s", EVENT, json.dumps(event, sort_keys=True))


_TRACE: ContextVar[AnswerTrace | None] = ContextVar("m1_answer_trace", default=None)


def active_trace_id():
    trace = _TRACE.get()
    return trace.trace_id if trace is not None else None


def m1_stage(name):
    trace = _TRACE.get()
    if trace is None or name not in STAGES:
        return nullcontext()
    return observe_operation("request", {}, recorder=partial(trace.record_stage, name))


def note_reason(reason):
    trace = _TRACE.get()
    if trace is not None and isinstance(reason, str) and reason in REASONS:
        trace.reason = reason


def answer_completed(status):
    trace = _TRACE.get()
    if trace is not None and isinstance(status, str) and status in ANSWER_OUTCOMES:
        trace.outcome = status
        trace.reason = trace.reason or ANSWER_OUTCOMES[status]


def answer_failed(detail):
    trace = _TRACE.get()
    if trace is None:
        return
    if isinstance(detail, str) and detail in REJECTIONS:
        trace.outcome, trace.reason = "REJECTED", detail
    else:
        trace.outcome = "ERROR"
        trace.reason = trace.reason or "DEPENDENCY_ERROR"


class AnswerTelemetryMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        match = ANSWER_PATH.fullmatch(get_route_path(scope)) if scope["type"] == "http" and scope["method"] == "POST" else None
        if match is None:
            await self.app(scope, receive, send)
            return
        trace = AnswerTrace("sse" if match["mode"] == "stream" else "sync")
        token = _TRACE.set(trace)

        async def observe_send(message):
            if message["type"] == "http.response.start":
                trace.http_status = message["status"]
                headers = [*message.get("headers", ()), (HEADER.encode("ascii"), trace.trace_id.encode("ascii"))]
                message = {**message, "headers": headers}
            await send(message)
            if message["type"] == "http.response.body" and not message.get("more_body", False):
                trace.response_complete = True

        try:
            await self.app(scope, receive, observe_send)
        except Exception:
            answer_failed(None)
            raise
        finally:
            _TRACE.reset(token)
            try:
                trace.emit()
            except Exception:
                # Observability is best effort even when the log sink fails.
                pass
