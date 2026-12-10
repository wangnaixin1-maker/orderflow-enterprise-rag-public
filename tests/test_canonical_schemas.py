"""Isolated contract tests. Fixtures are hand-built canonical examples, NOT parser output."""
import copy
import json
import unicodedata

import pytest
from pydantic import ValidationError

from app.canonical_schemas import (
    SCHEMA_VERSION, CanonicalDocument, DocumentRef, ParserInfo, SourceLocator,
    PDFSpan, XLSXSpan, TableData, TableCell, compute_block_id, table_to_text,
)

HASH_A = "sha256:" + "a" * 64
HASH_B = "sha256:" + "b" * 64
PDF = "application/pdf"
DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
CSV = "text/csv"
MD = "text/markdown"
TXT = "text/plain"


def ref(media=DOCX, suffix="docx"):
    return DocumentRef(document_id=f"doc-{suffix}", document_version_id="ver-1",
                       filename=f"f.{suffix}", media_type=media, content_hash=HASH_A)


def parser():
    return ParserInfo(parser_name="test-parser", parser_version="1.0.0",
                      parser_config_hash=HASH_B, raw_metadata={"mode": "fixture"})


def loc(kind, **kw):
    return {"precision": "exact", "spans": [{"kind": kind, **kw}]}


def missing():
    return {"precision": "unavailable", "spans": []}


def data_for(block_type):
    if block_type == "heading":
        return {"level": 1, "numbering": None}
    if block_type == "paragraph":
        return {}
    if block_type == "list_item":
        return {"list_id": "list-1", "level": 1, "marker_kind": "ordered",
                "marker_text": "1.", "parent_list_item_id": None}
    if block_type == "table":
        return {"row_count": 2, "column_count": 2, "coverage_status": "complete",
                "header_status": "identified", "header_row_indices": [0],
                "header_column_indices": [], "cells": [
                    {"row_index": 0, "column_index": 0, "row_span": 1, "col_span": 1,
                     "value_type": "string", "raw_value": "SKU", "display_text": "SKU"},
                    {"row_index": 0, "column_index": 1, "row_span": 1, "col_span": 1,
                     "value_type": "string", "raw_value": "Qty", "display_text": "Qty"},
                    {"row_index": 1, "column_index": 0, "row_span": 1, "col_span": 1,
                     "value_type": "string", "raw_value": "LAB-A-001", "display_text": "LAB-A-001"},
                    {"row_index": 1, "column_index": 1, "row_span": 1, "col_span": 1,
                     "value_type": "number", "raw_value": "50", "display_text": "50"},
                ]}
    if block_type == "image":
        return {"asset_ref": "assets/img-1.png", "alt_text": None,
                "caption": "pump", "extraction_status": "available"}
    if block_type == "code":
        return {"language": "python"}
    if block_type in ("page_header", "page_footer"):
        return {}
    if block_type == "unknown":
        return {"reason": "Unrecognized embedded object", "original_type": "OLE"}
    raise AssertionError(block_type)


def make_cell(row, col, value, *, value_type="string", rowspan=1, colspan=1, source=None):
    return {"row_index": row, "column_index": col,
            "row_span": rowspan, "col_span": colspan,
            "value_type": value_type,
            "raw_value": None if value_type == "blank" else value,
            "display_text": "" if value_type == "blank" else value,
            **({"source_locator": source} if source else {})}


