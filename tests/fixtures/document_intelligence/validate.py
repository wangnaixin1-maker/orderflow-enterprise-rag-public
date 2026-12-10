"""Read-only, local M2-01 corpus validation and optional legacy Parser baseline.

Usage: .venv/Scripts/python.exe -B tests/fixtures/document_intelligence/validate.py
       .venv/Scripts/python.exe -B tests/fixtures/document_intelligence/validate.py --legacy-baseline
"""

from __future__ import annotations

import argparse
import csv
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
import sys

from docx import Document
from openpyxl import load_workbook
from pypdf import PdfReader

from generate import build_payloads


HERE = Path(__file__).resolve().parent
PROJECT = HERE.parents[2]


def require(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def normalize(value: str) -> str:
    return " ".join(value.replace("|", " ").split())


def validate_manifest(root: Path) -> tuple[dict, dict[str, bytes]]:
    manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
    require(manifest["fixture_ids"] == [f"F{i:02d}" for i in range(1, 8)], "fixture IDs")
    generated = build_payloads()
    require((root / "manifest.json").read_bytes() == generated["manifest.json"], "manifest reproducibility")
    seen = set()
    for entry in manifest["files"]:
        name = entry["path"]
        require(name not in seen, f"duplicate manifest path: {name}")
        seen.add(name)
        path = root / name
        require(path.is_file() and path.resolve().is_relative_to(root.resolve()), f"missing or escaped: {name}")
        actual = path.read_bytes()
        require(len(actual) == entry["bytes"], f"size mismatch: {name}")
        require(sha256(actual).hexdigest() == entry["sha256"], f"hash mismatch: {name}")
        require(actual == generated[name], f"non-reproducible: {name}")
    require(seen == set(generated) - {"manifest.json"}, "manifest entries incomplete")
    require(len([p for p in seen if p.startswith("source/")]) == 8, "source count")
    require(len([p for p in seen if p.startswith("expected/")]) == 7, "expected count")
    require("questions/questions.json" in seen, "questions missing")
    print(f"PASS manifest: {len(seen)} files, hashes, sizes, byte-for-byte regeneration")
    return manifest, generated


def validate_expected(root: Path) -> dict[str, dict]:
    values = {}
    for number in range(1, 8):
        fixture_id = f"F{number:02d}"
        value = json.loads((root / "expected" / f"{fixture_id}.json").read_text(encoding="utf-8"))
        require(value["fixture_id"] == fixture_id, f"expected ID {fixture_id}")
        require(value["source_files"] and value["elements"], f"missing content {fixture_id}")
        require(value["structure_boundaries"] and value["location_tolerance"], f"missing structure {fixture_id}")
        ids = [e["id"] for e in value["elements"]]
        require(len(ids) == len(set(ids)), f"duplicate element ID {fixture_id}")
        require(ids == value["expected_reading_order"], f"reading order {fixture_id}")
        require({a["element_id"] for a in value["key_text_assertions"]} <= set(ids), f"key texts {fixture_id}")
        require(all(e["kind"] and e["text"] and e["location"] for e in value["elements"]), f"element data {fixture_id}")
        require(all((root / path).is_file() for path in value["source_files"]), f"source paths {fixture_id}")
        values[fixture_id] = value
    require({e["location"].get("level") for e in values["F01"]["elements"]} >= {1, 2, 3}, "F01 H1/H2/H3")
    require({e["kind"] for e in values["F01"]["elements"]} >= {"ordered_list_item", "unordered_list_item"}, "F01 lists")
    f02 = values["F02"]
    continuity = next(x for x in f02["structure_boundaries"] if x["kind"] == "table_continuation")
    require(continuity["repeated_header_ids"] == ["f02-header-1", "f02-header-2"], "F02 repeated header")
    require([r["line"] for r in f02["tables"][0]["rows"]] == list(range(1, 7)), "F02 row sequence")
    require(f02["tables"][0]["rows"][-1]["material_code"] == "MAT-206", "F02 last code")
    require(len(values["F04"]["tables"][0]["merged_ranges"]) == 2, "F04 merges")
    require([x["name"] for x in values["F05"]["sheets"]] == ["Stock", "Reservations"], "F05 sheets")
    require(len(values["F07"]["source_files"]) == 2, "F07 MD/TXT")
    print("PASS expected: 7 logical structures, locations, boundaries, table relations")
    return values


def validate_sources(root: Path, expected: dict[str, dict]) -> None:
    for fixture_id in ("F01", "F02"):
        source = root / expected[fixture_id]["source_files"][0]
        reader = PdfReader(BytesIO(source.read_bytes()))
        require(len(reader.pages) == expected[fixture_id]["page_count"] == 2, f"{fixture_id} pages")
        texts = [normalize(page.extract_text() or "") for page in reader.pages]
        cursor = {1: 0, 2: 0}
        for item in expected[fixture_id]["elements"]:
            page = item["location"]["page"]
            needle = normalize(item["text"])
            if item["kind"] == "table_header":
                needle = "Line SKU Material code Quantity"
            position = texts[page - 1].find(needle, cursor[page])
            require(position >= 0, f"{fixture_id} page {page} missing/out of order: {item['id']}")
            cursor[page] = position + len(needle)
        print(f"PASS {fixture_id}: PDF opens, 2 pages, text and page reading order")
    table_pdf = PdfReader(BytesIO((root / "source/F02_continued_table.pdf").read_bytes()))
    page_text = [page.extract_text() or "" for page in table_pdf.pages]
    require(all("Line SKU Material code Quantity" in text for text in page_text), "F02 repeated header on both pages")
    require("3 LAB-C-003 MAT-203 18" in page_text[0] and "4 LAB-D-004 MAT-204 3" in page_text[1], "F02 continuation")

    document = Document(BytesIO((root / "source/F03_structured.docx").read_bytes()))
    value = expected["F03"]
    require(not document.tables, "F03 unexpectedly has a table")
    require([p.text for p in document.paragraphs] == [e["text"] for e in value["elements"]], "F03 paragraph order")
    require([p.style.name for p in document.paragraphs][:3] == ["Heading 1", "Heading 2", "Heading 3"], "F03 heading hierarchy")
    require([p.style.name for p in document.paragraphs][4:6] == ["List Number", "List Number"], "F03 numbering")
    require(document.sections[0].header.paragraphs[0].text == value["header_text"], "F03 header")
    require(document.sections[0].footer.paragraphs[0].text == value["footer_text"], "F03 footer")
    print("PASS F03: DOCX hierarchy, paragraphs, numbered list, header/footer")

    document = Document(BytesIO((root / "source/F04_merged_table.docx").read_bytes()))
    value = expected["F04"]
    require(len(document.tables) == 1, "F04 table count")
    table = document.tables[0]
    require(len(table.rows) == 5 and len(table.columns) == 4, "F04 table geometry")
    require(table.cell(0, 0).text == table.cell(0, 3).text == "Inspection result overview", "F04 horizontal merge")
    require(table.cell(2, 0).text.strip() == table.cell(3, 0).text.strip() == "North wing", "F04 vertical merge")
    require([table.cell(1, col).text for col in range(4)] == value["tables"][0]["headers"], "F04 headers")
    for row_number, row in enumerate(value["tables"][0]["rows"], 2):
        require([table.cell(row_number, col).text.strip() for col in range(4)] ==
                [row[key] for key in ("area", "device", "status", "owner")], f"F04 row {row_number}")
    require(table.cell(0, 0)._tc.tcPr.gridSpan.val == 4, "F04 horizontal merge XML")
    require(table.rows[2]._tr.tc_lst[0].tcPr.vMerge.val == "restart", "F04 vertical merge XML")
    require(table.rows[3]._tr.tc_lst[0].tcPr.vMerge.val == "continue", "F04 continuation merge XML")
    body_types = [node.tag.rsplit("}", 1)[-1] for node in document.element.body if node.tag.rsplit("}", 1)[-1] != "sectPr"]
    require(body_types == ["p", "p", "tbl", "p"], "F04 paragraph/table order")
    require(document.sections[0].header.paragraphs[0].text == value["header_text"], "F04 header")
    require(document.sections[0].footer.paragraphs[0].text == value["footer_text"], "F04 footer")
    print("PASS F04: DOCX table rows, both merge axes, body order, header/footer")

    workbook = load_workbook(BytesIO((root / "source/F05_inventory.xlsx").read_bytes()), read_only=False, data_only=True)
    value = expected["F05"]
    require(workbook.sheetnames == [s["name"] for s in value["sheets"]], "F05 sheet order")
    for sheet_value in value["sheets"]:
        sheet = workbook[sheet_value["name"]]
        require({str(r) for r in sheet.merged_cells.ranges} == set(sheet_value["merged_ranges"]), f"F05 merge {sheet.title}")
        require([sheet.cell(2, col).value for col in range(1, len(sheet_value["headers"]) + 1)] == sheet_value["headers"], f"F05 header {sheet.title}")
        for row_number, row in enumerate(sheet_value["rows"], 3):
            require([sheet.cell(row_number, col).value for col in range(1, len(row) + 1)] == row, f"F05 row {sheet.title}:{row_number}")
        require(all(sheet[cell].value is None for cell in sheet_value["blank_cells"]), f"F05 blanks {sheet.title}")
    workbook.close()
    print("PASS F05: XLSX sheets, numeric/blank cells, merges and row mapping")

    with (root / "source/F06_purchasing.csv").open("r", encoding="utf-8", newline="") as source:
        rows = list(csv.reader(source))
    require(rows[0] == expected["F06"]["table"]["headers"], "F06 CSV header")
    require(rows[1:] == expected["F06"]["table"]["rows"], "F06 CSV rows")
    require(rows[1][3] == "12.50" and rows[1][4] == "轴承采购", "F06 price/Chinese")
    print("PASS F06: UTF-8 CSV, header/data rows, Chinese and decimal price")

    markdown = (root / "source/F07_guide.md").read_text(encoding="utf-8")
    note = (root / "source/F07_notes.txt").read_text(encoding="utf-8")
    require("```python\n" in markdown and '\n```\n' in markdown, "F07 code fence")
    require(max(map(len, markdown.splitlines())) > expected["F07"]["long_paragraph_min_chars"], "F07 long paragraph")
    cursor = {"source/F07_guide.md": 0, "source/F07_notes.txt": 0}
    for item in expected["F07"]["elements"]:
        name = item["location"]["file"]
        content = markdown if name.endswith(".md") else note
        position = content.find(item["text"], cursor[name])
        require(position >= 0, f"F07 missing/out of order: {item['id']}")
        cursor[name] = position + len(item["text"])
    print("PASS F07: Markdown/TXT headings, lists, code, long text, special symbols")


def validate_questions(root: Path, expected: dict[str, dict]) -> None:
    questions = json.loads((root / "questions/questions.json").read_text(encoding="utf-8"))
    require(len(questions) >= 5, "question count")
    require({q["fixture_id"] for q in questions} == set(expected), "question fixture coverage")
    require(len({q["question_id"] for q in questions}) == len(questions), "duplicate question ID")
    for item in questions:
        fixture = expected[item["fixture_id"]]
        location = item["expected_evidence_location"]
        element = next((e for e in fixture["elements"] if e["id"] == location["element_id"]), None)
        require(element is not None, f"question evidence element {item['question_id']}")
        require(location["source_file"] in fixture["source_files"], f"question source {item['question_id']}")
        require(item["expected_answer"] in element["text"], f"question answer {item['question_id']}")
        require(all(location.get(k) == v for k, v in element["location"].items() if k in location),
                f"question location {item['question_id']}")
        require((root / location["source_file"]).is_file(), f"question file {item['question_id']}")
    print(f"PASS questions: {len(questions)} answers mapped to evidence and all 7 fixtures")


def legacy_baseline(root: Path) -> None:
    """Observe current parser; these observations never enter expected/*.json."""
    sys.path.insert(0, str(PROJECT))
    from app.document_parser import extract_document, extract_docx_file
    from app.document_storage import validate_document_filename
    from app.ocr import DocumentOCRFailure
    allowed = [
        ("F01", "source/F01_policy_multipage.pdf", 2),
        ("F02", "source/F02_continued_table.pdf", 2),
        ("F03", "source/F03_structured.docx", 8),
        ("F07-MD", "source/F07_guide.md", None),
        ("F07-TXT", "source/F07_notes.txt", None),
    ]
    for label, name, expected_count in allowed:
        result = extract_document(root / name, 1)
        segments = result["segments"]
        require(result["document_version_id"] == 1 and segments, f"legacy {label} empty")
        if expected_count is not None:
            require(len(segments) == expected_count, f"legacy {label} count")
        print(f"LEGACY {label}: SUCCESS segments={len(segments)} pages={sorted({s['page_number'] for s in segments if s['page_number'] is not None})}")
    try:
        extract_docx_file(root / "source/F04_merged_table.docx")
    except ValueError as error:
        require("不支持表格" in str(error), "legacy F04 rejection detail")
        print(f"LEGACY F04: REJECTED direct={error}")
    else:
        raise AssertionError("legacy F04 unexpectedly accepted")
    for label, name in [("F04", "F04_merged_table.docx"), ("F05", "F05_inventory.xlsx"), ("F06", "F06_purchasing.csv")]:
        try:
            extract_document(root / "source" / name, 1)
        except DocumentOCRFailure as error:
            require(error.code == "DOCUMENT_PARSE_FAILED", f"legacy {label} error code")
            print(f"LEGACY {label}: REJECTED public_parser={error.code}")
        else:
            raise AssertionError(f"legacy {label} unexpectedly accepted")
    for name in ("F05_inventory.xlsx", "F06_purchasing.csv"):
        try:
            validate_document_filename(name)
        except ValueError as error:
            require("不支持的文件类型" in str(error), f"legacy upload {name}")
            print(f"LEGACY {name}: REJECTED upload={error}")
        else:
            raise AssertionError(f"legacy upload {name} unexpectedly accepted")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=HERE)
    parser.add_argument("--legacy-baseline", action="store_true")
    args = parser.parse_args()
    root = args.root.resolve()
    validate_manifest(root)
    expected = validate_expected(root)
    validate_sources(root, expected)
    validate_questions(root, expected)
    if args.legacy_baseline:
        legacy_baseline(root)
    print("PASS M2-01 local validation")


if __name__ == "__main__":
    main()
