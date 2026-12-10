"""Rank two branches inside a current SQL publication scope."""

from collections.abc import Sequence
from math import isfinite

from qdrant_client import models

from app import m3_index_publication as publication
from app.m3_index_lifecycle import _digest
from app.m4_lexical import CHUNKER_VERSION, ID_FIELD, _match, _round_robin, _scoped_generations, identifier_terms


BRANCHES = ("dense", "bm25")
RRF_K = 60


def _point_key(hit):
    return hit["document_version_id"], hit["index_run_id"], hit["point_id"]


def fuse_branches(dense, bm25, limit):
    """Give an eligible point one rank and one contribution per branch."""
    ranked, fused = {}, {}
    for mode, hits in (("dense", dense), ("bm25", bm25)):
        ordered = sorted(hits, key=lambda hit: (-hit["score"], hit["chunk_id"], hit["point_id"]))
        unique = {}
        for hit in ordered:
            unique.setdefault(_point_key(hit), hit)
        ranked[mode] = list(unique.values())
        for rank, (identity, hit) in enumerate(unique.items(), 1):
            if identity not in fused:
                fused[identity] = {**hit, "dense_rank": None, "bm25_rank": None,
                                   "dense_score": None, "bm25_score": None, "rrf_score": 0.0}
            entry = fused[identity]
            entry[f"{mode}_rank"] = rank
            entry[f"{mode}_score"] = hit["score"]
            entry["rrf_score"] += 1 / (RRF_K + rank)
    ranked["rrf"] = sorted(fused.values(), key=lambda hit: (
        -hit["rrf_score"], hit["chunk_id"], hit["point_id"],
    ))[:limit]
    return ranked


def _snapshot(engine, user_id, profile, version_ids):
    return {(entry.version_id, entry.run_id): entry.point_digests
            for entry in _scoped_generations(engine, user_id, profile, version_ids)}


def _eligible_payload(payload, point_id, scope, user_id):
    if not isinstance(payload, dict) or type(payload.get("user_id")) is not int or payload["user_id"] != user_id:
        return False
    version, run = payload.get("document_version_id"), payload.get("index_run_id")
    if type(version) is not int or type(run) is not int:
        return False
    digests = scope.get((version, run))
    return digests is not None and digests.get(point_id) == _digest(payload)


def _requests(terms, scope, user_id, question, vector, limit):
    pairs = [models.Filter(must=[_match("document_version_id", version), _match("index_run_id", run)])
             for version, run in sorted(scope)]
    requests, slots = [], []
    for code in terms:
        required = [_match("user_id", user_id)]
        if code is not None:
            required.append(_match(ID_FIELD, code))
        condition = models.Filter(must=required, should=pairs)
        for mode, query, using in (("dense", list(vector), None),
                                   ("bm25", models.TextQuery(text=question), "text")):
            requests.append(models.QueryRequest(query=query, using=using, filter=condition, limit=limit,
                                                with_payload=True))
            slots.append((code, mode))
    return requests, slots


def search_fused(engine, client, profile, user_id, question, query_vector, *,
                 version_ids=None, limit=20):
    """Use the M4-01 identifier contract and revalidate the fused evidence."""
    if profile.chunker_version != CHUNKER_VERSION or type(limit) is not int or not 1 <= limit <= 20:
        raise ValueError("invalid fusion profile or limit")
    if not isinstance(question, str) or not question.strip():
        raise ValueError("a nonempty question is required")
    normalized = question.strip()
    terms = identifier_terms(normalized)
    lanes = terms or (None,)
    scope = _snapshot(engine, user_id, profile, version_ids)
    if not scope:
        return {
            "dense": [], "bm25": [], "rrf": [], "by_identifier": {code: [] for code in terms},
            "missing_identifiers": list(terms), "discarded_before_fusion": 0, "discarded_on_recheck": 0,
        }
    if not isinstance(query_vector, Sequence) or not publication._vector_valid(list(query_vector), profile.dimension):
        raise ValueError("invalid query vector for the selected publication profile")
    requests, slots = _requests(lanes, scope, user_id, normalized, query_vector, limit)
    responses = client.query_batch_points(profile.collection_name, requests=requests)
    if len(responses) != len(slots):
        raise RuntimeError("Qdrant returned a mismatched query batch")

    grouped = {code: {mode: [] for mode in BRANCHES} for code in lanes}
    raw, rejected = {}, 0
    for response, (code, mode) in zip(responses, slots, strict=True):
        for hit in response.points:
            point_id = str(hit.id)
            payload = hit.payload
            if not isfinite(hit.score) or not _eligible_payload(payload, point_id, scope, user_id):
                rejected += 1
                continue
            if code is not None:
                identifiers = payload.get(ID_FIELD)
                if not isinstance(identifiers, list) or code not in identifiers:
                    rejected += 1
                    continue
            entry = {**payload, "point_id": point_id, "score": hit.score}
            grouped[code][mode].append(entry)
            raw[_point_key(entry)] = payload

    fused = {code: fuse_branches(**hit_lists, limit=limit) for code, hit_lists in grouped.items()}
    current = _snapshot(engine, user_id, profile, version_ids)
    eligible = {key for key, payload in raw.items() if _eligible_payload(payload, key[2], current, user_id)}
    for results in fused.values():
        for mode, hits in results.items():
            results[mode] = [hit for hit in hits if _point_key(hit) in eligible]
    return {
        mode: _round_robin([results[mode] for results in fused.values()], limit)
        for mode in (*BRANCHES, "rrf")
    } | {
        "by_identifier": {code: fused[code]["rrf"] for code in terms},
        "missing_identifiers": [code for code in terms if not fused[code]["rrf"]],
        "discarded_before_fusion": rejected,
        "discarded_on_recheck": len(raw) - len(eligible),
    }
