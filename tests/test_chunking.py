import json
from collections import defaultdict
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.canonical_schemas import CanonicalDocument, TableBlock, compute_block_id, table_to_text
from app.chunk_schemas import Chunk, ChunkingConfig, TableSlice, TextSlice, estimate_tokens
from app.chunking import ChunkBudgetError, chunk_document, index_preview

ROOT = Path(__file__).resolve().parents[1]
SAMPLES = ROOT / "exports" / "m2_03_parser_reacceptance"
STRATEGIES = ("recursive", "heading-aware", "table-aware")


@pytest.fixture(scope="module")
def documents():
    return {path.name.split(".")[0]: CanonicalDocument.from_json(path.read_bytes())
            for path in sorted(SAMPLES.glob("*.canonical.json"))}


def _chunks(documents, sample, strategy="table-aware", config=None):
    return chunk_document(documents[sample], strategy, config)


@pytest.mark.parametrize("strategy", STRATEGIES)
def test_all_frozen_outputs_fit_contract_and_trace_to_current_version(documents, strategy):
    assert len(documents) == 8
    for document in documents.values():
        blocks = {block.block_id: block for block in document.blocks}
        chunks = chunk_document(document, strategy)
        assert chunks and len({chunk.chunk_id for chunk in chunks}) == len(chunks)
        assert [chunk.model_dump_json() for chunk in chunks] == [
            chunk.model_dump_json() for chunk in chunk_document(document, strategy)
        ]
        text_frontiers = defaultdict(int)
        covered_rows = defaultdict(set)
        accounted_headers = defaultdict(set)
        for chunk in chunks:
            assert Chunk.model_validate_json(chunk.model_dump_json()) == chunk
            assert chunk.document_id == document.document_ref.document_id
            assert chunk.document_version_id == document.document_ref.document_version_id
            assert chunk.parent_chunk_id is None and chunk.child_chunk_ids == []
            assert chunk.token_count == estimate_tokens(chunk.retrieval_text) <= 480
            if not document.pages:
                assert chunk.page_start is None and chunk.page_end is None
            portions = []
            for part in chunk.metadata.source_slices:
                source = blocks[part.block_id]
                assert source.type not in {"page_header", "page_footer"}
                if isinstance(part, TextSlice):
                    assert 0 <= part.start_char < part.end_char <= len(source.text)
                    assert part.start_char <= text_frontiers[part.block_id]
                    text_frontiers[part.block_id] = max(text_frontiers[part.block_id], part.end_char)
                    portions.append(source.text[part.start_char:part.end_char])
                else:
                    assert isinstance(source, TableBlock)
                    assert part.row_end <= source.data.row_count
                    assert part.column_count == source.data.column_count
                    assert set(part.header_rows) <= set(source.data.header_row_indices)
                    rows = set(range(part.row_start, part.row_end))
                    assert not rows & covered_rows[part.block_id]
                    if part.row_role == "header":
                        assert rows <= set(source.data.header_row_indices)
                        accounted_headers[part.block_id].update(rows)
                    else:
                        assert not rows & set(source.data.header_row_indices)
                        covered_rows[part.block_id].update(rows)
                    accounted_headers[part.block_id].update(part.header_rows)
                    for row_index, line in zip(sorted(rows), chunk.text.splitlines(), strict=True):
                        label, _, payload = line.partition(": ")
                        assert label == f"R{row_index + 1}"
                        values = ["" if source.data.coverage_status == "complete" else None] * part.column_count
                        for cell in source.data.cells:
                            if cell.row_index <= row_index < cell.row_index + cell.row_span:
                                for column in range(cell.column_index, cell.column_index + cell.col_span):
                                    values[column] = cell.display_text
                        assert json.loads(payload) == values
            if portions:
                assert chunk.text == "\n\n".join(portions)
        for block in blocks.values():
            if isinstance(block, TableBlock):
                assert covered_rows[block.block_id] == set(range(block.data.row_count)) - set(block.data.header_row_indices)
                assert accounted_headers[block.block_id] == set(block.data.header_row_indices)
            elif block.type not in {"page_header", "page_footer"} and block.text.strip():
                assert text_frontiers[block.block_id] == len(block.text)


@pytest.mark.parametrize("sample", ("F01_policy_multipage", "F03_structured"))
def test_heading_paths_do_not_cross_sibling_sections(documents, sample):
    source = documents[sample]
    chunks = _chunks(documents, sample, "heading-aware", ChunkingConfig(max_tokens=80, overlap_tokens=8))
    by_block = {block.block_id: block for block in source.blocks}
    paths = set()
    for chunk in chunks:
        titles = [entry.title for entry in chunk.section_path]
        assert titles
        assert all(by_block[block_id].section_path == chunk.section_path for block_id in chunk.source_block_ids)
        assert chunk.retrieval_text.startswith(" / ".join(titles) + "\n\n")
        assert chunk.metadata.fallback_reason is None
        paths.add(tuple(titles))
    assert len(paths) >= 4


