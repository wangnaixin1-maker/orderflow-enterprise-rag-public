"""OrderFlow Document Intelligence canonical schema (standalone M2-02).

No DB, network, external parser, vector store or other side effects.
Pydantic 2.x only; authored independently of the user's existing local file.
"""
from __future__ import annotations

from typing import Any, Annotated, Literal, Union

from pydantic import BaseModel, ConfigDict, Field


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

import hashlib
import json
import math
import re
import unicodedata
from bisect import bisect_left
from collections import defaultdict

from pydantic import field_validator, model_validator

SCHEMA_VERSION = "1.0.0"
_HASH_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_BLOCK_ID_RE = re.compile(r"^blk_[0-9a-f]{64}$")
_A1_RANGE_RE = re.compile(r"^([A-Z]+)([1-9][0-9]*)(?::([A-Z]+)([1-9][0-9]*))?$")


def _nonempty(v: str) -> str:
    if not v.strip():
        raise ValueError("string must not be empty or whitespace")
    return v


def _normal_text(s: str) -> str:
    return unicodedata.normalize("NFC", s.replace("\r\n", "\n").replace("\r", "\n"))


def _check_json(value: Any) -> None:
    """Validate JSON-native metadata and reject circular containers."""
    ancestors: set[int] = set()
    pending: list[tuple[Any, str | None]] = [(value, "$")]
    while pending:
        item, path = pending.pop()
        if path is None:
            # The exit marker lets sibling fields share a container.
            ancestors.remove(id(item))
            continue
        if item is None or isinstance(item, (str, bool, int)):
            continue
        if isinstance(item, float):
            if not math.isfinite(item):
                raise ValueError(f"{path}: non-finite JSON number")
            continue
        if not isinstance(item, (list, dict)):
            raise ValueError(f"{path}: unsupported JSON value: {type(item).__name__}")
        if id(item) in ancestors:
            raise ValueError(f"{path}: cyclic JSON container")
        ancestors.add(id(item))
        pending.append((item, None))
        if isinstance(item, list):
            pending.extend((child, f"{path}[{index}]") for index, child in enumerate(item))
        else:
            for key, child in item.items():
                if not isinstance(key, str):
                    raise ValueError(f"{path}: JSON object keys must be strings")
                pending.append((child, f"{path}.{key}"))


def _canonicalize(value: Any) -> Any:
    if isinstance(value, BaseModel):
        value = value.model_dump(mode="json", exclude_none=False)
    if isinstance(value, str):
        return _normal_text(value)
    if isinstance(value, list):
        return [_canonicalize(x) for x in value]
    if isinstance(value, dict):
        return {_normal_text(k): _canonicalize(v) for k, v in value.items()}
    return value


def canonical_json(value: Any) -> str:
    """Canonical JSON for the M2-02 ID contract, not a general-purpose JCS library."""
    obj = _canonicalize(value)
    _check_json(obj)
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _digest(value: Any) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def _col_number(col: str) -> int:
    n = 0
    for ch in col:
        n = n * 26 + ord(ch) - 64
    return n


def _a1_range_bounds(value: str) -> tuple[int, int, int, int]:
    """Return inclusive (min_row, min_col, max_row, max_col) coordinates."""
    match = _A1_RANGE_RE.fullmatch(value)
    if match is None:
        raise ValueError("cell_range must use uppercase A1 notation, e.g. A1:D10")
    left_col, left_row, right_col, right_row = match.groups()
    min_row, min_col = int(left_row), _col_number(left_col)
    if right_col is None:
        return min_row, min_col, min_row, min_col
    max_row, max_col = int(right_row), _col_number(right_col)
    if max_row < min_row or max_col < min_col:
        raise ValueError("cell_range is reversed")
    return min_row, min_col, max_row, max_col


