"""Assemble citable source units and the exact model input from published M4 results."""

from collections import Counter
from hashlib import sha256
import json
from typing import Literal
from uuid import uuid4

from pydantic import ConfigDict
from sqlalchemy.orm import Session

from app.canonical_schemas import PDFSpan, SectionEntry, SourceLocator, StrictModel, TableCell
from app.chunk_schemas import SourceSlice, TableSlice
from app.chunking import _locator, _render_table, _table_rows
from app.document_models import Document, DocumentVersion
from app.m3_index_models import IndexManifest
from app.m4_final_retrieval import published_payload
from app.m4_fusion import _eligible_payload, _snapshot
from app.m4_parent_child import _parent_key, _profile_supported, _read_artifact


DEFAULT_PAYLOAD_BYTES = 12 * 1024
DEFAULT_BACKGROUND_BYTES = 4 * 1024


class PackageModel(StrictModel):
    model_config = ConfigDict(frozen=True)


class EvidenceSource(PackageModel):
    document_id: int
    document_title: str
    document_version_id: int
    version_number: int
    index_run_id: int
    point_id: str
    chunk_id: str
    parent_id: str
    payload_sha256: str
    artifact_sha256: str


class TableRowEvidence(PackageModel):
    row_index: int
    cells: tuple[TableCell, ...]
    header_status: Literal["identified", "none", "unknown"]


class EvidenceItem(PackageModel):
    evidence_id: str
    role: Literal["CANDIDATE"] = "CANDIDATE"
    source: EvidenceSource
    exact_text: str
    model_text: str
    source_locator: SourceLocator
    source_slices: tuple[SourceSlice, ...]
    section_path: tuple[SectionEntry, ...]
    table_row: TableRowEvidence | None = None
    retrieval_channels: tuple[Literal["dense", "bm25", "structural"], ...]
    retrieval_rank: int | None
    rrf_score: float | None

    @property
    def pdf_pages(self) -> tuple[int, ...]:
        return tuple(sorted({span.page_number for span in self.source_locator.spans if isinstance(span, PDFSpan)}))


class ParentBackground(PackageModel):
    source: EvidenceSource
    text: str


def _payload(question, evidence, background):
    payload = {"question": question,
               "evidence": [{"source_id": item.evidence_id, "text": item.model_text} for item in evidence]}
    if background:
        payload["background"] = [entry.text for entry in background]
    return payload


def _wire(value):
    # The existing document-answer client serializes the user message this way.
    return json.dumps(value, ensure_ascii=False).encode("utf-8")


class EvidencePackage(PackageModel):
    protocol: Literal["orderflow-m5-evidence-v1"] = "orderflow-m5-evidence-v1"
    request_id: str
    question: str
    items: tuple[EvidenceItem, ...]
    background: tuple[ParentBackground, ...]
    omissions: tuple[tuple[str, int], ...]

    @property
    def citable_ids(self) -> tuple[str, ...]:
        return tuple(item.evidence_id for item in self.items)

    @property
    def visible_sources(self) -> tuple[EvidenceSource, ...]:
        return tuple({entry.source.point_id: entry.source for entry in (*self.items, *self.background)}.values())

    def model_payload(self) -> dict:
        return _payload(self.question, self.items, self.background)

    @property
    def payload_bytes(self) -> int:
        return len(_wire(self.model_payload()))

    @property
    def payload_sha256(self) -> str:
        return sha256(_wire(self.model_payload())).hexdigest()


def _load_source(engine, root, hit):
    with Session(engine) as session:
        record = session.get(IndexManifest, hit["index_run_id"])
        version = session.get(DocumentVersion, hit["document_version_id"])
        document = session.get(Document, hit["document_id"])
        if record is None or record.verified_at is None or version is None or document is None:
            raise ValueError("published evidence binding is missing")
        manifest = record.manifest
        if (manifest["version_id"], manifest["user_id"], manifest["source_sha256"], version.document_id, document.user_id) != (
                version.id, hit["user_id"], hit["parent_artifact_sha256"], document.id, hit["user_id"]):
            raise ValueError("published evidence binding does not match the source")
        if type(version.sha256) is not str:
            raise ValueError("source version has no content digest")
        version_number, title, source_hash = version.version_number, document.title, version.sha256

    artifact = _read_artifact(root, manifest["source_path"], manifest["source_sha256"])
    if (artifact.document_id, artifact.document_version_id, artifact.canonical.document_ref.content_hash) != (
            hit["document_id"], hit["document_version_id"], f"sha256:{source_hash}"):
        raise ValueError("Canonical artifact does not match the SQL source")
    artifact.batch.validate_against(artifact.canonical)
    return ({child.chunk_id: child for child in artifact.batch.children},
            {parent.parent_id: parent for parent in artifact.batch.parents},
            {block.block_id: block for block in artifact.canonical.blocks}, version_number, title)


def _units(child, blocks, tables):
    parts = child.metadata.source_slices
    if child.chunk_type != "table":
        fragments = [blocks[part.block_id].text[part.start_char:part.end_char] for part in parts]
        text = "\n\n".join(fragments)
        yield text, text, child.source_locator, tuple(parts), None
        return

    part, = parts
    table = blocks[part.block_id]
    if part.block_id not in tables:
        rows, headers = _table_rows(table)
        tables[part.block_id] = {row.index: row for row in rows}, headers
    rows, headers = tables[part.block_id]
    for index in range(part.row_start, part.row_end):
        row = rows[index]
        cells = tuple({(cell.row_index, cell.column_index): cell for cell in row.slots if cell is not None}.values())
        exact, text, _ = _render_table(table, row, headers)
        sliced = TableSlice.model_validate({**part.model_dump(), "row_start": index, "row_end": index + 1,
                                          "merged_cells": [merge.model_dump() for merge in part.merged_cells
                                                           if merge.row_index <= index < merge.row_index + merge.row_span]})
        yield exact, text, row.location, (sliced,), TableRowEvidence(
            row_index=index, cells=cells, header_status=part.header_status,
        )


