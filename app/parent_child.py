"""Offline M2-05 relationships over unchanged M2-04 Chunks."""

from __future__ import annotations

import json
from collections import defaultdict
from hashlib import sha256
from typing import Annotated, Literal, Sequence

from pydantic import Field, model_validator

from app.canonical_schemas import Block, CanonicalDocument, StrictModel, TableBlock
from app.chunk_schemas import CHUNKER_VERSION, Chunk, ChunkerName, ChunkingConfig, TextSlice, estimate_tokens

VERSION = "1.0.0"
BlockID = Annotated[str, Field(pattern=r"^blk_[0-9a-f]{64}$")]
ChunkID = Annotated[str, Field(pattern=r"^chk_[0-9a-f]{64}$")]
ParentID = Annotated[str, Field(pattern=r"^par_[0-9a-f]{64}$")]
Scope = Literal["section", "section_intro", "table", "document"]
Group = tuple[str, str | None]


def _digest(payload: dict) -> str:
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return sha256(encoded.encode("utf-8")).hexdigest()


class BatchIdentity(StrictModel):
    document_id: str = Field(min_length=1)
    document_version_id: str = Field(min_length=1)
    canonical_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    chunker_name: ChunkerName
    chunker_version: Literal["1.0.0"] = CHUNKER_VERSION
    chunking_config: ChunkingConfig
    section_level: int = Field(ge=1)


class ChildLink(StrictModel):
    chunk_id: ChunkID
    parent_id: ParentID


class ParentChunk(StrictModel):
    parent_id: ParentID
    scope: Scope
    anchor_block_id: BlockID | None
    blocks: list[Block] = Field(min_length=1)
    child_chunk_ids: list[ChunkID] = Field(min_length=1)
    estimated_context_tokens: int = Field(ge=0)

    @property
    def context_text(self) -> str:
        return "\n\n".join(block.text for block in self.blocks if block.text)


def _parent_id(identity: BatchIdentity, parent_payload: dict) -> str:
    return "par_" + _digest({"version": VERSION, "identity": identity.model_dump(mode="json"),
                             "parent": parent_payload})


def _group(block: Block, section_level: int) -> Group:
    if block.section_path:
        anchor = next((entry for entry in reversed(block.section_path) if entry.level <= section_level),
                      block.section_path[0])
        return "section", anchor.heading_block_id
    if isinstance(block, TableBlock):
        return "table", block.block_id
    return "document", None


def _check_child(chunk: Chunk, blocks: dict[str, Block], identity: BatchIdentity) -> Group:
    if (chunk.document_id != identity.document_id or chunk.document_version_id != identity.document_version_id
            or chunk.chunker_name != identity.chunker_name or chunk.chunker_version != identity.chunker_version
            or chunk.metadata.config != identity.chunking_config):
        raise ValueError(f"{chunk.chunk_id}: Child belongs to another document/version or chunking configuration")
    groups = set()
    portions = []
    for part in chunk.metadata.source_slices:
        block = blocks.get(part.block_id)
        if block is None:
            raise ValueError(f"{chunk.chunk_id}: unknown source Block {part.block_id}")
        groups.add(_group(block, identity.section_level))
        if isinstance(part, TextSlice):
            if (block.type in {"table", "page_header", "page_footer"}
                    or (chunk.chunk_type == "code") != (block.type == "code")
                    or part.end_char > len(block.text)):
                raise ValueError(f"{chunk.chunk_id}: text slice does not fit source Block {part.block_id}")
            portions.append(block.text[part.start_char:part.end_char])
        elif (not isinstance(block, TableBlock) or part.row_end > block.data.row_count
              or part.column_count != block.data.column_count or part.header_status != block.data.header_status
              or part.coverage_status != block.data.coverage_status
              or part.header_columns != block.data.header_column_indices
              or not set(part.header_rows) <= set(block.data.header_row_indices)):
            raise ValueError(f"{chunk.chunk_id}: table slice does not fit source Block {part.block_id}")
        else:
            headers_in_range = sum(part.row_start <= row < part.row_end for row in block.data.header_row_indices)
            expected = part.row_end - part.row_start if part.row_role == "header" else 0
            if headers_in_range != expected:
                raise ValueError(f"{chunk.chunk_id}: table row role does not match source Block {part.block_id}")
    if portions and "\n\n".join(portions) != chunk.text:
        raise ValueError(f"{chunk.chunk_id}: Child text does not match source slices")
    if len(groups) != 1:
        raise ValueError(f"{chunk.chunk_id}: Child crosses Parent boundaries")
    return groups.pop()