def make_document(specs, *, media=DOCX, suffix="docx", pages=None, doc_metadata=None,
                  document_ref=None, parser_info=None):
    document_ref = document_ref or ref(media, suffix)
    parser_info = parser_info or parser()
    pages = pages if pages is not None else []
    blocks = []
    ids = []
    for order, spec in enumerate(specs):
        data = copy.deepcopy(spec.get("data", data_for(spec["type"])))
        block_type = spec["type"]
        text = spec.get("text", f"{block_type}-{order}")
        if block_type == "table":
            data_obj = TableData.model_validate(data)
            text = table_to_text(data_obj)
        block_id = compute_block_id(document_ref, parser_info, order=order,
                                    block_type=block_type, text=text, data=data)
        ids.append(block_id)
        blocks.append({"block_id": block_id, "order": order, "type": block_type,
                       "text": text, "parent_block_id": None, "section_path": [],
                       "source_locator": copy.deepcopy(spec.get("source_locator", missing())),
                       "data": data, "metadata": copy.deepcopy(spec.get("metadata", {}))})

    # Parent references are explicit test inputs, so no heuristic inference.
    for i, spec in enumerate(specs):
        parent_index = spec.get("parent_order")
        if parent_index is not None:
            blocks[i]["parent_block_id"] = ids[parent_index]
        if spec["type"] == "list_item" and spec.get("list_parent_order") is not None:
            blocks[i]["data"]["parent_list_item_id"] = ids[spec["list_parent_order"]]
            # References are not part of the semantic ID; this is intentional.
        path = []
        cursor = i if spec["type"] == "heading" else parent_index
        while cursor is not None:
            path.insert(0, {
                "heading_block_id": ids[cursor],
                "level": specs[cursor]["data"]["level"] if "data" in specs[cursor] else data_for("heading")["level"],
                "title": blocks[cursor]["text"],
            })
            cursor = specs[cursor].get("parent_order")
        blocks[i]["section_path"] = path

    payload = {
        "schema_version": SCHEMA_VERSION,
        "document_ref": document_ref.model_dump(mode="json"),
        "parser_info": parser_info.model_dump(mode="json"),
        "document_metadata": doc_metadata or {"title": "Fixture", "language": "zh", "properties": {}, "warnings": []},
        "pages": pages,
        "blocks": blocks,
    }
    return CanonicalDocument.model_validate(payload)


def assert_roundtrip(doc):
    restored = CanonicalDocument.from_json(doc.to_json())
    assert restored == doc
    assert json.loads(restored.to_json()) == json.loads(doc.to_json())


def test_module_import_and_all_nine_block_types():
    types = ["heading", "paragraph", "list_item", "table", "image", "code",
             "page_header", "page_footer", "unknown"]
    specs = [{"type": t, "data": data_for(t),
              **({"parent_order": 0} if t not in ("heading", "page_header", "page_footer") else {})}
             for t in types]
    doc = make_document(specs)
    assert [block.type for block in doc.blocks] == types
    assert doc.blocks[3].section_path[0].title == doc.blocks[0].text
    assert_roundtrip(doc)


def test_f01_pdf_pages_heading_hierarchy_and_locator_precision():
    pages = [{"page_number": 1, "width_pt": 600., "height_pt": 800.},
             {"page_number": 2, "width_pt": 600., "height_pt": 800.}]
    specs = [
        {"type": "heading", "text": "Chapter 1 Orders",
         "data": {"level": 1, "numbering": "1"},
         "source_locator": loc("pdf", page_number=1, bbox=[40., 40., 200., 65.])},
        {"type": "heading", "text": "1.1 Inventory Reserve",
         "data": {"level": 2, "numbering": "1.1"}, "parent_order": 0,
         "source_locator": loc("pdf", page_number=1, bbox=[40., 90., 250., 110.])},
        {"type": "paragraph", "text": "Reserve after CONFIRMED.", "parent_order": 1,
         "source_locator": {"precision": "partial", "spans": [{"kind": "pdf", "page_number": 1}]}},
        {"type": "heading", "text": "Chapter 2 Cancel",
         "data": {"level": 1, "numbering": "2"},
         "source_locator": loc("pdf", page_number=2, bbox=[40., 40., 200., 65.])},
        {"type": "paragraph", "text": "Release reserved quantity after CANCELED.",
         "parent_order": 3,
         "source_locator": loc("pdf", page_number=2, bbox=[40., 80., 350., 100.])},
    ]
    doc = make_document(specs, media=PDF, suffix="pdf", pages=pages)
    assert doc.blocks[2].section_path[-1].title == "1.1 Inventory Reserve"
    assert doc.blocks[4].section_path[0].title == "Chapter 2 Cancel"
    assert doc.blocks[2].source_locator.precision == "partial"
    assert_roundtrip(doc)


