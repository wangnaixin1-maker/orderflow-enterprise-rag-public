"""Run both local parsers on source files, then grade against M2-01 Expected."""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from ctypes import byref, c_double
from dataclasses import dataclass
from hashlib import sha256
from importlib.metadata import version
import json
from pathlib import Path
import re
from statistics import median
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import perf_counter
import unicodedata
from unittest.mock import patch
from xml.etree import ElementTree
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.canonical_schemas import CanonicalDocument
from app.parser_adapter import ExistingParserAdapter, ParserAdapterError

FIXTURES = ROOT / "tests/fixtures/document_intelligence"
RUN_TIMEOUT_SECONDS = 75
TRIALS = 3
PDF_TABLE_ROWS = {"table_header", "table_row"}


# Run the same worker module in this interpreter, then read the live process's OS high-water mark.
# Windows can discard the parsing high-water mark by the time the parent observes process exit.
_MEASURE_PARSER = """
import ctypes as ct
import json
import os
import runpy
import sys

class Counters(ct.Structure):
    _fields_ = [
        ("size", ct.c_uint32), ("faults", ct.c_uint32), ("peak", ct.c_size_t), ("current", ct.c_size_t),
        ("peak_paged", ct.c_size_t), ("paged", ct.c_size_t), ("peak_nonpaged", ct.c_size_t),
        ("nonpaged", ct.c_size_t), ("pagefile", ct.c_size_t), ("peak_pagefile", ct.c_size_t),
    ]

kernel = ct.WinDLL("kernel32")
kernel.GetCurrentProcess.restype = ct.c_void_p
metrics = ct.WinDLL("psapi", use_last_error=True).GetProcessMemoryInfo
metrics.argtypes = [ct.c_void_p, ct.POINTER(Counters), ct.c_uint32]
counters = Counters()
counters.size = ct.sizeof(counters)
module, output, *arguments = sys.argv[1:]
sys.argv[:] = [module, *arguments]
try:
    runpy.run_module(module, run_name="__main__", alter_sys=True)
finally:
    measurement = {"pid": os.getpid(), "parent_pid": os.getppid(), "module": module}
    if metrics(kernel.GetCurrentProcess(), ct.byref(counters), counters.size) and counters.peak:
        measurement["peak_working_set_bytes"] = counters.peak
    else:
        measurement["error"] = f"GetProcessMemoryInfo returned no peak (WinError {ct.get_last_error()})"
    with open(output, "x", encoding="utf-8") as stream:
        json.dump(measurement, stream)
"""


def _parse(mode, path):
    if mode == "canonical":
        try:
            document = ExistingParserAdapter().parse(path, document_id=f"m2-01:{path.stem}", document_version_id="1")
            content = document.model_dump(mode="json")
        except ParserAdapterError as error:
            result = {"status": "REJECTED", "error": error.code, "message": str(error)}
        else:
            status = "DEGRADED" if document.document_metadata.warnings else "SUCCESS"
            result = {"status": status, "output": content}
    else:
        from app.document_parser import extract_document
        from app.ocr import DocumentOCRFailure
        try:
            result = {"status": "SUCCESS", "output": extract_document(path, 1)}
        except (DocumentOCRFailure, ValueError) as error:
            result = {"status": "REJECTED", "error": getattr(error, "code", type(error).__name__), "message": str(error)}
    return result


def _worker(mode, path):
    module = "app.parser_adapter" if mode == "canonical" else "app.document_parse_worker"
    with TemporaryDirectory(prefix="orderflow-parser-peak-") as directory:
        metric = Path(directory) / "peak.json"
        processes = []
        launch = subprocess.Popen

        def capture(command, *args, **kwargs):
            is_parser = isinstance(command, (list, tuple)) and list(command[2:4]) == ["-m", module]
            if is_parser and sys.platform == "win32":
                command = [*command[:2], "-c", _MEASURE_PARSER, module, str(metric), *command[4:]]
            process = launch(command, *args, **kwargs)
            if is_parser:
                processes.append(process)
            return process

        # Instrument only the comparison's launch of the real parser child. Keep its module and arguments.
        with patch.object(subprocess, "Popen", capture):
            result = _parse(mode, path)
        if len(processes) == 1 and metric.is_file():
            child, = processes
            evidence = json.loads(metric.read_bytes())
            # A Windows venv redirector can start the Python interpreter under its own PID.
            if (evidence.get("module") != module
                    or child.pid not in (evidence.get("pid"), evidence.get("parent_pid"))):
                raise RuntimeError("Peak working set did not come from the actual parser child")
            result["parser_process"] = {**evidence, "launcher_pid": child.pid, "exit_code": child.returncode}
        else:
            result["parser_process"] = {"module": module, "error": "Parser child emitted no reliable working set"}
    sys.stdout.buffer.write(json.dumps(result, ensure_ascii=False).encode("utf-8"))


