"""Measure a top-five reranking arm as a permutation of a captured RRF pool."""

from collections import Counter
from copy import deepcopy
from hashlib import sha256
import json
from math import ceil, log2
import os
from time import perf_counter
from urllib.request import urlopen

from httpx import TransportError
from ollama import ResponseError

from app.ai_client import rerank_document_hits


PREFIX = 5
TARGET_FAMILIES = ("f02", "lab-stock", "order-flow")
ARMS = ("rrf", "rerank")


def permute(question, pool, rank=rerank_document_hits):
    if len(pool) < 2:
        return pool, "skipped", 0.0
    prefix = pool[:PREFIX]
    before = {hit["point_id"]: hit for hit in prefix}
    started = perf_counter()
    try:
        ranked = rank(question, deepcopy(prefix), timeout_seconds=15.0)
        order = [hit["point_id"] for hit in ranked]
        if len(order) != len(prefix) or set(order) != set(before):
            raise ValueError("result is not a permutation of the RRF prefix")
        result, status = [before[key] for key in order] + pool[PREFIX:], "valid"
    except (ResponseError, TransportError, ConnectionError, TimeoutError):
        result, status = pool, "unavailable"
    except (ValueError, TypeError, KeyError):
        result, status = pool, "invalid"
    return result, status, (perf_counter() - started) * 1000


def score(pool, anchors):
    ranks = [next((i for i, hit in enumerate(pool, 1) if hit["point_id"] in anchor["point_ids"]), None)
             for anchor in anchors]
    metrics = {"gold_ranks": ranks}
    if ranks:
        for k in (5, 10):
            within = [rank for rank in ranks if rank is not None and rank <= k]
            ideal = sum(1 / log2(i + 1) for i in range(1, min(len(anchors), k) + 1))
            metrics[f"recall@{k}"] = len(within) / len(anchors)
            metrics[f"ndcg@{k}"] = sum(1 / log2(i + 1) for i in set(within)) / ideal
            metrics[f"mrr@{k}"] = 1 / min(within) if within else 0.0
    return metrics


def p95(values):
    return round(sorted(values)[ceil(len(values) * .95) - 1], 3) if values else None


