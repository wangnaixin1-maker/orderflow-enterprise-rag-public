"""Retrieve published M2 children and load bounded, separately identified parent context."""

from hashlib import sha256
import json
from math import isfinite
import re
from typing import Literal

from pydantic import Field
from qdrant_client.http.exceptions import ApiException
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from app import m3_index_publication as publication
from app.canonical_schemas import CanonicalDocument, StrictModel, TableBlock
from app.document_models import Document, DocumentVersion
from app.document_paths import stored_path
from app.m2_index_compat import IndexBinding, prepare_index_chunks
from app.m3_index_lifecycle import Candidate, claim_execution, fail_execution
from app.m3_index_models import IndexManifest
from app.m4_fusion import BRANCHES, _eligible_payload, _point_key, _requests, _snapshot, fuse_branches
from app.m4_lexical import ID_FIELD, _identifier_spans, _round_robin, identifier_terms
from app.parent_child import ParentChildBatch
from app.retrieval_repository import build_index_point_id


PROTOCOL = "m4-canonical-parent-child-v1"
CHUNKER = "m2-heading-aware-parent-child-v1"
MAX_ARTIFACT_BYTES = 4 * 1024 * 1024
DEFAULT_CONTEXT_BYTES = 16 * 1024
CONTINUATION_LAST = re.compile(r"^(?:(?:请)?(?:查询|查找|查看)\s*)?(?:续页|续表)(?:上|中|里)?的?\s*最后一(?:行|笔|条)")
AMBIGUOUS_ROW = re.compile(r"不要|不是|别查|而是|还是|或者|倒数|第一(?:行|笔|条)|前一")


class ParentChildArtifact(StrictModel):
    protocol: Literal["m4-canonical-parent-child-v1"]
    document_id: int = Field(gt=0)
    document_version_id: int = Field(gt=0)
    canonical: CanonicalDocument
    batch: ParentChildBatch


def _profile_supported(profile):
    return profile.parser_version == PROTOCOL and profile.chunker_version == CHUNKER


def _read_artifact(root, path, expected_sha256):
    with stored_path(root, path).open("rb") as stream:
        content = stream.read(MAX_ARTIFACT_BYTES + 1)
    if len(content) > MAX_ARTIFACT_BYTES or sha256(content).hexdigest() != expected_sha256:
        raise ValueError("parent-child artifact differs from the published snapshot")
    artifact = ParentChildArtifact.model_validate_json(content)
    return artifact


def _source_identifiers(child, blocks):
    identifiers = {}
    for part in child.metadata.source_slices:
        block = blocks[part.block_id]
        if part.kind == "text":
            values = (code for start, end, code in _identifier_spans(block.text)
                      if part.start_char <= start and end <= part.end_char)
        else:
            values = (code for cell in block.data.cells
                      if cell.row_index < part.row_end and part.row_start < cell.row_index + cell.row_span
                      for code in identifier_terms(cell.display_text))
        identifiers.update(dict.fromkeys(values))
    return list(identifiers)


def _index_payloads(session, execution, artifact):
    version = session.get(DocumentVersion, execution.candidate.version_id)
    if (version is None or artifact.document_version_id != version.id or artifact.document_id != version.document_id
            or artifact.canonical.document_ref.content_hash != f"sha256:{version.sha256}"):
        raise ValueError("Canonical artifact does not match the SQL source version")
    identity = artifact.batch.identity
    if ((identity.chunker_name, identity.section_level) != ("heading-aware", 2)
            or (identity.chunking_config.max_tokens, identity.chunking_config.overlap_tokens)
            != (execution.profile.chunk_size, execution.profile.overlap)):
        raise ValueError("batch settings differ from the published profile")
    document = session.get(Document, version.document_id)
    ref = artifact.canonical.document_ref
    binding = IndexBinding(document.id, version.id, document.user_id, execution.candidate.run_id,
                           ref.document_id, ref.document_version_id, ref.content_hash)
    chunks = prepare_index_chunks(artifact.canonical, artifact.batch, binding)
    blocks = {block.block_id: block for block in artifact.canonical.blocks}
    for chunk, child in zip(chunks, artifact.batch.children, strict=True):
        chunk[ID_FIELD] = _source_identifiers(child, blocks)
        chunk["child_page_start"] = child.page_start
        chunk["child_page_end"] = child.page_end
        chunk["parent_artifact_sha256"] = execution.source_sha256
    return chunks


