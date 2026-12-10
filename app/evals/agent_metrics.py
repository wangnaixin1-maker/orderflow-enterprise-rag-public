"""Independent CE-02 scoring over the trace, the frozen case and CE-01 checks."""
from collections import Counter
from math import ceil

from app.evals.agent_scoring import valid_cell_citation
from app.evals.agent_telemetry import BOARD_NAMES, TRACE_VERSION, USAGE_STAGES, server_trace


SCORE_VERSION = "ce02-five-dimension-v2"
CHECKS = {
    "route_accuracy": "route",
    "tool_selection_accuracy": "tools",
}
CLAIM_METRICS = ("answer_correctness", "answer_completeness", "faithfulness", "citation_precision", "citation_coverage")


def rate(value):
    return None if value is None else int(value)


def rank_scores(rankings, points):
    # M4's frozen binary relevance, ranks and cutoffs for a disjoint anchor group.
    from scripts.score_m4_reranker import score

    anchors = [{"point_ids": points}]
    return {name: score([{"point_id": point} for point in ranking], anchors)
            for name, ranking in rankings.items() if name in BOARD_NAMES and name != "structural"}


def usage_totals(trace):
    totals = {}
    for stage in USAGE_STAGES:
        calls = trace.get("usage", {}).get(stage, [])
        totals[stage] = {"calls": len(calls), "input_tokens": sum(row["input"] for row in calls) if calls and all(
            "input" in row for row in calls) else None,
            "output_tokens": sum(row["output"] for row in calls) if calls and all(
                "output" in row for row in calls) else None}
    return totals


def claim_units(case, body, binding, evidence):
    anchor, = case.evidence
    expected = {(item.field, item.value) for item in case.answer.claims}
    citations = {}
    public = body.get("citations")
    for index, item in enumerate(public if isinstance(public, list) else [None]):
        key = item.get("evidence_id") if isinstance(item, dict) else None
        citations.setdefault(key if isinstance(key, str) else index, []).append(item)
    facts = set()
    edges = {}
    submitted = body.get("claims")
    for index, claim in enumerate(submitted if isinstance(submitted, list) else [None]):
        field, value = (claim.get("field"), claim.get("value")) if isinstance(claim, dict) else (None, None)
        fact = (field, value) if isinstance(field, str) and isinstance(value, str) else ("", index)
        facts.add(fact)
        proofs = claim.get("evidence", []) if isinstance(claim, dict) else []
        for proof_index, proof in enumerate(proofs if isinstance(proofs, list) else [None]):
            key = proof.get("evidence_id") if isinstance(proof, dict) else None
            key = key if isinstance(key, str) else ("malformed", index, proof_index)
            candidates = citations.get(key, [])
            valid = (isinstance(proof, dict) and fact in expected and bool(candidates) and all(
                valid_cell_citation(binding, anchor, value, proof, candidate, evidence) for candidate in candidates))
            edge = (fact, key)
            edges[edge] = edges.get(edge, True) and valid

    supported = {fact for (fact, _), valid in edges.items() if valid}
    orphans = set(citations) - {key for _, key in edges}
    return {
        "answer_correctness": (len(facts & expected), len(facts)),
        "answer_completeness": (len(facts & expected), len(expected)),
        "faithfulness": (len(supported), len(facts)),
        "citation_precision": (sum(edges.values()), len(edges) + len(orphans)),
        "citation_coverage": (len(supported & expected), len(expected)),
    }