def _ordered_hits(result, scope, owner):
    ranked = {}
    for rank, hit in enumerate(result["children"], 1):
        if _eligible_payload(published_payload(hit), hit["point_id"], scope, owner):
            ranked.setdefault(hit["point_id"], (hit, rank))
    seen = set()
    for hit in result["structural_evidence"]:
        point = hit["point_id"]
        if point not in seen and _eligible_payload(published_payload(hit), point, scope, owner):
            ranked_hit, rank = ranked.get(point, (hit, None))
            seen.add(point)
            yield ranked_hit, rank, True
    for point, (hit, rank) in ranked.items():
        if point not in seen:
            yield hit, rank, False


def _build_items(engine, root, result, scope, owner, omissions):
    loaded, tables = {}, {}
    items, parents = [], {}
    for hit, rank, structural in _ordered_hits(result, scope, owner):
        key = _parent_key(hit)
        version, run, parent_id = key
        if run not in loaded:
            try:
                loaded[run] = _load_source(engine, root, hit)
            except (OSError, ValueError, KeyError, TypeError):
                loaded[run] = None
        if loaded[run] is None:
            omissions["source_unavailable"] += 1
            continue
        children, parent_index, blocks, version_number, title = loaded[run]
        parent = parent_index.get(parent_id)
        child = children.get(hit["chunk_id"])
        if child is None or parent is None or child.chunk_id not in parent.child_chunk_ids:
            omissions["source_unavailable"] += 1
            continue
        parents[key] = parent
        source = EvidenceSource(document_id=hit["document_id"], document_title=title, document_version_id=version,
                                version_number=version_number, index_run_id=run, point_id=hit["point_id"],
                                chunk_id=child.chunk_id, parent_id=parent_id, payload_sha256=scope[(version, run)][hit["point_id"]],
                                artifact_sha256=hit["parent_artifact_sha256"])
        channels = (("structural",) if structural else ()) + tuple(
            name for name in ("dense", "bm25") if hit.get(f"{name}_rank") is not None
        )
        for exact, text, locator, slices, row in _units(child, blocks, tables.setdefault(run, {})):
            items.append(EvidenceItem(evidence_id="", source=source, exact_text=exact, model_text=text,
                                      source_locator=locator, source_slices=slices, section_path=tuple(child.section_path),
                                      table_row=row, retrieval_channels=channels, retrieval_rank=rank,
                                      rrf_score=hit.get("rrf_score")))
    return items, parents


def prepare_evidence_package(engine, root, profile, user_id, result, *, question, version_ids=None,
                             max_payload_bytes=DEFAULT_PAYLOAD_BYTES, max_background_bytes=DEFAULT_BACKGROUND_BYTES,
                             max_items=12) -> EvidencePackage:
    """Accept trusted M4 output and bind IDs only to complete items admitted to model input."""
    if (not _profile_supported(profile) or not isinstance(question, str) or not question.strip()
            or type(max_payload_bytes) is not int or not 1 <= max_payload_bytes <= 64 * 1024
            or type(max_background_bytes) is not int or not 0 <= max_background_bytes <= 64 * 1024
            or type(max_items) is not int or not 1 <= max_items <= 40):
        raise ValueError("invalid evidence package settings")
    question = question.strip()
    if len(_wire(_payload(question, (), ()))) > max_payload_bytes:
        raise ValueError("model payload budget does not fit the question")
    request_id = uuid4().hex
    omissions = Counter()
    scope = _snapshot(engine, user_id, profile, version_ids)
    items, parents = _build_items(engine, root, result, scope, user_id, omissions)
    current = _snapshot(engine, user_id, profile, version_ids) if items else {}

    selected = []
    for item in items:
        source = item.source
        if current.get((source.document_version_id, source.index_run_id), {}).get(source.point_id) != source.payload_sha256:
            omissions["source_changed"] += 1
            continue
        if len(selected) == max_items:
            omissions["item_limit"] += 1
            continue
        admitted = item.model_copy(update={"evidence_id": f"E-{request_id}-{len(selected) + 1}"})
        if len(_wire(_payload(question, (*selected, admitted), ()))) > max_payload_bytes:
            omissions["evidence_budget"] += 1
            continue
        selected.append(admitted)

    witnesses = {(item.source.document_version_id, item.source.index_run_id, item.source.parent_id): item.source
                 for item in reversed(selected)}
    background = []
    for ctx in result["parent_contexts"]:
        key = ctx["document_version_id"], ctx["index_run_id"], ctx["parent_id"]
        source = witnesses.pop(key, None)
        if source is None:
            continue
        parent = parents[key]
        if ctx["blocks"] != [block.model_dump(mode="json") for block in parent.blocks]:
            omissions["background_mismatch"] += 1
            continue
        entry = ParentBackground(source=source, text=parent.context_text)
        candidates = (*background, entry)
        if (len(_wire([value.text for value in candidates])) > max_background_bytes
                or len(_wire(_payload(question, selected, candidates))) > max_payload_bytes):
            omissions["background_budget"] += 1
            continue
        background.append(entry)
    return EvidencePackage(request_id=request_id, question=question, items=tuple(selected),
                           background=tuple(background), omissions=tuple(sorted(omissions.items())))