def handoff_parent_child(engine, root, candidate: Candidate, client, embed):
    """Consume a versioned Canonical envelope on the existing M3 execution contract."""
    with Session(engine) as session, session.begin():
        execution = claim_execution(session, candidate)
    if execution is None:
        return "SKIPPED"
    try:
        if not _profile_supported(execution.profile):
            raise ValueError("candidate is outside the parent-child profile")
        artifact = _read_artifact(root, execution.source_path, execution.source_sha256)
        with Session(engine) as session:
            chunks = _index_payloads(session, execution, artifact)
    except (OSError, ValueError, KeyError):
        with Session(engine) as session, session.begin():
            fail_execution(session, execution, "PARENT_CHILD_ARTIFACT_INVALID", retryable=False)
        return "REJECTED"

    try:
        prepared = publication._prepare_manifest(engine, execution, chunks)
        if prepared is None:
            return "STALE"
        payloads, manifest, digest = prepared
        publication._write(engine, execution, client, embed, payloads)
        for attempt in range(2):
            publication._verify(engine, execution, client, manifest)
            try:
                return "PUBLISHED" if publication._publish(engine, execution, digest) else "STALE"
            except DBAPIError:
                if publication._committed(engine, execution.candidate.run_id, digest):
                    return "PUBLISHED"
                if attempt:
                    raise
    except publication.CandidateLost:
        return "STALE"
    except (ApiException, publication.VerificationFailed, ValueError, RuntimeError):
        with Session(engine) as session, session.begin():
            fail_execution(session, execution, "PARENT_CHILD_VECTOR_ERROR", retryable=True)
        return "REJECTED"


def _retrieve(client, profile, question, vector, terms, scope, user_id, limit):
    lanes = terms or (None,)
    grouped = {code: {mode: [] for mode in BRANCHES} for code in lanes}
    raw = {}
    if not scope:
        return grouped, raw
    if not publication._vector_valid(vector, profile.dimension):
        raise ValueError("invalid query vector for the parent-child profile")
    requests, slots = _requests(lanes, scope, user_id, question, vector, limit)
    responses = client.query_batch_points(profile.collection_name, requests=requests)
    if len(responses) != len(slots):
        raise RuntimeError("Qdrant returned a mismatched query batch")
    for response, (code, mode) in zip(responses, slots, strict=True):
        for hit in response.points:
            payload, point_id = hit.payload, str(hit.id)
            if not isfinite(hit.score) or not _eligible_payload(payload, point_id, scope, user_id):
                continue
            if code is not None and (not isinstance(payload.get(ID_FIELD), list) or code not in payload[ID_FIELD]):
                continue
            child = {**payload, "point_id": point_id, "score": hit.score}
            grouped[code][mode].append(child)
            raw[_point_key(child)] = payload
    return grouped, raw


def _load_parent_batch(engine, root, hit):
    with Session(engine) as session:
        record = session.get(IndexManifest, hit["index_run_id"])
        if record is None or record.verified_at is None:
            raise ValueError("missing published manifest")
        binding = record.manifest
    if (binding["version_id"], binding["user_id"], binding["source_sha256"]) != (
            hit["document_version_id"], hit["user_id"], hit["parent_artifact_sha256"]):
        raise ValueError("parent binding mismatch")
    artifact = _read_artifact(root, binding["source_path"], binding["source_sha256"])
    if (artifact.document_id, artifact.document_version_id) != (hit["document_id"], hit["document_version_id"]):
        raise ValueError("parent artifact belongs to another document version")
    artifact.batch.validate_against(artifact.canonical)
    return artifact.batch


def _parent_key(hit):
    return hit["document_version_id"], hit["index_run_id"], hit["parent_chunk_id"]


def _encoded_size(value):
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def _expand(engine, root, children, budget, max_parents):
    groups = {}
    for hit in children:
        groups.setdefault(_parent_key(hit), []).append(hit)
    contexts, omissions, batches = {}, {}, {}
    remaining = budget - 2  # Compact JSON array brackets.
    for key, hits in groups.items():
        version, run, parent_id = key
        if not budget:
            omissions[key] = "context_disabled"
            continue
        if len(contexts) >= max_parents:
            omissions[key] = "context_limit"
            continue
        try:
            if run not in batches:
                batches[run] = _load_parent_batch(engine, root, hits[0])
            parent = batches[run].get_parent(parent_id)
            if any(hit["chunk_id"] not in parent.child_chunk_ids for hit in hits):
                raise ValueError("child does not link to the published parent")
        except (OSError, ValueError, KeyError, TypeError):
            omissions[key] = "artifact_unavailable"
            continue
        context = {
            "document_version_id": version, "index_run_id": run, "parent_id": parent_id, "scope": parent.scope,
            "matched_child_ids": list(dict.fromkeys(hit["chunk_id"] for hit in hits)),
            "blocks": [block.model_dump(mode="json") for block in parent.blocks],
        }
        size = _encoded_size(context) + int(bool(contexts))
        if size > remaining:
            omissions[key] = "context_budget"
            continue
        contexts[key] = context
        remaining -= size
    return contexts, omissions, batches


def _cell_pages(table, row):
    cells = [cell for cell in table.data.cells if cell.row_index == row]
    if not cells or any(cell.source_locator is None or cell.source_locator.precision != "exact" for cell in cells):
        return set()
    return {span.page_number for cell in cells for span in cell.source_locator.spans if span.kind == "pdf"}


