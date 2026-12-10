"""Request-correlated observations for the disposable CE-02 server."""
from contextlib import ExitStack, contextmanager
import json
import logging
from math import isfinite
import re
from threading import Condition
from time import perf_counter
from unittest.mock import patch

from app.model_usage import extract_model_usage


TRACE_VERSION = "ce02-m1-trace-v1"
REQUEST_ID = re.compile(r"^[0-9a-f]{32}$")
POINT_ID = re.compile(r"^[0-9a-f-]{36}$")
PLANS = frozenset({"AUTO", "CLARIFY", "DOCUMENT"})
BOARD_NAMES = ("dense", "bm25", "rrf", "final", "structural")
USAGE_STAGES = ("embedding", "generation")
MAX_POINTS = 240


def elapsed(started):
    return round((perf_counter() - started) * 1000, 3)


def count(value):
    return type(value) is int and value >= 0


def finite_ms(value):
    return type(value) in (int, float) and isfinite(value) and value >= 0


def point_ids(hits):
    ids = [str(hit["point_id"]) for hit in hits]
    if len(ids) > MAX_POINTS or any(not POINT_ID.fullmatch(value) for value in ids):
        raise ValueError("invalid point identifiers")
    return ids


def clean_event(event, stages, outcomes, reasons):
    trace_id = event.get("trace_id")
    if not isinstance(trace_id, str) or not REQUEST_ID.fullmatch(trace_id):
        raise ValueError("invalid trace ID")
    current = {}
    for name, stage in event.get("stages", {}).items():
        if name in stages and count(stage.get("calls")) and count(stage.get("failures")) and finite_ms(stage.get("duration_ms")):
            current[name] = {key: stage[key] for key in ("calls", "failures", "duration_ms")}
    value = {"trace_id": trace_id, "stages": current}
    if event.get("transport") in {"sync", "sse"}:
        value["transport"] = event["transport"]
    if event.get("outcome") in outcomes:
        value["outcome"] = event["outcome"]
    if event.get("reason") in reasons:
        value["reason"] = event["reason"]
    if type(event.get("response_complete")) is bool:
        value["response_complete"] = event["response_complete"]
    if count(event.get("http_status")) and 100 <= event["http_status"] <= 599:
        value["http_status"] = event["http_status"]
    if finite_ms(event.get("duration_ms")):
        value["server_duration_ms"] = event["duration_ms"]
    return value


def server_trace(trace):
    return {key: trace[key] for key in ("trace_id", "response_complete", "outcome", "reason", "http_status",
                                        "server_duration_ms", "stages") if key in trace}


class Capture(logging.Handler):
    def __init__(self, telemetry):
        super().__init__(level=logging.INFO)
        self.telemetry = telemetry
        self.condition = Condition()
        self.rows = {}
        self.responses = {}

    def emit(self, record):
        try:
            if record.name != self.telemetry.LOGGER.name or record.msg != "%s %s" or record.args[0] != self.telemetry.EVENT:
                return
            item = clean_event(json.loads(record.args[1]), self.telemetry.STAGES,
                               set(self.telemetry.ANSWER_OUTCOMES) | {"REJECTED", "ERROR", "CANCELLED"},
                               self.telemetry.REASONS)
            with self.condition:
                key = item["trace_id"]
                if key in self.responses:
                    self.responses[key] = None
                else:
                    self.responses[key] = item
                self.condition.notify_all()
        except Exception:
            # Diagnostics must never affect the request or log original input.
            pass

    def record(self, update):
        try:
            trace = self.telemetry._TRACE.get()
            if trace is not None:
                with self.condition:
                    update(self.rows.setdefault(trace.trace_id, {}))
        except Exception:
            pass

    def collect(self, trace_id):
        if not isinstance(trace_id, str) or not REQUEST_ID.fullmatch(trace_id):
            return None
        with self.condition:
            if not self.condition.wait_for(lambda: trace_id in self.responses, timeout=1):
                return None
            event = self.responses.pop(trace_id)
            observed = self.rows.pop(trace_id, {})
        return {**event, **observed} if event is not None else None


@contextmanager
def capture_scoring_telemetry(answer, retrieval, vectors, telemetry, ai_client, embedding_client):
    capture = Capture(telemetry)
    logging_source = telemetry.LOGGER
    log_level = logging_source.level
    plan, search, retrieve = answer.plan_routes, retrieval._search, retrieval._retrieve
    assemble = retrieval._package_items
    queries = vectors.query_batch_points

    def observed_plan(*args, **kwargs):
        start = perf_counter()
        routes = plan(*args, **kwargs)
        capture.record(lambda row: row.update(router={
            "plans": [r.mode for r in routes if r.mode in PLANS], "duration_ms": elapsed(start)}))
        return routes

    def observed_queries(*args, **kwargs):
        response = queries(*args, **kwargs)

        def save(row):
            received = [{"point_id": point.id} for result in response for point in result.points]
            row.setdefault("raw_points", []).extend(point_ids(received))

        capture.record(save)
        return response

    def observed_retrieve(*args, **kwargs):
        compare = kwargs.pop("compare", False)
        result, terms = retrieve(*args, **kwargs, compare=True)
        capture.record(lambda row: row.setdefault("rankings", {}).update({
            board: point_ids(result[board]) for board in ("dense", "bm25", "rrf")
        }))
        return (result if compare else result["rrf"]), terms

    def observed_search(*args, **kwargs):
        result = search(*args, **kwargs)
        capture.record(lambda row: row.setdefault("rankings", {}).update(
            final=point_ids(result["children"]), structural=point_ids(result["structural_evidence"])))
        return result

    def observed_assembly(*args, **kwargs):
        started = perf_counter()
        result = assemble(*args, **kwargs)
        capture.record(lambda row: row.update(assembly={"source_load_ms": elapsed(started)}))
        return result

    class Generation(ai_client.Client):
        def chat(self, *args, **kwargs):
            outcome = None
            try:
                outcome = super().chat(*args, **kwargs)
                return outcome
            finally:
                capture.record(lambda row: row.setdefault("usage", {}).setdefault("generation", []).append(
                    extract_model_usage(outcome)))

    class Embedding(embedding_client.Client):
        def embed(self, *args, **kwargs):
            outcome = None
            try:
                outcome = super().embed(*args, **kwargs)
                return outcome
            finally:
                capture.record(lambda row: row.setdefault("usage", {}).setdefault("embedding", []).append(
                    extract_model_usage(outcome)))

    logging_source.addHandler(capture)
    logging_source.setLevel(logging.INFO)
    try:
        with ExitStack() as stack:
            stack.enter_context(patch.object(answer, "plan_routes", observed_plan))
            stack.enter_context(patch.object(retrieval, "_retrieve", observed_retrieve))
            stack.enter_context(patch.object(retrieval, "_search", observed_search))
            stack.enter_context(patch.object(retrieval, "_package_items", observed_assembly))
            stack.enter_context(patch.object(vectors, "query_batch_points", observed_queries))
            stack.enter_context(patch.object(ai_client, "Client", Generation))
            stack.enter_context(patch.object(embedding_client, "Client", Embedding))
            yield capture
    finally:
        logging_source.removeHandler(capture)
        logging_source.setLevel(log_level)
        capture.close()
