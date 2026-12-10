"""Compare live M1 retrieval branches and read the frozen evaluation summaries."""

from hashlib import sha256
import json
from math import isfinite
import os
from pathlib import Path
from time import perf_counter
from urllib.parse import urlsplit

from fastapi import HTTPException
from httpx import TransportError
from ollama import ResponseError
from qdrant_client.http.exceptions import ApiException
from sqlalchemy.orm import Session

from app.ai_client import rerank_document_hits
from app.evals.public_evaluations import read_catalog
from app.m1_access import resolve_search_scope
from app.m1_retrieval import _digests, _eligible, _retrieve, published_scope
from app.m4_final_retrieval import published_payload


ROOT = Path(__file__).resolve().parents[1] / "exports"
M6_REPORTS = ("m6_00_baseline", "m6_01_excerpt", "m6_02_continuation", "m6_03_observability",
              "m6_final_acceptance", "m6_workspace_recheck")


def _rerank(question, pool, rank):
    if len(pool) < 2:
        return pool, "SKIPPED"
    prefix = {hit["point_id"]: hit for hit in pool[:5]}
    inputs = [{"point_id": key, "text": hit["text"]} for key, hit in prefix.items()]
    try:
        url = urlsplit(os.getenv("ORDERFLOW_RERANK_BASE_URL", "http://127.0.0.1:11434"))
        if url.scheme != "http" or url.hostname not in {"127.0.0.1", "::1"} or url.username is not None:
            return pool, "UNAVAILABLE"
        proposed = rank(question, inputs, timeout_seconds=15.0)
        order = [entry["point_id"] for entry in proposed]
        if len(order) != len(prefix) or set(order) != set(prefix):
            return pool, "INVALID"
    except (ResponseError, TransportError, OSError):
        return pool, "UNAVAILABLE"
    except (ValueError, TypeError, KeyError):
        return pool, "INVALID"
    return [prefix[key] for key in order] + pool[5:], "APPLIED"


def compare_retrieval(engine, client, profile, embed, user_id, organization_id, library_id, question, limit,
                      *, use_rerank=False):
    def snapshot():
        with Session(engine) as session:
            scope = resolve_search_scope(session, user_id, organization_id, knowledge_base_ids=(library_id,))
            return published_scope(session, profile, scope)

    started = perf_counter()
    generations = snapshot()
    branches = {"dense": [], "bm25": [], "rrf": []}
    terms = ()
    if generations:
        try:
            branches, terms = _retrieve(client, profile, organization_id, generations, question, embed(question),
                                        limit=limit, compare=True)
        except (ValueError, RuntimeError, TransportError, ResponseError, ApiException, OSError):
            raise HTTPException(503, "DEPENDENCY_ERROR") from None

    def check_candidates():
        current = snapshot()
        points = _digests(current)
        for hits in branches.values():
            if any(not _eligible(published_payload(hit), hit["point_id"], current, points) for hit in hits):
                raise HTTPException(409, "SOURCE_CHANGED")

    check_candidates()
    status = "NOT_RUN"
    if use_rerank:
        branches["rerank"], status = _rerank(question, branches["rrf"], rerank_document_hits)
        check_candidates()
    keys = ("document_id", "document_version_id", "index_run_id", "chunk_id", "parent_chunk_id", "source_locator")
    public = {
        branch: [{**{key: hit[key] for key in keys}, "text": hit["text"][:600], "rank": position,
                  "score": hit.get("rrf_score") if branch in {"rrf", "rerank"} else hit["score"]}
                 for position, hit in enumerate(hits, 1)]
        for branch, hits in branches.items()
    }
    return {"branches": public, "identifiers": list(terms), "rerank_status": status,
            "duration_ms": round((perf_counter() - started) * 1000, 2)}


def _read_report(key):
    root = ROOT / key
    try:
        raw = (root / "summary.json").read_bytes()
        if len(raw) > 512 * 1024:
            return None
        freeze = json.loads((root / "freeze.json").read_bytes())
        frozen = freeze.get("evidence_sha256") or freeze.get("outputs_sha256") or {}
        if frozen.get("summary.json") != sha256(raw).hexdigest():
            return None
        return json.loads(raw)
    except (ValueError, OSError, TypeError):
        return None


def _numbers(data, keys):
    return {key: number for key in keys if type(number := data.get(key)) in {int, float} and isfinite(number)}


def evaluation_history():
    runs = []
    for key in M6_REPORTS:
        report = _read_report(key)
        if report is None:
            continue
        metrics = _numbers(report, ("cases", "quality_pass", "scope_violations", "ranked_gold_first",
                                   "ranked_gold_total", "real_model_calls"))
        metrics.update(_numbers(report.get("groups", {}).get("business", {}), ("proofs_correct", "proofs_expected")))
        if latency := _numbers(report.get("latency", {}).get("http", {}), ("p95_ms",)):
            metrics["http_p95_ms"] = latency["p95_ms"]
        runs.append({"id": key, "family": "M6", "metrics": metrics})
    for key, variants in (("m4_00_baseline", ("dense", "bm25", "rrf")), ("m4_05_final", ("rrf", "rerank"))):
        if (report := _read_report(key)) is None:
            continue
        overall = report.get("all", {})
        branches = overall.get("ranked", overall)
        for variant in variants:
            metrics = _numbers(overall, ("cases", "evidence_cases"))
            metrics.update(_numbers(branches.get(variant, {}), ("recall@10", "ndcg@10", "mrr@10", "p95_ms")))
            runs.append({"id": key + "_" + variant, "family": "M4", "metrics": metrics})
    if (report := _read_report("m5_05_final_acceptance")) is not None:
        metrics = _numbers(report, ("qualification_violations", "real_model_calls", "verified_holdout_locations", "expected_holdout_locations"))
        metrics["cases"] = sum(state["n"] for state in report.get("holdout_states", {}).values())
        metrics["quality_pass"] = sum(state["passed"] for state in report.get("holdout_states", {}).values())
        runs.append({"id": "m5_05_final_acceptance", "family": "M5", "metrics": metrics})
    return [*runs, *read_catalog(ROOT / "ce03_public_report_catalog.json", os.getenv("ORDERFLOW_CE03_CATALOG_SHA256"))]
