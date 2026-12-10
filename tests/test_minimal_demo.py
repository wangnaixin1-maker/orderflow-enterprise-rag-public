"""Service-independent checks for the real offline document pipeline."""

import json
from pathlib import Path
import subprocess
import sys

from examples.minimal_demo import SYNTHETIC_MARKDOWN, inspect_document


def test_synthetic_markdown_parsing_chunking_and_parent_links(tmp_path):
    source = tmp_path / "policy.md"
    source.write_text(SYNTHETIC_MARKDOWN, encoding="utf-8")

    result = inspect_document(source)

    assert result["input"]["content"] == SYNTHETIC_MARKDOWN
    assert result["canonical"]["document_id"] == "synthetic-policy"
    assert result["canonical"]["block_types"].count("heading") == 3
    assert set(result["chunks"]) == {"recursive", "heading-aware", "table-aware"}
    for chunks in result["chunks"].values():
        assert chunks
        assert "30 days" in " ".join(chunk["text"] for chunk in chunks)
    child_ids = {chunk["id"] for chunk in result["chunks"]["heading-aware"]}
    assert result["parent_child"]["parent_count"] > 0
    assert {link["chunk_id"] for link in result["parent_child"]["links"]} == child_ids


def test_demo_runs_from_checkout_without_database_or_model():
    root = Path(__file__).resolve().parents[1]
    process = subprocess.run(
        [sys.executable, "examples/minimal_demo.py"], cwd=root,
        capture_output=True, text=True, encoding="utf-8", check=True, timeout=30,
    )
    result = json.loads(process.stdout)
    assert result["canonical"]["document_id"] == "synthetic-policy"
    assert result["parent_child"]["links"]