class DocumentRef(StrictModel):
    document_id: str
    document_version_id: str
    filename: str
    media_type: str
    content_hash: str

    @field_validator("document_id", "document_version_id", "filename", "media_type")
    @classmethod
    def nonempty_fields(cls, v: str) -> str:
        return _nonempty(v)

    @field_validator("content_hash")
    @classmethod
    def valid_hash(cls, v: str) -> str:
        if not _HASH_RE.fullmatch(v):
            raise ValueError("content_hash must be sha256:<64 lowercase hex>")
        return v


class ParserInfo(StrictModel):
    parser_name: str
    parser_version: str
    parser_config_hash: str
    raw_metadata: dict[str, Any] = Field(default_factory=dict)

    @field_validator("parser_name", "parser_version")
    @classmethod
    def nonempty_fields(cls, v: str) -> str:
        return _nonempty(v)

    @field_validator("parser_config_hash")
    @classmethod
    def valid_hash(cls, v: str) -> str:
        if not _HASH_RE.fullmatch(v):
            raise ValueError("parser_config_hash must be sha256:<64 lowercase hex>")
        return v

    @field_validator("raw_metadata")
    @classmethod
    def json_only(cls, v: dict[str, Any]) -> dict[str, Any]:
        _check_json(v)
        return v


class ParseWarning(StrictModel):
    code: str
    message: str
    block_order: int | None = Field(default=None, ge=0)

    @field_validator("code", "message")
    @classmethod
    def nonempty_fields(cls, v: str) -> str:
        return _nonempty(v)


class DocumentMetadata(StrictModel):
    title: str | None = None
    language: str | None = None
    properties: dict[str, Any] = Field(default_factory=dict)
    warnings: list[ParseWarning] = Field(default_factory=list)

    @field_validator("properties")
    @classmethod
    def json_only(cls, v: dict[str, Any]) -> dict[str, Any]:
        _check_json(v)
        return v


class PageInfo(StrictModel):
    page_number: int = Field(ge=1)
    width_pt: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    height_pt: float | None = Field(default=None, gt=0, allow_inf_nan=False)

    @model_validator(mode="after")
    def dimensions_together(self) -> "PageInfo":
        if (self.width_pt is None) != (self.height_pt is None):
            raise ValueError("page width_pt and height_pt must be both known or both null")
        return self


class SectionEntry(StrictModel):
    heading_block_id: str
    level: int = Field(ge=1)
    title: str

    @field_validator("heading_block_id")
    @classmethod
    def valid_id(cls, v: str) -> str:
        if not _BLOCK_ID_RE.fullmatch(v):
            raise ValueError("invalid heading_block_id")
        return v

    @field_validator("title")
    @classmethod
    def normalize_title(cls, v: str) -> str:
        return _normal_text(v)


class PDFSpan(StrictModel):
    kind: Literal["pdf"]
    page_number: int = Field(ge=1)
    bbox: list[float] | None = Field(default=None, min_length=4, max_length=4)

    @field_validator("bbox")
    @classmethod
    def valid_bbox(cls, box: list[float] | None) -> list[float] | None:
        if box is None:
            return box
        x0, y0, x1, y1 = box
        if not all(math.isfinite(x) for x in box) or x0 < 0 or y0 < 0 or x1 <= x0 or y1 <= y0:
            raise ValueError("bbox must be finite [x0,y0,x1,y1], with nonnegative start and positive size")
        return box


class DOCXSpan(StrictModel):
    kind: Literal["docx"]
    part: Literal["body", "header", "footer"]
    element_path: str | None = None
    body_element_index: int | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def part_index(self) -> "DOCXSpan":
        if self.part != "body" and self.body_element_index is not None:
            raise ValueError("body_element_index only applies to the body part")
        if self.element_path is not None:
            _nonempty(self.element_path)
        return self


class XLSXSpan(StrictModel):
    kind: Literal["xlsx"]
    sheet_index: int = Field(ge=0)
    sheet_name: str
    cell_range: str

    @field_validator("sheet_name")
    @classmethod
    def nonempty_name(cls, v: str) -> str:
        return _nonempty(v)

    @field_validator("cell_range")
    @classmethod
    def valid_a1_range(cls, v: str) -> str:
        _a1_range_bounds(v)
        return v


