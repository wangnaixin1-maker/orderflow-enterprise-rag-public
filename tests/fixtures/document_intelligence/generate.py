"""Build the M2-01 synthetic corpus in a NEW directory; never replace a file.

Usage: .venv/Scripts/python.exe tests/fixtures/document_intelligence/generate.py
       .venv/Scripts/python.exe tests/fixtures/document_intelligence/generate.py --output NEW_DIR
"""

from __future__ import annotations

import argparse
import csv
from datetime import datetime, timezone
from hashlib import sha256
from io import BytesIO, StringIO
import json
from pathlib import Path
import re
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

from docx import Document
from openpyxl import Workbook


HERE = Path(__file__).resolve().parent
STAMP = (2020, 1, 1, 0, 0, 0)


def json_bytes(value: object) -> bytes:
    return (json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")


def stable_zip(raw: bytes, *, modified_timestamp: str | None = None) -> bytes:
    """Normalize library ZIP timestamps and member order for byte reproducibility."""
    target = BytesIO()
    with ZipFile(BytesIO(raw), "r") as source, ZipFile(target, "w") as output:
        for name in sorted(source.namelist()):
            info = ZipInfo(name, STAMP)
            info.compress_type = ZIP_DEFLATED
            info.external_attr = 0o600 << 16
            data = source.read(name)
            if name == "docProps/core.xml" and modified_timestamp is not None:
                data, count = re.subn(
                    rb"(<dcterms:modified[^>]*>)[^<]*(</dcterms:modified>)",
                    lambda match: match.group(1) + modified_timestamp.encode("ascii") + match.group(2),
                    data,
                )
                if count != 1:
                    raise ValueError("XLSX modified timestamp missing")
            output.writestr(info, data)
    return target.getvalue()


def pdf_escape(value: str) -> str:
    value.encode("ascii")  # built-in Helvetica: intentionally ASCII source text
    return value.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def pdf_page(lines: list[tuple[int, int, int, str]], grid: list[tuple[int, int, int, int]] = []) -> bytes:
    parts = []
    for x, y, size, value in lines:
        parts.append(f"BT /F1 {size} Tf {x} {y} Td ({pdf_escape(value)}) Tj ET")
    for x1, y1, x2, y2 in grid:
        parts.append(f"{x1} {y1} m {x2} {y2} l S")
    return ("\n".join(parts) + "\n").encode("ascii")


def pdf_document(pages: list[bytes]) -> bytes:
    """Minimal PDF 1.4 with standard Helvetica and stable object offsets."""
    count = len(pages)
    objects: list[bytes] = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        ("<< /Type /Pages /Kids [" + " ".join(f"{4 + i * 2} 0 R" for i in range(count))
         + f"] /Count {count} >>").encode("ascii"),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    for index, content in enumerate(pages):
        page_id, stream_id = 4 + index * 2, 5 + index * 2
        objects.append((f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
                        f"/Resources << /Font << /F1 3 0 R >> >> /Contents {stream_id} 0 R >>").encode("ascii"))
        objects.append(f"<< /Length {len(content)} >>\nstream\n".encode("ascii") + content + b"endstream")
        assert len(objects) == stream_id
    output = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = [0]
    for number, body in enumerate(objects, 1):
        offsets.append(len(output))
        output.extend(f"{number} 0 obj\n".encode("ascii") + body + b"\nendobj\n")
    xref = len(output)
    output.extend(f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode("ascii"))
    for offset in offsets[1:]:
        output.extend(f"{offset:010} 00000 n \n".encode("ascii"))
    output.extend((f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\n"
                   f"startxref\n{xref}\n%%EOF\n").encode("ascii"))
    return bytes(output)


def f01_pdf() -> bytes:
    p1 = [
        (48, 742, 17, "ORDERFLOW INVENTORY AND ORDER POLICY"),
        (48, 694, 15, "Chapter 1. Order confirmation"),
        (48, 660, 13, "1.1 Reservation timing"),
        (48, 628, 11, "Reserve inventory only after the order enters CONFIRMED state."),
        (48, 596, 11, "The reservation is a ledger quantity linked to the confirmed order."),
        (60, 552, 11, "1. Validate the order items."),
        (60, 530, 11, "2. Confirm the order."),
        (60, 488, 11, "- Keep the stock ledger traceable."),
        (60, 466, 11, "- Reject requests with a missing SKU."),
        (270, 35, 10, "Page 1 of 2"),
    ]
    p2 = [
        (48, 742, 17, "ORDERFLOW INVENTORY AND ORDER POLICY"),
        (48, 694, 15, "Chapter 2. Cancellation and release"),
        (48, 660, 13, "2.1 Release rule"),
        (48, 628, 11, "When a CONFIRMED order is CANCELED, release its reserved quantity."),
        (48, 596, 11, "Do not release physical on-hand stock a second time."),
        (60, 552, 11, "- Record the cancellation reason."),
        (60, 530, 11, "- Retain the original order reference."),
        (270, 35, 10, "Page 2 of 2"),
    ]
    return pdf_document([pdf_page(p1), pdf_page(p2)])


F02_ROWS = [
    (1, "LAB-A-001", "MAT-201", 12),
    (2, "LAB-B-002", "MAT-202", 5),
    (3, "LAB-C-003", "MAT-203", 18),
    (4, "LAB-D-004", "MAT-204", 3),
    (5, "LAB-E-005", "MAT-205", 9),
    (6, "LAB-F-006", "MAT-206", 14),
]


def f02_table_page(page: int, rows: list[tuple[int, str, str, int]]) -> bytes:
    title = "Table 1. Approved procurement lines" if page == 1 else "Table 1. Approved procurement lines (continued)"
    lines = [(45, 742, 16, "PURCHASE MATERIALS - CONTINUED TABLE"),
             (45, 702, 12, title),
             (55, 660, 10, "Line"), (170, 660, 10, "SKU"),
             (315, 660, 10, "Material code"), (480, 660, 10, "Quantity")]
    for index, (number, sku, code, quantity) in enumerate(rows):
        y = 620 - 40 * index
        lines.extend([(55, y, 10, str(number)), (170, y, 10, sku),
                      (315, y, 10, code), (480, y, 10, str(quantity))])
    lines.append((270, 35, 10, f"Page {page} of 2"))
    bottom = 640 - 40 * len(rows)
    grid = [(x, 680, x, bottom) for x in (45, 160, 305, 470, 565)]
    grid += [(45, y, 565, y) for y in range(680, bottom - 1, -40)]
    return pdf_page(lines, grid)


def f02_pdf() -> bytes:
    return pdf_document([f02_table_page(1, F02_ROWS[:3]), f02_table_page(2, F02_ROWS[3:])])


def save_docx(document: Document) -> bytes:
    raw = BytesIO()
    document.save(raw)
    return stable_zip(raw.getvalue())


def f03_docx() -> bytes:
    document = Document()
    document.core_properties.title = "Equipment Inspection Standard"
    document.core_properties.created = datetime(2020, 1, 1, tzinfo=timezone.utc)
    document.core_properties.modified = datetime(2020, 1, 1, tzinfo=timezone.utc)
    section = document.sections[0]
    section.header.paragraphs[0].text = "OrderFlow / Equipment Operations"
    section.footer.paragraphs[0].text = "Controlled copy - Page 1"
    document.add_heading("Equipment Inspection Standard", level=1)
    document.add_heading("Chapter 1 Routine checks", level=2)
    document.add_heading("1.1 Pump inspection", level=3)
    document.add_paragraph("Inspect pump P-01 before the morning shift.")
    document.add_paragraph("Check pressure gauge.", style="List Number")
    document.add_paragraph("Record any leakage.", style="List Number")
    document.add_heading("Chapter 2 Escalation", level=2)
    document.add_paragraph("Escalate unresolved alarms to the duty supervisor.")
    return save_docx(document)


def f04_docx() -> bytes:
    document = Document()
    document.core_properties.title = "Inspection Findings"
    document.core_properties.created = datetime(2020, 1, 1, tzinfo=timezone.utc)
    document.core_properties.modified = datetime(2020, 1, 1, tzinfo=timezone.utc)
    document.sections[0].header.paragraphs[0].text = "OrderFlow Inspection"
    document.sections[0].footer.paragraphs[0].text = "Inspection record / internal"
    document.add_heading("Inspection Findings", level=1)
    document.add_paragraph("The table below is the approved inspection sequence.")
    table = document.add_table(rows=5, cols=4)
    table.style = "Table Grid"
    table.cell(0, 0).text = "Inspection result overview"
    table.cell(0, 0).merge(table.cell(0, 3))
    for col, text in enumerate(("Check area", "Device", "Status", "Owner")):
        table.cell(1, col).text = text
    rows = [
        ("North wing", "Pump P-01", "Pass", "Chen"),
        ("", "Valve V-02", "Repair", "Li"),
        ("South wing", "Sensor S-03", "Pass", "Wang"),
    ]
    for row_number, row in enumerate(rows, 2):
        for col, text in enumerate(row):
            table.cell(row_number, col).text = text
    table.cell(2, 0).merge(table.cell(3, 0))
    document.add_paragraph("Repair Valve V-02 before next shift.")
    return save_docx(document)


def f05_xlsx() -> bytes:
    workbook = Workbook()
    workbook.properties.title = "OrderFlow inventory fixture"
    workbook.properties.created = datetime(2020, 1, 1, tzinfo=timezone.utc)
    workbook.properties.modified = datetime(2020, 1, 1, tzinfo=timezone.utc)
    stock = workbook.active
    stock.title = "Stock"
    stock.merge_cells("A1:D1")
    stock["A1"] = "Inventory snapshot"
    stock.append(["SKU", "material_code", "on_hand", "note"])
    stock.append(["LAB-A-001", "MAT-101", 120, None])
    stock.append(["LAB-B-002", "MAT-102", 75, "Safety stock"])
    stock.append(["LAB-C-003", "MAT-103", 0, None])
    reservations = workbook.create_sheet("Reservations")
    reservations.merge_cells("A1:C1")
    reservations["A1"] = "Open reservations"
    reservations.append(["SKU", "order_state", "reserved_qty"])
    reservations.append(["LAB-A-001", "CONFIRMED", 12])
    reservations.append(["LAB-B-002", "PENDING", 0])
    raw = BytesIO()
    workbook.save(raw)
    workbook.close()
    # openpyxl rewrites Modified with the wall clock during save. Freeze the
    # first corpus generation timestamp so existing create-only artifacts stay
    # byte-for-byte reproducible without replacing them.
    return stable_zip(raw.getvalue(), modified_timestamp="2026-11-17T09:23:52Z")


def f06_csv() -> bytes:
    output = StringIO(newline="")
    writer = csv.writer(output, lineterminator="\n")
    writer.writerow(["SKU", "物料编码", "数量", "单价", "说明"])
    writer.writerow(["LAB-A-001", "MAT-101", "12", "12.50", "轴承采购"])
    writer.writerow(["LAB-B-002", "MAT-102", "5", "8.75", "密封圈补货"])
    writer.writerow(["LAB-C-003", "MAT-103", "2", "120.00", "巡检传感器"])
    return output.getvalue().encode("utf-8")


def f07_markdown() -> bytes:
    long_text = ("Long paragraph anchor: " +
                 "Inventory evidence must preserve source order, exact symbols, and the distinction between "
                 "on-hand and reserved quantity. " * 13 + "END-OF-LONG-PARAGRAPH.")
    return ("# Purchase and inspection field notes\n\n"
            "## Purchase workflow\n\n"
            "- Verify SKU LAB-A-001 before approval.\n"
            "- Record the material code MAT-101.\n\n"
            "1. Confirm the order.\n"
            "2. Reserve the approved quantity.\n\n"
            "```python\nif order.status == \"CONFIRMED\":\n    reserve(order.sku)\n```\n\n"
            "## Equipment checks\n\n"
            "Special symbols: # @ & < > [ ] { } | \\ and 中文标记。\n\n"
            + long_text + "\n").encode("utf-8")


def f07_txt() -> bytes:
    return ("OrderFlow independent plain text note\n\n"
            "Device P-01 is inspected before the morning shift.\n"
            "The inspection result is recorded in the equipment log.\n\n"
            "Special symbols: # @ & < > and 中文说明。\n").encode("utf-8")


def element(id: str, kind: str, text: str, **location: object) -> dict:
    return {"id": id, "kind": kind, "text": text, "location": location}


def expected(fixture_id: str, source_files: list[str], elements: list[dict],
             boundaries: list[dict], tolerance: dict, **extra: object) -> dict:
    return {"fixture_id": fixture_id, "source_files": source_files,
            "elements": elements, "expected_reading_order": [item["id"] for item in elements],
            "structure_boundaries": boundaries, "location_tolerance": tolerance,
            "key_text_assertions": [{"element_id": item["id"], "text": item["text"]}
                                    for item in elements if item["kind"] not in {"page_marker"}],
            **extra}


def expected_payloads() -> dict[str, dict]:
    f01 = expected("F01", ["source/F01_policy_multipage.pdf"], [
        element("f01-h1", "heading", "ORDERFLOW INVENTORY AND ORDER POLICY", page=1, level=1),
        element("f01-h2-1", "heading", "Chapter 1. Order confirmation", page=1, level=2),
        element("f01-h3-1", "heading", "1.1 Reservation timing", page=1, level=3),
        element("f01-p-reserve", "paragraph", "Reserve inventory only after the order enters CONFIRMED state.", page=1),
        element("f01-p-ledger", "paragraph", "The reservation is a ledger quantity linked to the confirmed order.", page=1),
        element("f01-ol-1", "ordered_list_item", "1. Validate the order items.", page=1, ordinal=1),
        element("f01-ol-2", "ordered_list_item", "2. Confirm the order.", page=1, ordinal=2),
        element("f01-ul-1", "unordered_list_item", "- Keep the stock ledger traceable.", page=1),
        element("f01-ul-2", "unordered_list_item", "- Reject requests with a missing SKU.", page=1),
        element("f01-page-1", "page_marker", "Page 1 of 2", page=1),
        element("f01-h2-2", "heading", "Chapter 2. Cancellation and release", page=2, level=2),
        element("f01-h3-2", "heading", "2.1 Release rule", page=2, level=3),
        element("f01-p-cancel", "paragraph", "When a CONFIRMED order is CANCELED, release its reserved quantity.", page=2),
        element("f01-p-onhand", "paragraph", "Do not release physical on-hand stock a second time.", page=2),
        element("f01-ul-3", "unordered_list_item", "- Record the cancellation reason.", page=2),
        element("f01-ul-4", "unordered_list_item", "- Retain the original order reference.", page=2),
        element("f01-page-2", "page_marker", "Page 2 of 2", page=2),
    ], [{"kind": "page_break", "after": "f01-page-1", "before": "f01-h2-2"},
        {"kind": "chapter", "starts_at": "f01-h2-2", "chapter_number": 2}],
        {"page": 0, "relative_order": 0}, page_count=2)

    f02_elements = [
        element("f02-title", "heading", "PURCHASE MATERIALS - CONTINUED TABLE", page=1, level=1),
        element("f02-caption-1", "table_caption", "Table 1. Approved procurement lines", page=1),
        element("f02-header-1", "table_header", "Line | SKU | Material code | Quantity", page=1),
    ]
    for number, sku, code, quantity in F02_ROWS[:3]:
        f02_elements.append(element(f"f02-row-{number}", "table_row", f"{number} | {sku} | {code} | {quantity}", page=1, row=number))
    f02_elements += [element("f02-page-1", "page_marker", "Page 1 of 2", page=1),
                     element("f02-caption-2", "table_caption", "Table 1. Approved procurement lines (continued)", page=2),
                     element("f02-header-2", "table_header", "Line | SKU | Material code | Quantity", page=2)]
    for number, sku, code, quantity in F02_ROWS[3:]:
        f02_elements.append(element(f"f02-row-{number}", "table_row", f"{number} | {sku} | {code} | {quantity}", page=2, row=number))
    f02_elements.append(element("f02-page-2", "page_marker", "Page 2 of 2", page=2))
    f02 = expected("F02", ["source/F02_continued_table.pdf"], f02_elements,
        [{"kind": "table_continuation", "table_id": "table-1", "from_page": 1, "to_page": 2,
          "repeated_header_ids": ["f02-header-1", "f02-header-2"],
          "last_row_before_break": "f02-row-3", "first_row_after_break": "f02-row-4"}],
        {"page": 0, "row_order": 0}, page_count=2,
        tables=[{"id": "table-1", "pages": [1, 2], "headers": ["Line", "SKU", "Material code", "Quantity"],
                 "rows": [{"line": n, "sku": sku, "material_code": code, "quantity": qty, "page": 1 if n <= 3 else 2}
                          for n, sku, code, qty in F02_ROWS]}])

    f03 = expected("F03", ["source/F03_structured.docx"], [
        element("f03-h1", "heading", "Equipment Inspection Standard", body_order=1, level=1),
        element("f03-h2-1", "heading", "Chapter 1 Routine checks", body_order=2, level=2),
        element("f03-h3", "heading", "1.1 Pump inspection", body_order=3, level=3),
        element("f03-p-pump", "paragraph", "Inspect pump P-01 before the morning shift.", body_order=4),
        element("f03-list-1", "numbered_list_item", "Check pressure gauge.", body_order=5, ordinal=1),
        element("f03-list-2", "numbered_list_item", "Record any leakage.", body_order=6, ordinal=2),
        element("f03-h2-2", "heading", "Chapter 2 Escalation", body_order=7, level=2),
        element("f03-p-escalate", "paragraph", "Escalate unresolved alarms to the duty supervisor.", body_order=8),
    ], [{"kind": "section", "starts_at": "f03-h2-1"}, {"kind": "section", "starts_at": "f03-h2-2"}],
        {"body_order": 0, "page": "not_asserted"},
        header_text="OrderFlow / Equipment Operations", footer_text="Controlled copy - Page 1")

    f04 = expected("F04", ["source/F04_merged_table.docx"], [
        element("f04-h1", "heading", "Inspection Findings", body_order=1, level=1),
        element("f04-p-before", "paragraph", "The table below is the approved inspection sequence.", body_order=2),
        element("f04-table-title", "table_title", "Inspection result overview", body_order=3, table_row=1),
        element("f04-header", "table_header", "Check area | Device | Status | Owner", body_order=3, table_row=2),
        element("f04-row-1", "table_row", "North wing | Pump P-01 | Pass | Chen", body_order=3, table_row=3),
        element("f04-row-2", "table_row", "North wing | Valve V-02 | Repair | Li", body_order=3, table_row=4),
        element("f04-row-3", "table_row", "South wing | Sensor S-03 | Pass | Wang", body_order=3, table_row=5),
        element("f04-p-after", "paragraph", "Repair Valve V-02 before next shift.", body_order=4),
    ], [{"kind": "body_sequence", "ordered_types": ["paragraph", "paragraph", "table", "paragraph"]},
        {"kind": "table", "starts_at": "f04-table-title", "ends_at": "f04-row-3"}],
        {"body_order": 0, "table_row": 0, "page": "not_asserted"},
        tables=[{"id": "inspection-table", "headers": ["Check area", "Device", "Status", "Owner"],
                 "merged_ranges": [
                     {"start_row": 1, "start_col": 1, "end_row": 1, "end_col": 4, "text": "Inspection result overview"},
                     {"start_row": 3, "start_col": 1, "end_row": 4, "end_col": 1, "text": "North wing"}],
                 "rows": [{"area": "North wing", "device": "Pump P-01", "status": "Pass", "owner": "Chen"},
                          {"area": "North wing", "device": "Valve V-02", "status": "Repair", "owner": "Li"},
                          {"area": "South wing", "device": "Sensor S-03", "status": "Pass", "owner": "Wang"}]}],
        header_text="OrderFlow Inspection", footer_text="Inspection record / internal")

    f05 = expected("F05", ["source/F05_inventory.xlsx"], [
        element("f05-stock-title", "sheet_title", "Inventory snapshot", sheet="Stock", cell="A1"),
        element("f05-stock-header", "table_header", "SKU | material_code | on_hand | note", sheet="Stock", row=2),
        element("f05-stock-a", "table_row", "LAB-A-001 | MAT-101 | 120 | blank", sheet="Stock", row=3),
        element("f05-stock-b", "table_row", "LAB-B-002 | MAT-102 | 75 | Safety stock", sheet="Stock", row=4),
        element("f05-stock-c", "table_row", "LAB-C-003 | MAT-103 | 0 | blank", sheet="Stock", row=5),
        element("f05-res-title", "sheet_title", "Open reservations", sheet="Reservations", cell="A1"),
        element("f05-res-header", "table_header", "SKU | order_state | reserved_qty", sheet="Reservations", row=2),
        element("f05-res-a", "table_row", "LAB-A-001 | CONFIRMED | 12", sheet="Reservations", row=3),
        element("f05-res-b", "table_row", "LAB-B-002 | PENDING | 0", sheet="Reservations", row=4),
    ], [{"kind": "sheet", "name": "Stock", "next_sheet": "Reservations"},
        {"kind": "table", "sheet": "Stock", "header_row": 2, "data_rows": [3, 4, 5]},
        {"kind": "table", "sheet": "Reservations", "header_row": 2, "data_rows": [3, 4]}],
        {"sheet_order": 0, "row": 0, "cell": 0},
        sheets=[{"name": "Stock", "merged_ranges": ["A1:D1"], "blank_cells": ["D3", "D5"],
                 "headers": ["SKU", "material_code", "on_hand", "note"],
                 "rows": [["LAB-A-001", "MAT-101", 120, None], ["LAB-B-002", "MAT-102", 75, "Safety stock"],
                          ["LAB-C-003", "MAT-103", 0, None]]},
                {"name": "Reservations", "merged_ranges": ["A1:C1"], "blank_cells": [],
                 "headers": ["SKU", "order_state", "reserved_qty"],
                 "rows": [["LAB-A-001", "CONFIRMED", 12], ["LAB-B-002", "PENDING", 0]]}])

    f06 = expected("F06", ["source/F06_purchasing.csv"], [
        element("f06-header", "table_header", "SKU | 物料编码 | 数量 | 单价 | 说明", row=1),
        element("f06-row-a", "table_row", "LAB-A-001 | MAT-101 | 12 | 12.50 | 轴承采购", row=2),
        element("f06-row-b", "table_row", "LAB-B-002 | MAT-102 | 5 | 8.75 | 密封圈补货", row=3),
        element("f06-row-c", "table_row", "LAB-C-003 | MAT-103 | 2 | 120.00 | 巡检传感器", row=4),
    ], [{"kind": "table", "header_row": 1, "data_rows": [2, 3, 4]}], {"row": 0},
        table={"headers": ["SKU", "物料编码", "数量", "单价", "说明"],
               "rows": [["LAB-A-001", "MAT-101", "12", "12.50", "轴承采购"],
                        ["LAB-B-002", "MAT-102", "5", "8.75", "密封圈补货"],
                        ["LAB-C-003", "MAT-103", "2", "120.00", "巡检传感器"]]})

    long_text = f07_markdown().decode("utf-8").split("Long paragraph anchor: ", 1)[1].strip()
    f07 = expected("F07", ["source/F07_guide.md", "source/F07_notes.txt"], [
        element("f07-md-h1", "heading", "# Purchase and inspection field notes", file="source/F07_guide.md", level=1),
        element("f07-md-h2-a", "heading", "## Purchase workflow", file="source/F07_guide.md", level=2),
        element("f07-md-ul-1", "unordered_list_item", "- Verify SKU LAB-A-001 before approval.", file="source/F07_guide.md"),
        element("f07-md-ul-2", "unordered_list_item", "- Record the material code MAT-101.", file="source/F07_guide.md"),
        element("f07-md-ol-1", "ordered_list_item", "1. Confirm the order.", file="source/F07_guide.md"),
        element("f07-md-ol-2", "ordered_list_item", "2. Reserve the approved quantity.", file="source/F07_guide.md"),
        element("f07-md-code", "code_block", 'if order.status == "CONFIRMED":\n    reserve(order.sku)', file="source/F07_guide.md"),
        element("f07-md-h2-b", "heading", "## Equipment checks", file="source/F07_guide.md", level=2),
        element("f07-md-symbols", "paragraph", "Special symbols: # @ & < > [ ] { } | \\ and 中文标记。", file="source/F07_guide.md"),
        element("f07-md-long", "long_paragraph", "Long paragraph anchor: " + long_text, file="source/F07_guide.md"),
        element("f07-txt-title", "paragraph", "OrderFlow independent plain text note", file="source/F07_notes.txt"),
        element("f07-txt-device", "paragraph", "Device P-01 is inspected before the morning shift.", file="source/F07_notes.txt"),
        element("f07-txt-log", "paragraph", "The inspection result is recorded in the equipment log.", file="source/F07_notes.txt"),
        element("f07-txt-symbols", "paragraph", "Special symbols: # @ & < > and 中文说明。", file="source/F07_notes.txt"),
    ], [{"kind": "file", "name": "source/F07_guide.md", "next_file": "source/F07_notes.txt"},
        {"kind": "code_fence", "starts_after": "f07-md-ol-2", "ends_before": "f07-md-h2-b"}],
        {"file": 0, "relative_order": 0}, long_paragraph_min_chars=800)
    return {value["fixture_id"]: value for value in (f01, f02, f03, f04, f05, f06, f07)}


def questions() -> list[dict]:
    entries = [
        ("Q01", "库存预留发生在订单哪个状态之后？", "CONFIRMED", "F01", "f01-p-reserve", "source/F01_policy_multipage.pdf", {"page": 1}),
        ("Q02", "订单取消后释放什么库存？", "reserved quantity", "F01", "f01-p-cancel", "source/F01_policy_multipage.pdf", {"page": 2}),
        ("Q03", "取消订单后的释放规定属于第几章？", "Chapter 2", "F01", "f01-h2-2", "source/F01_policy_multipage.pdf", {"page": 2}),
        ("Q04", "跨页表格最后一行对应哪个物料编码？", "MAT-206", "F02", "f02-row-6", "source/F02_continued_table.pdf", {"page": 2, "row": 6}),
        ("Q05", "设备 P-01 应在什么时候巡检？", "before the morning shift", "F03", "f03-p-pump", "source/F03_structured.docx", {"body_order": 4}),
        ("Q06", "复杂巡检表中 Valve V-02 的状态是什么？", "Repair", "F04", "f04-row-2", "source/F04_merged_table.docx", {"table_row": 4}),
        ("Q07", "库存工作簿 Stock Sheet 中 LAB-A-001 的在库数是多少？", "120", "F05", "f05-stock-a", "source/F05_inventory.xlsx", {"sheet": "Stock", "row": 3, "column": "C"}),
        ("Q08", "SKU LAB-A-001 的单价是多少？", "12.50", "F06", "f06-row-a", "source/F06_purchasing.csv", {"row": 2, "column": "单价"}),
        ("Q09", "Markdown 代码块在哪个订单状态执行预留？", "CONFIRMED", "F07", "f07-md-code", "source/F07_guide.md", {"section": "Purchase workflow"}),
        ("Q10", "独立 TXT 中设备 P-01 在何时巡检？", "before the morning shift", "F07", "f07-txt-device", "source/F07_notes.txt", {"paragraph": 2}),
    ]
    return [{"question_id": qid, "question": question, "expected_answer": answer, "fixture_id": fixture,
             "expected_evidence_location": {"source_file": source, "element_id": element_id, **location}}
            for qid, question, answer, fixture, element_id, source, location in entries]


def build_payloads() -> dict[str, bytes]:
    payloads = {
        "source/F01_policy_multipage.pdf": f01_pdf(),
        "source/F02_continued_table.pdf": f02_pdf(),
        "source/F03_structured.docx": f03_docx(),
        "source/F04_merged_table.docx": f04_docx(),
        "source/F05_inventory.xlsx": f05_xlsx(),
        "source/F06_purchasing.csv": f06_csv(),
        "source/F07_guide.md": f07_markdown(),
        "source/F07_notes.txt": f07_txt(),
    }
    payloads.update({f"expected/{id}.json": json_bytes(value) for id, value in expected_payloads().items()})
    payloads["questions/questions.json"] = json_bytes(questions())
    manifest = {"corpus_id": "OrderFlow-M2-01", "fixture_ids": [f"F{i:02d}" for i in range(1, 8)],
                "generation": "deterministic; create-only; no model or external service",
                "files": [{"path": path, "bytes": len(content), "sha256": sha256(content).hexdigest()}
                          for path, content in sorted(payloads.items())]}
    payloads["manifest.json"] = json_bytes(manifest)
    return payloads


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=HERE)
    args = parser.parse_args()
    root = args.output.resolve()
    payloads = build_payloads()
    conflicts = [str(root / name) for name in payloads if (root / name).exists()]
    if conflicts:
        raise SystemExit("Refusing to overwrite existing files:\n" + "\n".join(conflicts))
    for name, content in sorted(payloads.items()):
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("xb") as output:
            output.write(content)
        print(f"CREATED {name} {len(content)} bytes")


if __name__ == "__main__":
    main()
