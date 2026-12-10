"""Local Document Intelligence parsing into the frozen Canonical contract."""
from __future__ import annotations

import csv
from collections import Counter
from contextlib import closing
from ctypes import byref, c_float, c_int
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from hashlib import sha256
from importlib.metadata import version
from io import BytesIO, StringIO
import json
from math import isfinite
from pathlib import Path
import re
from statistics import median
import subprocess
import sys
from typing import Protocol
from xml.etree import ElementTree
from zipfile import BadZipFile, ZipFile

from app.canonical_schemas import (
    SCHEMA_VERSION, CanonicalDocument, DocumentRef, ParserInfo, TableData,
    canonical_json, compute_block_id, table_to_text,
)

MAX_SOURCE_BYTES = 10 * 1024 * 1024
MAX_OFFICE_BYTES = 64 * 1024 * 1024
MAX_PDF_PAGES = 20
MAX_TABLE_ROWS = 10_000
MAX_TABLE_COLUMNS = 256
MAX_GRID_POSITIONS = 100_000
PARSE_TIMEOUT_SECONDS = 30
ADAPTER_VERSION = "1.0.0"

_MEDIA = {
    ".pdf": "application/pdf",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".csv": "text/csv",
    ".md": "text/markdown",
    ".txt": "text/plain",
}
_PACKAGES = {".pdf": ("pypdf", "pypdfium2"), ".docx": ("python-docx",), ".xlsx": ("openpyxl",)}
_NUMBER = re.compile(r"[+-]?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?")
_LIST = re.compile(r"^([ \t]*)([-+*]|\d+[.)])[ \t]+(\S.*)$")
_UNAVAILABLE = {"precision": "unavailable", "spans": []}


class Parser(Protocol):
    def parse(self, source: Path, *, document_id: str, document_version_id: str) -> CanonicalDocument: ...


class ParserAdapterError(ValueError):
    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(message)