def test_no_heading_fallback_same_body_as_recursive(documents):
    sample = "F07_notes"
    heading = _chunks(documents, sample, "heading-aware")
    recursive = _chunks(documents, sample, "recursive")
    assert [chunk.text for chunk in heading] == [chunk.text for chunk in recursive]
    assert all(chunk.metadata.fallback_reason == "no_heading" and not chunk.section_path for chunk in heading)
    assert heading[0].chunk_id != recursive[0].chunk_id


@pytest.mark.parametrize("strategy", STRATEGIES)
def test_long_text_can_be_rebuilt_without_overlap(documents, strategy):
    sample = "F07_guide"
    document = documents[sample]
    longest = max(document.blocks, key=lambda block: len(block.text))
    assert estimate_tokens(longest.text) > 480
    chosen = [(chunk, part) for chunk in _chunks(documents, sample, strategy)
              for part in chunk.metadata.source_slices if part.block_id == longest.block_id]
    assert len(chosen) > 1
    assert all(chunk.source_locator.precision == "partial" for chunk, _ in chosen)
    cursor, recovered, overlap_seen = 0, [], False
    for _, part in chosen:
        assert part.start_char <= cursor < part.end_char
        if part.start_char < cursor:
            overlap_seen = True
        assert estimate_tokens(longest.text[part.start_char:cursor]) <= 48
        recovered.append(longest.text[cursor:part.end_char])
        cursor = part.end_char
    assert overlap_seen and "".join(recovered) == longest.text


def test_code_chunk_keeps_original_indentation_and_line_boundary(documents):
    sample = "F07_guide"
    code = next(block for block in documents[sample].blocks if block.type == "code")
    chunks = [chunk for chunk in _chunks(documents, sample, "recursive",
              ChunkingConfig(max_tokens=11, overlap_tokens=0)) if chunk.chunk_type == "code"]
    assert len(chunks) > 1 and any(chunk.text.startswith("    ") for chunk in chunks)
    assert "".join(chunk.text for chunk in chunks) == code.text
    assert chunks[0].text.endswith("\n")


def test_pdf_row_and_repeated_header_use_actual_page(documents):
    sample = "F02_continued_table"
    tables = [chunk for chunk in _chunks(documents, sample) if chunk.chunk_type == "table"]
    assert [(chunk.page_start, chunk.page_end) for chunk in tables] == [(1, 1), (2, 2)]
    last = tables[-1]
    part, = last.metadata.source_slices
    assert isinstance(part, TableSlice)
    assert (part.row_start, part.row_end, part.header_rows) == (5, 8, [4])
    assert {span.page_number for span in part.header_source_locator.spans} == {2}
    assert {span.page_number for span in last.source_locator.spans} == {2}
    assert "Material code: MAT-206 | Quantity: 14" in last.retrieval_text
    assert '["6","LAB-F-006","MAT-206","14"]' in last.text
    assert "14" not in tables[0].text


def test_grouping_never_splits_a_table_row_or_reuses_header_as_data(documents):
    sample = "F02_continued_table"
    config = ChunkingConfig(max_tokens=40, overlap_tokens=5)
    tables = [chunk for chunk in _chunks(documents, sample, config=config) if chunk.chunk_type == "table"]
    assert len(tables) == 6
    assert all(chunk.token_count <= 40 for chunk in tables)
    parts = [chunk.metadata.source_slices[0] for chunk in tables]
    assert [(part.row_start, part.row_end) for part in parts] == [
        (1, 2), (2, 3), (3, 4), (5, 6), (6, 7), (7, 8)
    ]
    assert all("Material code:" in chunk.retrieval_text and "Quantity:" in chunk.retrieval_text for chunk in tables)


def test_word_unknown_header_stays_unknown_and_merges_keep_anchors(documents):
    chunks = [chunk for chunk in _chunks(documents, "F04_merged_table") if chunk.chunk_type == "table"]
    assert chunks
    anchors = set()
    for chunk in chunks:
        part, = chunk.metadata.source_slices
        assert part.header_status == "unknown" and part.header_rows == []
        assert not part.header_source_locator.spans
        assert "C1:" in chunk.retrieval_text and "Check area:" not in chunk.retrieval_text
        anchors.update((cell.row_index, cell.column_index, cell.row_span, cell.col_span) for cell in part.merged_cells)
    assert (0, 0, 1, 4) in anchors and (2, 0, 2, 1) in anchors
    assert any("Valve V-02" in line and "North wing" in line for chunk in chunks for line in chunk.text.splitlines())


def test_sheets_and_precise_decimal_stay_intact(documents):
    sheets = _chunks(documents, "F05_inventory")
    assert {span.sheet_name for chunk in sheets for span in chunk.source_locator.spans} == {"Stock", "Reservations"}
    assert all(len({span.sheet_name for span in chunk.source_locator.spans}) == 1 for chunk in sheets)
    assert any("[blank]" in chunk.retrieval_text for chunk in sheets)
    invoice = _chunks(documents, "F06_purchasing")
    assert any("12.50" in chunk.retrieval_text for chunk in invoice)
    assert any(span.row_start == 2 and span.column_start == 4 for chunk in invoice for span in chunk.source_locator.spans)