def _run(mode, path):
    start = perf_counter()
    try:
        process = subprocess.run(
            [sys.executable, "-B", str(Path(__file__).resolve()), "--worker", mode, str(path)],
            cwd=ROOT, capture_output=True, timeout=RUN_TIMEOUT_SECONDS,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired:
        payload = {"status": "TIMEOUT", "error": "COMPARE_TIMEOUT"}
    else:
        if process.returncode:
            payload = {"status": "FAILED", "exit_code": process.returncode,
                       "stderr": process.stderr.decode("utf-8", errors="replace")[-2000:]}
        else:
            payload = json.loads(process.stdout)
    payload["elapsed_seconds"] = round(perf_counter() - start, 6)
    return payload


@dataclass
class Evidence:
    text: str
    kind: str
    position: dict
    level: int | None = None
    marker: str | None = None


def _rows(table):
    grid = [[None] * table.data.column_count for _ in range(table.data.row_count)]
    for cell in table.data.cells:
        for r in range(cell.row_index, cell.row_index + cell.row_span):
            for c in range(cell.column_index, cell.column_index + cell.col_span):
                grid[r][c] = cell.raw_value
    return grid


def _project(document, source):
    items = []
    for block in document.blocks:
        spans = block.source_locator.spans
        locator = spans[0].model_dump() if spans else {}
        if "body_element_index" in locator and locator["body_element_index"] is not None:
            locator["body_order"] = locator["body_element_index"] + 1
        if "sheet_name" in locator:
            locator["sheet"] = locator["sheet_name"]
        locator["file"] = f"source/{source.name}"
        if block.type == "table":
            anchors = defaultdict(list)
            for cell in block.data.cells:
                anchors[cell.row_index].append(cell)
            for r, values in enumerate(_rows(block)):
                position = {**locator, "row": r + 1}
                row_anchors = anchors[r]
                if "table_row" not in position:
                    position["table_row"] = r + 1
                if source.suffix == ".pdf" and row_anchors:
                    row_spans = [span for cell in row_anchors if cell.source_locator is not None
                                 for span in cell.source_locator.spans]
                    pages = {span.page_number for span in row_spans}
                    if len(pages) == 1:
                        position["page_number"] = pages.pop()
                        position["bbox"] = min((span.bbox for span in row_spans if span.bbox),
                                               key=lambda box: box[1], default=None)
                if len(row_anchors) == 1 and row_anchors[0].col_span == block.data.column_count:
                    position["cell"] = f"A{r + 1}"
                    text = row_anchors[0].display_text
                else:
                    blank = "blank" if source.suffix == ".xlsx" and block.data.coverage_status == "complete" else ""
                    text = " | ".join(value if value is not None else blank for value in values)
                items.append(Evidence(text, "table_header" if r in block.data.header_row_indices else "table_row", position))
        else:
            kind = block.type
            if kind == "list_item":
                kind = block.data.marker_kind + "_list_item"
            if kind == "page_footer" and source.suffix == ".pdf":
                kind = "page_marker"
            if kind == "code":
                kind = "code_block"
            if kind == "paragraph" and source.suffix == ".pdf" and re.match(r"Table\s+\d+", block.text, re.I):
                kind = "table_caption"
            level = block.data.level if block.type == "heading" else None
            marker = block.data.marker_text if block.type == "list_item" else None
            items.append(Evidence(block.text, kind, locator, level, marker))
    if source.suffix == ".pdf":
        items.sort(key=lambda it: (it.position.get("page_number", 0),
                                   (it.position.get("bbox") or [0, float("inf")])[1]))
    return items


def _norm(text):
    return " ".join(text.replace(" | ", " ").split())


def _text_for(element, value=None):
    text = element["text"] if value is None else value
    if element["kind"] == "heading":
        text = re.sub(r"^#{1,6}\s+", "", text)
    if element["kind"] in {"ordered_list_item", "unordered_list_item", "numbered_list_item"}:
        text = re.sub(r"^(?:[-+*]|\d+[.)])\s+", "", text)
    return _norm(text)


def _where(element, position):
    location = element.get("location", {})
    checks = (("page", "page_number"), ("body_order", "body_order"), ("sheet", "sheet"),
              ("table_row", "table_row"), ("cell", "cell"), ("file", "file"))
    if "row" in location and "page" not in location:
        checks += (("row", "row"),)
    return all(position.get(actual) == location[desired] for desired, actual in checks if desired in location)


def _text_and_order(expected, items, filename):
    elements = [item for item in expected["elements"] if item["location"].get("file", f"source/{filename}")
                == f"source/{filename}"]
    element_by_id = {item["id"]: item for item in elements}
    checks = [assertion for assertion in expected["key_text_assertions"] if assertion["element_id"] in element_by_id]
    normalized = [_norm(item.text) for item in items]
    missing = [item["element_id"] for item in checks
               if not any(_text_for(element_by_id[item["element_id"]], item["text"]) in t for t in normalized)]
    chosen = {}
    for element in elements:
        text = _text_for(element)
        options = [(i, t.index(text)) for i, t in enumerate(normalized) if text in t]
        correct = [option for option in options if _where(element, items[option[0]].position)]
        if correct or options:
            chosen[element["id"]] = (correct or options)[0]
    expected_order = [key for key in expected["expected_reading_order"] if key in element_by_id]
    order_ok = all(key in chosen for key in expected_order) and all(
        chosen[a] <= chosen[b] for a, b in zip(expected_order, expected_order[1:])
    )
    headings = [e for e in elements if e["kind"] == "heading"]
    heading_hits = sum(e["id"] in chosen and items[chosen[e["id"]][0]].kind == "heading"
                       and items[chosen[e["id"]][0]].level == e["location"].get("level") for e in headings)
    lists = [e for e in elements if e["kind"].endswith("list_item")]
    list_hits = 0
    for element in lists:
        if element["id"] not in chosen:
            continue
        item = items[chosen[element["id"]][0]]
        expected_kind = "ordered_list_item" if element["kind"] == "numbered_list_item" else element["kind"]
        ordinal = element["location"].get("ordinal")
        if item.kind == expected_kind and (ordinal is None or (item.marker or "").rstrip(".)") == str(ordinal)):
            list_hits += 1
    location_hits = sum(e["id"] in chosen and _where(e, items[chosen[e["id"]][0]].position) for e in elements)
    return {"text": [len(checks)-len(missing), len(checks)], "missing_text": missing,
            "headings": [heading_hits, len(headings)], "source_anchors": [location_hits, len(elements)],
            "lists": [list_hits, len(lists)],
            "physical_reading_order": "PASS" if order_ok else "FAIL"}


def _pdf_text(block):
    if block.type == "list_item" and block.data.marker_text:
        return f"{block.data.marker_text} {block.text}"
    return block.text


def _pdf_body_matches(document, expected):
    candidates = defaultdict(list)
    for block in document.blocks:
        if block.type != "table":
            candidates[_norm(_pdf_text(block))].append(block)
    matched = {}
    for item in expected["elements"]:
        if item["kind"] in PDF_TABLE_ROWS:
            continue
        options = candidates[_norm(item["text"])]
        page = item["location"]["page"]
        block = next((option for option in options if any(span.page_number == page
                                                          for span in option.source_locator.spans)), None)
        if block is None and options:
            block = options[0]
        if block is not None:
            options.remove(block)
        matched[item["id"]] = block
    return matched, [block for options in candidates.values() for block in options]


def _pdf_block_order(document, expected):
    matched, _ = _pdf_body_matches(document, expected)
    # The one logical F02 table belongs at its first occurrence. Its rows are graded separately.
    table = next((block for block in document.blocks if block.type == "table"), None)
    by_id = {element["id"]: element for element in expected["elements"]}
    order = []
    table_counted = False
    for item_id in expected["expected_reading_order"]:
        if by_id[item_id]["kind"] in PDF_TABLE_ROWS:
            if table_counted:
                continue
            block = table
            table_counted = True
        else:
            block = matched[item_id]
        if block is None:
            return "FAIL"
        order.append(block.order)
    return "PASS" if all(a < b for a, b in zip(order, order[1:])) else "FAIL"


def _pdf_expected_rows(table, page):
    return [table["headers"]] + [
        [str(row["line"]), row["sku"], row["material_code"], str(row["quantity"])]
        for row in table["rows"] if row["page"] == page
    ]


def _pdf_required_evidence(document, expected):
    """Yield one slot per required body block, table page and table cell, even without a locator."""
    matched, extra_blocks = _pdf_body_matches(document, expected)
    for item in expected["elements"]:
        if item["kind"] not in PDF_TABLE_ROWS:
            block = matched[item["id"]]
            yield item["id"], item["location"]["page"], item["text"], block.source_locator if block else None
    for block in extra_blocks:
        # Keep coverage of actual repeated page headers even if Expected lists the title only once.
        yield f"block[{block.order}]", None, _pdf_text(block), block.source_locator

    actual_rows = []
    for block in document.blocks:
        if block.type == "table":
            anchors = {(cell.row_index, cell.column_index): cell for cell in block.data.cells}
            for r in range(block.data.row_count):
                actual_rows.append((block.source_locator, [anchors.get((r, c)) for c in range(block.data.column_count)]))
    cursor = 0
    for table in expected.get("tables", []):
        for page in table["pages"]:
            rows = _pdf_expected_rows(table, page)
            table_locator = actual_rows[cursor][0] if cursor < len(actual_rows) else None
            yield f"{table['id']} p{page} grid", page, " ".join(value for row in rows for value in row), table_locator
            for row_number, row in enumerate(rows, start=1):
                cells = actual_rows[cursor][1] if cursor < len(actual_rows) else ()
                cursor += 1
                for col, value in enumerate(row):
                    cell = cells[col] if col < len(cells) else None
                    yield (f"{table['id']} p{page} r{row_number}c{col + 1} {value}", page, value,
                           cell.source_locator if cell is not None else None)


def _pdf_quality(source, document, expected):
    import pypdfium2 as pdfium
    from pypdfium2 import raw

    required = list(_pdf_required_evidence(document, expected))
    spans_to_check = defaultdict(list)
    missing_pages, missing_boxes, mismatches = [], [], []
    for label, expected_page, wanted, locator in required:
        spans = locator.spans if locator is not None else ()
        match = next((span for span in spans if expected_page is None or span.page_number == expected_page), None)
        if match is None:
            missing_pages.append(label)
            missing_boxes.append(label)
        elif match.bbox is None:
            missing_boxes.append(label)
        else:
            spans_to_check[match.page_number].append((label, match.bbox, wanted))
    aligned = 0
    with pdfium.PdfDocument(source) as pdf:
        for number, evidence in spans_to_check.items():
            if not 1 <= number <= len(pdf):
                missing_pages.extend(label for label, _, _ in evidence)
                missing_boxes.extend(label for label, _, _ in evidence)
                continue
            page = pdf[number - 1]
            textpage = page.get_textpage()
            try:
                width, height = page.get_size()
                for label, box, wanted in evidence:
                    points = []
                    for x in (box[0], box[2]):
                        for y in (box[1], box[3]):
                            xx, yy = c_double(), c_double()
                            ok = raw.FPDF_DeviceToPage(page, 0, 0, round(width*1000), round(height*1000), 0,
                                                       round(x*1000), round(y*1000), byref(xx), byref(yy))
                            if not ok:
                                raise RuntimeError("PDFium could not invert the page transform")
                            points.append((xx.value, yy.value))
                    xs, ys = zip(*points)
                    actual = textpage.get_text_bounded(min(xs)-.12, min(ys)-.12, max(xs)+.12, max(ys)+.12)
                    if wanted and _norm(wanted) == _norm(actual):
                        aligned += 1
                    else:
                        mismatches.append(label)
            finally:
                textpage.close()
                page.close()
    declared_pages_ok = [p.page_number for p in document.pages] == list(range(1, expected["page_count"] + 1))
    return {"pdf_pages": "PASS" if declared_pages_ok and not missing_pages else "FAIL",
            "pdf_pages_declared": "PASS" if declared_pages_ok else "FAIL",
            "pdf_pages_matched": [len(required) - len(missing_pages), len(required)],
            "pdf_boxes": "PASS" if required and aligned == len(required) else "FAIL",
            "pdf_boxes_matched": [aligned, len(required)],
            "pdf_missing_pages": missing_pages, "pdf_missing_boxes": missing_boxes,
            "pdf_misaligned_boxes": mismatches}


def _table_quality(doc, expected, fixture):
    tables = [block for block in doc.blocks if block.type == "table"]
    if fixture == "F02":
        original = expected["tables"][0]
        per_page = defaultdict(list)
        for table in tables:
            for r, row in enumerate(_rows(table)):
                cells = [c for c in table.data.cells if c.row_index == r]
                if not cells or any(not c.source_locator or not c.source_locator.spans for c in cells):
                    continue
                pages = {span.page_number for cell in cells for span in cell.source_locator.spans}
                if len(pages) == 1:
                    per_page[pages.pop()].append((row, r in table.data.header_row_indices))
        page_ok = {}
        for page in original["pages"]:
            wanted = [(row, i == 0) for i, row in enumerate(_pdf_expected_rows(original, page))]
            page_ok[str(page)] = per_page[page] == wanted
        single = all(page_ok.values())
        continued = (len(tables) == 1 and single
                     and [span.page_number for span in tables[0].source_locator.spans] == original["pages"]
                     and tables[0].data.header_row_indices == [0, 4])
        return {"single_page_table": "PASS" if single else "FAIL", "per_page_table": page_ok,
                "continued_table": "PASS" if continued else "FAIL"}
    if fixture == "F04" and len(tables) == 1:
        table = tables[0]
        original = expected["tables"][0]
        grid = [[value.strip() if value is not None else None for value in row] for row in _rows(table)]
        merges = {(c.row_index, c.column_index, c.row_span, c.col_span, (c.raw_value or "").strip())
                  for c in table.data.cells if c.row_span > 1 or c.col_span > 1}
        wanted_merges = {(m["start_row"]-1, m["start_col"]-1, m["end_row"]-m["start_row"]+1,
                          m["end_col"]-m["start_col"]+1, m["text"]) for m in original["merged_ranges"]}
        wanted = [[row[k] for k in ("area", "device", "status", "owner")] for row in original["rows"]]
        rows_ok = grid[1] == original["headers"] and grid[2:] == wanted and merges == wanted_merges
        return {"grid_rows_and_merges": "PASS" if rows_ok else "FAIL",
                "identified_header": "PASS" if table.data.header_row_indices == [1] else "FAIL"}
    if fixture == "F05":
        actual = []
        for table in tables:
            grid = _rows(table)
            span, = table.source_locator.spans
            merge_ranges = [c.source_locator.spans[0].cell_range for c in table.data.cells
                            if c.row_span > 1 or c.col_span > 1]
            actual.append((span.sheet_name, grid[1], grid[2:], merge_ranges, table.data.header_row_indices,
                           table.data.coverage_status))
        wanted = [(s["name"], s["headers"], [[str(v) if v is not None else None for v in r] for r in s["rows"]],
                   s["merged_ranges"], [1], "complete") for s in expected["sheets"]]
        return {"sheet_tables_and_blanks": "PASS" if actual == wanted else "FAIL"}
    if fixture == "F06" and len(tables) == 1:
        table = tables[0]
        grid = _rows(table)
        source_ok = all((c.source_locator.spans[0].row_start, c.source_locator.spans[0].column_start)
                        == (c.row_index+1, c.column_index+1) for c in table.data.cells)
        ok = grid == [expected["table"]["headers"], *expected["table"]["rows"]]
        return {"csv_table_and_logical_coordinates": "PASS" if ok and source_ok and table.data.header_row_indices == [0] else "FAIL"}
    return {"structure_table": "NOT_RUN" if fixture in {"F01", "F03", "F07"} else "FAIL"}


def _evaluate(source, mode, result, expected):
    if "output" not in result:
        return {"output_validity": "NOT_RUN", "text_structure_and_location": "NOT_RUN"}
    if mode == "legacy":
        payload = result["output"]
        valid = payload.get("document_version_id") == 1 and bool(payload["segments"]) and all(
            isinstance(part["text"], str) and part["text"].strip() for part in payload["segments"]
        )
        items = [Evidence(part["text"], "segment", {"page_number": part["page_number"],
                                                    "body_order": part["paragraph_number"],
                                                    "file": f"source/{source.name}"})
                 for part in payload["segments"]]
        quality = _text_and_order(expected, items, source.name)
        scoped_headers = "header_text" in expected or source.suffix == ".pdf"
        quality.update({"output_validity": "PASS" if valid else "FAIL",
                        "structured_headers_footers": "FAIL" if scoped_headers else "NOT_RUN"})
        if source.suffix == ".pdf":
            quality.update({"pdf_pages": "PASS" if {part.position["page_number"] for part in items}
                            == set(range(1, expected["page_count"]+1)) else "FAIL",
                            "pdf_boxes": "FAIL", "single_page_table": "FAIL" if source.name.startswith("F02") else "NOT_RUN",
                            "continued_table": "FAIL" if source.name.startswith("F02") else "NOT_RUN"})
        return quality
    doc = CanonicalDocument.model_validate(result["output"])
    valid = (CanonicalDocument.from_json(doc.to_json()) == doc
             and doc.document_ref.content_hash == "sha256:" + sha256(source.read_bytes()).hexdigest()
             and doc.schema_version == "1.0.0" and bool(doc.parser_info.parser_version))
    quality = _text_and_order(expected, _project(doc, source), source.name)
    quality["output_validity"] = "PASS" if valid else "FAIL"
    quality["adapter_block_order"] = (
        _pdf_block_order(doc, expected) if source.suffix == ".pdf" else quality["physical_reading_order"]
    )
    if source.suffix == ".pdf":
        quality.update(_pdf_quality(source, doc, expected))
        footer_values = {b.text for b in doc.blocks if b.type == "page_footer" and not b.section_path}
        expected_footers = {e["text"] for e in expected["elements"] if e["kind"] == "page_marker"}
        quality["structured_headers_footers"] = "PASS" if expected_footers <= footer_values else "FAIL"
    if source.suffix in {".md", ".txt"}:
        raw = unicodedata.normalize("NFC", source.read_text(encoding="utf-8-sig")).split("\n")
        verified = 0
        for block in doc.blocks:
            location, = block.source_locator.spans
            actual = raw[location.line_start - 1:location.line_end]
            if block.type == "code":
                actual = actual[1:-1]
            elif block.type in {"heading", "list_item"}:
                actual = [_text_for({"kind": "heading" if block.type == "heading" else "ordered_list_item",
                                     "text": actual[0].lstrip()})]
            verified += "\n".join(actual) == block.text
        quality["text_line_spans"] = [verified, len(doc.blocks)]
    quality.update(_table_quality(doc, expected, source.name[:3]))
    if "header_text" in expected:
        for kind in ("header", "footer"):
            quality[kind] = "PASS" if any(b.type == "page_" + kind and b.text == expected[f"{kind}_text"]
                                          and not b.section_path for b in doc.blocks) else "FAIL"
    quality["warnings"] = [warning.code for warning in doc.document_metadata.warnings]
    if source.name.startswith("F04"):
        with ZipFile(source) as package:
            xml = ElementTree.fromstring(package.read("word/document.xml"))
        header_tag = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}tblHeader"
        source_has_header = next(xml.iter(header_tag), None) is not None
        tables = [b for b in doc.blocks if b.type == "table"]
        approved = (result["status"] == "DEGRADED" and not source_has_header and len(tables) == 1
                    and tables[0].data.header_status == "unknown" and quality["warnings"] == ["DOCX_HEADER_UNKNOWN"]
                    and quality.get("grid_rows_and_merges") == "PASS"
                    and quality.get("identified_header") == "FAIL" and quality["adapter_block_order"] == "PASS")
        quality["approved_degradation"] = "PASS" if approved else "FAIL"
    return quality


