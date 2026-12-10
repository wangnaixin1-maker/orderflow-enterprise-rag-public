"""Through the real M1 HTTP routes, collect published results and readbacks."""
from dataclasses import dataclass, field
from time import perf_counter
from types import SimpleNamespace
from uuid import uuid4

from app.evals.agent_metrics import apply_metrics, evaluate
from app.evals.agent_scoring import score
from app.evals.agent_telemetry import server_trace
from app.evals.bindings import BindingError, verify_original
from app.evals.sse_client import frames


class HttpContractError(RuntimeError):
    pass


class DependencyError(RuntimeError):
    pass


def check_dependency(status, stream_error=None):
    if status >= 500 or stream_error == "DEPENDENCY_ERROR":
        raise DependencyError("isolated HTTP dependency failed")


def require(response, status):
    check_dependency(response.status_code)
    if response.status_code != status:
        raise HttpContractError(f"expected HTTP {status}, received {response.status_code}")
    return response


@dataclass
class Answer:
    transport: str
    status: int
    trace_id: str | None
    body: dict
    duration_ms: float
    events: list[str] = field(default_factory=list)
    stream_text: str | None = None
    stream_verified: bool = False
    stream_error: str | None = None


def call_answer(client, conversation, payload, transport):
    path = f"/m1/conversations/{conversation}"
    started = perf_counter()
    if transport == "sync":
        response = client.post(path + "/answer", json=payload)
        try:
            body = response.json()
        except ValueError:
            if response.status_code < 500:
                raise
            body = {}
        if not isinstance(body, dict):
            if response.status_code < 500:
                raise HttpContractError("answer is not a JSON object")
            body = {}
        return Answer(transport, response.status_code, response.headers.get("x-m1-trace-id"), body,
                      round((perf_counter() - started) * 1000, 3))

    with client.stream("POST", path + "/stream", json=payload) as response:
        is_stream = response.headers.get("content-type", "").split(";")[0] == "text/event-stream"
        stream = list(frames(response.iter_lines())) if response.status_code == 200 and is_stream else []
        trace = response.headers.get("x-m1-trace-id")
    names = [event for event, _ in stream]
    text = next((body.get("text") for event, body in stream if event == "text"), None)
    done = next((body for event, body in stream if event == "done"), {})
    verified = bool(stream and stream[0] == ("status", {"status": "VERIFYING"}))
    error = next((body.get("code") for event, body in stream if event == "error"), None)
    return Answer(transport, response.status_code, trace, done, round((perf_counter() - started) * 1000, 3),
                  names, text, verified, error)


def prepare_target(client, case, actor_id, actor_name, upload, publish, *, promoted=False):
    request = case.request
    org = require(client.post("/m1/organizations", json={"name": request.organization}), 201).json()["id"]
    api = f"/m1/organizations/{org}"
    library = require(client.post(api + "/knowledge-bases", json={"name": request.library}), 201).json()["id"]
    require(client.get(api + "/documents", params={"library_id": library}), 200)
    filename, title = ("promoted-case.pdf", "Approved replay source") if promoted else ("F02_continued_table.pdf", "CE-01 F02")
    source = require(client.post(f"{api}/knowledge-bases/{library}/documents",
                                 files={"file": (filename, upload, "application/pdf")}, data={"title": title}), 201).json()
    document, version = source["document_id"], source["version_id"]
    index_path = f"{api}/versions/{version}/index"
    index = require(client.post(index_path), 202).json()
    # Reissuing the index intent must not allocate another generation.
    if require(client.post(index_path), 202).json() != index:
        raise HttpContractError("index intent was not idempotent")
    run_id = index["run_id"]
    processing_id = publish(run_id)
    parsed = require(client.get(f"{api}/processing-runs/{processing_id}/result"), 200).content
    downloaded = require(client.get(f"{api}/versions/{version}/file"), 200).content
    verify_original(downloaded, case.evidence[0])
    return SimpleNamespace(actor_id=actor_id, actor_name=actor_name, organization_id=org, library_id=library,
                           document_id=document, version_id=version, index_run_id=run_id, parsed=parsed,
                           processing_run_id=processing_id)