class CSVSpan(StrictModel):
    kind: Literal["csv"]
    row_start: int = Field(ge=1)
    row_end: int = Field(ge=1)
    column_start: int | None = Field(default=None, ge=1)
    column_end: int | None = Field(default=None, ge=1)
    line_start: int | None = Field(default=None, ge=1)
    line_end: int | None = Field(default=None, ge=1)

    @model_validator(mode="after")
    def valid_ranges(self) -> "CSVSpan":
        if self.row_end < self.row_start:
            raise ValueError("CSV row range reversed")
        for name in ("column", "line"):
            start, end = getattr(self, f"{name}_start"), getattr(self, f"{name}_end")
            if (start is None) != (end is None):
                raise ValueError(f"CSV {name} start/end must both be set")
            if start is not None and end < start:
                raise ValueError(f"CSV {name} range reversed")
        return self


class TextSpan(StrictModel):
    kind: Literal["text"]
    line_start: int = Field(ge=1)
    line_end: int = Field(ge=1)
    column_start: int | None = Field(default=None, ge=1)
    column_end: int | None = Field(default=None, ge=1)

    @model_validator(mode="after")
    def valid_ranges(self) -> "TextSpan":
        if self.line_end < self.line_start:
            raise ValueError("text line range reversed")
        if (self.column_start is None) != (self.column_end is None):
            raise ValueError("text column start/end must both be set")
        if self.column_start is not None and self.column_end < self.column_start:
            raise ValueError("text column range reversed")
        return self


LocatorSpan = Annotated[
    Union[PDFSpan, DOCXSpan, XLSXSpan, CSVSpan, TextSpan], Field(discriminator="kind")
]


class SourceLocator(StrictModel):
    precision: Literal["exact", "partial", "unavailable"]
    spans: list[LocatorSpan] = Field(default_factory=list)

    @model_validator(mode="after")
    def meaningful_precision(self) -> "SourceLocator":
        if self.precision == "unavailable":
            if self.spans:
                raise ValueError("unavailable locator must have zero spans")
            return self
        if not self.spans:
            raise ValueError("exact/partial locator must have at least one span")
        if self.precision == "exact":
            for span in self.spans:
                if isinstance(span, PDFSpan) and span.bbox is None:
                    raise ValueError("exact PDF requires bbox")
                if isinstance(span, DOCXSpan) and (span.element_path is None or (span.part == "body" and span.body_element_index is None)):
                    raise ValueError("exact DOCX requires element path and body index for body parts")
        return self


class HeadingData(StrictModel):
    level: int = Field(ge=1)
    numbering: str | None = None


class ParagraphData(StrictModel):
    pass


class ListItemData(StrictModel):
    list_id: str
    level: int = Field(ge=1)
    marker_kind: Literal["ordered", "unordered", "unknown"]
    marker_text: str | None = None
    parent_list_item_id: str | None = None

    @field_validator("list_id")
    @classmethod
    def nonempty_id(cls, v: str) -> str:
        return _nonempty(v)


class TableCell(StrictModel):
    row_index: int = Field(ge=0)
    column_index: int = Field(ge=0)
    row_span: int = Field(ge=1)
    col_span: int = Field(ge=1)
    value_type: Literal["string", "number", "boolean", "date", "datetime", "formula", "blank", "error"]
    raw_value: str | None
    display_text: str
    formula: str | None = None
    cached_value: str | None = None
    number_format: str | None = None
    source_locator: SourceLocator | None = None

    @model_validator(mode="after")
    def coherent_value(self) -> "TableCell":
        if self.value_type == "blank":
            if self.raw_value is not None or self.display_text != "" or self.formula is not None:
                raise ValueError("blank cells must have null raw_value and empty display_text")
        elif self.raw_value is None:
            raise ValueError("nonblank cells must have raw_value")
        if self.value_type == "formula":
            if self.formula is None or not self.formula.startswith("="):
                raise ValueError("formula cells require formula starting with =")
        elif self.formula is not None or self.cached_value is not None:
            raise ValueError("formula/cached_value fields only apply to formula cells")
        return self


