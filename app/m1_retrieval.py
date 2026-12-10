"""Retrieve and assemble evidence using an organization-bound SearchScope."""

from collections import Counter
from dataclasses import dataclass
from math import isfinite
from uuid import uuid4

from qdrant_client import models
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.document_models import DocumentVersion
from app.m1_access import IndexScope, scope_documents
from app.m3_index_models import IndexDispatch
from app.m3_index_publication import _vector_valid, published_generations
from app.m4_final_retrieval import published_payload
from app.m4_fusion import BRANCHES, _eligible_payload, fuse_branches
from app.m4_lexical import ID_FIELD, _match, _round_robin, identifier_terms
from app.m4_parent_child import DEFAULT_CONTEXT_BYTES, _expand, _find_structural_evidence, _parent_key
from app.m5_claim_answer import _requested_fields
from app.m5_evidence_package import (
    DEFAULT_BACKGROUND_BYTES, DEFAULT_PAYLOAD_BYTES, EvidencePackage, ParentBackground, _build_items, _payload, _wire,
)


CANDIDATE_LIMIT = 10


@dataclass(frozen=True)
class Generation:
    document_id: int
    organization_id: int
    knowledge_base_id: int
    uploader_id: int
    points: dict[str, str]


def published_scope(session, profile, scope):
    documents = {row.document_id: row for row in scope_documents(session, scope)}
    if not documents:
        return {}
    versions = dict(session.execute(select(DocumentVersion.id, DocumentVersion.document_id)
                                    .where(DocumentVersion.document_id.in_(documents))).all())
    intents = {run_id: (org, library, doc) for run_id, org, library, doc in session.execute(
        select(IndexDispatch.run_id, IndexScope.organization_id, IndexScope.knowledge_base_id, IndexScope.document_id)
        .join(IndexScope, IndexScope.request_id == IndexDispatch.request_id)
        .where(IndexScope.organization_id == scope.organization_id, IndexScope.document_id.in_(documents)),
    )}
    result = {}
    for uploader in {row.user_id for row in documents.values()}:
        for generation in published_generations(session.connection(), uploader):
            doc = documents.get(versions.get(generation.version_id))
            if (doc is not None and doc.user_id == uploader and generation.profile == profile
                    and intents.get(generation.run_id) == (doc.organization_id, doc.knowledge_base_id, doc.document_id)):
                result[(generation.version_id, generation.run_id)] = Generation(
                    doc.document_id, doc.organization_id, doc.knowledge_base_id, uploader, generation.point_digests,
                )
    return result


def build_retrieval_filter(organization_id, generations, *, identifier=None):
    if not generations:
        raise ValueError("cannot build a query for an empty publication scope")
    required = [_match("organization_id", organization_id)]
    if identifier is not None:
        required.append(_match(ID_FIELD, identifier))
    pairs = [models.Filter(must=[_match("knowledge_base_id", entry.knowledge_base_id),
                                 _match("document_id", entry.document_id), _match("document_version_id", version),
                                 _match("index_run_id", run)]) for (version, run), entry in sorted(generations.items())]
    return models.Filter(must=required, should=pairs)


def _digests(generations):
    return {key: entry.points for key, entry in generations.items()}


def _eligible(payload, point, generations, digests):
    if not isinstance(payload, dict):
        return False
    version, run = payload.get("document_version_id"), payload.get("index_run_id")
    if type(version) is not int or type(run) is not int:
        return False
    entry = generations.get((version, run))
    return (entry is not None and payload.get("organization_id") == entry.organization_id
            and payload.get("knowledge_base_id") == entry.knowledge_base_id and payload.get("document_id") == entry.document_id
            and _eligible_payload(payload, point, digests, entry.uploader_id))


def _retrieve(client, profile, organization_id, generations, question, vector, *, limit=CANDIDATE_LIMIT,
              compare=False):
    if not _vector_valid(vector, profile.dimension):
        raise ValueError("invalid query vector")
    terms = identifier_terms(question)
    grouped = {code: {mode: [] for mode in BRANCHES} for code in terms or (None,)}
    requests, slots = [], []
    for code in grouped:
        condition = build_retrieval_filter(organization_id, generations, identifier=code)
        for mode, query, using in (("dense", list(vector), None), ("bm25", models.TextQuery(text=question), "text")):
            requests.append(models.QueryRequest(query=query, using=using, filter=condition, limit=limit, with_payload=True))
            slots.append((code, mode))
    responses = client.query_batch_points(profile.collection_name, requests=requests)
    if len(responses) != len(slots):
        raise RuntimeError("incomplete search batch")
    digests = _digests(generations)
    for (code, mode), response in zip(slots, responses, strict=True):
        for hit in response.points:
            point, payload = str(hit.id), hit.payload
            if (isfinite(hit.score) and _eligible(payload, point, generations, digests)
                    and (code is None or code in payload.get(ID_FIELD, ()))):
                grouped[code][mode].append({**payload, "point_id": point, "score": hit.score})
    lanes = [fuse_branches(**modes, limit=limit) for modes in grouped.values()]
    rrf = _round_robin([lane["rrf"] for lane in lanes], limit)
    if compare:
        return {**{branch: _round_robin([lane[branch] for lane in lanes], limit) for branch in BRANCHES},
                "rrf": rrf}, terms
    return rrf, terms


