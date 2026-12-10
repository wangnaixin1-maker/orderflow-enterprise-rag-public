"""Bind source anchors to live disposable M1 publication and Qdrant payloads."""
from dataclasses import asdict, dataclass
from hashlib import sha256
from io import BytesIO

from pypdf import PdfReader


class BindingError(ValueError):
    pass


def verify_original(data, anchor):
    if sha256(data).hexdigest() != anchor.source.sha256:
        raise BindingError("original SHA-256 mismatch")
    pdf = PdfReader(BytesIO(data))
    if anchor.page > len(pdf.pages):
        raise BindingError("source page missing")
    page = pdf.pages[anchor.page - 1].extract_text(extraction_mode="layout")
    if sum(line.split() == anchor.row_values for line in page.splitlines()) != 1:
        raise BindingError("printed row is not unique on the expected page")


@dataclass(frozen=True)
class BoundPoint:
    point_id: str
    chunk_id: str
    payload_sha256: str


@dataclass(frozen=True)
class Binding:
    dataset_version: str
    environment_id: str
    actor_id: int
    organization_id: int
    library_id: int
    library_role: str
    document_id: int
    version_id: int
    version_number: int
    index_run_id: int
    manifest_sha256: str
    collection: str
    document_sha256: str
    artifact_sha256: str
    anchor_key: str
    block_id: str
    cell_locator: dict
    points: tuple[BoundPoint, ...]
    published_point_ids: tuple[str, ...] = ()

    def wire(self):
        return asdict(self)


def bind(engine, vectors, profile, dataset_version, environment_id, case, target):
    # Import only after the isolated process configures its service endpoints.
    from sqlalchemy.orm import Session

    from app.document_models import DocumentIndexRun, DocumentProcessingRun, DocumentVersion
    from app.m1_access import resolve_search_scope
    from app.m1_retrieval import published_scope
    from app.m1_knowledge_models import KnowledgeBase, KnowledgeBaseMember, Organization
    from app.m3_index_lifecycle import _digest
    from app.m3_index_models import IndexManifest, IndexPublication
    from app.models import User

    anchor, = case.evidence
    with Session(engine) as session:
        actor = session.get(User, target.actor_id)
        org = session.get(Organization, target.organization_id)
        library = session.get(KnowledgeBase, target.library_id)
        member = session.get(KnowledgeBaseMember, (target.library_id, target.actor_id))
        if (not actor or actor.username != target.actor_name or not org or org.name != case.request.organization
                or not library or library.name != case.request.library or library.organization_id != org.id
                or not member or member.organization_id != org.id or member.role != case.request.library_role):
            raise BindingError("test actor or library permission mismatch")
        scope = resolve_search_scope(session, actor.id, org.id, knowledge_base_ids=(library.id,),
                                     document_id=target.document_id)
        generations = published_scope(session, profile, scope)
        key = (target.version_id, target.index_run_id)
        generation = generations.get(key)
        version = session.get(DocumentVersion, key[0])
        pointer = session.get(IndexPublication, key[0])
        manifest = session.get(IndexManifest, key[1])
        run = session.get(DocumentIndexRun, key[1])
        if (set(generations) != {key} or generation.document_id != target.document_id
                or not version or version.sha256 != anchor.source.sha256
                or not pointer or pointer.run_id != key[1] or not run or run.status != "M3_PUBLISHED"
                or not manifest or not manifest.verified_at or manifest.sha256 != pointer.manifest_sha256
                or manifest.sha256 != _digest(manifest.manifest) or generation.points != manifest.manifest["points"]):
            raise BindingError("original version or currently published generation mismatch")
        processing = session.get(DocumentProcessingRun, run.source_processing_run_id)
        if not processing or processing.id != target.processing_run_id or processing.status != "SUCCESS":
            raise BindingError("processing artifact is no longer current")
        artifact_hash = manifest.manifest["source_sha256"]
        manifest_hash = manifest.sha256
        point_digests = dict(generation.points)
        version_number = version.version_number

    envelope_bytes = target.parsed
    if sha256(envelope_bytes).hexdigest() != artifact_hash:
        raise BindingError("canonical artifact SHA-256 mismatch")
    from app.m4_parent_child import ParentChildArtifact
    envelope = ParentChildArtifact.model_validate_json(envelope_bytes)
    if ((envelope.document_id, envelope.document_version_id) != (target.document_id, target.version_id)
            or envelope.canonical.document_ref.content_hash != f"sha256:{anchor.source.sha256}"):
        raise BindingError("canonical artifact source mismatch")

    cell = None
    block_id = None
    for block in envelope.canonical.blocks:
        if block.type != "table":
            continue
        row = [entry for entry in block.data.cells if entry.row_index == anchor.row]
        if [entry.display_text for entry in row] != anchor.row_values:
            continue
        if cell is not None:
            raise BindingError("ambiguous canonical evidence row")
        cell, = (entry for entry in row if entry.column_index == anchor.column)
        block_id = block.block_id
    if (cell is None or not cell.source_locator or not cell.source_locator.spans or
            any(span.kind != "pdf" or span.page_number != anchor.page for span in cell.source_locator.spans)):
        raise BindingError("canonical evidence cell is absent from the expected page")

    children = {child.chunk_id for child in envelope.batch.children for part in child.metadata.source_slices
                if part.kind == "table" and part.block_id == block_id and part.row_start <= anchor.row < part.row_end}
    points = []
    records = vectors.retrieve(profile.collection_name, ids=list(point_digests), with_payload=True)
    if {str(record.id) for record in records} != set(point_digests) or len(records) != len(point_digests):
        raise BindingError("Qdrant points are missing from the verified publication")
    for record in records:
        payload = record.payload
        point_id = str(record.id)
        if (not payload or payload.get("document_id") != target.document_id
                or payload.get("document_version_id") != target.version_id
                or payload.get("index_run_id") != target.index_run_id
                or payload.get("organization_id") != target.organization_id
                or payload.get("knowledge_base_id") != target.library_id
                or point_digests.get(point_id) != _digest(payload)):
            raise BindingError("Qdrant payload differs from the verified publication manifest")
        if payload.get("chunk_id") in children:
            points.append(BoundPoint(point_id, payload["chunk_id"], point_digests[point_id]))
    if not points:
        raise BindingError("no current Qdrant point covers the evidence anchor")
    return Binding(dataset_version, environment_id, target.actor_id, target.organization_id, target.library_id,
                   member.role, target.document_id, target.version_id, version_number, target.index_run_id,
                   manifest_hash, profile.collection_name, anchor.source.sha256, artifact_hash, anchor.key, block_id,
                   cell.source_locator.model_dump(mode="json"), tuple(sorted(points, key=lambda point: point.point_id)),
                   tuple(sorted(point_digests)))
