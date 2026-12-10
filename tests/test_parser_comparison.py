"""Acceptance regressions against native source, separate from Adapter parsing tests."""
from pathlib import Path
import json
import subprocess
import sys

from pypdf import PdfReader, PdfWriter
from pypdf.generic import TextStringObject
import pytest

from app.canonical_schemas import CanonicalDocument, compute_block_id
from app.parser_adapter import ExistingParserAdapter
from scripts.compare_document_parsers import _MEASURE_PARSER, _evaluate, _pdf_quality, _table_quality


FIXTURES = Path(__file__).parent / "fixtures/document_intelligence"


@pytest.fixture(scope="module")
def f01_case():
    return _load_case("F01")


@pytest.fixture(scope="module")
def f02_case():
    return _load_case("F02")


def _load_case(fixture):
    source, = (FIXTURES / "source").glob(f"{fixture}_*")
    expected = json.loads((FIXTURES / "expected" / f"{fixture}.json").read_bytes())
    doc = ExistingParserAdapter().parse(source, document_id=source.stem, document_version_id="1")
    return source, expected, doc


def _grade(source, expected, payload, *, status="SUCCESS"):
    return _evaluate(source, "canonical", {"status": status, "output": payload}, expected)


def _rehash_order(payload, original):
    for order, block in enumerate(payload["blocks"]):
        block["order"] = order
        block["block_id"] = compute_block_id(
            original.document_ref, original.parser_info, order=order,
            block_type=block["type"], text=block["text"], data=block["data"],
        )
    return CanonicalDocument.model_validate(payload)


def test_missing_f01_body_location_keeps_required_box_in_denominator(f01_case):
    source, expected, original = f01_case
    payload = original.model_dump(mode="json")
    body = next(b for b in payload["blocks"] if b["text"].startswith("Reserve inventory"))
    body["source_locator"] = {"precision": "unavailable", "spans": []}
    doc = CanonicalDocument.model_validate(payload)
    quality = _pdf_quality(source, doc, expected)
    assert quality["pdf_pages_declared"] == "PASS"
    assert quality["pdf_pages"] == "FAIL"
    assert quality["pdf_boxes"] == "FAIL"
    assert quality["pdf_boxes_matched"] == [17, 18]
    assert quality["pdf_missing_boxes"] == ["f01-p-reserve"]


@pytest.mark.parametrize("missing", ["quantity_box", "quantity_locator", "table_locator"])
def test_missing_f02_cell_or_table_location_fails_without_shrinking_denominator(f02_case, missing):
    source, expected, original = f02_case
    payload = original.model_dump(mode="json")
    table = next(b for b in payload["blocks"] if b["type"] == "table")
    quantity = next(c for c in table["data"]["cells"] if c["row_index"] == 7 and c["column_index"] == 3)
    assert quantity["raw_value"] == "14"
    if missing == "quantity_box":
        quantity["source_locator"] = {"precision": "partial", "spans": [{"kind": "pdf", "page_number": 2}]}
    elif missing == "quantity_locator":
        quantity["source_locator"] = None
    else:
        table["source_locator"] = {"precision": "unavailable", "spans": []}
    CanonicalDocument.model_validate(payload)
    quality = _grade(source, expected, payload)
    assert quality["pdf_pages_declared"] == "PASS"
    assert quality["pdf_boxes"] == "FAIL"
    assert quality["pdf_boxes_matched"] == ([38, 40] if missing == "table_locator" else [39, 40])
    assert quality["pdf_pages"] == ("PASS" if missing == "quantity_box" else "FAIL")


def test_reordered_f01_valid_blocks_fail_adapter_order_even_with_the_same_physical_order(f01_case):
    source, expected, original = f01_case
    payload = original.model_dump(mode="json")
    blocks = payload["blocks"]
    left = next(i for i, b in enumerate(blocks) if b["text"].startswith("Reserve inventory"))
    assert blocks[left + 1]["text"].startswith("The reservation is")
    blocks[left], blocks[left + 1] = blocks[left + 1], blocks[left]
    checked = _rehash_order(payload, original)
    assert checked.blocks[left].type == checked.blocks[left + 1].type == "paragraph"
    quality = _grade(source, expected, payload)
    assert quality["physical_reading_order"] == "PASS"
    assert quality["pdf_boxes"] == "PASS"
    assert quality["adapter_block_order"] == "FAIL"