def test_oversized_table_row_is_rejected_instead_of_truncated(documents):
    with pytest.raises(ChunkBudgetError, match="row"):
        _chunks(documents, "F02_continued_table", config=ChunkingConfig(max_tokens=12, overlap_tokens=0))


def test_small_budget_preserves_unicode_and_always_advances(documents):
    document = documents["F07_notes"]
    original = document.blocks[0]
    text = "库存✅π。发票🚀"
    block = original.model_copy(update={"order": 0, "text": text, "block_id": compute_block_id(
        document.document_ref, document.parser_info, order=0, block_type=original.type,
        text=text, data=original.data,
    )})
    sample = CanonicalDocument.model_validate(document.model_dump() | {"blocks": [block]})
    chunks = chunk_document(sample, "recursive", ChunkingConfig(max_tokens=2, overlap_tokens=1))
    cursor = 0
    for chunk in chunks:
        part, = chunk.metadata.source_slices
        assert part.start_char <= cursor < part.end_char
        assert chunk.text == text[part.start_char:part.end_char]
        assert estimate_tokens(text[part.start_char:cursor]) <= 1
        cursor = part.end_char
    assert cursor == len(text)


def _with_table_data(document, data):
    original, = document.blocks
    grid = type(original.data).model_validate(data)
    text = table_to_text(grid)
    block = original.model_copy(update={"text": text, "data": grid, "block_id": compute_block_id(
        document.document_ref, document.parser_info, order=0, block_type="table", text=text, data=grid,
    )})
    return CanonicalDocument.model_validate(document.model_dump() | {"blocks": [block]})


def test_partial_table_does_not_render_unread_cells_as_blank(documents):
    document = documents["F06_purchasing"]
    original, = document.blocks
    data = original.data.model_dump()
    data["coverage_status"] = "partial"
    data["cells"] = [cell for cell in data["cells"] if (cell["row_index"], cell["column_index"]) != (1, 3)]
    sample = _with_table_data(document, data)
    chunk = next(chunk for chunk in chunk_document(sample, "table-aware") if "[unknown]" in chunk.retrieval_text)
    assert chunk.metadata.source_slices[0].coverage_status == "partial"
    assert "null" in chunk.text
    assert "[blank]" not in chunk.retrieval_text


@pytest.mark.parametrize("strategy", STRATEGIES)
@pytest.mark.parametrize("only_header", (True, False), ids=("header-only", "trailing-header"))
def test_retains_confirmed_header_rows_without_dependent_data(documents, strategy, only_header):
    document = documents["F06_purchasing"]
    table, = document.blocks
    data = table.data.model_dump()
    header_row = 0 if only_header else data["row_count"] - 1
    if only_header:
        data["row_count"] = 1
        data["cells"] = [cell for cell in data["cells"] if cell["row_index"] == 0]
    else:
        data["header_row_indices"] = [0, header_row]
    sample = _with_table_data(document, data)
    chunks = chunk_document(sample, strategy)
    header_chunk = chunks[-1]
    part, = header_chunk.metadata.source_slices
    assert part.row_role == "header"
    assert (part.row_start, part.row_end) == (header_row, header_row + 1)
    assert part.header_status == "identified" and not part.header_rows
    wanted = [cell.display_text for cell in table.data.cells if cell.row_index == header_row]
    assert json.loads(header_chunk.text.partition(": ")[2]) == wanted
    assert header_chunk.retrieval_text.startswith(f"Header R{header_row + 1} | ")
    assert {span.row_start for span in header_chunk.source_locator.spans} == {header_row + 1}
    assert all(chunk.metadata.source_slices[0].row_role == "data" for chunk in chunks[:-1])


def test_chunk_schema_rejects_tampered_id_and_budget(documents):
    chunk, = _chunks(documents, "F07_notes")
    payload = chunk.model_dump()
    with pytest.raises(ValidationError, match="chunk_id does not match"):
        Chunk.model_validate({**payload, "display_text": "different"})
    with pytest.raises(ValidationError, match="token_count must match"):
        Chunk.model_validate({**payload, "token_count": 1})
    with pytest.raises(ValidationError, match="overlap_tokens"):
        ChunkingConfig(max_tokens=12, overlap_tokens=12)


def test_index_preview_has_no_legacy_offsets_or_batch_ids(documents):
    chunk = next(chunk for chunk in _chunks(documents, "F02_continued_table") if chunk.chunk_type == "table")
    preview = index_preview(chunk)
    assert preview["embedding_input"] == chunk.retrieval_text
    assert preview["canonical_chunk"]["display_text"] == chunk.display_text
    assert not {"segment_index", "paragraph_number", "index_run_id", "user_id"} & set(preview["canonical_chunk"])
