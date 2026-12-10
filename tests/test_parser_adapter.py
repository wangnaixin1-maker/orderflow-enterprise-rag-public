from hashlib import sha256
from pathlib import Path
from zipfile import ZipFile

import pytest
from pypdf import PdfReader, PdfWriter
from pypdf.generic import RectangleObject

from app.canonical_schemas import CanonicalDocument
from app.parser_adapter import (
    MAX_PDF_PAGES, MAX_SOURCE_BYTES, ExistingParserAdapter, ParserAdapterError,
)

SOURCES = Path(__file__).parent / "fixtures" / "document_intelligence" / "source"


@pytest.fixture(scope="module")
def parsed():
    adapter = ExistingParserAdapter()
    return {path.name[:3] if not path.name.startswith("F07") else path.suffix[1:]:
            adapter.parse(path, document_id=path.stem, document_version_id="1")
            for path in sorted(SOURCES.iterdir())}


def test_all_real_sources_roundtrip_and_trace_to_bytes(parsed):
    assert len(parsed) == 8
    for doc in parsed.values():
        path = SOURCES / doc.document_ref.filename
        assert doc.document_ref.content_hash == "sha256:" + sha256(path.read_bytes()).hexdigest()
        assert doc.parser_info.parser_version and "backends" in doc.parser_info.raw_metadata
        assert doc.blocks and CanonicalDocument.from_json(doc.to_json()) == doc
    source = SOURCES / parsed["F02"].document_ref.filename
    repeated = ExistingParserAdapter().parse(source, document_id=source.stem, document_version_id="1")
    assert repeated.to_json() == parsed["F02"].to_json()


def test_f01_native_page_outline_and_text_evidence(parsed):
    doc = parsed["F01"]
    assert [p.page_number for p in doc.pages] == [1, 2]
    assert [b.data.level for b in doc.blocks if b.type == "heading"] == [1, 2, 3, 2, 3]
    body = next(b for b in doc.blocks if "release its reserved quantity" in b.text)
    assert body.section_path[-1].title == "2.1 Release rule"
    assert body.source_locator.spans[0].page_number == 2
    assert body.source_locator.precision == "exact"
    assert len([b for b in doc.blocks if b.type == "list_item"]) == 6
    assert len([b for b in doc.blocks if b.type == "page_footer"]) == 2


def test_f02_continuation_retains_both_headers_and_part_provenance(parsed):
    table, = [b for b in parsed["F02"].blocks if b.type == "table"]
    assert (table.data.row_count, table.data.column_count) == (8, 4)
    assert table.data.header_row_indices == [0, 4]
    assert [s.page_number for s in table.source_locator.spans] == [1, 2]
    cells = {(c.row_index, c.column_index): c for c in table.data.cells}
    assert [cells[4, c].raw_value for c in range(4)] == ["Line", "SKU", "Material code", "Quantity"]
    assert [cells[7, c].raw_value for c in range(4)] == ["6", "LAB-F-006", "MAT-206", "14"]
    assert all(cells[7, c].source_locator.spans[0].page_number == 2 for c in range(4))


def test_f03_docx_numbering_outline_and_separate_parts(parsed):
    doc = parsed["F03"]
    assert [b.data.level for b in doc.blocks if b.type == "heading"] == [1, 2, 3, 2]
    items = [b for b in doc.blocks if b.type == "list_item"]
    assert [b.data.marker_text for b in items] == ["1.", "2."]
    assert all(b.section_path[-1].title == "1.1 Pump inspection" for b in items)
    assert [items[0].source_locator.spans[0].body_element_index,
            items[1].source_locator.spans[0].body_element_index] == [4, 5]
    assert doc.blocks[0].source_locator.spans[0].part == "header"
    assert doc.blocks[-1].source_locator.spans[0].part == "footer"