def test_f02_table_block_placement_is_independent_of_row_order(f02_case):
    source, expected, original = f02_case
    payload = original.model_dump(mode="json")
    before = _grade(source, expected, payload)
    assert before["adapter_block_order"] == before["physical_reading_order"] == "PASS"
    assert before["single_page_table"] == before["continued_table"] == "PASS"
    blocks = payload["blocks"]
    index = next(i for i, b in enumerate(blocks) if b["type"] == "table")
    assert blocks[index + 1]["text"] == "Page 1 of 2"
    blocks[index], blocks[index + 1] = blocks[index + 1], blocks[index]
    _rehash_order(payload, original)
    after = _grade(source, expected, payload)
    assert after["adapter_block_order"] == "FAIL"
    assert after["physical_reading_order"] == after["continued_table"] == "PASS"


@pytest.mark.parametrize("case, count", [("f01_case", 18), ("f02_case", 40)])
def test_unmodified_pdf_samples_align_every_required_box(request, case, count):
    source, expected, original = request.getfixturevalue(case)
    quality = _grade(source, expected, original.model_dump(mode="json"))
    assert quality["pdf_pages"] == quality["pdf_boxes"] == "PASS"
    assert quality["pdf_boxes_matched"] == [count, count]


def test_f02_without_continuation_label_passes_only_single_page_tables(tmp_path, f02_case):
    source, expected, original = f02_case
    assert _table_quality(original, expected, "F02")["continued_table"] == "PASS"
    writer = PdfWriter(clone_from=PdfReader(source))
    contents = writer.pages[1].get_contents()
    changes = 0
    for operands, operator in contents.operations:
        if operator == b"Tj" and str(operands[0]).endswith(" (continued)"):
            operands[0] = TextStringObject(str(operands[0]).removesuffix(" (continued)"))
            changes += 1
    assert changes == 1
    writer.pages[1].replace_contents(contents)
    control = tmp_path / source.name
    writer.write(control)
    parsed = ExistingParserAdapter().parse(control, document_id="continuation-control", document_version_id="1")
    assert len([block for block in parsed.blocks if block.type == "table"]) == 2
    assert _table_quality(parsed, expected, "F02") == {
        "single_page_table": "PASS", "per_page_table": {"1": True, "2": True}, "continued_table": "FAIL",
    }


def test_f04_approved_degradation_requires_the_accurate_header_warning():
    source, expected, original = _load_case("F04")
    payload = original.model_dump(mode="json")
    grade = _grade(source, expected, payload, status="DEGRADED")
    assert grade["identified_header"] == "FAIL"
    assert grade["grid_rows_and_merges"] == grade["adapter_block_order"] == grade["approved_degradation"] == "PASS"
    payload["document_metadata"]["warnings"].clear()
    assert _grade(source, expected, payload, status="DEGRADED")["approved_degradation"] == "FAIL"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows parser memory measurement")
def test_kernel_peak_in_live_child_counts_touched_pages(tmp_path):
    (tmp_path / "memory_control.py").write_text(
        "data=bytearray(32*1024*1024)\ndata[::4096]=b'x'*8192\n", encoding="utf-8",
    )
    metric = tmp_path / "peak.json"
    with subprocess.Popen([sys.executable, "-B", "-c", _MEASURE_PARSER, "memory_control", str(metric)],
                          cwd=tmp_path) as process:
        assert process.wait(timeout=10) == 0
    peak = json.loads(metric.read_bytes())
    assert process.pid in (peak["pid"], peak["parent_pid"])
    assert peak["module"] == "memory_control"
    assert peak["peak_working_set_bytes"] >= 32 * 1024 * 1024

