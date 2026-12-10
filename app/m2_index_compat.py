"""Map validated Canonical children at the existing index task's vector-input boundary."""

from dataclasses import dataclass

from app.canonical_schemas import CanonicalDocument
from app.parent_child import ParentChildBatch


@dataclass(frozen=True)
class IndexBinding:
    document_id: int
    document_version_id: int
    user_id: int
    index_run_id: int
    canonical_document_id: str
    canonical_version_id: str
    content_hash: str


def prepare_index_chunks(document: CanonicalDocument, batch: ParentChildBatch,
                         binding: IndexBinding) -> list[dict]:
    numeric_ids = (binding.document_id, binding.document_version_id, binding.user_id, binding.index_run_id)
    if any(type(value) is not int or value <= 0 for value in numeric_ids):
        raise ValueError("index binding requires positive integer IDs")
    ref = document.document_ref
    if (ref.document_id, ref.document_version_id, ref.content_hash) != (
            binding.canonical_document_id, binding.canonical_version_id, binding.content_hash):
        raise ValueError("index binding does not match the Canonical document")
    batch = ParentChildBatch.model_validate_json(batch.model_dump_json())
    batch.validate_against(document)
    return [
        {
            "chunk_id": child.chunk_id,
            "document_id": binding.document_id,
            "document_version_id": binding.document_version_id,
            "user_id": binding.user_id,
            "index_run_id": binding.index_run_id,
            "text": child.retrieval_text,
            "display_text": child.display_text,
            "page_number": child.page_start if child.page_start == child.page_end else None,
            "source_locator": child.source_locator.model_dump(mode="json"),
            "source_block_ids": child.source_block_ids.copy(),
            "source_slices": [part.model_dump(mode="json") for part in child.metadata.source_slices],
            "parent_chunk_id": batch.parent_for(child.chunk_id).parent_id,
        }
        for child in batch.children
    ]