def _search(engine, client, root, profile, scope, question, embed, *, limit=CANDIDATE_LIMIT):
    if type(limit) is not int or not 1 <= limit <= CANDIDATE_LIMIT:
        raise ValueError("invalid scoped candidate limit")
    with Session(engine) as session:
        generations = published_scope(session, profile, scope)
    if not generations:
        return {"children": [], "parent_contexts": [], "structural_evidence": []}
    ranked, terms = _retrieve(client, profile, scope.organization_id, generations, question, embed(question), limit=limit)
    parents, _, batches = _expand(engine, root, ranked, DEFAULT_CONTEXT_BYTES, 4)
    tables = [hit for hit in ranked if any(part["kind"] == "table" for part in hit["source_slices"])]
    keys = {_parent_key(hit) for hit in tables}
    selected = None
    if len(keys) == 1 and not any(key not in keys and any(block["type"] == "table" for block in parent["blocks"])
                                  for key, parent in parents.items()):
        key, = keys
        uploader = generations[key[:2]].uploader_id
        selected = _find_structural_evidence(client, profile, question, terms, tables, parents, batches,
                                             _digests(generations), uploader)
    with Session(engine) as session:
        current = published_scope(session, profile, scope)
    points = _digests(current)
    children = [hit for hit in ranked if _eligible(published_payload(hit), hit["point_id"], current, points)]
    visible = {_parent_key(hit) for hit in children}
    structural = []
    if selected is not None:
        point, payload = selected
        if _parent_key(payload) in visible and _eligible(payload, point, current, points):
            reason = "last_continuation_row"
            structural.append({**payload, "point_id": point, "selection_reason": reason})
            if _requested_fields(question) == (("quantity",), ""):
                # Keep branch scores when the structural match was also retrieved by RRF.
                match = next((hit for hit in children if hit["point_id"] == point), structural[0])
                remaining = [hit for hit in children if hit["point_id"] != point]
                children = [{**match, "selection_reason": reason}, *remaining[:limit - 1]]
                visible = {_parent_key(hit) for hit in children}
    return {"children": children, "parent_contexts": [parent for key, parent in parents.items() if key in visible],
            "structural_evidence": structural}


def _package_items(engine, root, result, generations, omissions):
    owners = {entry.uploader_id for entry in generations.values()}
    points, items, parents = _digests(generations), [], {}
    ranking = {hit["point_id"]: index for index, hit in enumerate(result["children"], 1)}
    for uploader in owners:
        offered = {key: [hit for hit in result[key] if hit["user_id"] == uploader and
                         _eligible(published_payload(hit), hit["point_id"], generations, points)]
                   for key in ("children", "structural_evidence")}
        owned_items, owned_parents = _build_items(engine, root, offered, points, uploader, omissions)
        items.extend(item.model_copy(update={"retrieval_rank": ranking.get(item.source.point_id)}) for item in owned_items)
        parents.update(owned_parents)
    return sorted(items, key=lambda item: ("structural" not in item.retrieval_channels,
                                           item.retrieval_rank or 0)), parents


def _admit_items(question, request_id, items, current, omissions):
    selected = []
    for item in items:
        source = item.source
        entry = current.get((source.document_version_id, source.index_run_id))
        if entry is None or entry.points.get(source.point_id) != source.payload_sha256:
            omissions["source_changed"] += 1
            continue
        if len(selected) == 12:
            omissions["item_limit"] += 1
            break
        evidence = item.model_copy(update={"evidence_id": f"E-{request_id}-{len(selected) + 1}"})
        if len(_wire(_payload(question, (*selected, evidence), ()))) <= DEFAULT_PAYLOAD_BYTES:
            selected.append(evidence)
        else:
            omissions["evidence_budget"] += 1
    return tuple(selected)


def search_evidence(engine, client, root, profile, scope, question, embed, *, review_ranking=None):
    result = _search(engine, client, root, profile, scope, question, embed)
    omissions, request_id = Counter(), uuid4().hex
    with Session(engine) as session:
        generations = published_scope(session, profile, scope)
    items, parents = _package_items(engine, root, result, generations, omissions)
    with Session(engine) as session:
        current = published_scope(session, profile, scope)
    if review_ranking is not None:
        digests = _digests(current)
        for rank, hit in enumerate(result["children"], 1):
            point, version, run = hit["point_id"], hit["document_version_id"], hit["index_run_id"]
            if _eligible(published_payload(hit), point, current, digests):
                entry = current[(version, run)]
                review_ranking.append({"rank": rank, "chunk_id": hit["chunk_id"],
                                       "receipt": [entry.organization_id, entry.knowledge_base_id, entry.document_id,
                                                   version, run, point, entry.points[point]]})
    selected = _admit_items(question, request_id, items, current, omissions)
    witnesses = {(item.source.document_version_id, item.source.index_run_id, item.source.parent_id): item.source
                 for item in reversed(selected)}
    background = []
    for ctx in result["parent_contexts"]:
        key = (ctx["document_version_id"], ctx["index_run_id"], ctx["parent_id"])
        source = witnesses.get(key)
        if source is None:
            continue
        parent = parents[key]
        if ctx["blocks"] != [block.model_dump(mode="json") for block in parent.blocks]:
            continue
        offered = (*background, ParentBackground(source=source, text=parent.context_text))
        if (len(_wire([item.text for item in offered])) <= DEFAULT_BACKGROUND_BYTES
                and len(_wire(_payload(question, selected, offered))) <= DEFAULT_PAYLOAD_BYTES):
            background = list(offered)
    return EvidencePackage(request_id=request_id, question=question, items=selected,
                           background=tuple(background), omissions=tuple(sorted(omissions.items())))
