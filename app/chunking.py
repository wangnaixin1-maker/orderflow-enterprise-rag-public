"""Isolated chunking strategies for validated Canonical documents."""

from __future__ import annotations

import json
import re
from bisect import bisect_left, bisect_right
from dataclasses import dataclass
from itertools import accumulate

from app.canonical_schemas import (
    BaseBlock, CanonicalDocument, PDFSpan, SectionEntry, SourceLocator, TableBlock, TableCell,
)
from app.chunk_schemas import (
    CHUNKER_VERSION, Chunk, ChunkerName, ChunkingConfig, ChunkMetadata, TableSlice, TextSlice,
    compute_chunk_id, estimate_tokens,
)

_SENTENCE = re.compile(r"(?:[.!?](?=\s|$)|[。！？；])(?:[ \t]+)?")
_CHUNKERS = {"recursive", "heading-aware", "table-aware"}
_EXCLUDED = {"page_header", "page_footer"}


class ChunkBudgetError(ValueError):
    """The minimum content and its required context cannot fit the budget."""


def _locator(parts: list[tuple[SourceLocator | None, bool]]) -> SourceLocator:
    spans = []
    seen = set()
    exact = bool(parts)
    for locator, whole in parts:
        if locator is None:
            exact = False
            continue
        exact &= whole and locator.precision == "exact"
        for span in locator.spans:
            key = span.model_dump_json()
            if key not in seen:
                seen.add(key)
                spans.append(span)
    return SourceLocator(precision=("exact" if exact else "partial") if spans else "unavailable", spans=spans)


def _common_path(blocks: list[BaseBlock]) -> list[SectionEntry]:
    if not blocks:
        return []
    return [entries[0] for entries in _matching_prefix(blocks)]


def _matching_prefix(blocks: list[BaseBlock]):
    for entries in zip(*(block.section_path for block in blocks)):
        if any(entry != entries[0] for entry in entries):
            return
        yield entries


def _context(path: list[SectionEntry]) -> str:
    return " / ".join(entry.title for entry in path)


def _prefix(label: str) -> str:
    return label + "\n\n" if label else ""


def _make_chunk(document, name, config, kind, text, retrieval, display, locator, path, slices, fallback=False):
    pages = [span.page_number for span in locator.spans if isinstance(span, PDFSpan)]
    metadata = ChunkMetadata(config=config, source_slices=slices, fallback_reason="no_heading" if fallback else None)
    payload = {
        "document_id": document.document_ref.document_id,
        "document_version_id": document.document_ref.document_version_id,
        "chunk_type": kind,
        "text": text,
        "retrieval_text": retrieval,
        "display_text": display,
        "source_block_ids": list(dict.fromkeys(part.block_id for part in slices)),
        "section_path": [entry.model_dump(mode="json") for entry in path],
        "page_start": min(pages, default=None),
        "page_end": max(pages, default=None),
        "source_locator": locator.model_dump(mode="json"),
        "parent_chunk_id": None,
        "child_chunk_ids": [],
        "token_count": estimate_tokens(retrieval),
        "chunker_name": name,
        "chunker_version": CHUNKER_VERSION,
        "metadata": metadata.model_dump(mode="json"),
    }
    return Chunk.model_validate({"chunk_id": compute_chunk_id(payload), **payload})