def _acceptance_failures(source, outcomes):
    fixture = source.name[:3]
    failures = []
    canonical = outcomes["canonical"]
    expected_status = {
        "legacy": "REJECTED" if fixture in {"F04", "F05", "F06"} else "SUCCESS",
        "canonical": "DEGRADED" if fixture == "F04" else "SUCCESS",
    }
    for mode in ("legacy", "canonical"):
        evidence = outcomes[mode]
        status = expected_status[mode]
        if not evidence["stable"] or evidence["trials"] != {status: TRIALS}:
            failures.append(f"{mode}: expected {TRIALS} stable {status} trials")
        if evidence["peak_parser_mib"] == "NOT_MEASURED":
            failures.append(f"{mode}: missing parser child peak working set")
        if status == "REJECTED":
            if evidence["error"] != "DOCUMENT_PARSE_FAILED":
                failures.append(f"{mode}: unexpected legacy rejection code")
        elif evidence["quality"].get("output_validity") != "PASS":
            failures.append(f"{mode}: output validity")
    grade = canonical["quality"]
    required = ["physical_reading_order", "adapter_block_order"]
    if fixture in {"F01", "F02"}:
        required += ["pdf_pages", "pdf_boxes", "structured_headers_footers"]
    if fixture == "F02":
        required += ["single_page_table", "continued_table"]
    if fixture in {"F03", "F04"}:
        required += ["header", "footer"]
    if fixture == "F04":
        required += ["approved_degradation", "grid_rows_and_merges"]
    if fixture == "F05":
        required.append("sheet_tables_and_blanks")
    if fixture == "F06":
        required.append("csv_table_and_logical_coordinates")
    failures += [f"canonical: {key}" for key in required if grade.get(key) != "PASS"]
    counts = ["text", "headings", "lists", "source_anchors"]
    if fixture == "F07":
        counts.append("text_line_spans")
    for key in counts:
        actual = grade.get(key)
        if actual is None or actual[0] != actual[1]:
            failures.append(f"canonical: {key} coverage")
    return failures