def score_case(row):
    pool = row["children"]
    ids = [hit["point_id"] for hit in pool]
    assert len(ids) == len(set(ids))
    snapshot = sha256(json.dumps(pool, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()
    trials = []
    for _ in range(2):
        result, status, wall = permute(row["effective_query"], pool)
        assert {hit["point_id"] for hit in result} == set(ids) and len(result) == len(pool)
        assert result[PREFIX:] == pool[PREFIX:]
        assert all(hit == pool[ids.index(hit["point_id"])] for hit in result)
        trials.append({"status": status, "wall_ms": wall, "point_ids": [hit["point_id"] for hit in result],
                       "scores": score(result, row["anchors"])})
    info = {key: value for key, value in row.items() if key != "children"}
    return {**info, "frozen_pool_sha256": snapshot,
            "rrf": {"point_ids": ids, "scores": score(pool, row["anchors"])},
            "rerank_trials": trials, "candidates": pool}


def aggregate(rows):
    evidence = [row for row in rows if row["anchors"]]
    keys = [f"{metric}@{k}" for k in (5, 10) for metric in ("recall", "ndcg", "mrr")]
    results = {}
    for arm in ARMS:
        timings, scored = [], []
        for row in rows:
            if arm == "rrf":
                timings.extend(row["warm_ms"])
                if row["anchors"]:
                    scored.append(row["rrf"]["scores"])
            else:
                timings.extend(retrieval + trial["wall_ms"] for retrieval, trial in zip(row["warm_ms"], row["rerank_trials"]))
                if row["anchors"]:
                    scored.extend(trial["scores"] for trial in row["rerank_trials"])
        results[arm] = {"p95_ms": p95(timings), "timed_samples": len(timings),
                        **{key: round(sum(entry[key] for entry in scored) / len(scored), 5) if scored else None
                           for key in keys}}
    outcomes = Counter(trial["status"] for row in rows for trial in row["rerank_trials"])
    calls = sum(outcomes[status] for status in ("valid", "invalid", "unavailable"))
    return {"cases": len(rows), "evidence_cases": len(evidence), "calls": calls, "outcomes": dict(outcomes), **results}


def compare_gates(splits, groups, baseline, meta):
    holdout = splits["holdout"]
    frozen = baseline["splits"]["holdout"]["ranked"]["rrf"]
    base, candidate = holdout["rrf"], holdout["rerank"]
    no_regression = lambda left, right: all(left[key] >= right[key] for key in ("recall@10", "ndcg@10"))
    improved_groups = [group["family"] for group in groups if group["split"] == "holdout"
                       and group["family"] in TARGET_FAMILIES and group["evidence_cases"]
                       and group["rerank"]["ndcg@10"] > group["rrf"]["ndcg@10"]]
    maximum = baseline["warm_retrieval_budget_ms"]
    return {"frozen_baseline_holdout": {key: frozen[key] for key in ("recall@10", "ndcg@10")},
            "max_p95_ms": maximum,
            "integrated_rrf_no_regression": no_regression(base, frozen),
            "rerank_no_regression_vs_integrated_rrf": no_regression(candidate, base),
            "holdout_target_groups_improved": improved_groups,
            "scope_pass": meta["scope_violations"] == 0,
            "rerank_latency_pass": candidate["p95_ms"] <= maximum}


def run_comparison(work, base, model, expected_digest, model_bytes, baseline):
    with urlopen(f"{base}/api/tags", timeout=5) as reply:
        installed = [item for item in json.load(reply)["models"] if item["name"] == model]
    assert len(installed) == 1 and installed[0]["digest"] == expected_digest
    os.environ["ORDERFLOW_RERANK_BASE_URL"] = base
    os.environ["ORDERFLOW_MODEL_NAME"] = model
    os.environ["ORDERFLOW_MODEL_TIMEOUT_SECONDS"] = "15"
    rows = json.loads((work / "pool.json").read_bytes())
    warmup = next(row for row in rows if row["split"] == "dev" and len(row["children"]) > 1)
    _, status, warm_ms = permute(warmup["effective_query"], warmup["children"])
    print(f"reranker warmed: {status}, {warm_ms:.1f} ms", flush=True)
    results = []
    for row in rows:
        results.append(score_case(row))
        print(f"{row['id']}: {' / '.join(t['status'] for t in results[-1]['rerank_trials'])}", flush=True)
    with urlopen(f"{base}/api/ps", timeout=5) as reply:
        resident = next((item for item in json.load(reply)["models"] if item["name"] == model), {})
    totals = aggregate(results)
    splits = {split: aggregate([row for row in results if row["split"] == split]) for split in ("dev", "holdout")}
    groups = [{"split": split, "family": family,
               **aggregate([row for row in results if (row["split"], row["family"]) == (split, family)])}
              for split, family in sorted({(row["split"], row["family"]) for row in results})]
    meta = json.loads((work / "retrieval.json").read_bytes())
    gates = compare_gates(splits, groups, baseline, meta)
    accept = (gates["rerank_no_regression_vs_integrated_rrf"] and bool(gates["holdout_target_groups_improved"])
              and gates["scope_pass"] and gates["rerank_latency_pass"])
    summary = {**meta, "all": totals, "splits": splits, "groups": groups, "gates": gates,
               "enable_reranker_by_default": accept,
               "reranker": {"model": model, "digest": expected_digest, "artifact_bytes": model_bytes,
                            "warmup_ms": warm_ms, "warmup_status": status, "resident_bytes": resident.get("size"),
                            "resident_vram_bytes": resident.get("size_vram"), "trials_per_case": 2,
                            "identical_order_trials": sum(row["rerank_trials"][0]["point_ids"] ==
                                                          row["rerank_trials"][1]["point_ids"] for row in results)}}
    (work / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (work / "cases.jsonl").write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in results),
                                     encoding="utf-8")
    print(json.dumps({"holdout": splits["holdout"], "gates": gates, "default": accept}, ensure_ascii=False), flush=True)