def test_f02_repeated_header_cross_page_table():
    pages = [{"page_number": 1, "width_pt": 600., "height_pt": 800.},
             {"page_number": 2, "width_pt": 600., "height_pt": 800.}]
    cells = []
    for row in range(8):
        is_header = row in (0, 4)
        for col, name in enumerate(("Line", "SKU", "Material code", "Quantity")):
            value = name if is_header else ("MAT-206" if row == 7 and col == 2 else f"v{row}:{col}")
            page = 1 if row <= 3 else 2
            cells.append(make_cell(row, col, value,
                source={"precision": "partial", "spans": [{"kind": "pdf", "page_number": page}]}))
    table = {"row_count": 8, "column_count": 4,
             "coverage_status": "complete", "header_status": "identified",
             "header_row_indices": [0, 4], "header_column_indices": [], "cells": cells}
    doc = make_document([{"type": "table", "data": table,
        "source_locator": {"precision": "partial", "spans": [
            {"kind": "pdf", "page_number": 1}, {"kind": "pdf", "page_number": 2}]} }],
        media=PDF, suffix="pdf", pages=pages)
    block = doc.blocks[0]
    assert block.data.header_row_indices == [0, 4]
    assert block.data.cells[-2].raw_value == "MAT-206"
    assert len(block.source_locator.spans) == 2
    assert block.data.cells[-2].source_locator.spans[0].page_number == 2
    assert_roundtrip(doc)


def test_f03_docx_headings_lists_header_footer():
    specs = [
        {"type": "page_header", "text": "Inspection Standard",
         "source_locator": loc("docx", part="header", element_path="header/0")},
        {"type": "heading", "text": "Equipment Inspection Standard",
         "data": {"level": 1, "numbering": None},
         "source_locator": loc("docx", part="body", element_path="body/0", body_element_index=0)},
        {"type": "heading", "text": "1. Before Shift",
         "data": {"level": 2, "numbering": "1"}, "parent_order": 1},
        {"type": "list_item", "text": "Check pump P-01", "parent_order": 2,
         "data": {"list_id": "a", "level": 1, "marker_kind": "ordered",
                  "marker_text": "1.", "parent_list_item_id": None}},
        {"type": "page_footer", "text": "Confidential",
         "source_locator": loc("docx", part="footer", element_path="footer/0")},
    ]
    doc = make_document(specs)
    assert doc.pages == []
    assert doc.blocks[3].section_path[-1].title == "1. Before Shift"
    assert doc.blocks[0].section_path == []
    assert_roundtrip(doc)


def test_f04_horizontal_and_vertical_merges_and_order():
    cells = [make_cell(0, 0, "Inspection Findings", colspan=4)]
    cells += [make_cell(1, col, v) for col, v in enumerate(("Region", "Item", "Status", "Action"))]
    cells += [make_cell(2, 0, "North wing", rowspan=2)]
    for row in (2, 3, 4):
        for col in (1, 2, 3):
            cells.append(make_cell(row, col, f"r{row}c{col}"))
    cells.append(make_cell(4, 0, "South wing"))
    cells.sort(key=lambda c: (c["row_index"], c["column_index"]))
    table = {"row_count": 5, "column_count": 4, "coverage_status": "complete",
             "header_status": "identified", "header_row_indices": [1],
             "header_column_indices": [], "cells": cells}
    doc = make_document([
        {"type": "paragraph", "text": "Before table"},
        {"type": "table", "data": table},
        {"type": "paragraph", "text": "Fix findings"},
    ])
    assert doc.blocks[1].data.cells[0].col_span == 4
    assert doc.blocks[1].data.cells[5].row_span == 2
    assert [b.type for b in doc.blocks] == ["paragraph", "table", "paragraph"]
    assert_roundtrip(doc)


