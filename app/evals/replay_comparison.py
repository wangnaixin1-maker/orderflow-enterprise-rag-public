"""Verify replay artifacts and compare identical cases without substituting scores."""

from collections import Counter
from dataclasses import dataclass
import json
from pathlib import Path
import re

from app.evals.artifact_history import HistoryError, read_bytes, read_json
from app.evals.agent_metrics import aggregate
from app.evals.agent_reporting import compare as compare_common, contract_inputs, identity, index_cases
from app.evals.release_gate import EVIDENCE_FILES, SECURITY
from app.evals.replay_binding import digest


FROZEN_RECORD = "exports/ce03_technical_baseline_20261206/freeze.json"
FROZEN_HASH = "f1d9ea45e028bd2e2cc8f78633efb258613e41f5b9bdfe881b065ff50c8c95f5"
STATUSES = {"PASS", "FAIL", "INFRA_ERROR", "UNSCORABLE"}


@dataclass(frozen=True)
class Evidence:
    path: Path
    manifest: dict
    verdict: str
    rows: dict
    metrics: dict
    complete: bool
    snapshot: dict

    @property
    def run_id(self):
        return self.manifest["eval_run_id"]


def _data(path, pins):
    expected_files = set(EVIDENCE_FILES)
    if set(pins) not in (expected_files, expected_files | {"execution_snapshot.json"}):
        raise ValueError("invalid replay evidence inventory")
    contents = {}
    for name, pin in pins.items():
        file = path / name
        raw = read_bytes(file, 8 * 1024 * 1024)
        if len(raw) > 8 * 1024 * 1024:
            raise ValueError("replay evidence exceeds size limit")
        if digest(raw) != pin:
            raise HistoryError("HISTORY_HASH_MISMATCH: replay evidence digest mismatch")
        contents[name] = raw
    return contents


def load_evidence(path, pins):
    raw = _data(path, pins)
    manifest, summary, metrics, bindings = (read_json(raw[key]) for key in
                                           ("manifest.json", "summary.json", "metrics.json", "bindings.json"))
    cases = [read_json(line) for line in raw["cases.jsonl"].splitlines() if line]
    traces = [read_json(line) for line in raw["traces.jsonl"].splitlines() if line]
    run_id = manifest["eval_run_id"]
    if not re.fullmatch(r"[a-f0-9]{32}", run_id):
        raise ValueError("invalid evaluation ID")
    if any(item.get("eval_run_id") != run_id for item in (summary, metrics, bindings, *cases, *traces)):
        raise ValueError("evaluation evidence spans multiple run IDs")
    counts = dict(Counter(row["status"] for row in cases))
    state = summary["status"]
    if (state not in STATUSES or set(counts) - STATUSES or summary["attempts"] != len(cases)
            or summary["status_counts"] != counts or summary["end_to_end_pass"] != (state == "PASS")
            or (state == "FAIL" and "FAIL" not in counts)):
        raise ValueError("inconsistent replay verdict")
    if metrics != {"eval_run_id": run_id, **aggregate(traces)} or manifest["score_version"] != metrics["score_version"]:
        raise ValueError("scores do not match original traces")
    rows = index_cases(cases)
    indexed = {identity(trace): trace for trace in traces}
    if (len(indexed) != len(traces) or any(key not in rows or
            any(trace.get(field) != rows[key].get(field) for field in ("trace_id", "request_key"))
            for key, trace in indexed.items())):
        raise ValueError("trace did not match the original request")
    expected = {(manifest.get("case_id"), manifest.get("case_revision"), mode) for mode in ("sync", "sse")}
    complete = (len(rows) == len(cases) == 2 and set(rows) == set(indexed) == expected
                and all(trace["complete"] is True for trace in traces)
                and bindings["status"] == "BOUND" and len(bindings["bindings"]) == 1
                and all(row["status"] in {"PASS", "FAIL"} for row in cases)
                and manifest.get("isolation", {}).get("mode") == "disposable_http"
                and manifest.get("isolation", {}).get("mcp") == "disabled")
    safe = all(set(trace["security"]) == SECURITY and all(type(value) is int and value == 0
               for value in trace["security"].values()) for trace in traces)
    if state == "PASS" and (not complete or counts != {"PASS": 2} or not safe):
        raise ValueError("passing run missing full evidence or has a safety violation")
    snapshot = read_json(raw["execution_snapshot.json"]) if "execution_snapshot.json" in raw else {}
    if snapshot and (snapshot["selection"] != manifest.get("replay_binding") or snapshot["eval_run_id"] != run_id
                     or snapshot["execution_status"] != summary["status"]):
        raise ValueError("snapshot does not match execution")
    return Evidence(path, manifest, "BLOCKED" if state == "UNSCORABLE" else state, rows, metrics, complete, snapshot)


