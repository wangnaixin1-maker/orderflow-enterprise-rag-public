"""Compare common case results with explicit coverage and score-version checks."""
from hashlib import sha256

from app.evals.artifact_history import HistoryError, read_bytes, read_json


def identity(row):
    return row.get("case_id"), row.get("case_revision"), row.get("transport")


def index_cases(rows):
    indexed = {}
    for row in rows:
        key = identity(row)
        if key[2] not in {"sync", "sse"}:
            continue
        if not isinstance(key[0], str) or type(key[1]) is not int or row.get("status") not in {
                "PASS", "FAIL", "UNSCORABLE", "INFRA_ERROR"}:
            raise ValueError("invalid case identity or verdict")
        if key in indexed:
            raise ValueError("duplicate case and transport")
        indexed[key] = row
    return indexed


def contract_inputs(manifest):
    profile = manifest.get("retrieval", {}).get("profile", {})
    return {"source": manifest.get("source_sha256"), "model": manifest.get("model"),
            "mysql": manifest.get("mysql_version"), "qdrant": manifest.get("qdrant_version"),
            "migration": manifest.get("migration"), "docker": manifest.get("docker_version"),
            "profile": {key: value for key, value in profile.items() if key != "collection_name"}}


def compare(run_id, manifest, rows, metrics, reference):
    result = {"eval_run_id": run_id, "status": "NO_BASELINE", "compared": 0}
    if reference is None:
        return result
    try:
        source = read_bytes(reference / "manifest.json")
        cases = read_bytes(reference / "cases.jsonl")
        previous = read_json(source)
        before = index_cases(read_json(line) for line in cases.splitlines() if line)
        after = index_cases(rows)
        previous_id = previous["eval_run_id"]
        if any(row.get("eval_run_id") != previous_id for row in before.values()):
            raise ValueError("baseline case journal does not match its manifest")
    except HistoryError as error:
        return {**result, "status": "INCOMPARABLE", "reason": str(error)}
    except (ValueError, TypeError, KeyError, AttributeError):
        return {**result, "status": "INCOMPARABLE", "reason": "INVALID_REFERENCE"}

    result.update(reference_run_id=previous_id, reference_manifest_sha256=sha256(source).hexdigest(),
                  reference_cases_sha256=sha256(cases).hexdigest())
    if manifest.get("dataset_sha256") != previous.get("dataset_sha256") or contract_inputs(manifest) != contract_inputs(previous):
        return {**result, "status": "INCOMPARABLE", "reason": "DATASET_OR_RUNTIME_MISMATCH"}

    common = before.keys() & after.keys()
    case_diffs = []
    for key in sorted(common):
        prior = before[key]
        current = after[key]
        quality = ("publication_status", "actual_claims", "actual_missing_fields", "citation_valid", "history_consistent")
        case_diffs.append({"case_id": key[0], "revision": key[1], "transport": key[2],
                           "before": prior["status"], "after": current["status"],
                           "released_answer_matches": all(prior.get(name) == current.get(name) for name in quality)
                           if prior["status"] == current["status"] == "PASS" else None})
    result.update(compared=len(common), cases=case_diffs,
                  added=sorted(after.keys() - before.keys()), removed=sorted(before.keys() - after.keys()))
    if not common:
        return {**result, "status": "INCOMPARABLE", "reason": "NO_COMMON_CASES"}

    result["status"] = "COMMON_CASES_ONLY"
    result["metric_deltas"] = None
    if (manifest.get("score_version") != previous.get("score_version")
            or manifest.get("scoring_code_sha256") != previous.get("scoring_code_sha256")):
        return {**result, "metric_comparison": "SCORER_VERSION_MISMATCH"}
    if before.keys() != after.keys():
        return {**result, "metric_comparison": "CASE_COVERAGE_MISMATCH"}
    try:
        prior = read_json(read_bytes(reference / "metrics.json"))
        if (prior["eval_run_id"] != previous_id or prior["score_version"] != metrics["score_version"]
                or not isinstance(prior.get("attempt_metrics"), dict)):
            raise ValueError("metrics do not match reference")
    except HistoryError as error:
        return {**result, "metric_comparison": str(error)}
    except (ValueError, TypeError, KeyError):
        return {**result, "metric_comparison": "INVALID_REFERENCE_METRICS"}
    # Only compare quality rates with equal measured denominators. Timing is
    # reported per run until a repeatable hardware/warmth protocol is approved.
    deltas = {}
    for name, current in metrics["attempt_metrics"].items():
        old = prior["attempt_metrics"].get(name, {})
        if (isinstance(old, dict) and current["n"] and current["n"] == old.get("n")
                and type(old.get("value")) in (int, float)):
            deltas[name] = round(current["value"] - old["value"], 6)
    return {**result, "metric_comparison": "QUALITY_RATES_ONLY", "metric_deltas": deltas}