def test_f05_sparse_complete_grid_known_blanks_and_two_sheets():
    stock = {"row_count": 5, "column_count": 4, "coverage_status": "complete",
        "header_status": "identified", "header_row_indices": [1], "header_column_indices": [],
        "cells": [
            make_cell(0, 0, "Stock", colspan=4),
            *[make_cell(1, i, v) for i, v in enumerate(("SKU", "On hand", "Unit", "Remark"))],
            make_cell(2, 0, "LAB-A-001"), make_cell(2, 1, "120", value_type="number"),
            make_cell(4, 0, "LAB-B-002"), make_cell(4, 1, "40", value_type="number"),
        ]}
    reserve = {"row_count": 3, "column_count": 3, "coverage_status": "complete",
        "header_status": "identified", "header_row_indices": [1], "header_column_indices": [],
        "cells": [
            make_cell(0, 0, "Reservations", colspan=3),
            make_cell(1, 0, "SKU"), make_cell(1, 1, "Status"), make_cell(1, 2, "Quantity"),
            make_cell(2, 0, "LAB-A-001"), make_cell(2, 1, "CONFIRMED"),
            make_cell(2, 2, "12", value_type="number"),
        ]}
    doc = make_document([
        {"type": "table", "data": stock,
         "source_locator": loc("xlsx", sheet_index=0, sheet_name="Stock", cell_range="A1:D5")},
        {"type": "table", "data": reserve,
         "source_locator": loc("xlsx", sheet_index=1, sheet_name="Reservations", cell_range="A1:C3")},
    ], media=XLSX, suffix="xlsx")
    assert len(doc.blocks[0].data.cells) < 5 * 4
    assert not any(c.row_index == 2 and c.column_index == 3 for c in doc.blocks[0].data.cells)
    assert not any(c.row_index == 4 and c.column_index == 3 for c in doc.blocks[0].data.cells)
    assert doc.blocks[0].data.coverage_status == "complete"  # omitted cells are known blank
    assert [b.source_locator.spans[0].sheet_name for b in doc.blocks] == ["Stock", "Reservations"]
    assert_roundtrip(doc)


def test_f06_csv_decimal_precision_and_unicode():
    table = {"row_count": 2, "column_count": 5, "coverage_status": "complete",
        "header_status": "identified", "header_row_indices": [0], "header_column_indices": [],
        "cells": [
            *[make_cell(0, i, h) for i, h in enumerate(("SKU", "Material", "Qty", "Price", "Description"))],
            make_cell(1, 0, "LAB-A-001"), make_cell(1, 1, "MAT-101"),
            make_cell(1, 2, "12", value_type="number"),
            make_cell(1, 3, "12.50", value_type="number"),
            make_cell(1, 4, "轴承采购"),
        ]}
    doc = make_document([{"type": "table", "data": table,
        "source_locator": loc("csv", row_start=1, row_end=2, column_start=1, column_end=5)}],
        media=CSV, suffix="csv")
    assert doc.blocks[0].data.cells[-2].raw_value == "12.50"
    assert "轴承采购" in doc.blocks[0].text
    assert_roundtrip(doc)


def test_f07_markdown_and_txt_are_separate_documents():
    md = make_document([
        {"type": "heading", "text": "Purchasing", "data": {"level": 1, "numbering": None},
         "source_locator": loc("text", line_start=1, line_end=1)},
        {"type": "list_item", "text": "Reserve after CONFIRMED", "parent_order": 0,
         "source_locator": loc("text", line_start=2, line_end=2)},
        {"type": "code", "text": "if status == 'CONFIRMED':\r\n    reserve()",
         "parent_order": 0, "source_locator": loc("text", line_start=4, line_end=5)},
        {"type": "paragraph", "text": "A" * 801, "parent_order": 0,
         "source_locator": loc("text", line_start=7, line_end=7)},
    ], media=MD, suffix="md")
    txt = make_document([{"type": "paragraph", "text": "P-01 inspected before morning shift.",
                          "source_locator": loc("text", line_start=1, line_end=1)}],
                        media=TXT, suffix="txt")
    assert md.document_ref.document_id != txt.document_ref.document_id
    assert len(md.blocks[3].text) > 800
    assert "\r" not in md.blocks[2].text
    assert_roundtrip(md)
    assert_roundtrip(txt)