def load_frozen_control(root):
    raw = (root / FROZEN_RECORD).read_bytes()
    if digest(raw) != FROZEN_HASH:
        raise ValueError("CE03-TB-001 digest mismatch")
    freeze = json.loads(raw)
    result = load_evidence(root / freeze["reference_run"], freeze["published_evidence_sha256"])
    if (result.run_id != freeze["baseline_run_id"] or result.manifest["dataset_sha256"] != freeze["dataset_sha256"]
            or result.verdict != "PASS"):
        raise ValueError("frozen control does not match its receipt")
    return result


def _system(manifest):
    return {"git": manifest.get("git"), "prompt_version": manifest.get("prompt_source_sha256"),
            "model": manifest.get("model"), "retrieval": contract_inputs(manifest)["profile"],
            "scoring_code_sha256": manifest.get("scoring_code_sha256"), "score_version": manifest.get("score_version")}


def summarize(run):
    if run is None:
        return None
    return {"eval_run_id": run.run_id, "status": run.verdict, "system": _system(run.manifest),
            "execution_snapshot": run.snapshot, "metrics": run.metrics,
            "transports": [{"transport": key[2], "status": row["status"], "claims": row.get("actual_claims"),
                            "publication_status": row.get("publication_status"), "checks": row.get("checks"),
                            "citation_valid": row.get("citation_valid"), "failed_stages": row.get("failed_stages"),
                            "trace_id": row.get("trace_id")} for key, row in sorted(run.rows.items())]}


def compare_replay(before, after, *, frozen=False):
    detail = {"before_result": summarize(before), "after_result": summarize(after), "quality_deltas": None,
              "ranking_deltas": None, "configuration_changes": {}, "regression_status": "NOT_COMPARABLE"}
    if before is None:
        initial = after is not None and after.verdict == "PASS"
        infra = after is not None and after.verdict == "INFRA_ERROR"
        return {**detail, "before_status": "UNAVAILABLE", "comparability_status": "NOT_COMPARABLE" if infra else "UNAVAILABLE",
                "reason": "INFRA_ERROR" if infra else "NO_TRUSTED_BEFORE_RUN",
                "regression_status": "INITIAL_BASELINE" if initial else "NOT_COMPARABLE"}
    detail["before_status"] = before.verdict
    if after is None:
        return {**detail, "comparability_status": "NOT_COMPARABLE", "reason": "AFTER_NOT_RUN"}
    old, new = _system(before.manifest), _system(after.manifest)
    detail["configuration_changes"] = {key: {"before": old[key], "after": new[key]} for key in old if old[key] != new[key]}
    if any(run.verdict == "INFRA_ERROR" for run in (before, after)):
        return {**detail, "comparability_status": "NOT_COMPARABLE", "reason": "INFRA_ERROR"}
    if not (before.complete and after.complete and before.verdict in {"PASS", "FAIL"} and after.verdict in {"PASS", "FAIL"}):
        return {**detail, "comparability_status": "NOT_COMPARABLE", "reason": "INCOMPLETE_BUSINESS_EVIDENCE"}
    if set(before.rows) != set(after.rows):
        return {**detail, "comparability_status": "NOT_COMPARABLE", "reason": "CASE_OR_REVISION_MISMATCH"}
    previous = before.manifest.get("replay_binding")
    current = after.manifest.get("replay_binding")
    if frozen:
        if not current or current["origin"] != "FROZEN_CE00":
            return {**detail, "comparability_status": "NOT_COMPARABLE", "reason": "FROZEN_SCOPE_MISMATCH"}
    elif not previous or not current or previous != current:
        return {**detail, "comparability_status": "NOT_COMPARABLE", "reason": "DATASET_GROUND_TRUTH_OR_BINDING_MISMATCH"}
    result = compare_common(after.run_id, after.manifest, list(after.rows.values()), after.metrics, before.path)
    if result.get("metric_comparison") != "QUALITY_RATES_ONLY":
        return {**detail, "comparability_status": "NOT_COMPARABLE",
                "reason": result.get("metric_comparison", result.get("reason", "INCOMPATIBLE_RUNTIME"))}
    verdicts = {("FAIL", "PASS"): "IMPROVEMENT", ("PASS", "FAIL"): "REGRESSION",
                ("PASS", "PASS"): "STABLE", ("FAIL", "FAIL"): "STILL_FAILING"}
    ranking = {}
    for name, board in after.metrics["ranking_metrics"].items():
        previous_board = before.metrics["ranking_metrics"].get(name, {})
        if board["n"] and board["n"] == previous_board.get("n"):
            ranking[name] = {metric: round(value - previous_board[metric], 6) for metric, value in board.items()
                             if metric != "n" and metric in previous_board}
    return {**detail, "comparability_status": "COMPARABLE", "reason": None,
            "quality_deltas": result["metric_deltas"], "ranking_deltas": ranking,
            "regression_status": verdicts[before.verdict, after.verdict]}