def table_to_text(data: "TableData") -> str:
    """Lossless canonical cell view (not Markdown); separate from retrieval formatting."""
    lines = []
    for cell in data.cells:
        payload = json.dumps(_normal_text(cell.display_text), ensure_ascii=False)
        lines.append(
            f"[r{cell.row_index},c{cell.column_index},rs{cell.row_span},cs{cell.col_span}] {payload}"
        )
    return "\n".join(lines)


class TableData(StrictModel):
    row_count: int = Field(ge=1)
    column_count: int = Field(ge=1)
    coverage_status: Literal["complete", "partial"]
    header_status: Literal["identified", "none", "unknown"]
    header_row_indices: list[int] = Field(default_factory=list)
    header_column_indices: list[int] = Field(default_factory=list)
    cells: list[TableCell] = Field(default_factory=list)

    @model_validator(mode="after")
    def valid_grid(self) -> "TableData":
        if self.header_status == "identified":
            if not self.header_row_indices and not self.header_column_indices:
                raise ValueError("identified headers require at least one header row/column")
        elif self.header_row_indices or self.header_column_indices:
            raise ValueError("none/unknown headers must not assert header indices")
        for indices, bound, label in (
            (self.header_row_indices, self.row_count, "row"),
            (self.header_column_indices, self.column_count, "column"),
        ):
            if indices != sorted(set(indices)) or any(type(i) is not int or i < 0 or i >= bound for i in indices):
                raise ValueError(f"invalid header {label} indices")
        keys = [(c.row_index, c.column_index) for c in self.cells]
        if keys != sorted(set(keys)):
            raise ValueError("table cells must be unique and sorted by (row_index, column_index)")
        for cell in self.cells:
            if cell.row_index + cell.row_span > self.row_count or cell.column_index + cell.col_span > self.column_count:
                raise ValueError("cell span exceeds declared grid")
        # Sweep-line over row interval starts. Check adjacent active column
        # intervals; no expansion of giant merged ranges or blank grid cells.
        active: list[tuple[int, int, int]] = []  # col_start, col_end_exclusive, row_end_exclusive
        for row, row_cells in _group_cells_by_row(self.cells):
            active = [a for a in active if a[2] > row]
            for c in row_cells:
                start, end = c.column_index, c.column_index + c.col_span
                pos = bisect_left(active, (start, -1, -1))
                if (pos > 0 and active[pos - 1][1] > start) or (pos < len(active) and active[pos][0] < end):
                    raise ValueError("overlapping table cell rectangles")
                active.insert(pos, (start, end, c.row_index + c.row_span))
        return self


def _group_cells_by_row(cells: list[TableCell]):
    group: list[TableCell] = []
    current_row: int | None = None
    for cell in cells:
        if current_row is not None and cell.row_index != current_row:
            yield current_row, group
            group = []
        group.append(cell)
        current_row = cell.row_index
    if current_row is not None:
        yield current_row, group


class ImageData(StrictModel):
    asset_ref: str | None = None
    alt_text: str | None = None
    caption: str | None = None
    extraction_status: Literal["available", "missing", "failed"]

    @model_validator(mode="after")
    def asset_state(self) -> "ImageData":
        if self.extraction_status == "available" and not self.asset_ref:
            raise ValueError("available image must have asset_ref")
        return self


class CodeData(StrictModel):
    language: str | None = None


class PageHeaderData(StrictModel):
    pass


class PageFooterData(StrictModel):
    pass