def test_f04_merges_and_does_not_invent_word_header(parsed):
    doc = parsed["F04"]
    assert [b.type for b in doc.blocks] == ["page_header", "heading", "paragraph", "table", "paragraph", "page_footer"]
    table = doc.blocks[3]
    cells = {(c.row_index, c.column_index): c for c in table.data.cells}
    assert cells[0, 0].col_span == 4
    assert cells[2, 0].row_span == 2
    assert (3, 0) not in cells
    assert cells[3, 1].raw_value == "Valve V-02"
    assert table.data.header_status == "unknown"
    assert [w.code for w in doc.document_metadata.warnings] == ["DOCX_HEADER_UNKNOWN"]


def test_f05_spreadsheet_sheet_addresses_and_confirmed_blanks(parsed):
    stock, reserves = parsed["F05"].blocks
    assert [b.source_locator.spans[0].sheet_name for b in (stock, reserves)] == ["Stock", "Reservations"]
    assert stock.data.cells[0].col_span == 4
    assert stock.data.cells[0].source_locator.spans[0].cell_range == "A1:D1"
    assert stock.data.coverage_status == "complete" and stock.data.header_row_indices == [1]
    positions = {(c.row_index, c.column_index) for c in stock.data.cells}
    assert {(2, 3), (4, 3)}.isdisjoint(positions)


def test_f06_csv_decimal_and_logical_row(parsed):
    block, = parsed["F06"].blocks
    price = next(c for c in block.data.cells if (c.row_index, c.column_index) == (1, 3))
    assert price.raw_value == "12.50"
    span = price.source_locator.spans[0]
    assert (span.row_start, span.column_start, span.line_start) == (2, 4, None)
    assert block.data.header_row_indices == [0]


def test_f07_md_and_txt_keep_content_and_lines(parsed):
    md, txt = parsed["md"], parsed["txt"]
    assert len(md.blocks) == 10
    assert [b.data.marker_kind for b in md.blocks if b.type == "list_item"] == [
        "unordered", "unordered", "ordered", "ordered",
    ]
    code, = [b for b in md.blocks if b.type == "code"]
    assert code.text == 'if order.status == "CONFIRMED":\n    reserve(order.sku)'
    assert len(md.blocks[-1].text) > 800
    assert txt.document_ref.document_id != md.document_ref.document_id
    assert [(b.source_locator.spans[0].line_start, b.source_locator.spans[0].line_end)
            for b in txt.blocks] == [(1, 1), (3, 4), (6, 6)]


@pytest.mark.parametrize(("filename", "content", "code"), [
    ("bad.bin", b"hello", "UNSUPPORTED_FORMAT"),
    ("bad.pdf", b"invalid PDF", "MALFORMED_DOCUMENT"),
    ("bad.docx", b"invalid package", "MALFORMED_DOCUMENT"),
    ("bad.txt", b"\xff", "INVALID_ENCODING"),
    ("empty.txt", b" \n\t", "EMPTY_DOCUMENT"),
    ("bad.csv", b"A,B\nx\n", "CSV_WIDTH_MISMATCH"),
    ("wide.csv", b"x," * 256 + b"x", "TABLE_LIMIT"),
])
def test_document_errors_are_distinguishable(tmp_path, filename, content, code):
    path = tmp_path / filename
    path.write_bytes(content)
    with pytest.raises(ParserAdapterError) as caught:
        ExistingParserAdapter().parse(path, document_id="test", document_version_id="1")
    assert caught.value.code == code