def _child_order(chunk: Chunk, blocks: dict[str, Block]) -> tuple[int, int, str]:
    part = chunk.metadata.source_slices[0]
    offset = part.start_char if isinstance(part, TextSlice) else part.row_start
    return blocks[part.block_id].order, offset, chunk.chunk_id


def _check_sheets(blocks: list[Block]) -> None:
    sheets = set()
    for block in blocks:
        locators = [block.source_locator]
        if isinstance(block, TableBlock):
            locators.extend(cell.source_locator for cell in block.data.cells if cell.source_locator is not None)
        sheets.update((span.sheet_index, span.sheet_name)
                      for locator in locators for span in locator.spans if span.kind == "xlsx")
    if len(sheets) > 1:
        raise ValueError("Parent context cannot span XLSX Sheets")


class ParentChildBatch(StrictModel):
    schema_version: Literal["1.0.0"] = VERSION
    identity: BatchIdentity
    parents: list[ParentChunk] = Field(min_length=1)
    children: list[Chunk] = Field(min_length=1)
    links: list[ChildLink] = Field(min_length=1)

    @model_validator(mode="after")
    def validate_relationships(self) -> ParentChildBatch:
        parents = {parent.parent_id: parent for parent in self.parents}
        children = {child.chunk_id: child for child in self.children}
        links = {link.chunk_id: link.parent_id for link in self.links}
        if len(parents) != len(self.parents) or len(children) != len(self.children):
            raise ValueError("duplicate Parent or Child IDs")
        if len(links) != len(self.links) or list(links) != list(children):
            raise ValueError("each Child must have exactly one link in Child order")
        if not set(links.values()) <= parents.keys():
            raise ValueError("link references a missing Parent")
        reverse = defaultdict(list)
        for child_id, parent_id in links.items():
            reverse[parent_id].append(child_id)

        groups = set()
        used_blocks = {}
        used_orders = set()
        parent_orders = []
        for parent in self.parents:
            parent_id = parent.parent_id
            if parent_id != _parent_id(self.identity, parent.model_dump(mode="json", exclude={"parent_id"})):
                raise ValueError(f"{parent_id}: Parent ID does not match context and relationships")
            if parent.child_chunk_ids != reverse[parent_id]:
                raise ValueError(f"{parent_id}: Parent and Child links disagree")
            group = ("section" if parent.scope == "section_intro" else parent.scope, parent.anchor_block_id)
            if group in groups:
                raise ValueError(f"{parent_id}: duplicate Parent scope")
            groups.add(group)
            blocks = {block.block_id: block for block in parent.blocks}
            orders = [block.order for block in parent.blocks]
            if (len(blocks) != len(parent.blocks) or used_blocks.keys() & blocks.keys()
                    or orders != sorted(set(orders)) or used_orders.intersection(orders)):
                raise ValueError(f"{parent_id}: context Blocks must be unique and in source order")
            if parent.anchor_block_id is not None and parent.anchor_block_id not in blocks:
                raise ValueError(f"{parent_id}: missing Parent anchor Block")
            if (parent.scope == "document") != (parent.anchor_block_id is None):
                raise ValueError(f"{parent_id}: only a document-scope Parent has no anchor Block")
            if group[0] == "section" and blocks[parent.anchor_block_id].type != "heading":
                raise ValueError(f"{parent_id}: a section anchor must be a heading")
            if any(_group(block, self.identity.section_level) != group
                   or block.type in {"page_header", "page_footer"} for block in parent.blocks):
                raise ValueError(f"{parent_id}: context contains a Block from another scope")
            if parent.estimated_context_tokens != estimate_tokens(parent.context_text):
                raise ValueError(f"{parent_id}: context estimate mismatch")
            _check_sheets(parent.blocks)
            for child_id in parent.child_chunk_ids:
                if _check_child(children[child_id], blocks, self.identity) != group:
                    raise ValueError(f"{child_id}: Child linked to the wrong Parent")
            used_blocks.update(blocks)
            used_orders.update(orders)
            parent_orders.append(orders[0])
        if parent_orders != sorted(parent_orders) or self.children != sorted(
                self.children, key=lambda child: _child_order(child, used_blocks)):
            raise ValueError("Parents and Children must be in source order")
        return self

    def get_parent(self, parent_id: str) -> ParentChunk:
        for parent in self.parents:
            if parent.parent_id == parent_id:
                return parent
        raise KeyError(parent_id)

    def parent_for(self, chunk_id: str) -> ParentChunk:
        for link in self.links:
            if link.chunk_id == chunk_id:
                return self.get_parent(link.parent_id)
        raise KeyError(chunk_id)

    def children_of(self, parent_id: str) -> list[Chunk]:
        parent = self.get_parent(parent_id)
        children = {child.chunk_id: child for child in self.children}
        return [children[child_id] for child_id in parent.child_chunk_ids]

    def validate_against(self, document: CanonicalDocument) -> None:
        if self != build_parent_child(document, self.children, section_level=self.identity.section_level):
            raise ValueError("batch does not match the Canonical document or its complete context")


