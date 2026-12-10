import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.canonical_schemas import CanonicalDocument, TableBlock
from app.chunk_schemas import Chunk, ChunkingConfig, compute_chunk_id, estimate_tokens
from app.chunking import chunk_document
from app.parent_child import ParentChildBatch, _parent_id, build_parent_child

ROOT = Path(__file__).resolve().parents[1]
CANONICAL = ROOT / "exports" / "m2_03_parser_reacceptance"
FROZEN_CHUNKS = ROOT / "exports" / "m2_04_chunking_reacceptance"
F01 = "F01_policy_multipage"


@pytest.fixture
def load_batch():
    def load(sample=F01, strategy="heading-aware"):
        document = CanonicalDocument.from_json((CANONICAL / f"{sample}.canonical.json").read_bytes())
        recorded = json.loads((FROZEN_CHUNKS / f"{sample}.{strategy}.json").read_bytes())["chunks"]
        children = [Chunk.model_validate(child) for child in recorded]
        return document, children, build_parent_child(document, children, section_level=2)
    return load


@pytest.mark.parametrize("path", sorted(CANONICAL.glob("*.canonical.json")), ids=lambda path: path.stem)
def test_frozen_payloads_lookup_json_round_trip_and_rebuild(path, load_batch):
    sample = path.name.removesuffix(".canonical.json")
    document, children, batch = load_batch(sample)
    encoded = batch.model_dump_json()
    restored = ParentChildBatch.model_validate_json(encoded)
    restored.validate_against(document)
    assert restored.children == children
    assert restored.model_dump_json() == encoded
    fresh = chunk_document(document, "heading-aware", batch.identity.chunking_config)
    assert build_parent_child(document, list(reversed(fresh)), section_level=2).model_dump_json() == encoded
    for child in children:
        parent = restored.parent_for(child.chunk_id)
        assert restored.get_parent(parent.parent_id) == parent
        assert child in restored.children_of(parent.parent_id)


def test_sections_keep_nested_headings_without_a_sibling_or_page_noise(load_batch):
    document, children, batch = load_batch()
    release = next(child for child in children if child.section_path[-1].level == 3 and child.page_start == 2)
    parent = batch.parent_for(release.chunk_id)
    assert parent.scope == "section"
    assert [block for block in document.blocks
            if parent.anchor_block_id in [entry.heading_block_id for entry in block.section_path]] == parent.blocks
    assert "Chapter 2. Cancellation and release" in parent.context_text
    assert "2.1 Release rule" in parent.context_text
    assert "Chapter 1. Order confirmation" not in parent.context_text
    intro = next(item for item in batch.parents if item.scope == "section_intro")
    assert all("Chapter " not in block.text for block in intro.blocks)


def test_parent_keeps_each_canonical_block_once_and_can_exceed_child_budget(load_batch):
    document, children, batch = load_batch("F07_guide")
    parent = max(batch.parents, key=lambda item: item.estimated_context_tokens)
    assert parent.estimated_context_tokens > batch.identity.chunking_config.max_tokens
    siblings = [block for block in document.blocks
                if parent.anchor_block_id in [entry.heading_block_id for entry in block.section_path]]
    assert parent.blocks == siblings
    assert len(batch.children_of(parent.parent_id)) > 1
    code = next(child for child in children if child.chunk_type == "code")
    assert any(block.type == "code" and block.text == code.text for block in batch.parent_for(code.chunk_id).blocks)


@pytest.mark.parametrize("strategy, row_start, row_end", [("heading-aware", 7, 8), ("table-aware", 5, 8)])
def test_continued_table_context_does_not_replace_specific_child_evidence(load_batch, strategy, row_start, row_end):
    document, children, batch = load_batch("F02_continued_table", strategy)
    child = next(child for child in children if "MAT-206" in child.text)
    parent = batch.parent_for(child.chunk_id)
    table, = [block for block in parent.blocks if isinstance(block, TableBlock)]
    assert table == next(block for block in document.blocks if isinstance(block, TableBlock))
    assert {span.page_number for span in table.source_locator.spans} == {1, 2}
    part, = child.metadata.source_slices
    assert (part.row_start, part.row_end, part.header_rows) == (row_start, row_end, [4])
    assert {span.page_number for span in child.source_locator.spans} == {2}
    assert {span.page_number for span in part.header_source_locator.spans} == {2}
    assert '["6","LAB-F-006","MAT-206","14"]' in child.text


def test_word_unknown_headers_and_merged_cells_remain_in_parent(load_batch):
    document, children, batch = load_batch("F04_merged_table")
    child = next(child for child in children if child.chunk_type == "table")
    parent = batch.parent_for(child.chunk_id)
    table, = [block for block in parent.blocks if isinstance(block, TableBlock)]
    assert table == next(block for block in document.blocks if isinstance(block, TableBlock))
    assert table.data.header_status == "unknown" and not table.data.header_row_indices
    assert any(cell.row_span > 1 for cell in table.data.cells)
    assert any(cell.col_span > 1 for cell in table.data.cells)


def test_unsectioned_tables_stay_separate_and_unsectioned_text_is_labeled(load_batch):
    _, _, inventory = load_batch("F05_inventory")
    assert len(inventory.parents) == 2
    sheets = []
    for parent in inventory.parents:
        table, = parent.blocks
        assert parent.scope == "table" and parent.anchor_block_id == table.block_id
        sheets.append({span.sheet_name for span in table.source_locator.spans})
    assert sheets == [{"Stock"}, {"Reservations"}]
    _, _, notes = load_batch("F07_notes")
    parent, = notes.parents
    assert parent.scope == "document" and parent.anchor_block_id is None