def _last_continuation_child(batch, parent_id):
    parent = batch.get_parent(parent_id)
    tables = [block for block in parent.blocks if isinstance(block, TableBlock)]
    if len(tables) != 1:
        return None
    table, = tables
    data = table.data
    if data.coverage_status != "complete" or data.header_status != "identified" or len(data.header_row_indices) < 2:
        return None
    header_pages = [_cell_pages(table, row) for row in data.header_row_indices]
    if any(len(pages) != 1 for pages in header_pages):
        return None
    pages = [next(iter(item)) for item in header_pages]
    if pages != sorted(set(pages)):
        return None
    final_row = data.row_count - 1
    if final_row <= data.header_row_indices[-1] or _cell_pages(table, final_row) != {pages[-1]}:
        return None
    matches = []
    for child in batch.children_of(parent_id):
        for part in child.metadata.source_slices:
            if (part.kind == "table" and part.block_id == table.block_id and part.row_role == "data"
                    and (part.row_start, part.row_end) == (final_row, final_row + 1)
                    and child.page_start == child.page_end == pages[-1] and child.source_locator.precision == "exact"):
                matches.append(child)
    return matches[0] if len(matches) == 1 else None


def _find_structural_evidence(client, profile, question, terms, candidates, contexts, batches, scope, user_id):
    if terms or not CONTINUATION_LAST.search(question) or AMBIGUOUS_ROW.search(question):
        return None
    parent_keys = {_parent_key(hit) for hit in candidates}
    if len(parent_keys) != 1:
        return None
    key, = parent_keys
    if key not in contexts:
        return None
    version, run, parent = key
    child = _last_continuation_child(batches[run], parent)
    if child is None:
        return None
    point_id = build_index_point_id(run, child.chunk_id)
    if point_id not in scope[(version, run)]:
        return None
    records = client.retrieve(profile.collection_name, ids=[point_id], with_payload=True, with_vectors=False)
    if len(records) != 1 or str(records[0].id) != point_id:
        return None
    payload = records[0].payload
    if (not _eligible_payload(payload, point_id, scope, user_id) or payload["chunk_id"] != child.chunk_id
            or payload["parent_chunk_id"] != parent):
        return None
    return point_id, payload


def search_parent_child(engine, client, root, profile, user_id, question, query_vector, *,
                        version_ids=None, limit=10, parent_budget_bytes=DEFAULT_CONTEXT_BYTES, max_parents=4):
    """Return citable child hits and optional whole parent contexts."""
    if (not _profile_supported(profile) or type(limit) is not int or not 1 <= limit <= 20
            or type(parent_budget_bytes) is not int or not 0 <= parent_budget_bytes <= 256 * 1024
            or type(max_parents) is not int or not 1 <= max_parents <= 20):
        raise ValueError("invalid parent-child retrieval settings")
    if not isinstance(question, str) or not question.strip():
        raise ValueError("a nonempty question is required")
    normalized = question.strip()
    terms = identifier_terms(normalized)
    scope = _snapshot(engine, user_id, profile, version_ids)
    grouped, raw = _retrieve(client, profile, normalized, query_vector, terms, scope, user_id, limit)
    fused = {code: fuse_branches(**hits, limit=limit)["rrf"] for code, hits in grouped.items()}
    candidates = _round_robin(list(fused.values()), limit)
    contexts, omissions, batches = _expand(engine, root, candidates, parent_budget_bytes, max_parents)
    structural = _find_structural_evidence(client, profile, normalized, terms, candidates, contexts, batches,
                                          scope, user_id)

    current = _snapshot(engine, user_id, profile, version_ids) if raw else {}
    accepted = {key for key, payload in raw.items() if _eligible_payload(payload, key[2], current, user_id)}
    children = [hit for hit in candidates if _point_key(hit) in accepted]
    visible = {}
    for hit in children:
        visible.setdefault(_parent_key(hit), []).append(hit["chunk_id"])
    parents = [{**value, "matched_child_ids": list(dict.fromkeys(visible[key]))}
               for key, value in contexts.items() if key in visible]
    by_identifier = {code: [hit for hit in fused[code] if _point_key(hit) in accepted] for code in terms}
    structural_evidence = []
    if structural is not None:
        point_id, payload = structural
        if _parent_key(payload) in visible and _eligible_payload(payload, point_id, current, user_id):
            structural_evidence.append({**payload, "point_id": point_id, "selection_reason": "last_continuation_row"})
    return {
        "children": children, "parent_contexts": parents, "parent_context_bytes": _encoded_size(parents) if parents else 0,
        "structural_evidence": structural_evidence,
        "by_identifier": by_identifier, "missing_identifiers": [code for code in terms if not by_identifier[code]],
        "omissions": [{"document_version_id": key[0], "index_run_id": key[1], "parent_id": key[2], "reason": reason}
                      for key, reason in omissions.items() if key in visible],
    }