def _write(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--output-dir", type=Path)
    cli.add_argument("--worker", nargs=2, metavar=("MODE", "SOURCE"), help=argparse.SUPPRESS)
    args = cli.parse_args()
    if args.worker:
        _worker(args.worker[0], Path(args.worker[1]))
        return 0
    if args.output_dir is None or args.output_dir.exists():
        cli.error("--output-dir must point to a new directory")
    output = args.output_dir.resolve()
    output.mkdir(parents=True)
    summary = {"trials": TRIALS, "timeout_seconds": RUN_TIMEOUT_SECONDS,
               "runtime": sys.version.split()[0],
               "peak_scope": "GetProcessMemoryInfo/PeakWorkingSetSize in parser child before exit; process tree NOT_MEASURED",
               "dependencies": {name: version(name) for name in ("pydantic", "pypdf", "pypdfium2", "python-docx", "openpyxl")},
               "files": {}}
    all_failures = {}
    for source in sorted((FIXTURES / "source").iterdir()):
        per_source = summary["files"][source.name] = {"input_sha256": sha256(source.read_bytes()).hexdigest(),
                                                       "input_bytes": source.stat().st_size}
        # Grade after parsing. No Expected file or expected text is passed to either worker.
        runs = {mode: [_run(mode, source) for _ in range(TRIALS)] for mode in ("legacy", "canonical")}
        if sha256(source.read_bytes()).hexdigest() != per_source["input_sha256"]:
            raise RuntimeError(f"Source changed during comparison: {source.name}")
        expected = json.loads((FIXTURES / "expected" / f"{source.name[:3]}.json").read_bytes())
        for mode, trials in runs.items():
            first = trials[0]
            pathname = output / f"{source.stem}.{mode}.json"
            _write(pathname, first.get("output", {k:v for k,v in first.items() if k not in {
                "parser_process", "elapsed_seconds"}}))
            durations = [run["elapsed_seconds"] for run in trials]
            processes = [{"status": run["status"], "elapsed_seconds": run["elapsed_seconds"],
                          **run.get("parser_process", {})} for run in trials]
            working_sets = [proc.get("peak_working_set_bytes") for proc in processes]
            outcomes = Counter(run["status"] for run in trials)
            stable = all((run.get("output"), run.get("error"), run["status"])
                         == (first.get("output"), first.get("error"), first["status"]) for run in trials)
            per_source[mode] = {
                "output": pathname.name, "status": first["status"], "error": first.get("error"),
                "trials": dict(outcomes), "stable": stable,
                "median_seconds": median(durations), "max_seconds": max(durations),
                "peak_parser_mib": round(max(working_sets) / 2**20, 2) if all(working_sets) else "NOT_MEASURED",
                "parser_process_trials": processes,
                "quality": _evaluate(source, mode, first, expected),
            }
            print(f"{source.name} {mode}: {dict(outcomes)} stable={stable}", flush=True)
        failures = _acceptance_failures(source, per_source)
        if failures:
            all_failures[source.name] = failures
    summary["acceptance"] = {"status": "FAIL" if all_failures else "PASS", "failures": all_failures}
    _write(output / "summary.json", summary)
    print(f"ACCEPTANCE {summary['acceptance']['status']} {all_failures}", flush=True)
    print(output / "summary.json", flush=True)
    return int(bool(all_failures))


if __name__ == "__main__":
    raise SystemExit(_main())