def _rehash_parents(batch, payload):
    remap = {}
    for parent in payload["parents"]:
        old = parent.pop("parent_id")
        parent["parent_id"] = _parent_id(batch.identity, parent)
        remap[old] = parent["parent_id"]
    for link in payload["links"]:
        link["parent_id"] = remap[link["parent_id"]]


@pytest.mark.parametrize("defect, message", [
    ("missing_parent", "missing Parent"),
    ("duplicate_link", "exactly one link"),
    ("inconsistent_reverse", "links disagree"),
    ("self_link", "parent_id"),
    ("parent_cycle", "child_chunk_ids"),
    ("duplicate_child", "duplicate Parent or Child"),
    ("wrong_section", "unknown source Block"),
])
def test_bad_relationships_fail_on_wire(defect, message, load_batch):
    _, _, batch = load_batch()
    payload = batch.model_dump(mode="json")
    if defect == "missing_parent":
        payload["parents"].pop()
    elif defect == "duplicate_link":
        payload["links"].append(payload["links"][0])
    elif defect == "inconsistent_reverse":
        payload["parents"][-1]["child_chunk_ids"].pop()
        _rehash_parents(batch, payload)
    elif defect == "self_link":
        payload["links"][0]["parent_id"] = payload["links"][0]["chunk_id"]
    elif defect == "parent_cycle":
        payload["parents"][0]["child_chunk_ids"] = [payload["parents"][1]["parent_id"]]
        payload["parents"][1]["child_chunk_ids"] = [payload["parents"][0]["parent_id"]]
    elif defect == "duplicate_child":
        payload["children"].append(payload["children"][0])
    else:
        first, second = payload["parents"][1:]
        first_child, second_child = first["child_chunk_ids"][0], second["child_chunk_ids"][0]
        targets = {first_child: second["parent_id"], second_child: first["parent_id"]}
        first["child_chunk_ids"][0], second["child_chunk_ids"][0] = second_child, first_child
        for parent in (first, second):
            order = {child["chunk_id"]: index for index, child in enumerate(payload["children"])}
            parent["child_chunk_ids"].sort(key=order.__getitem__)
        for link in payload["links"]:
            if link["chunk_id"] in targets:
                link["parent_id"] = targets[link["chunk_id"]]
        _rehash_parents(batch, payload)
    with pytest.raises(ValidationError, match=message):
        ParentChildBatch.model_validate_json(json.dumps(payload))


@pytest.mark.parametrize("field,value", [("document_version_id", "other-version"), ("chunker_name", "recursive")])
def test_rejects_mixed_batch_even_with_recomputed_child_id(load_batch, field, value):
    document, children, _ = load_batch()
    payload = children[-1].model_dump(mode="json")
    payload[field] = value
    payload["chunk_id"] = compute_chunk_id(payload)
    with pytest.raises(ValueError, match="another document/version or chunking configuration"):
        build_parent_child(document, [*children[:-1], Chunk.model_validate(payload)], section_level=2)


def test_rejects_child_crossing_two_chapters(load_batch):
    document = CanonicalDocument.from_json((CANONICAL / f"{F01}.canonical.json").read_bytes())
    children = chunk_document(document, "recursive", ChunkingConfig(max_tokens=2000))
    with pytest.raises(ValueError, match=r"chk_[0-9a-f]{64}: Child crosses Parent boundaries"):
        build_parent_child(document, children, section_level=2)


def test_rebuild_with_changed_config_cannot_resolve_old_ids(load_batch):
    document, _, batch = load_batch("F07_guide")
    fresh = chunk_document(document, "heading-aware", ChunkingConfig(max_tokens=400, overlap_tokens=30))
    rebuilt = build_parent_child(document, fresh, section_level=2)
    assert {item.chunk_id for item in batch.children}.isdisjoint(item.chunk_id for item in rebuilt.children)
    for parent in batch.parents:
        with pytest.raises(KeyError):
            rebuilt.get_parent(parent.parent_id)
    rebuilt.validate_against(document)


def test_complete_context_is_checked_against_canonical_not_just_the_hash(load_batch):
    document, children, _ = load_batch()
    child = next(item for item in children if item.section_path[-1].level == 2 and item.page_start == 2)
    batch = build_parent_child(document, [child], section_level=2)
    payload = batch.model_dump(mode="json")
    parent, = payload["parents"]
    parent["blocks"] = parent["blocks"][:1]
    parent["estimated_context_tokens"] = estimate_tokens(parent["blocks"][0]["text"])
    _rehash_parents(batch, payload)
    restored = ParentChildBatch.model_validate(payload)
    with pytest.raises(ValueError, match="complete context"):
        restored.validate_against(document)


def test_same_document_version_with_different_canonical_payload_is_not_the_same_batch(load_batch):
    document, children, batch = load_batch()
    payload = document.model_dump(mode="json")
    payload["document_metadata"]["properties"]["new_context"] = True
    changed = CanonicalDocument.model_validate(payload)
    assert changed.document_ref.document_version_id == document.document_ref.document_version_id
    rebuilt = build_parent_child(changed, children, section_level=2)
    assert rebuilt.identity.canonical_sha256 != batch.identity.canonical_sha256
    assert {item.parent_id for item in batch.parents}.isdisjoint(item.parent_id for item in rebuilt.parents)
    with pytest.raises(ValueError, match="does not match the Canonical document"):
        batch.validate_against(changed)