class UnknownData(StrictModel):
    reason: str
    original_type: str | None = None

    @field_validator("reason")
    @classmethod
    def nonempty_reason(cls, v: str) -> str:
        return _nonempty(v)


class BaseBlock(StrictModel):
    block_id: str
    order: int = Field(ge=0)
    text: str
    parent_block_id: str | None
    section_path: list[SectionEntry]
    source_locator: SourceLocator
    metadata: dict[str, Any] = Field(default_factory=dict)

    @field_validator("block_id")
    @classmethod
    def valid_block_id(cls, v: str) -> str:
        if not _BLOCK_ID_RE.fullmatch(v):
            raise ValueError("block_id must be blk_<64 lowercase hex>")
        return v

    @field_validator("text")
    @classmethod
    def normalize_text(cls, v: str) -> str:
        return _normal_text(v)

    @field_validator("metadata")
    @classmethod
    def json_only(cls, v: dict[str, Any]) -> dict[str, Any]:
        _check_json(v)
        return v


class HeadingBlock(BaseBlock):
    type: Literal["heading"]
    data: HeadingData


class ParagraphBlock(BaseBlock):
    type: Literal["paragraph"]
    data: ParagraphData


class ListItemBlock(BaseBlock):
    type: Literal["list_item"]
    data: ListItemData


class TableBlock(BaseBlock):
    type: Literal["table"]
    data: TableData

    @model_validator(mode="after")
    def text_matches_cells(self) -> "TableBlock":
        if self.text != table_to_text(self.data):
            raise ValueError("table Block.text must equal table_to_text(data)")
        return self


class ImageBlock(BaseBlock):
    type: Literal["image"]
    data: ImageData


class CodeBlock(BaseBlock):
    type: Literal["code"]
    data: CodeData


class PageHeaderBlock(BaseBlock):
    type: Literal["page_header"]
    data: PageHeaderData


class PageFooterBlock(BaseBlock):
    type: Literal["page_footer"]
    data: PageFooterData


class UnknownBlock(BaseBlock):
    type: Literal["unknown"]
    data: UnknownData


Block = Annotated[
    Union[HeadingBlock, ParagraphBlock, ListItemBlock, TableBlock, ImageBlock,
          CodeBlock, PageHeaderBlock, PageFooterBlock, UnknownBlock],
    Field(discriminator="type"),
]


_DATA_MODELS = {
    "heading": HeadingData, "paragraph": ParagraphData, "list_item": ListItemData,
    "table": TableData, "image": ImageData, "code": CodeData,
    "page_header": PageHeaderData, "page_footer": PageFooterData,
    "unknown": UnknownData,
}


def _semantic_data(block_type: str, data: BaseModel | dict[str, Any]) -> dict[str, Any]:
    # Always normalize through the *same* typed data model, whether the caller
    # passes a Python dict or a previously validated Pydantic instance.
    if block_type not in _DATA_MODELS:
        raise ValueError(f"unknown block type: {block_type}")
    data_type = _DATA_MODELS[block_type]
    parsed = data if isinstance(data, data_type) else data_type.model_validate(data)
    raw = parsed.model_dump(mode="json")
    if block_type == "table":
        # Locations are provenance, not semantic content. Do not hash them.
        raw["cells"] = [
            {k: v for k, v in cell.items() if k != "source_locator"}
            for cell in raw["cells"]
        ]
    if block_type == "list_item":
        # List-parent references are attached *after* IDs are calculated.
        raw.pop("parent_list_item_id", None)
    return raw