def test_table_partial_unknown_differs_from_blank():
    table = {"row_count": 2, "column_count": 2, "coverage_status": "partial",
             "header_status": "unknown", "header_row_indices": [], "header_column_indices": [],
             "cells": [make_cell(0, 0, "known"), make_cell(1, 0, "", value_type="blank")]}
    doc = make_document([{"type": "table", "data": table}])
    assert doc.blocks[0].data.cells[1].value_type == "blank"
    assert not any(c.column_index == 1 for c in doc.blocks[0].data.cells)
    assert_roundtrip(doc)


def test_id_stable_and_changes_with_content_config_and_position():
    dref, info = ref(), parser()
    base = {"document_ref": dref, "parser_info": info, "order": 0,
            "block_type": "paragraph", "text": "Café", "data": {}}
    original = compute_block_id(**base)
    assert original == compute_block_id(**base)
    assert original == compute_block_id(**{**base, "text": unicodedata.normalize("NFD", "Café")})
    assert original != compute_block_id(**{**base, "text": "Cafe"})
    assert original != compute_block_id(**{**base, "order": 1})
    info2 = info.model_copy(update={"parser_config_hash": HASH_A})
    assert original != compute_block_id(**{**base, "parser_info": info2})
    info3 = info.model_copy(update={"parser_version": "2.0.0"})
    assert original != compute_block_id(**{**base, "parser_info": info3})
    doc = make_document([{"type": "paragraph", "text": "Café", "metadata": {"session": 1}}])
    other = make_document([{"type": "paragraph", "text": "Café", "metadata": {"session": 2}}])
    assert doc.blocks[0].block_id == other.blocks[0].block_id


def test_table_id_does_not_depend_on_cell_locator():
    table = data_for("table")
    doc1 = make_document([{"type": "table", "data": table}])
    table["cells"][0]["source_locator"] = loc("docx", part="body", element_path="body/0", body_element_index=0)
    doc2 = make_document([{"type": "table", "data": table}])
    assert doc1.blocks[0].block_id == doc2.blocks[0].block_id
    table["cells"][0]["display_text"] = "Changed"
    doc3 = make_document([{"type": "table", "data": table}])
    assert doc2.blocks[0].block_id != doc3.blocks[0].block_id


@pytest.mark.parametrize("bad", [
    {"precision": "exact", "spans": []},
    {"precision": "unavailable", "spans": [{"kind": "pdf", "page_number": 1}]},
    {"precision": "exact", "spans": [{"kind": "pdf", "page_number": 1}]},
    {"precision": "exact", "spans": [{"kind": "docx", "part": "body", "element_path": "body/0"}]},
    {"precision": "partial", "spans": [{"kind": "text", "line_start": 5, "line_end": 4}]},
    {"precision": "exact", "spans": [{"kind": "xlsx", "sheet_index": 0,
                                      "sheet_name": "Stock", "cell_range": "D5:A1"}]},
])
def test_invalid_locators_rejected(bad):
    with pytest.raises(ValidationError):
        SourceLocator.model_validate(bad)


def test_invalid_table_overlap_and_header_rejected():
    cells = [make_cell(0, 0, "wide", colspan=2), make_cell(0, 1, "overlap")]
    table = {"row_count": 1, "column_count": 2, "coverage_status": "complete",
             "header_status": "unknown", "cells": cells}
    with pytest.raises(ValidationError, match="overlapping"):
        TableData.model_validate(table)
    table["cells"] = [make_cell(0, 0, "ok")]
    table["header_status"] = "identified"
    with pytest.raises(ValidationError, match="header"):
        TableData.model_validate(table)