def test_limits_and_encryption(tmp_path):
    too_large = tmp_path / "bad.txt"
    with too_large.open("wb") as stream:
        stream.truncate(MAX_SOURCE_BYTES + 1)
    too_many = tmp_path / "too-many.pdf"
    writer = PdfWriter()
    for _ in range(MAX_PDF_PAGES + 1):
        writer.add_blank_page(612, 792)
    writer.write(too_many)
    encrypted = tmp_path / "encrypted.pdf"
    writer = PdfWriter()
    writer.add_blank_page(612, 792)
    writer.encrypt("local-test-only")
    writer.write(encrypted)
    all_blank = tmp_path / "all-blank.pdf"
    writer = PdfWriter()
    writer.add_blank_page(612, 792)
    writer.write(all_blank)
    oversized_merge = tmp_path / "oversized-merge.xlsx"
    with ZipFile(oversized_merge, "w") as dst:
        with ZipFile(SOURCES / "F05_inventory.xlsx") as src:
            for file in src.namelist():
                data = src.read(file)
                if file == "xl/worksheets/sheet1.xml":
                    data = data.replace(b'<mergeCell ref="A1:D1"/>', b'<mergeCell ref="A1:XFD1048576"/>')
                dst.writestr(file, data)
    for path, reason in [(too_large, "SOURCE_LIMIT"), (too_many, "PAGE_LIMIT"), (encrypted, "ENCRYPTED_DOCUMENT"),
                         (all_blank, "EMPTY_DOCUMENT"), (oversized_merge, "TABLE_LIMIT")]:
        with pytest.raises(ParserAdapterError) as caught:
            ExistingParserAdapter().parse(path, document_id="test", document_version_id="1")
        assert caught.value.code == reason


def test_adapter_terminates_worker_on_timeout(tmp_path, monkeypatch):
    import app.parser_adapter as adapter_module

    source = tmp_path / "example.txt"
    source.write_text("content", encoding="utf-8")
    assert adapter_module.PARSE_TIMEOUT_SECONDS == 30
    monkeypatch.setattr(adapter_module, "PARSE_TIMEOUT_SECONDS", .001)
    with pytest.raises(ParserAdapterError) as caught:
        ExistingParserAdapter().parse(source, document_id="test", document_version_id="1")
    assert caught.value.code == "TIMEOUT"


def test_rotated_and_cropped_pdf_coordinates(tmp_path):
    import pypdfium2 as pdfium
    from ctypes import byref, c_double
    from pypdfium2 import raw

    source = SOURCES / "F01_policy_multipage.pdf"
    transformed = tmp_path / "rotated-cropped.pdf"
    reader = PdfReader(source)
    writer = PdfWriter()
    page = writer.add_page(reader.pages[0])
    page.cropbox = RectangleObject((30, 15, 580, 780))
    page.rotate(90)
    writer.write(transformed)
    doc = ExistingParserAdapter().parse(transformed, document_id="rotated", document_version_id="1")
    assert (doc.pages[0].width_pt, doc.pages[0].height_pt) == (765, 550)
    span = doc.blocks[0].source_locator.spans[0]
    assert doc.blocks[0].source_locator.precision == "exact"
    with pdfium.PdfDocument(transformed) as native:
        page = native[0]
        text = page.get_textpage()
        try:
            points = []
            for x in (span.bbox[0], span.bbox[2]):
                for y in (span.bbox[1], span.bbox[3]):
                    target_x, target_y = c_double(), c_double()
                    assert raw.FPDF_DeviceToPage(page, 0, 0, 765000, 550000, 0,
                                                 round(x * 1000), round(y * 1000), byref(target_x), byref(target_y))
                    points.append((target_x.value, target_y.value))
            xs, ys = zip(*points)
            bounded = text.get_text_bounded(min(xs)-.1, min(ys)-.1, max(xs)+.1, max(ys)+.1)
            assert bounded.strip() == doc.blocks[0].text
        finally:
            text.close()
            page.close()


def test_page_without_native_text_is_only_degraded(tmp_path):
    reader = PdfReader(SOURCES / "F01_policy_multipage.pdf")
    writer = PdfWriter()
    writer.add_page(reader.pages[0])
    writer.add_blank_page(612, 792)
    path = tmp_path / "one-blank-page.pdf"
    writer.write(path)
    doc = ExistingParserAdapter().parse(path, document_id="degraded", document_version_id="1")
    assert [page.page_number for page in doc.pages] == [1, 2]
    assert any(w.code == "PDF_NO_NATIVE_TEXT" for w in doc.document_metadata.warnings)
    assert not any(span.page_number == 2 for block in doc.blocks for span in block.source_locator.spans)