def build_parent_child(document: CanonicalDocument, children: Sequence[Chunk], *,
                       section_level: int) -> ParentChildBatch:
    if not children:
        raise ValueError("Parent-child build requires at least one Child")
    source = document.model_dump(mode="json")
    document = CanonicalDocument.model_validate(source)
    identity = BatchIdentity(
        document_id=document.document_ref.document_id,
        document_version_id=document.document_ref.document_version_id,
        canonical_sha256=_digest(source),
        chunker_name=children[0].chunker_name,
        chunking_config=children[0].metadata.config,
        section_level=section_level,
    )
    blocks = {block.block_id: block for block in document.blocks}
    context = defaultdict(list)
    intros = set()
    for block in document.blocks:
        if block.type in {"page_header", "page_footer"}:
            continue
        group = _group(block, section_level)
        context[group].append(block)
        if block.type == "heading" and group == ("section", block.block_id):
            intros.update(entry.heading_block_id for entry in block.section_path[:-1])

    members = defaultdict(list)
    for child in children:
        members[_check_child(child, blocks, identity)].append(child.chunk_id)
    ordered = sorted(children, key=lambda child: _child_order(child, blocks))
    positions = {child.chunk_id: index for index, child in enumerate(ordered)}
    parents = []
    link_targets = {}
    for (kind, anchor), parts in context.items():
        child_ids = members.get((kind, anchor))
        if not child_ids:
            continue
        child_ids.sort(key=positions.__getitem__)
        payload = {
            "scope": "section_intro" if kind == "section" and anchor in intros else kind,
            "anchor_block_id": anchor,
            "blocks": [block.model_dump(mode="json") for block in parts],
            "child_chunk_ids": child_ids,
            "estimated_context_tokens": estimate_tokens("\n\n".join(block.text for block in parts if block.text)),
        }
        parent_id = _parent_id(identity, payload)
        parents.append({"parent_id": parent_id, **payload})
        link_targets.update(dict.fromkeys(child_ids, parent_id))
    return ParentChildBatch.model_validate({
        "identity": identity.model_dump(mode="json"),
        "parents": parents,
        "children": [child.model_dump(mode="json") for child in ordered],
        "links": [{"chunk_id": child.chunk_id, "parent_id": link_targets[child.chunk_id]} for child in ordered],
    })