class ExistingParserAdapter:
    """Parse an owned byte snapshot in a bounded local child process."""

    def parse(self, source: Path, *, document_id: str, document_version_id: str) -> CanonicalDocument:
        source = Path(source)
        _check_source(source, document_id, document_version_id)
        try:
            result = subprocess.run(
                [sys.executable, "-B", "-m", "app.parser_adapter", str(source.resolve()),
                 document_id, document_version_id],
                cwd=Path(__file__).resolve().parents[1],
                capture_output=True, check=False, timeout=PARSE_TIMEOUT_SECONDS,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except subprocess.TimeoutExpired:
            raise ParserAdapterError("TIMEOUT", "Local parser exceeded its wall-clock limit") from None
        try:
            payload = json.loads(result.stdout)
        except (ValueError, UnicodeError):
            raise ParserAdapterError("WORKER_FAILED", f"Parser worker exited {result.returncode}") from None
        if result.returncode:
            raise ParserAdapterError(payload["code"], payload["message"])
        return CanonicalDocument.model_validate(payload)


def _check_source(source: Path, document_id: str, document_version_id: str) -> str:
    extension = source.suffix.lower()
    if extension not in _MEDIA:
        raise ParserAdapterError("UNSUPPORTED_FORMAT", f"Unsupported source extension: {extension}")
    if any(not isinstance(value, str) or not value.strip() or "\x00" in value
           for value in (document_id, document_version_id)):
        raise ParserAdapterError("INVALID_IDENTITY", "Both identity fields must be nonblank strings")
    if not source.is_file():
        raise ParserAdapterError("SOURCE_MISSING", "Source must be a local regular file")
    if source.stat().st_size > MAX_SOURCE_BYTES:
        raise ParserAdapterError("SOURCE_LIMIT", "Source exceeds 10 MiB")
    return extension


@dataclass
class _Draft:
    kind: str
    text: str
    source: dict
    data: dict | TableData = field(default_factory=dict)


@dataclass
class _Extraction:
    blocks: list[_Draft] = field(default_factory=list)
    pages: list[dict] = field(default_factory=list)
    warnings: list[dict] = field(default_factory=list)
    grid_positions: int = 0

    def warn(self, code: str, message: str) -> None:
        self.warnings.append({"code": code, "message": message})

    def reserve_grid(self, rows: int, columns: int) -> None:
        if (rows > MAX_TABLE_ROWS or columns > MAX_TABLE_COLUMNS
                or self.grid_positions + rows * columns > MAX_GRID_POSITIONS):
            raise ParserAdapterError("TABLE_LIMIT", "Extracted grid exceeds the table limits")
        self.grid_positions += rows * columns


def _span(kind: str, *, precision: str = "exact", **coordinates) -> dict:
    return {"precision": precision, "spans": [{"kind": kind, **coordinates}]}


def _office_check(content: bytes, extension: str) -> None:
    if content.startswith(bytes.fromhex("d0cf11e0a1b11ae1")):
        raise ParserAdapterError("ENCRYPTED_OR_LEGACY_OFFICE", "Compound Office containers are unsupported")
    with ZipFile(BytesIO(content)) as archive:
        members = archive.infolist()
        if any(item.flag_bits & 1 for item in members):
            raise ParserAdapterError("ENCRYPTED_DOCUMENT", "Encrypted Office members are unsupported")
        if sum(item.file_size for item in members) > MAX_OFFICE_BYTES:
            raise ParserAdapterError("OFFICE_EXPANSION_LIMIT", "Office archive expands beyond 64 MiB")
        if extension == ".xlsx":
            _xlsx_package_limits(archive)


def _xlsx_package_limits(archive: ZipFile) -> None:
    """Bound worksheet cells and merge extents before openpyxl expands merged grids."""
    from openpyxl.utils import range_boundaries

    total = 0
    for name in archive.namelist():
        if not name.startswith("xl/worksheets/") or not name.endswith(".xml"):
            continue
        rows, columns = 1, 1
        with archive.open(name) as stream:
            for _, element in ElementTree.iterparse(stream, events=("end",)):
                tag = element.tag.rsplit("}", 1)[-1]
                address = element.get("r") if tag == "c" else element.get("ref") if tag == "mergeCell" else None
                if address:
                    _, _, right, bottom = range_boundaries(address)
                    rows = max(rows, bottom)
                    columns = max(columns, right)
                    if (rows > MAX_TABLE_ROWS or columns > MAX_TABLE_COLUMNS
                            or total + rows * columns > MAX_GRID_POSITIONS):
                        raise ParserAdapterError("TABLE_LIMIT", "Worksheet cells or merges exceed the table limits")
                element.clear()
        total += rows * columns


def _parse_snapshot(source: Path, document_id: str, document_version_id: str) -> CanonicalDocument:
    extension = _check_source(source, document_id, document_version_id)
    with source.open("rb") as stream:
        content = stream.read(MAX_SOURCE_BYTES + 1)
    if len(content) > MAX_SOURCE_BYTES:
        raise ParserAdapterError("SOURCE_LIMIT", "Source exceeds 10 MiB")
    if not content:
        raise ParserAdapterError("EMPTY_DOCUMENT", "Source is empty")
    packages = {package: version(package) for package in _PACKAGES.get(extension, ())}
    config = {
        "format": extension, "backends": packages,
        "python": ".".join(str(part) for part in sys.version_info[:3]),
        "limits": [MAX_SOURCE_BYTES, MAX_OFFICE_BYTES, MAX_PDF_PAGES, MAX_TABLE_ROWS,
                   MAX_TABLE_COLUMNS, MAX_GRID_POSITIONS, PARSE_TIMEOUT_SECONDS],
        "ocr": False,
    }
    result = _Extraction()
    try:
        if extension in {".docx", ".xlsx"}:
            _office_check(content, extension)
        if extension == ".pdf":
            _pdf(content, result)
        elif extension == ".docx":
            _docx(content, result)
        elif extension == ".xlsx":
            _xlsx(content, result)
        else:
            text = content.decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
            if "\x00" in text:
                raise ParserAdapterError("INVALID_TEXT", "Text input contains a NUL character")
            if extension == ".csv":
                _csv(text, result)
            else:
                _text(text, result, markdown=extension == ".md")
    except UnicodeDecodeError:
        raise ParserAdapterError("INVALID_ENCODING", "Source is not valid UTF-8") from None
    except ParserAdapterError:
        raise
    except (BadZipFile, csv.Error, KeyError, ValueError, OSError, SyntaxError) as error:
        raise ParserAdapterError("MALFORMED_DOCUMENT", f"{type(error).__name__}: {error}") from None
    if not any(block.text.strip() for block in result.blocks):
        raise ParserAdapterError("EMPTY_DOCUMENT", "No usable text or table values were extracted")
    reference = DocumentRef(
        document_id=document_id, document_version_id=document_version_id, filename=source.name,
        media_type=_MEDIA[extension], content_hash="sha256:" + sha256(content).hexdigest(),
    )
    parser = ParserInfo(
        parser_name="orderflow-existing-parser-adapter", parser_version=ADAPTER_VERSION,
        parser_config_hash="sha256:" + sha256(canonical_json(config).encode("utf-8")).hexdigest(),
        raw_metadata=config,
    )
    return _assemble(reference, parser, result)


def _assemble(reference: DocumentRef, parser: ParserInfo, result: _Extraction) -> CanonicalDocument:
    headings: list[dict] = []
    lists: dict[str, list[tuple[int, str]]] = {}
    blocks = []
    for order, draft in enumerate(result.blocks):
        block_id = compute_block_id(reference, parser, order=order, block_type=draft.kind,
                                    text=draft.text, data=draft.data)
        parent = None
        path = []
        data = draft.data
        if draft.kind not in {"page_header", "page_footer"}:
            if draft.kind == "heading":
                level = data["level"]
                while headings and headings[-1]["level"] >= level:
                    headings.pop()
            parent = headings[-1]["heading_block_id"] if headings else None
            if draft.kind == "heading":
                title = draft.text.replace("\r\n", "\n").replace("\r", "\n")
                headings.append({"heading_block_id": block_id, "level": level, "title": title})
            path = list(headings)
        if draft.kind == "list_item":
            stack = lists.setdefault(data["list_id"], [])
            while stack and stack[-1][0] >= data["level"]:
                stack.pop()
            data = {**data, "parent_list_item_id": stack[-1][1] if stack else None}
            stack.append((data["level"], block_id))
        blocks.append({"block_id": block_id, "order": order, "type": draft.kind, "text": draft.text,
                       "parent_block_id": parent, "section_path": path, "source_locator": draft.source,
                       "data": data})
    return CanonicalDocument(
        schema_version=SCHEMA_VERSION, document_ref=reference, parser_info=parser,
        document_metadata={"warnings": result.warnings}, pages=result.pages, blocks=blocks,
    )


def _table(result: _Extraction, source: dict, rows: int, columns: int, cells: list[dict],
           *, headers: list[int], complete: bool = True) -> _Draft:
    result.reserve_grid(rows, columns)
    data = TableData(
        row_count=rows, column_count=columns, cells=sorted(cells, key=lambda c: (c["row_index"], c["column_index"])),
        header_row_indices=headers, header_status="identified" if headers else "unknown",
        coverage_status="complete" if complete else "partial",
    )
    return _Draft("table", table_to_text(data), source, data)


def _cell(row: int, column: int, text: str | None, source: dict, *, kind: str | None = None,
          row_span: int = 1, col_span: int = 1, **extra) -> dict:
    if kind is None:
        kind = "blank" if text is None else "number" if _NUMBER.fullmatch(text) else "string"
    return {"row_index": row, "column_index": column, "row_span": row_span, "col_span": col_span,
            "value_type": kind, "raw_value": text, "display_text": text or "", "source_locator": source, **extra}


def _infer_header(rows: list[list[str]], start: int = 0) -> list[int]:
    """Identify a label row only when later values give contrasting column evidence."""
    if len(rows) < start + 3:
        return []
    labels = rows[start]
    if (not all(label.strip() and not _NUMBER.fullmatch(label) for label in labels)
            or len(set(labels)) != len(labels)):
        return []
    if any(all(_NUMBER.fullmatch(row[column]) for row in rows[start + 1:])
           for column in range(len(labels))):
        return [start]
    return []


def _list_data(list_id: str, level: int, kind: str, marker: str | None) -> dict:
    return {"list_id": list_id, "level": level, "marker_kind": kind, "marker_text": marker}


_FENCE = re.compile(r"^ {0,3}(\x60{3,}|~{3,})(.*)$")
_ATX = re.compile(r"^ {0,3}(#{1,6})[ \t]+(.+?)\s*$")


def _text(text: str, result: _Extraction, *, markdown: bool) -> None:
    lines = text.split("\n")
    index = 0
    active_list = None
    while index < len(lines):
        line = lines[index]
        start = index
        index += 1
        if not line.strip():
            active_list = None
            continue
        fence = _FENCE.match(line) if markdown else None
        heading = _ATX.match(line) if markdown else None
        item = _LIST.match(line) if markdown else None
        kind, data = "paragraph", {}
        if fence:
            marker, info = fence.groups()
            closing_fence = re.compile(r"^ {0,3}" + re.escape(marker[0]) + "{%d,}[ \t]*$" % len(marker))
            body = []
            while index < len(lines) and not closing_fence.fullmatch(lines[index]):
                body.append(lines[index])
                index += 1
            if index < len(lines):
                index += 1
            else:
                result.warn("MARKDOWN_UNCLOSED_FENCE", f"Code fence opened at source line {start + 1}")
            line = "\n".join(body)
            kind, data = "code", {"language": info.strip().split()[0] if info.strip() else None}
        elif heading:
            marks, line = heading.groups()
            line = re.sub(r"[ \t]+#+$", "", line)
            kind, data = "heading", {"level": len(marks)}
        elif item:
            indent, marker, line = item.groups()
            marker_kind = "ordered" if marker[0].isdigit() else "unordered"
            if not active_list or active_list[0] != marker_kind:
                active_list = (marker_kind, f"md:{start + 1}")
            kind = "list_item"
            data = _list_data(active_list[1], len(indent.expandtabs(4)) // 2 + 1, marker_kind, marker)
        else:
            while index < len(lines) and lines[index].strip():
                if markdown and any(pattern.match(lines[index]) for pattern in (_FENCE, _ATX, _LIST)):
                    break
                index += 1
            line = "\n".join(lines[start:index])
        if kind != "list_item":
            active_list = None
        result.blocks.append(_Draft(kind, line, _span("text", line_start=start + 1, line_end=index), data))


def _csv(text: str, result: _Extraction) -> None:
    rows = []
    reader = csv.reader(StringIO(text, newline=""), strict=True)
    for row in reader:
        if rows and len(row) != len(rows[0]):
            raise ParserAdapterError("CSV_WIDTH_MISMATCH", f"CSV record {len(rows) + 1} has a different width")
        if (len(rows) >= MAX_TABLE_ROWS or len(row) > MAX_TABLE_COLUMNS
                or (len(rows) + 1) * len(row) > MAX_GRID_POSITIONS):
            raise ParserAdapterError("TABLE_LIMIT", "CSV exceeds the table limits")
        rows.append(row)
    if not rows or not rows[0] or not any(value.strip() for row in rows for value in row):
        return
    columns = len(rows[0])
    cells = [_cell(r, c, value or None, _span("csv", row_start=r + 1, row_end=r + 1,
                                              column_start=c + 1, column_end=c + 1))
             for r, row in enumerate(rows) for c, value in enumerate(row)]
    headers = _infer_header(rows)
    if not headers:
        result.warn("CSV_HEADER_UNKNOWN", "Column labels could not be confirmed from the data")
    result.blocks.append(_table(result, _span("csv", row_start=1, row_end=len(rows),
                                              column_start=1, column_end=columns),
                                len(rows), columns, cells, headers=headers))


def _xlsx(content: bytes, result: _Extraction) -> None:
    from openpyxl import load_workbook
    from openpyxl.cell.cell import MergedCell
    from openpyxl.utils import get_column_letter

    with closing(load_workbook(BytesIO(content), keep_links=False)) as workbook:
        cache = None
        try:
            for sheet_index, sheet in enumerate(workbook.worksheets):
                rows, columns = sheet.max_row, sheet.max_column
                if (rows > MAX_TABLE_ROWS or columns > MAX_TABLE_COLUMNS
                        or result.grid_positions + rows * columns > MAX_GRID_POSITIONS):
                    raise ParserAdapterError("TABLE_LIMIT", "Worksheet exceeds the table limits")
                merges = {(area.min_row, area.min_col): area for area in sheet.merged_cells.ranges}
                grid = []
                cells = []
                start = 0
                for row in sheet.iter_rows():
                    grid_row = [""] * columns
                    for value_cell in row:
                        if isinstance(value_cell, MergedCell):
                            continue
                        value = value_cell.value
                        r, c = value_cell.row, value_cell.column
                        merge = merges.get((r, c))
                        if value is None and merge is None:
                            continue
                        last_r, last_c = (merge.max_row, merge.max_col) if merge else (r, c)
                        end = f"{get_column_letter(last_c)}{last_r}"
                        address = value_cell.coordinate if end == value_cell.coordinate else f"{value_cell.coordinate}:{end}"
                        locator = _span("xlsx", sheet_index=sheet_index, sheet_name=sheet.title, cell_range=address)
                        if merge and r == 1 and c == 1 and last_r == 1 and last_c == columns:
                            start = 1
                        kind, raw, extra = "string", str(value), {}
                        if value is None:
                            kind, raw = "blank", None
                        elif value_cell.data_type == "f":
                            if not isinstance(value, str) or not value.startswith("="):
                                result.warn("XLSX_FORMULA_UNSUPPORTED", f"{sheet.title}!{address} formula body unavailable")
                                continue
                            if cache is None:
                                cache = load_workbook(BytesIO(content), data_only=True, keep_links=False)
                            cached = cache[sheet.title][value_cell.coordinate].value
                            extra = {"formula": value, "cached_value": None if cached is None else str(cached)}
                            kind = "formula"
                        elif value_cell.data_type == "e":
                            kind = "error"
                        elif isinstance(value, bool):
                            kind, raw = "boolean", str(value).lower()
                        elif isinstance(value, (datetime, date, time)):
                            kind = "date" if type(value) is date else "datetime"
                            raw = value.isoformat()
                        elif isinstance(value, timedelta):
                            kind = "number"
                            raw = str(value.total_seconds() / 86400)
                        elif isinstance(value, (int, float)):
                            kind = "number"
                        grid_row[c - 1] = raw or ""
                        cells.append(_cell(r - 1, c - 1, raw, locator, kind=kind, row_span=last_r-r+1,
                                           col_span=last_c-c+1, number_format=value_cell.number_format, **extra))
                    grid.append(grid_row)
                if not any(cell["raw_value"] is not None for cell in cells):
                    result.warn("XLSX_EMPTY_SHEET", f"No usable values in sheet {sheet.title}")
                    continue
                headers = _infer_header(grid, start)
                if not headers:
                    result.warn("XLSX_HEADER_UNKNOWN", f"Column labels could not be confirmed in sheet {sheet.title}")
                entire = _span("xlsx", sheet_index=sheet_index, sheet_name=sheet.title,
                               cell_range=f"A1:{get_column_letter(columns)}{rows}")
                complete = not any(w["code"] == "XLSX_FORMULA_UNSUPPORTED" and w["message"].startswith(f"{sheet.title}!")
                                   for w in result.warnings)
                result.blocks.append(_table(result, entire, rows, columns, cells, headers=headers, complete=complete))
        finally:
            if cache is not None:
                cache.close()


def _docx(content: bytes, result: _Extraction) -> None:
    from docx import Document
    from docx.opc.constants import RELATIONSHIP_TYPE as RT
    from docx.oxml.ns import qn
    from docx.table import Table
    from docx.text.paragraph import Paragraph

    doc = Document(BytesIO(content))
    numbering = doc.part.numbering_part.element if any(
        rel.reltype == RT.NUMBERING for rel in doc.part.rels.values()
    ) else None
    counters: dict[tuple[str, int], int] = {}
    running_list = None
    for rel_type, kind, part_name in ((RT.HEADER, "page_header", "header"), (RT.FOOTER, "page_footer", "footer")):
        for rel in doc.part.rels.values():
            if rel.reltype != rel_type or rel.is_external:
                continue
            part = rel.target_part
            blocks = []
            for index, node in enumerate(part.element.xpath("./w:p")):
                text = Paragraph(node, part).text
                if text.strip():
                    blocks.append(_Draft(kind, text, _span("docx", part=part_name,
                                                           element_path=f"{part.partname}/p[{index}]")))
            result.blocks.extend(blocks)

    body_blocks = []
    for index, node in enumerate(doc.element.body):
        if node.tag == qn("w:sectPr"):
            continue
        location = f"body/{index}"
        locator = _span("docx", part="body", element_path=location, body_element_index=index)
        if node.xpath(".//w:drawing"):
            result.warn("DOCX_DRAWING_NOT_EXTRACTED", f"Drawing text/asset unavailable at {location}")
        if node.tag == qn("w:tbl"):
            running_list = None
            table = _docx_table(Table(node, doc), index, result)
            if table is not None:
                body_blocks.append(table)
            continue
        if node.tag != qn("w:p"):
            text = " ".join(node.xpath(".//w:t/text()"))
            result.warn("DOCX_BODY_ELEMENT_UNSUPPORTED", f"Unmapped body element at {location}")
            if text.strip():
                body_blocks.append(_Draft("unknown", text, locator, {"reason": "Unsupported OOXML body element"}))
            running_list = None
            continue
        para = Paragraph(node, doc)
        if not para.text.strip():
            running_list = None
            continue
        sources = [node]
        style = para.style
        seen = set()
        while style is not None and style.style_id not in seen:
            seen.add(style.style_id)
            sources.append(style.element)
            style = style.base_style
        outline = next((v for source in sources
                        for v in source.xpath("./w:pPr/w:outlineLvl/@w:val")), None)
        heading = next((match for source in sources
                        if (match := re.fullmatch(r"Heading([1-9])", source.get(qn("w:styleId"), "")))), None)
        if (outline is not None and int(outline) < 9) or (outline is None and heading is not None):
            level = int(outline) + 1 if outline is not None else int(heading[1])
            body_blocks.append(_Draft("heading", para.text, locator, {"level": level}))
            running_list = None
            continue
        num_id = next((v for source in sources
                       for v in source.xpath("./w:pPr/w:numPr/w:numId/@w:val")), None)
        if num_id is None or num_id == "0":
            body_blocks.append(_Draft("paragraph", para.text, locator))
            running_list = None
            continue
        level = int(next((v for source in sources for v in source.xpath("./w:pPr/w:numPr/w:ilvl/@w:val")), "0"))
        style_kind, marker = _docx_marker(numbering, num_id, level, counters)
        if running_list is None or running_list[0] != num_id:
            running_list = (num_id, f"docx:{index}")
        if style_kind == "unknown":
            result.warn("DOCX_LIST_MARKER_UNKNOWN", f"Numbering definition unavailable at {location}")
        body_blocks.append(_Draft("list_item", para.text, locator,
                                  _list_data(running_list[1], level + 1, style_kind, marker)))
    footers = [block for block in result.blocks if block.kind == "page_footer"]
    result.blocks = [block for block in result.blocks if block.kind != "page_footer"] + body_blocks + footers


def _docx_marker(numbering, num_id: str, level: int, counters: dict) -> tuple[str, str | None]:
    from docx.oxml.ns import qn

    if numbering is None or not num_id.isdigit():
        return "unknown", None
    ids = numbering.xpath(f'./w:num[@w:numId="{num_id}"]/w:abstractNumId/@w:val')
    if not ids or not ids[0].isdigit():
        return "unknown", None
    number = f'./w:num[@w:numId="{num_id}"]/w:lvlOverride[@w:ilvl="{level}"]'
    override = numbering.xpath(number + "/w:lvl")
    abstract = numbering.xpath(f'./w:abstractNum[@w:abstractNumId="{ids[0]}"]/w:lvl[@w:ilvl="{level}"]')
    nodes = override or abstract
    if not nodes:
        return "unknown", None
    node = nodes[0]
    def value(name):
        child = node.find(qn("w:" + name))
        return child.get(qn("w:val")) if child is not None else None

    format_name, label = value("numFmt"), value("lvlText")
    if not format_name or format_name == "none":
        return "unknown", None
    if format_name == "bullet":
        return "unordered", label
    starts = numbering.xpath(number + "/w:startOverride/@w:val")
    start = starts[0] if starts else value("start")
    if format_name == "decimal" and label and re.findall(r"%[1-9]", label) == [f"%{level + 1}"]:
        key = (num_id, level)
        counters[key] = counters.get(key, int(start) - 1 if start else 0) + 1
        return "ordered", label.replace(f"%{level + 1}", str(counters[key]))
    return "ordered", None


def _docx_table(table, index: int, result: _Extraction) -> _Draft | None:
    from docx.table import _Cell
    from docx.oxml.ns import qn

    location = f"body/{index}"
    locator = _span("docx", part="body", element_path=location, body_element_index=index)
    rows, columns = len(table._tbl.tr_lst), len(table._tbl.tblGrid.gridCol_lst)
    if rows > MAX_TABLE_ROWS or columns > MAX_TABLE_COLUMNS or result.grid_positions + rows * columns > MAX_GRID_POSITIONS:
        raise ParserAdapterError("TABLE_LIMIT", "Word table exceeds the table limits")
    cells = []
    previous = {}
    headers = []
    complete = True
    for r, row in enumerate(table._tbl.tr_lst):
        current = {}
        flags = row.xpath("./w:trPr/w:tblHeader")
        if flags and flags[0].get(qn("w:val"), "true") not in {"0", "false", "off"}:
            headers.append(r)
        c = row.grid_before
        if c or row.grid_after:
            complete = False
        for tc in row.tc_lst:
            width = tc.grid_span
            text = _Cell(tc, table).text
            if tc.xpath("./w:tbl"):
                complete = False
                text = " ".join(tc.xpath(".//w:t/text()"))
                result.warn("DOCX_NESTED_TABLE_FLATTENED", f"Nested grid flattened at {location}")
            if c + width > columns or (tc.vMerge == "continue" and (c, width) not in previous):
                text = " ".join(table._tbl.xpath(".//w:t/text()"))
                result.warn("DOCX_TABLE_GRID_UNSUPPORTED", f"Unresolved Word grid at {location}")
                return _Draft("unknown", text, locator, {"reason": "Word table grid unavailable"})
            if tc.vMerge == "continue":
                anchor = previous[(c, width)]
                anchor["row_span"] += 1
                current[(c, width)] = anchor
                if text.strip():
                    anchor["raw_value"] = "\n".join(filter(None, (anchor["raw_value"], text)))
                    anchor["display_text"] = anchor["raw_value"]
                    anchor["value_type"] = "string"
                    result.warn("DOCX_MERGE_CONTINUATION_TEXT", f"Text in a merge continuation at {location}")
            else:
                source = _span("docx", part="body", element_path=f"{location}/row/{r}/cell/{c}", body_element_index=index)
                anchor = _cell(r, c, text or None, source, col_span=width)
                cells.append(anchor)
                if tc.vMerge == "restart":
                    current[(c, width)] = anchor
            c += width
        if c + row.grid_after != columns:
            complete = False
        previous = current
    if not cells:
        result.warn("DOCX_EMPTY_TABLE", f"No usable cells at {location}")
        return None
    if not headers:
        result.warn("DOCX_HEADER_UNKNOWN", f"No explicit Word header row at {location}")
    if not complete:
        result.warn("DOCX_TABLE_PARTIAL", f"Grid has unrepresented positions at {location}")
    return _table(result, locator, rows, columns, cells, headers=headers, complete=complete)


_Box = tuple[float, float, float, float]


@dataclass
class _PdfPiece:
    text: str
    box: _Box
    size: float
    source: dict


@dataclass
class _PdfGrid:
    box: _Box
    columns: tuple[float, ...]
    objects: set[int]
    rows: list[list[str]]
    cells: list[dict]
    caption: str | None
    continued: bool


def _display_box(crop: _Box, rotation: int, box: _Box) -> list[float]:
    left, bottom, right, top = crop
    points = [(x - left, top - y) for x in (box[0], box[2]) for y in (box[1], box[3])]
    width, height = right - left, top - bottom
    if rotation == 90:
        points = [(height - y, x) for x, y in points]
    elif rotation == 180:
        points = [(width - x, height - y) for x, y in points]
    elif rotation == 270:
        points = [(y, width - x) for x, y in points]
    xs, ys = zip(*points)
    return [round(v, 4) for v in (min(xs), min(ys), max(xs), max(ys))]


def _pdf_source(number: int, crop: _Box, rotation: int, box: _Box,
                size: tuple[float, float], *, reliable: bool) -> dict:
    bounds = _display_box(crop, rotation, box)
    x0, y0, x1, y1 = bounds
    width, height = size
    if (reliable and all(isfinite(v) for v in bounds)
            and 0 <= x0 < x1 <= width and 0 <= y0 < y1 <= height):
        return _span("pdf", page_number=number, bbox=bounds)
    return _span("pdf", precision="partial", page_number=number)


def _pdf_stroke(obj, raw) -> tuple[float, float, float, float] | None:
    if raw.FPDFPath_CountSegments(obj) != 2:
        return None
    fill, stroke = c_int(), c_int()
    if not raw.FPDFPath_GetDrawMode(obj, byref(fill), byref(stroke)) or not stroke.value:
        return None
    coordinates = []
    matrix = obj.get_matrix()
    for index, kind in enumerate((raw.FPDF_SEGMENT_MOVETO, raw.FPDF_SEGMENT_LINETO)):
        segment = raw.FPDFPath_GetPathSegment(obj, index)
        x, y = c_float(), c_float()
        if raw.FPDFPathSegment_GetType(segment) != kind or not raw.FPDFPathSegment_GetPoint(segment, byref(x), byref(y)):
            return None
        coordinates.append(matrix.on_point(x.value, y.value))
    (x0, y0), (x1, y1) = coordinates
    return tuple(round(v, 1) for v in (min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1)))


def _pdf_grid(pieces: list[_PdfPiece], strokes: list[_Box], context: _Extraction) -> _PdfGrid | None:
    # Only closed ruled grids with one unambiguous value per populated cell.
    horizontal: dict[tuple[float, float], set[float]] = {}
    vertical = []
    for x0, y0, x1, y1 in strokes:
        if y0 == y1 and x0 < x1:
            horizontal.setdefault((x0, x1), set()).add(y0)
        elif x0 == x1 and y0 < y1:
            vertical.append((x0, y0, y1))
    grids = []
    for (left, right), lines in horizontal.items():
        ys = sorted(lines, reverse=True)
        if len(ys) < 3:
            continue
        xs = sorted({x for x, low, high in vertical if low <= ys[-1] and high >= ys[0] and left <= x <= right})
        if len(xs) < 3 or xs[0] != left or xs[-1] != right:
            continue
        rows, columns = len(ys) - 1, len(xs) - 1
        if rows > MAX_TABLE_ROWS or columns > MAX_TABLE_COLUMNS or context.grid_positions + rows * columns > MAX_GRID_POSITIONS:
            raise ParserAdapterError("TABLE_LIMIT", "Ruled PDF grid exceeds the table limits")
        box = (left, ys[-1], right, ys[0])
        entries = {}
        taken = set()
        for i, piece in enumerate(pieces):
            x0, y0, x1, y1 = piece.box
            if x1 <= left or x0 >= right or y1 <= ys[-1] or y0 >= ys[0]:
                continue
            col = next((c for c in range(columns) if xs[c] <= x0 and x1 <= xs[c+1]), None)
            row = next((r for r in range(rows) if ys[r+1] <= y0 and y1 <= ys[r]), None)
            if col is None or row is None or (row, col) in entries or piece.source["precision"] != "exact":
                break
            entries[row, col] = piece
            taken.add(i)
        else:
            # Require data in each row and column to avoid interpreting rules with no table content.
            if len({row for row, _ in entries}) != rows or len({col for _, col in entries}) != columns:
                continue
            values = [[entries[r, c].text if (r, c) in entries else "" for c in range(columns)] for r in range(rows)]
            cells = [_cell(r, c, piece.text, piece.source) for (r, c), piece in entries.items()]
            captions = [piece for piece in pieces if re.match(r"^Table\s+\d+", piece.text, re.I)
                        and 0 <= piece.box[1] - box[3] < 60 and left - 12 <= piece.box[0] < right]
            caption = min(captions, key=lambda p: p.box[1]).text if captions else None
            continued = bool(caption and re.search(r"\s*\(continued\)$", caption, re.I))
            if continued:
                caption = re.sub(r"\s*\(continued\)$", "", caption, flags=re.I)
            grids.append(_PdfGrid(box, tuple(xs), taken, values, cells, caption, continued))
    return grids[0] if len(grids) == 1 else None


def _join_pdf_tables(previous: _Draft, current: _Draft) -> None:
    first, second = previous.data, current.data
    offset = first.row_count
    if offset + second.row_count > MAX_TABLE_ROWS:
        raise ParserAdapterError("TABLE_LIMIT", "Continued PDF table exceeds the row limit")
    data = TableData(
        row_count=offset + second.row_count, column_count=first.column_count,
        coverage_status="complete", header_status="identified",
        header_row_indices=first.header_row_indices + [i + offset for i in second.header_row_indices],
        cells=first.cells + [cell.model_copy(update={"row_index": cell.row_index + offset}) for cell in second.cells],
    )
    spans = previous.source["spans"] + current.source["spans"]
    previous.source = {"precision": "exact", "spans": spans}
    previous.data, previous.text = data, table_to_text(data)


def _pdf(content: bytes, result: _Extraction) -> None:
    import pypdfium2 as pdfium
    from pypdfium2 import raw
    from pypdf import PdfReader
    from pypdf.errors import PdfReadError

    try:
        reader = PdfReader(BytesIO(content))
        if reader.is_encrypted:
            raise ParserAdapterError("ENCRYPTED_DOCUMENT", "Encrypted PDF is unsupported")
        if len(reader.pages) > MAX_PDF_PAGES:
            raise ParserAdapterError("PAGE_LIMIT", "PDF exceeds 20 pages")
        with pdfium.PdfDocument(content) as pdf:
            _pdf_pages(pdf, raw, pdfium.PdfTextObj, result)
    except (PdfReadError, pdfium.PdfiumError) as error:
        raise ParserAdapterError("MALFORMED_DOCUMENT", f"PDF: {error}") from None


def _pdf_pages(pdf, raw, text_object, result: _Extraction) -> None:
    title = None
    previous_table = None
    for number, page in enumerate(pdf, 1):
        with closing(page), closing(page.get_textpage()) as textpage:
            size, crop, rotation = tuple(page.get_size()), tuple(page.get_bbox()), page.get_rotation()
            result.pages.append({"page_number": number, "width_pt": size[0], "height_pt": size[1]})
            width, height = crop[2] - crop[0], crop[3] - crop[1]
            dimensions = (height, width) if rotation in {90, 270} else (width, height)
            reliable = rotation in {0, 90, 180, 270} and all(abs(a - b) < .01 for a, b in zip(size, dimensions))
            content = textpage.get_text_range().strip()
            if not content:
                result.warn("PDF_NO_NATIVE_TEXT", f"No native text on page {number}; OCR was not run")
                continue
            pieces = []
            strokes = []
            for obj in page.get_objects(max_depth=0, textpage=textpage):
                if isinstance(obj, text_object):
                    text = obj.extract().strip()
                    if not text:
                        continue
                    box = tuple(obj.get_bounds())
                    aligned = reliable and " ".join(text.split()) == " ".join(textpage.get_text_bounded(*box).split())
                    source = _pdf_source(number, crop, rotation, box, size, reliable=aligned)
                    pieces.append(_PdfPiece(text, box, obj.get_font_size(), source))
                elif obj.type == raw.FPDF_PAGEOBJ_PATH and rotation == 0:
                    stroke = _pdf_stroke(obj, raw)
                    if stroke is not None:
                        strokes.append(stroke)
            if rotation == 0:
                covered = "".join(content.split()) == "".join("".join(p.text.split()) for p in pieces)
            else:
                # PDFium may reorder complete lines when the displayed page is rotated.
                covered = (Counter(" ".join(line.split()) for line in content.splitlines() if line.strip())
                           == Counter(" ".join(piece.text.split()) for piece in pieces))
            if not covered or not pieces:
                result.warn("PDF_LAYOUT_UNVERIFIED", f"Page {number}: native text preserved, object order/coverage ambiguous")
                result.blocks.append(_Draft("paragraph", content, _span("pdf", precision="partial", page_number=number)))
                continue
            if any(piece.source["precision"] != "exact" for piece in pieces):
                result.warn("PDF_BBOX_UNVERIFIED", f"Page {number}: some objects retain page number only")
            grid = _pdf_grid(pieces, strokes, result) if strokes else None
            if strokes and grid is None:
                result.warn("PDF_TABLE_UNVERIFIED", f"Page {number}: vector grid could not be confirmed")
            body_size = median(p.size for p in pieces)
            list_group = None
            for index, piece in enumerate(pieces):
                if grid and index in grid.objects:
                    if index == min(grid.objects):
                        locator = _pdf_source(number, crop, rotation, grid.box, size, reliable=reliable)
                        if locator["precision"] == "partial":
                            result.warn("PDF_BBOX_UNVERIFIED", f"Page {number}: grid box extends beyond verified geometry")
                        headers = _infer_header(grid.rows)
                        if not headers:
                            result.warn("PDF_HEADER_UNKNOWN", f"Page {number}: ruled grid has no confirmed header")
                        parsed = _table(result, locator, len(grid.rows), len(grid.columns)-1, grid.cells, headers=headers)
                        if (grid.continued and previous_table and previous_table[0] + 1 == number
                                and grid.caption == previous_table[1].caption
                                and grid.columns == previous_table[1].columns
                                and grid.rows[0] == previous_table[1].rows[0] and headers
                                and previous_table[2].data.header_row_indices
                                and locator["precision"] == previous_table[2].source["precision"] == "exact"):
                            _join_pdf_tables(previous_table[2], parsed)
                            previous_table = (number, grid, previous_table[2])
                        else:
                            if grid.continued:
                                result.warn("PDF_CONTINUATION_UNVERIFIED", f"Page {number}: continued grid kept separate")
                            result.blocks.append(parsed)
                            previous_table = (number, grid, parsed)
                    list_group = None
                    continue
                text = piece.text
                kind, data = "paragraph", {}
                logical = _display_box(crop, 0, piece.box)
                if index == 0 and logical[1] < height * .18 and piece.size > body_size * 1.2:
                    if title is None:
                        kind, data, title = "heading", {"level": 1}, text
                    elif text == title:
                        kind = "page_header"
                elif logical[1] > height * .85 and re.fullmatch(r"Page\s+\d+\s+of\s+\d+", text, re.I):
                    kind = "page_footer"
                elif piece.size > body_size and re.match(r"^Chapter\s+\d+\b", text, re.I):
                    kind, data = "heading", {"level": 2}
                elif piece.size > body_size and (section := re.match(r"^(\d+(?:\.\d+)+)\s+", text)):
                    kind, data = "heading", {"level": section[1].count(".") + 2, "numbering": section[1]}
                elif item := _LIST.match(text):
                    _, marker, text = item.groups()
                    marker_kind = "ordered" if marker[0].isdigit() else "unordered"
                    if list_group is None or list_group[0] != marker_kind:
                        list_group = (marker_kind, f"pdf:{number}:{index}")
                    kind, data = "list_item", _list_data(list_group[1], 1, marker_kind, marker)
                if kind != "list_item":
                    list_group = None
                result.blocks.append(_Draft(kind, text, piece.source, data))


def _main() -> int:
    try:
        source, document_id, version_id = sys.argv[1:]
        result = _parse_snapshot(Path(source), document_id, version_id)
    except ParserAdapterError as error:
        payload, exit_code = json.dumps({"code": error.code, "message": str(error)}), 1
    except Exception as error:
        payload, exit_code = json.dumps({"code": "WORKER_FAILED", "message": f"{type(error).__name__}: {error}"}), 1
    else:
        payload, exit_code = result.to_json(), 0
    sys.stdout.buffer.write(payload.encode("utf-8"))
    return exit_code


if __name__ == "__main__":
    raise SystemExit(_main())


