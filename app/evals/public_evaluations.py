"""WorkBench projection for digest-pinned CE-03 reports."""
from hashlib import sha256
import json
from math import isfinite
from pathlib import Path
import re


SCHEMA = "ce03-public-v1"
METRICS = frozenset({"cases", "quality_pass", "complete_traces", "scope_violations", "real_model_calls",
                     "http_p95_ms", "ndcg@10", "recall@10", "mrr@10"})
REPORT_ID = re.compile(r"^ce03-[0-9]{8}-[0-9]{4}$")
SHA = re.compile(r"^[a-f0-9]{64}$")


def read_catalog(path: Path, pin: str | None):
    if not pin or not SHA.fullmatch(pin):
        return []
    try:
        if path.is_symlink():
            return []
        with path.open("rb") as stream:
            raw = stream.read(128 * 1024 + 1)
        if len(raw) > 128 * 1024 or sha256(raw).hexdigest() != pin:
            return []
        catalog = json.loads(raw)
        if set(catalog) != {"schema", "entries"} or catalog["schema"] != SCHEMA:
            return []
        rows = catalog["entries"]
        if not isinstance(rows, list) or len(rows) > 90:
            return []
        validated = []
        seen = set()
        for entry in rows:
            if set(entry) != {"id", "metrics"} or not REPORT_ID.fullmatch(entry["id"]) or entry["id"] in seen:
                return []
            seen.add(entry["id"])
            metrics = entry["metrics"]
            if (not isinstance(metrics, dict) or not set(metrics) <= METRICS
                    or not all(type(value) in (int, float) and isfinite(value) and value >= 0 for value in metrics.values())
                    or not all(type(metrics.get(key)) is int for key in ("cases", "quality_pass", "complete_traces"))):
                return []
            if not 0 <= metrics["quality_pass"] <= metrics["cases"] or not 0 <= metrics["complete_traces"] <= metrics["cases"]:
                return []
            validated.append({"id": entry["id"], "family": "CE-03", "metrics": metrics})
        return sorted(validated, key=lambda item: item["id"], reverse=True)
    except (AttributeError, OSError, TypeError, ValueError, OverflowError):
        return []