def test_invalid_parent_and_path_and_hash_rejected():
    doc = make_document([{"type": "heading", "text": "H", "data": {"level": 1}},
                         {"type": "paragraph", "text": "P", "parent_order": 0}])
    raw = doc.model_dump(mode="json")
    raw["blocks"][1]["section_path"] = []
    with pytest.raises(ValidationError, match="section_path"):
        CanonicalDocument.model_validate(raw)
    raw = doc.model_dump(mode="json")
    raw["blocks"][1]["block_id"] = raw["blocks"][0]["block_id"]
    with pytest.raises(ValidationError, match="duplicate"):
        CanonicalDocument.model_validate(raw)
    raw = doc.model_dump(mode="json")
    raw["blocks"][1]["text"] = "Changed"
    with pytest.raises(ValidationError, match="deterministic"):
        CanonicalDocument.model_validate(raw)


def test_invalid_table_text_and_metadata_rejected():
    doc = make_document([{"type": "table", "data": data_for("table")}])
    raw = doc.model_dump(mode="json")
    raw["blocks"][0]["text"] = "SKU changed"
    with pytest.raises(ValidationError, match="table Block.text"):
        CanonicalDocument.model_validate(raw)
    raw = doc.model_dump(mode="json")
    raw["document_metadata"]["properties"] = {"illegal": float("nan")}
    with pytest.raises(ValidationError, match="non-finite"):
        CanonicalDocument.model_validate(raw)
    raw = doc.model_dump(mode="json")
    raw["extra"] = 1
    with pytest.raises(ValidationError):
        CanonicalDocument.model_validate(raw)


def test_wrong_media_span_and_bbox_outside_page_rejected():
    pages = [{"page_number": 1, "width_pt": 100., "height_pt": 100.}]
    with pytest.raises(ValidationError, match="exceeds"):
        make_document([{"type": "paragraph",
          "source_locator": loc("pdf", page_number=1, bbox=[0., 0., 120., 50.])}],
          media=PDF, suffix="pdf", pages=pages)
    with pytest.raises(ValidationError, match="mismatches"):
        make_document([{"type": "paragraph",
          "source_locator": loc("pdf", page_number=1, bbox=[0., 0., 50., 50.])}],
          media=DOCX, suffix="docx")


def test_formulas_blank_cells_and_list_parent_validation():
    formula = make_cell(0, 0, "=SUM(A1:A2)", value_type="formula")
    formula["formula"] = "=SUM(A1:A2)"
    formula["cached_value"] = "12"
    assert TableCell.model_validate(formula).cached_value == "12"
    wrong_formula = dict(formula, formula="SUM(A1:A2)")
    with pytest.raises(ValidationError):
        TableCell.model_validate(wrong_formula)
    with pytest.raises(ValidationError):
        TableCell.model_validate(make_cell(0, 0, "1", value_type="blank") | {"display_text": "1"})
    doc = make_document([{"type": "list_item", "text": "top", "data": {
        "list_id": "a", "level": 1, "marker_kind": "ordered", "marker_text": "1.",
        "parent_list_item_id": None}},
        {"type": "list_item", "text": "nested", "list_parent_order": 0, "data": {
        "list_id": "a", "level": 2, "marker_kind": "unordered", "marker_text": "-",
        "parent_list_item_id": None}}])
    assert doc.blocks[1].data.parent_list_item_id == doc.blocks[0].block_id
    assert_roundtrip(doc)


def test_test_helpers_are_not_parser_integration():
    """Explicit guarantee: this suite does not invoke or claim to evaluate a Parser."""
    assert SCHEMA_VERSION == "1.0.0"