def _text_chunks(document, blocks, name, config, *, code=False, fallback=False):
    if not blocks:
        return
    text = "\n\n".join(block.text for block in blocks)
    ends = list(accumulate(len(block.text) + 2 for block in blocks))
    start_offsets = [0, *ends[:-1]]
    end_offsets = [end - 2 for end in ends]
    bytes_at = [0, *accumulate(len(char.encode("utf-8")) for char in text)]
    sentence_ends = [match.end() for match in _SENTENCE.finditer(text)] if not code else []
    line_ends = [match.end() for match in re.finditer("\n", text)]
    prefix = _prefix(_context(blocks[0].section_path)) if name == "heading-aware" else ""
    budget = config.max_tokens * 3 - len(prefix.encode("utf-8"))
    if budget <= 0:
        raise ChunkBudgetError(f"{blocks[0].block_id}: section context consumes the budget")
    start = frontier = 0
    while start < len(text):
        limit = bisect_right(bytes_at, bytes_at[start] + budget) - 1
        if limit <= frontier and start < frontier:
            start = frontier
            continue
        if limit <= start:
            raise ChunkBudgetError(f"{blocks[0].block_id}: no character fits the chunk budget")
        end = limit
        if limit < len(text):
            for boundaries in (end_offsets, sentence_ends, line_ends):
                index = bisect_right(boundaries, limit) - 1
                if index >= 0 and boundaries[index] > frontier:
                    end = boundaries[index]
                    break
        slices = []
        contributing = []
        portions = []
        locations = []
        for index in range(bisect_right(end_offsets, start), bisect_left(start_offsets, end)):
            block = blocks[index]
            left = max(start, start_offsets[index]) - start_offsets[index]
            right = min(end, end_offsets[index]) - start_offsets[index]
            if left < right:
                slices.append(TextSlice(block_id=block.block_id, start_char=left, end_char=right))
                contributing.append(block)
                portions.append(block.text[left:right])
                locations.append((block.source_locator, left == 0 and right == len(block.text)))
        body = "\n\n".join(portions)
        if body:
            yield _make_chunk(document, name, config, "code" if code else "text", body, prefix + body, body,
                              _locator(locations), _common_path(contributing), slices, fallback)
        frontier = end
        if end == len(text):
            break
        next_start = bisect_left(bytes_at, bytes_at[end] - config.overlap_tokens * 3)
        start = max(start + 1, next_start)


@dataclass
class _TableRow:
    index: int
    slots: list[TableCell | None]
    header_rows: list[int]
    location: SourceLocator
    role: str = "data"

    def values(self, complete: bool) -> list[str | None]:
        return [cell.display_text if cell is not None else "" if complete else None for cell in self.slots]


def _table_rows(table: TableBlock):
    data = table.data
    headers = set(data.header_row_indices)
    active: dict[int, TableCell] = {}
    cells = iter(data.cells)
    pending = next(cells, None)
    visible_headers: list[int] = []
    rows = []
    context_rows = {}
    for row in range(data.row_count):
        active = {index: cell for index, cell in active.items() if row < cell.row_index + cell.row_span}
        while pending is not None and pending.row_index == row:
            active[pending.column_index] = pending
            pending = next(cells, None)
        slots: list[TableCell | None] = [None] * data.column_count
        for cell in active.values():
            slots[cell.column_index:cell.column_index + cell.col_span] = [cell] * cell.col_span
        contributors = [(cell.source_locator, row == cell.row_index and cell.row_span == 1)
                        for cell in active.values()]
        location = _locator(contributors)
        if not location.spans and not any(isinstance(span, PDFSpan) for span in table.source_locator.spans):
            location = _locator([(table.source_locator, False)])
        if row in headers:
            if not visible_headers or row != visible_headers[-1] + 1:
                visible_headers = []
            context_rows[row] = _TableRow(row, slots, [], location, role="header")
            visible_headers.append(row)
        else:
            rows.append(_TableRow(row, slots, list(visible_headers), location))
    used_headers = {index for row in rows for index in row.header_rows}
    rows.extend(row for index, row in context_rows.items() if index not in used_headers)
    return sorted(rows, key=lambda row: row.index), context_rows


def _row_pages(row: _TableRow) -> tuple[int, ...]:
    return tuple(sorted({span.page_number for span in row.location.spans if isinstance(span, PDFSpan)}))


def _literal(value: str | None) -> str:
    if value is None:
        return "[unknown]"
    if not value:
        return "[blank]"
    return value.replace("\\", "\\\\").replace("\n", "\\n").replace("|", "\\|").replace("[", "\\[")


def _render_table(table, row, context_rows):
    data = table.data
    complete = data.coverage_status == "complete"
    values = row.values(complete)
    base = f"R{row.index + 1}: " + json.dumps(values, ensure_ascii=False, separators=(",", ":"))
    display = f"R{row.index + 1} | " + " | ".join(_literal(value) for value in values)
    if row.role == "header":
        display = f"Header {display}"
        return base, display, display
    labels = []
    for column in range(data.column_count):
        titles = []
        for index in row.header_rows:
            cell = context_rows[index].slots[column]
            if cell is not None and cell.display_text.strip() and cell.display_text not in titles:
                titles.append(cell.display_text)
        labels.append(" / ".join(titles) or f"C{column + 1}")
    if len(set(labels)) != len(labels):
        labels = [f"C{column + 1} ({label})" for column, label in enumerate(labels)]
    retrieval = " | ".join(f"{_literal(label)}: {_literal(value)}" for label, value in zip(labels, values))
    return base, retrieval, display