def run_questions(client, case, question, binding, get_current_binding, observations, artifacts, *, telemetry=None):
    from hashlib import sha256
    from httpx import HTTPError

    api = f"/m1/organizations/{binding.organization_id}"
    download_path = f"{api}/versions/{binding.version_id}/file"
    prior_evidence = set()
    replay_run = getattr(artifacts, "metadata", {}).get("execution_mode") == "CE04_REGRESSION_REPLAY"
    for transport in ("sync", "sse"):
        key = str(uuid4())
        record = {"case_id": case.case_id, "case_revision": case.revision, "transport": transport,
                  "request_key": key, "trace_id": None, "duration_ms": None,
                  "index_run_id": binding.index_run_id, "initial_response": None}
        stage = "pre_request_binding"
        measured = None
        try:
            if get_current_binding() != binding:
                raise BindingError("generation drift before request")
            stage = "conversation"
            conversation = require(client.post("/m1/conversations",
                                               json={"organization_id": binding.organization_id}), 201).json()["id"]
            payload = {"question": question, "document_id": binding.document_id,
                       "knowledge_base_ids": [binding.library_id], "request_key": key}
            stage = "answer"
            response = call_answer(client, conversation, payload, transport)
            record.update(trace_id=response.trace_id, duration_ms=response.duration_ms,
                          http_status=response.status, sse_events=response.events, initial_response={
                              "answer_status": response.body.get("answer_status"),
                              "claim_fields": [row.get("field") for row in response.body.get("claims", [])
                                               if isinstance(row, dict)] if isinstance(response.body.get("claims"), list) else [],
                              "citation_count": len(response.body["citations"]) if isinstance(response.body.get("citations"), list) else 0,
                          })
            observed = observations.get(response.trace_id, {})
            if replay_run:
                published = set(binding.published_point_ids)
                record["published_response"] = response.body
                record["observed_evidence"] = {key: evidence for key, evidence in observed.get("evidence", {}).items()
                                               if evidence["point_id"] in published}
            check_dependency(response.status, response.stream_error)
            stage = "history"
            history = require(client.get(f"/m1/conversations/{conversation}/messages"), 200).json()
            stage = "source_readback"
            downloaded = client.get(download_path)
            check_dependency(downloaded.status_code)
            original_hash = sha256(downloaded.content).hexdigest() if downloaded.status_code == 200 else None
            stage = "publication_recheck"
            try:
                current = get_current_binding() == binding
            except BindingError:
                current = False
            stage = "score"
            record.update(score(case, question, binding, response, observed, history, original_hash, current))
            ids = set(observed.get("evidence", ()))
            if ids & prior_evidence:
                record["status"] = "FAIL"
                record["failed_stages"].append("cross_request_evidence_reuse")
            prior_evidence.update(ids)
            if telemetry is not None:
                measured = evaluate(record, telemetry.collect(response.trace_id), observed, binding, case, response.body)
                apply_metrics(record, measured)
            # Replay only after the initial request was independently scored as a pass.
            if record["status"] == "PASS":
                stage = "same_request_key_replay"
                replay = call_answer(client, conversation, payload, transport)
                check_dependency(replay.status, replay.stream_error)
                readback = require(client.get(f"/m1/conversations/{conversation}/messages"), 200).json()
                replay_ok = (replay.status == response.status and replay.body == response.body
                             and replay.events == response.events and replay.stream_text == response.stream_text
                             and replay.trace_id and replay.trace_id != response.trace_id and readback == history)
                record["idempotence"] = {"trace_id": replay.trace_id, "passed": bool(replay_ok)}
                if telemetry is not None:
                    replay_event = telemetry.collect(replay.trace_id)
                    measured["replay"] = server_trace(replay_event) if replay_event else None
                    if (not replay_event or replay_event.get("reason") != "CACHED_RESULT"
                            or not replay_event.get("response_complete")
                            or {"retrieval", "model", "commit", "tool"}.intersection(replay_event["stages"])):
                        record["status"] = "UNSCORABLE"
                        record["failed_stages"].append("ce02_replay_trace_incomplete")
                if not replay_ok:
                    record["status"] = "FAIL"
                    record["failed_stages"].append(stage)
        except (DependencyError, HTTPError, TimeoutError, OSError) as exc:
            failure = {"stage": stage, "category": type(exc).__name__}
            record["followup_failure"] = failure
            if record.get("status") != "FAIL":
                record.update(status="INFRA_ERROR", failed_stages=[stage])
                if measured is not None:
                    record["diagnostic_trace"] = measured["server"]
                    measured = None
        except (BindingError, HttpContractError, KeyError, ValueError, TypeError) as exc:
            record["followup_failure"] = {"stage": stage, "category": type(exc).__name__}
            record.update(status="UNSCORABLE" if stage == "pre_request_binding" else "FAIL",
                          failed_stages=[*record.get("failed_stages", []), stage])
        if measured is not None:
            measured["case_id"] = case.case_id
            measured["case_revision"] = case.revision
            measured["metrics"]["task_success_rate"] = {"PASS": 1, "FAIL": 0}.get(record["status"])
            artifacts.observe(measured)
        elif telemetry is not None and record.get("trace_id") and "diagnostic_trace" not in record:
            event = telemetry.collect(record["trace_id"])
            if event:
                record["diagnostic_trace"] = server_trace(event)
        artifacts.append(record)