def test_cell_source_page_must_be_in_table_source_spans():
    table = data_for("table")
    table["cells"][0]["source_locator"] = {
        "precision": "partial", "spans": [{"kind": "pdf", "page_number": 2}]}
    pages = [{"page_number": 1}, {"page_number": 2}]
    with pytest.raises(ValidationError, match="Table source"):
        make_document([{"type": "table", "data": table,
            "source_locator": {"precision": "partial", "spans": [{"kind": "pdf", "page_number": 1}]} }],
            media=PDF, suffix="pdf", pages=pages)


def test_unknown_block_type_and_wrong_data_shape_rejected():
    doc = make_document([{"type": "heading", "data": {"level": 1}}])
    bad = doc.model_dump(mode="json")
    bad["blocks"][0]["data"] = {"row_count": 7}
    with pytest.raises(ValidationError):
        CanonicalDocument.model_validate(bad)
    bad = doc.model_dump(mode="json")
    bad["blocks"][0]["type"] = "invented_type"
    with pytest.raises(ValidationError):
        CanonicalDocument.model_validate(bad)


def test_large_sparse_table_does_not_materialize_blank_grid():
    table = {"row_count": 300000, "column_count": 300000,
             "coverage_status": "partial", "header_status": "unknown",
             "cells": [make_cell(0, 0, "A"), make_cell(299999, 299999, "B")]}
    parsed = TableData.model_validate(table)
    assert len(parsed.cells) == 2
    assert parsed.row_count == 300000



def test_section_path_normalizes_title_with_heading_text():
    title = unicodedata.normalize("NFD", "Café") + "\r\nStock"
    doc = make_document([
        {"type": "heading", "text": title},
        {"type": "paragraph", "parent_order": 0},
    ])
    assert doc.blocks[0].text == "Café\nStock"
    assert doc.blocks[1].section_path[0].title == doc.blocks[0].text
    assert_roundtrip(doc)


def test_f07_equal_block_contents_have_distinct_document_ids():
    specs = [{"type": "paragraph", "text": "Same text",
              "source_locator": loc("text", line_start=1, line_end=1)}]
    md = make_document(specs, media=MD, suffix="md")
    txt = make_document(specs, media=TXT, suffix="txt")
    assert md.document_ref.content_hash == txt.document_ref.content_hash
    assert md.blocks[0].block_id != txt.blocks[0].block_id


def test_id_changes_with_document_version_file_hash_parser_name_schema_or_type():
    dref, info = ref(), parser()
    arguments = {"document_ref": dref, "parser_info": info, "order": 0,
                 "block_type": "paragraph", "text": "Same text", "data": {}}
    expected = compute_block_id(**arguments)
    for changed in (
        {"document_ref": dref.model_copy(update={"document_version_id": "ver-2"})},
        {"document_ref": dref.model_copy(update={"content_hash": HASH_B})},
        {"parser_info": info.model_copy(update={"parser_name": "another-parser"})},
        {"schema_version": "2.0.0"},
        {"block_type": "page_header"},
    ):
        assert compute_block_id(**(arguments | changed)) != expected


def test_invalid_block_order_and_heading_parent_rejected():
    doc = make_document([
        {"type": "heading", "data": {"level": 2}},
        {"type": "paragraph", "parent_order": 0},
    ])
    raw = doc.model_dump(mode="json")
    raw["blocks"].reverse()
    with pytest.raises(ValidationError, match="order must be contiguous"):
        CanonicalDocument.model_validate(raw)
    raw = doc.model_dump(mode="json")
    raw["blocks"][0]["parent_block_id"] = raw["blocks"][1]["block_id"]
    with pytest.raises(ValidationError, match="preceding Heading"):
        CanonicalDocument.model_validate(raw)
    with pytest.raises(ValidationError, match="child level must be deeper"):
        make_document([
            {"type": "heading", "data": {"level": 2}},
            {"type": "heading", "data": {"level": 2}, "parent_order": 0},
        ])