def compute_block_id(
    document_ref: DocumentRef,
    parser_info: ParserInfo,
    *,
    order: int,
    block_type: str,
    text: str,
    data: BaseModel | dict[str, Any],
    schema_version: str = SCHEMA_VERSION,
) -> str:
    """Compute ID after parsing/normalization, before references are attached."""
    if type(order) is not int or order < 0:
        raise ValueError("order must be a nonnegative integer")
    artifact = {
        "document_id": document_ref.document_id,
        "document_version_id": document_ref.document_version_id,
        "content_hash": document_ref.content_hash,
        "schema_version": schema_version,
        "parser_name": parser_info.parser_name,
        "parser_version": parser_info.parser_version,
        "parser_config_hash": parser_info.parser_config_hash,
    }
    content = {"type": block_type, "text": text, "data": _semantic_data(block_type, data)}
    return "blk_" + _digest({
        "artifact_fingerprint": _digest(artifact),
        "order": order,
        "type": block_type,
        "block_content_hash": _digest(content),
    })


class CanonicalDocument(StrictModel):
    schema_version: Literal["1.0.0"]
    document_ref: DocumentRef
    parser_info: ParserInfo
    document_metadata: DocumentMetadata
    pages: list[PageInfo]
    blocks: list[Block]

    @model_validator(mode="after")
    def validate_document(self) -> "CanonicalDocument":
        media = self.document_ref.media_type
        expected_kind = {
            "application/pdf": "pdf",
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document": "docx",
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": "xlsx",
            "text/csv": "csv",
            "text/plain": "text",
            "text/markdown": "text",
            "text/x-markdown": "text",
        }.get(media)
        if expected_kind != "pdf" and self.pages:
            raise ValueError("non-PDF media types must have pages=[]")
        pages = {p.page_number: p for p in self.pages}
        if len(pages) != len(self.pages) or list(pages) != sorted(pages):
            raise ValueError("PDF pages must be unique and ordered")
        all_ids = {block.block_id: block for block in self.blocks}
        if len(all_ids) != len(self.blocks):
            raise ValueError("duplicate Block IDs")
        for index, block in enumerate(self.blocks):
            if block.order != index:
                raise ValueError("Block order must be contiguous and in blocks[] order")
            if block.block_id != compute_block_id(
                self.document_ref, self.parser_info,
                schema_version=self.schema_version,
                order=block.order, block_type=block.type,
                text=block.text, data=block.data,
            ):
                raise ValueError(f"Block {index} ID does not match deterministic content hash")
            locators = [block.source_locator]
            if isinstance(block, TableBlock):
                locators += [cell.source_locator for cell in block.data.cells if cell.source_locator is not None]
            for locator in locators:
                for span in locator.spans:
                    if expected_kind is not None and span.kind != expected_kind:
                        raise ValueError("Source Span kind mismatches media_type")
                    if isinstance(span, PDFSpan):
                        if span.page_number not in pages:
                            raise ValueError("PDF span must reference a declared PageInfo")
                        page = pages[span.page_number]
                        if span.bbox is not None:
                            if page.width_pt is None:
                                raise ValueError("PDF bbox requires page dimensions")
                            if span.bbox[2] > page.width_pt or span.bbox[3] > page.height_pt:
                                raise ValueError("PDF bbox exceeds page dimensions")
            if block.parent_block_id is not None:
                parent = all_ids.get(block.parent_block_id)
                if not isinstance(parent, HeadingBlock) or parent.order >= index:
                    raise ValueError("parent_block_id must refer to preceding Heading")
            if isinstance(block, TableBlock) and block.source_locator.spans:
                # A cell may have finer-grained provenance, but it must not
                # contradict the Table Block's coarse source spans.
                for cell in block.data.cells:
                    if cell.source_locator is None or not cell.source_locator.spans:
                        continue
                    for cell_span in cell.source_locator.spans:
                        parents = [s for s in block.source_locator.spans if s.kind == cell_span.kind]
                        if isinstance(cell_span, PDFSpan) and not any(
                            s.page_number == cell_span.page_number for s in parents
                        ):
                            raise ValueError("table cell PDF page missing from Table source")
                        if isinstance(cell_span, XLSXSpan):
                            same_sheet = [
                                span for span in parents
                                if isinstance(span, XLSXSpan)
                                and span.sheet_index == cell_span.sheet_index
                                and span.sheet_name == cell_span.sheet_name
                            ]
                            if not same_sheet:
                                raise ValueError("table cell XLSX sheet mismatches Table source")
                            cell_top, cell_left, cell_bottom, cell_right = _a1_range_bounds(cell_span.cell_range)
                            for span in same_sheet:
                                top, left, bottom, right = _a1_range_bounds(span.cell_range)
                                if top <= cell_top <= cell_bottom <= bottom and left <= cell_left <= cell_right <= right:
                                    break
                            else:
                                raise ValueError("table cell XLSX range outside Table source")
                        if isinstance(cell_span, DOCXSpan) and not any(
                            s.part == cell_span.part for s in parents
                        ):
                            raise ValueError("table cell DOCX part mismatches Table source")
                        if isinstance(cell_span, CSVSpan) and not any(
                            s.row_start <= cell_span.row_start <= cell_span.row_end <= s.row_end
                            for s in parents
                        ):
                            raise ValueError("table cell CSV rows outside Table source")
                        if isinstance(cell_span, TextSpan) and not any(
                            s.line_start <= cell_span.line_start <= cell_span.line_end <= s.line_end
                            for s in parents
                        ):
                            raise ValueError("table cell text lines outside Table source")
            if isinstance(block, (PageHeaderBlock, PageFooterBlock)):
                if block.parent_block_id is not None or block.section_path:
                    raise ValueError("page headers/footers must not have section parents")
            actual_path = []
            cursor = block if isinstance(block, HeadingBlock) else all_ids.get(block.parent_block_id)
            while cursor is not None:
                if not isinstance(cursor, HeadingBlock):
                    raise ValueError("chapter chain must contain Headings only")
                actual_path.append(SectionEntry(
                    heading_block_id=cursor.block_id,
                    level=cursor.data.level,
                    title=cursor.text,
                ))
                cursor = all_ids.get(cursor.parent_block_id)
                if len(actual_path) > len(self.blocks):
                    raise ValueError("section cycle")
            if block.section_path != list(reversed(actual_path)):
                raise ValueError("section_path does not match parent Heading chain")
            if isinstance(block, HeadingBlock) and block.parent_block_id is not None:
                parent = all_ids[block.parent_block_id]
                if parent.data.level >= block.data.level:
                    raise ValueError("heading child level must be deeper than parent")
            if isinstance(block, ListItemBlock) and block.data.parent_list_item_id is not None:
                parent = all_ids.get(block.data.parent_list_item_id)
                if not isinstance(parent, ListItemBlock) or parent.order >= index:
                    raise ValueError("list parent must be a preceding list item")
                if parent.data.list_id != block.data.list_id or parent.data.level >= block.data.level:
                    raise ValueError("list parent must have same list_id and shallower level")
        for w in self.document_metadata.warnings:
            if w.block_order is not None and w.block_order >= len(self.blocks):
                raise ValueError("warning.block_order does not reference an existing Block")
        return self

    def to_json(self, *, indent: int = 2) -> str:
        return self.model_dump_json(indent=indent)

    @classmethod
    def from_json(cls, payload: str | bytes) -> "CanonicalDocument":
        return cls.model_validate_json(payload)


__all__ = [
    "SCHEMA_VERSION", "DocumentRef", "ParserInfo", "DocumentMetadata", "ParseWarning", "PageInfo",
    "SectionEntry", "PDFSpan", "DOCXSpan", "XLSXSpan", "CSVSpan", "TextSpan", "SourceLocator",
    "HeadingData", "ParagraphData", "ListItemData", "TableCell", "TableData", "ImageData", "CodeData",
    "PageHeaderData", "PageFooterData", "UnknownData", "HeadingBlock", "ParagraphBlock", "ListItemBlock",
    "TableBlock", "ImageBlock", "CodeBlock", "PageHeaderBlock", "PageFooterBlock", "UnknownBlock", "Block",
    "CanonicalDocument", "canonical_json", "compute_block_id", "table_to_text",
]
