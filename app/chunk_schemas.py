"""Standalone M2-04 chunk contract; no indexing or model calls."""

from __future__ import annotations

from hashlib import sha256
from typing import Annotated, Literal

from pydantic import Field, model_validator

from app.canonical_schemas import PDFSpan, SectionEntry, SourceLocator, StrictModel, canonical_json

ChunkerName = Literal["recursive", "heading-aware", "table-aware"]
_BLOCK_ID = r"^blk_[0-9a-f]{64}$"
CHUNKER_VERSION = "1.0.0"
ESTIMATOR = "ceil_utf8_bytes_div_3_v1"


def estimate_tokens(text: str) -> int:
    return (len(text.encode("utf-8")) + 2) // 3


class ChunkingConfig(StrictModel):
    max_tokens: int = Field(default=480, gt=0)
    overlap_tokens: int = Field(default=48, ge=0)

    @model_validator(mode="after")
    def valid_overlap(self) -> ChunkingConfig:
        if self.overlap_tokens >= self.max_tokens:
            raise ValueError("overlap_tokens must be smaller than max_tokens")
        return self


class TextSlice(StrictModel):
    kind: Literal["text"] = "text"
    block_id: str = Field(pattern=_BLOCK_ID)
    start_char: int = Field(ge=0)
    end_char: int = Field(gt=0)

    @model_validator(mode="after")
    def valid_range(self) -> TextSlice:
        if self.end_char <= self.start_char:
            raise ValueError("end_char must be greater than start_char")
        return self


class MergeAnchor(StrictModel):
    row_index: int = Field(ge=0)
    column_index: int = Field(ge=0)
    row_span: int = Field(ge=1)
    col_span: int = Field(ge=1)


class TableSlice(StrictModel):
    kind: Literal["table"] = "table"
    block_id: str = Field(pattern=_BLOCK_ID)
    row_role: Literal["data", "header"] = "data"
    row_start: int = Field(ge=0)
    row_end: int = Field(gt=0)
    column_count: int = Field(gt=0)
    header_rows: list[Annotated[int, Field(ge=0)]]
    header_columns: list[Annotated[int, Field(ge=0)]]
    header_status: Literal["identified", "none", "unknown"]
    coverage_status: Literal["complete", "partial"]
    header_source_locator: SourceLocator
    merged_cells: list[MergeAnchor]

    @model_validator(mode="after")
    def valid_range(self) -> TableSlice:
        if self.row_end <= self.row_start:
            raise ValueError("row_end must be greater than row_start")
        for indices in (self.header_rows, self.header_columns):
            if indices != sorted(set(indices)):
                raise ValueError("header indices must be sorted and unique")
        if any(index >= self.column_count for index in self.header_columns):
            raise ValueError("header column outside the slice")
        if any(self.row_start <= index < self.row_end for index in self.header_rows):
            raise ValueError("context headers cannot also be data rows")
        if self.header_status != "identified" and (self.header_rows or self.header_columns):
            raise ValueError("unconfirmed headers cannot supply labels")
        if self.row_role == "header" and (self.header_status != "identified" or self.header_rows):
            raise ValueError("standalone header ranges must be identified and have no context headers")
        if not self.header_rows and self.header_source_locator.spans:
            raise ValueError("header spans require selected header rows")
        for anchor in self.merged_cells:
            if (anchor.row_span == anchor.col_span == 1
                    or anchor.row_index >= self.row_end or anchor.row_index + anchor.row_span <= self.row_start
                    or anchor.column_index + anchor.col_span > self.column_count):
                raise ValueError("merge anchor must intersect the table slice")
        return self


SourceSlice = Annotated[TextSlice | TableSlice, Field(discriminator="kind")]


class ChunkMetadata(StrictModel):
    config: ChunkingConfig
    token_count_method: Literal["ceil_utf8_bytes_div_3_v1"] = ESTIMATOR
    source_slices: list[SourceSlice] = Field(min_length=1)
    fallback_reason: Literal["no_heading"] | None = None


def compute_chunk_id(payload: dict) -> str:
    identity = {key: value for key, value in payload.items()
                if key not in {"chunk_id", "parent_chunk_id", "child_chunk_ids"}}
    return "chk_" + sha256(canonical_json(identity).encode("utf-8")).hexdigest()


class Chunk(StrictModel):
    chunk_id: str = Field(pattern=r"^chk_[0-9a-f]{64}$")
    document_id: str = Field(min_length=1)
    document_version_id: str = Field(min_length=1)
    chunk_type: Literal["text", "code", "table"]
    text: str = Field(min_length=1)
    retrieval_text: str = Field(min_length=1)
    display_text: str = Field(min_length=1)
    source_block_ids: list[Annotated[str, Field(pattern=_BLOCK_ID)]] = Field(min_length=1)
    section_path: list[SectionEntry]
    page_start: int | None = Field(ge=1)
    page_end: int | None = Field(ge=1)
    source_locator: SourceLocator
    parent_chunk_id: None = None
    child_chunk_ids: list[str] = Field(default_factory=list, max_length=0)
    token_count: int = Field(gt=0)
    chunker_name: ChunkerName
    chunker_version: Literal["1.0.0"] = CHUNKER_VERSION
    metadata: ChunkMetadata

    @model_validator(mode="after")
    def validate_contract(self) -> Chunk:
        if not self.document_id.strip() or not self.document_version_id.strip():
            raise ValueError("document identity must not be blank")
        slices = self.metadata.source_slices
        if self.source_block_ids != list(dict.fromkeys(part.block_id for part in slices)):
            raise ValueError("source_block_ids must match the source slices in order")
        if self.chunk_type == "table":
            if len(slices) != 1 or not isinstance(slices[0], TableSlice):
                raise ValueError("a table chunk must come from one contiguous table range")
        elif any(not isinstance(part, TextSlice) for part in slices):
            raise ValueError("prose and code chunks require text slices")
        if self.metadata.fallback_reason and self.chunker_name != "heading-aware":
            raise ValueError("only heading-aware chunks have a heading fallback")
        pages = [span.page_number for span in self.source_locator.spans if isinstance(span, PDFSpan)]
        if (self.page_start, self.page_end) != (min(pages, default=None), max(pages, default=None)):
            raise ValueError("page range must match known PDF source spans")
        if self.token_count != estimate_tokens(self.retrieval_text):
            raise ValueError("token_count must match the configured estimate")
        if self.token_count > self.metadata.config.max_tokens:
            raise ValueError("retrieval_text exceeds the chunk budget")
        if self.chunk_id != compute_chunk_id(self.model_dump(mode="json", exclude={"chunk_id"})):
            raise ValueError("chunk_id does not match the chunk content")
        return self