def _table_chunks(document, table, name, config):
    rows, context_rows = _table_rows(table)
    section = _context(table.section_path)
    sheet = next((span.sheet_name for span in table.source_locator.spans if span.kind == "xlsx"), None)
    prefix = _prefix(" · ".join(part for part in (section, f"Sheet: {sheet}" if sheet else "") if part))
    group = []
    used = len(prefix.encode("utf-8"))

    def emit():
        first, last = group[0][0], group[-1][0]
        selected = [row for row, _ in group]
        base, searches, displays = zip(*(views for _, views in group))
        merges = {(cell.row_index, cell.column_index): cell for row in selected for cell in row.slots
                  if cell is not None and (cell.row_span > 1 or cell.col_span > 1)}
        slice_ref = TableSlice(
            block_id=table.block_id, row_role=first.role, row_start=first.index, row_end=last.index + 1,
            column_count=table.data.column_count, header_rows=first.header_rows,
            header_columns=table.data.header_column_indices, header_status=table.data.header_status,
            coverage_status=table.data.coverage_status,
            header_source_locator=_locator([(context_rows[index].location, True) for index in first.header_rows]),
            merged_cells=[
                {"row_index": cell.row_index, "column_index": cell.column_index,
                 "row_span": cell.row_span, "col_span": cell.col_span}
                for cell in (merges[key] for key in sorted(merges))
            ],
        )
        complete = table.data.coverage_status == "complete"
        header_lines = [" | ".join(_literal(value) for value in context_rows[index].values(complete))
                        for index in first.header_rows]
        location = _locator([(row.location, True) for row in selected])
        return _make_chunk(document, name, config, "table", "\n".join(base), prefix + "\n".join(searches),
                           "\n".join([*header_lines, *displays]), location, table.section_path, [slice_ref])

    for row in rows:
        views = _render_table(table, row, context_rows)
        length = len(views[1].encode("utf-8"))
        if group:
            previous = group[-1][0]
            if (name != "table-aware" or row.index != previous.index + 1
                    or row.role != previous.role or row.header_rows != previous.header_rows
                    or _row_pages(row) != _row_pages(previous)
                    or used + 1 + length > config.max_tokens * 3):
                yield emit()
                group.clear()
                used = len(prefix.encode("utf-8"))
        if used + length > config.max_tokens * 3:
            raise ChunkBudgetError(f"{table.block_id}: row {row.index + 1} and its headers exceed the budget")
        used += length + bool(group)
        group.append((row, views))
    if group:
        yield emit()


def chunk_document(document: CanonicalDocument, strategy: ChunkerName,
                   config: ChunkingConfig | None = None) -> list[Chunk]:
    """Run one strategy without touching the raw file or an indexing service."""
    if strategy not in _CHUNKERS:
        raise ValueError(f"unknown chunking strategy: {strategy}")
    if config is None:
        config = ChunkingConfig()
    config = ChunkingConfig.model_validate(config.model_dump())
    result = []
    pending = []
    fallback = strategy == "heading-aware" and not any(block.type == "heading" for block in document.blocks)

    def flush():
        result.extend(_text_chunks(document, pending, strategy, config, fallback=fallback))
        pending.clear()

    for block in document.blocks:
        if block.type in _EXCLUDED or not block.text.strip():
            continue
        if isinstance(block, TableBlock):
            flush()
            result.extend(_table_chunks(document, block, strategy, config))
        elif block.type == "code":
            flush()
            result.extend(_text_chunks(document, [block], strategy, config, code=True, fallback=fallback))
        else:
            if pending and strategy == "heading-aware" and pending[-1].section_path != block.section_path:
                flush()
            pending.append(block)
    flush()
    return result


def index_preview(chunk: Chunk) -> dict:
    """Describe an offline handoff, not a legacy payload or a writable index request."""
    return {"embedding_input": chunk.retrieval_text, "canonical_chunk": chunk.model_dump(mode="json")}