def test_strict_order_rejects_bool_in_model_and_helper():
    doc = make_document([{"type": "paragraph"}])
    raw = doc.model_dump(mode="json")
    raw["blocks"][0]["order"] = False
    with pytest.raises(ValidationError, match="valid integer"):
        CanonicalDocument.model_validate(raw)
    with pytest.raises(ValueError, match="order"):
        compute_block_id(ref(), parser(), order=False, block_type="paragraph", text="text", data={})


def test_json_metadata_rejects_cycles_but_accepts_shared_values():
    props = {"lines": [{"unit": "kg"}]}
    props["also_lines"] = props["lines"]
    doc = make_document([], doc_metadata={"properties": props})
    assert_roundtrip(doc)
    props["lines"].append(props)
    with pytest.raises(ValidationError, match="cyclic JSON"):
        make_document([], doc_metadata={"properties": props})


@pytest.mark.parametrize(
    "validate",
    [
        pytest.param(CanonicalDocument.model_validate, id="model_validate"),
        pytest.param(lambda raw: CanonicalDocument.from_json(json.dumps(raw)), id="from_json"),
    ],
)
@pytest.mark.parametrize(
    "table_ranges, cell_range, cell_sheet, error",
    [
        pytest.param(("A1:B2",), "B2", (0, "Stock"), None, id="bottom_right"),
        pytest.param(("A1:B2",), "A1", (0, "Stock"), None, id="top_left"),
        pytest.param(("A1:B2",), "Z999", (0, "Stock"), "range outside", id="far_outside"),
        pytest.param(("A1:B2",), "B2:C3", (0, "Stock"), "range outside", id="partial_overlap"),
        pytest.param(("A1:B2",), "C1", (0, "Stock"), "range outside", id="column_outside"),
        pytest.param(("A1:B2",), "A3", (0, "Stock"), "range outside", id="row_outside"),
        pytest.param(("A1:B2", "D1:E2"), "D2", (0, "Stock"), None, id="second_span"),
        pytest.param(("A1:B2", "D1:E2"), "C1:D1", (0, "Stock"), "range outside", id="cross_gap"),
        pytest.param(("A1:B2", "C1:D2"), "B1:C1", (0, "Stock"), "range outside", id="cross_adjacent_spans"),
        pytest.param(("Z9:AA10",), "AA10", (0, "Stock"), None, id="two_letter_column"),
        pytest.param(("A1:B2",), "A1", (1, "Stock"), "sheet mismatches", id="wrong_sheet_index"),
        pytest.param(("A1:B2",), "A1", (0, "Other"), "sheet mismatches", id="wrong_sheet_name"),
        pytest.param((), "Z999", (0, "Stock"), None, id="unavailable_table_locator"),
        pytest.param(("A1:B2",), None, (0, "Stock"), None, id="unavailable_cell_locator"),
    ],
)
def test_xlsx_cell_locator_within_parent_spans(validate, table_ranges, cell_range, cell_sheet, error):
    document = make_document([{"type": "table"}], media=XLSX, suffix="xlsx")
    raw = document.model_dump(mode="json")
    table = raw["blocks"][0]
    table_locator = missing()
    if table_ranges:
        table_locator = {
            "precision": "partial" if len(table_ranges) > 1 else "exact",
            "spans": [
                {"kind": "xlsx", "sheet_index": 0, "sheet_name": "Stock", "cell_range": bounds}
                for bounds in table_ranges
            ],
        }
    index, name = cell_sheet
    cell_locator = missing() if cell_range is None else loc(
        "xlsx", sheet_index=index, sheet_name=name, cell_range=cell_range,
    )
    table["source_locator"] = table_locator
    table["data"]["cells"][0]["source_locator"] = cell_locator

    if error is not None:
        with pytest.raises(ValidationError, match=error):
            validate(raw)
        return

    block = validate(raw).blocks[0]
    assert block.source_locator.model_dump(mode="json") == table_locator
    assert block.data.cells[0].source_locator.model_dump(mode="json") == cell_locator
    assert block.block_id == document.blocks[0].block_id