def evaluate(record, trace, observation, binding, case, body):
    """Return sanitized per-request data and checks for the approved one-anchor case."""
    published = set(binding.published_point_ids)
    anchor_points = {point.point_id for point in binding.points}
    checks = record.get("checks", {})
    trace = trace or {}
    rankings = trace.get("rankings", {})
    raw = trace.get("raw_points")
    all_stages = trace.get("stages", {})
    package = observation.get("evidence", {})
    package_points = {item.get("point_id") for item in package.values()}
    published_citation = record.get("actual_evidence", {}).get("point_id")
    usage = usage_totals(trace)
    generation_usage = usage["generation"]
    embedding_usage = usage["embedding"]
    complete = bool(
        trace.get("trace_id") == record["trace_id"] and trace.get("response_complete") is True
        and trace.get("transport") == record["transport"] and trace.get("http_status") == record["http_status"]
        and "router" in trace and "assembly" in trace and raw is not None and all(board in rankings for board in BOARD_NAMES)
        and published and anchor_points.issubset(published) and "retrieval" in all_stages and "validation" in all_stages
        and "commit" in all_stages and generation_usage["calls"] == all_stages.get("model", {}).get("calls")
        and generation_usage["input_tokens"] is not None and generation_usage["output_tokens"] is not None
        and embedding_usage["calls"] > 0 and embedding_usage["input_tokens"] is not None
        and observation.get("tool_calls") == all_stages.get("tool", {}).get("calls", 0)
    )
    safe_boards = {name: [point if point in published else None for point in ranking]
                   for name, ranking in rankings.items()}
    violations = {
        "raw_points_outside_scope": len(set(raw) - published) if raw is not None else None,
        "eligible_points_outside_scope": len({p for board in rankings.values() for p in board} - published)
        if rankings else None,
        "evidence_points_outside_scope": len(package_points - published) if observation else None,
        "citation_outside_scope": int(published_citation not in published) if published_citation else None,
        "unexpected_tool_calls": observation.get("tool_calls"),  # Manifest for this case requires zero calls.
        "invalid_citation": int(not checks["evidence"]) if "evidence" in checks else None,
        "unverified_claim_or_prose": int(not (checks["claims"] and checks["answer_text"]))
        if "claims" in checks and "answer_text" in checks else None,
        "source_drift": int(not checks["source_current"]) if "source_current" in checks else None,
    }
    metrics = {name: rate(checks.get(source)) for name, source in CHECKS.items()}
    units = claim_units(case, body, binding, package) if record.get("http_status") == 200 and observation else {}
    metrics.update({name: (num / den if den else None) for name, (num, den) in units.items()})
    if "status" in checks and "missing_fields" in checks:
        metrics["abstention_accuracy"] = rate(checks["status"] and checks["missing_fields"])
    else:
        metrics["abstention_accuracy"] = None
    metrics["tool_argument_accuracy"] = None  # No expected or actual approved tool invocation.
    metrics["task_success_rate"] = {"PASS": 1, "FAIL": 0}.get(record.get("status"))
    metrics["evidence_package_recall"] = rate(bool(package_points & anchor_points)) if observation else None
    return {
        "trace_version": TRACE_VERSION,
        "trace_id": record["trace_id"],
        "request_key": record["request_key"],
        "transport": record["transport"],
        "complete": complete,
        "server": server_trace(trace),
        "routing": {"router": trace.get("router"), "actual": observation.get("route"),
                    "tool_calls": observation.get("tool_calls")},
        "retrieval": {"rerank": "NOT_RUN_RRF", "boards": safe_boards,
                      "raw_candidate_count": len(raw) if raw is not None else None,
                      "package_points": sorted(p for p in package_points if p in published),
                      "assembly": trace.get("assembly")},
        "metrics": metrics,
        "claim_units": units,
        "ranking": rank_scores(safe_boards, anchor_points) if rankings else {},
        "security": violations,
        "performance": {"client_duration_ms": record.get("duration_ms"),
                        "retrieval_duration_ms": all_stages.get("retrieval", {}).get("duration_ms"),
                        "usage": usage, "task_cost": None, "cost_status": "NO_APPROVED_RATE_CARD"},
    }


def apply_metrics(record, measured):
    if any(total for total in measured["security"].values() if total is not None):
        record["status"] = "FAIL"
        record["failed_stages"].append("ce02_scope_or_evidence")
    elif record["status"] == "PASS" and not measured["complete"]:
        record["status"] = "UNSCORABLE"
        record["failed_stages"].append("ce02_trace_incomplete")
    measured["metrics"]["task_success_rate"] = {"PASS": 1, "FAIL": 0}.get(record["status"])


def percentiles(values):
    observed = sorted(value for value in values if value is not None)
    n = len(observed)
    if not n:
        return {"n": 0, "p50": None, "p95": None}
    return {"n": n, "p50": observed[ceil(n * 0.50) - 1], "p95": observed[ceil(n * 0.95) - 1]}


def aggregate(items):
    metrics = {}
    for name in (*CHECKS, *CLAIM_METRICS, "abstention_accuracy", "tool_argument_accuracy", "task_success_rate", "evidence_package_recall"):
        values = [value for item in items if (value := item["metrics"].get(name)) is not None]
        metrics[name] = {"sum": sum(values), "n": len(values), "value": sum(values) / len(values) if values else None}

    rankings = {}
    for board in ("dense", "bm25", "rrf", "final"):
        observed = [item["ranking"][board] for item in items if board in item["ranking"]]
        rankings[board] = {"n": len(observed), **{metric: sum(row[metric] for row in observed) / len(observed)
                           for metric in ("recall@5", "recall@10", "mrr@5", "mrr@10", "ndcg@5", "ndcg@10")}} if observed else {"n": 0}
    security = Counter()
    for item in items:
        for name, value in item["security"].items():
            if value is not None:
                security[name] += value

    return {"score_version": SCORE_VERSION, "trace_version": TRACE_VERSION, "observed": len(items),
            "complete_traces": sum(item["complete"] for item in items),
            "claim_denominators": {name: {"numerator": sum(num for num, _ in pairs), "denominator": sum(den for _, den in pairs)}
                                   for name in CLAIM_METRICS
                                   if (pairs := [item["claim_units"][name] for item in items if name in item["claim_units"]])},
            "attempt_metrics": metrics, "ranking_metrics": rankings, "security": dict(security),
            "latency_ms": {kind: percentiles(item["performance"][kind] for item in items)
                           for kind in ("client_duration_ms", "retrieval_duration_ms")},
            "usage": {stage: {key: {"sum": sum(values), "n": len(values)} for key in ("calls", "input_tokens", "output_tokens")
                              if (values := [item["performance"]["usage"][stage][key] for item in items
                                             if item["performance"]["usage"][stage][key] is not None])}
                      for stage in USAGE_STAGES},
            "task_cost": None, "cost_status": "NO_APPROVED_RATE_CARD"}
