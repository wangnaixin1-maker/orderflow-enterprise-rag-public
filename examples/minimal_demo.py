"""Run the real parser, chunkers and parent-child builder on synthetic Markdown."""

from __future__ import annotations

import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

# This example can be run directly from a checkout without installing a package.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.chunk_schemas import ChunkingConfig
from app.chunking import chunk_document
from app.parent_child import build_parent_child
from app.parser_adapter import ExistingParserAdapter


SYNTHETIC_MARKDOWN = """# Order Handling Policy

## Returns
Orders may be returned within 30 days of delivery.

## Approvals
Refunds require approval from a manager.
"""


def inspect_document(source: Path) -> dict:
    """Parse Markdown and expose the actual chunks and parent-child links."""
    document = ExistingParserAdapter().parse(
        source, document_id="synthetic-policy", document_version_id="v1"
    )
    config = ChunkingConfig(max_tokens=80, overlap_tokens=8)
    chunked = {
        strategy: chunk_document(document, strategy, config)
        for strategy in ("recursive", "heading-aware", "table-aware")
    }
    batch = build_parent_child(document, chunked["heading-aware"], section_level=2)
    batch.validate_against(document)
    return {
        "input": {"format": "markdown", "content": source.read_text(encoding="utf-8")},
        "canonical": {
            "document_id": document.document_ref.document_id,
            "version_id": document.document_ref.document_version_id,
            "block_types": [block.type for block in document.blocks],
        },
        "chunks": {
            strategy: [{"id": chunk.chunk_id, "text": chunk.text} for chunk in chunks]
            for strategy, chunks in chunked.items()
        },
        "parent_child": {
            "parent_count": len(batch.parents),
            "links": [link.model_dump(mode="json") for link in batch.links],
        },
    }


def main() -> None:
    with TemporaryDirectory(prefix="orderflow-demo-") as directory:
        source = Path(directory) / "policy.md"
        source.write_text(SYNTHETIC_MARKDOWN, encoding="utf-8")
        print(json.dumps(inspect_document(source), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
