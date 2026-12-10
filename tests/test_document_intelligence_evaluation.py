import pytest

from app.canonical_schemas import CanonicalDocument, PDFSpan, SourceLocator
from app.chunking import chunk_document
from scripts.evaluate_document_intelligence import (
    FIXTURES, FROZEN_PARSERS, _evaluate_samples, _lengths, _matched_f02, _physical_noise, _rate, _read,
    render_report,
)


@pytest.fixture(scope="module")
def evaluated():
    return _evaluate_samples(FROZEN_PARSERS)


@pytest.mark.parametrize("mode, documents, chunks", [
    ("legacy", 5, 25), ("recursive", 8, 33), ("heading-aware", 8, 41), ("table-aware", 8, 20)
])
def test_comparison_covers_all_sources_with_actual_legacy_chunker(evaluated, mode, documents, chunks):
    assert len(evaluated["files"]) == 8
    assert evaluated["totals"][mode]["documents"] == documents
    assert evaluated["totals"][mode]["chunks"] == chunks
    assert evaluated["retrieval"]["status"] == "NOT_EVALUATED"


def test_rejection_is_not_a_zero_and_approved_degradation_stays_visible(evaluated):
    entry = evaluated["files"]["F04_merged_table.docx"]
    assert entry["parsers"]["legacy"]["status"] == "REJECTED"
    assert entry["pipelines"]["legacy"]["status"] == "NOT_RUN"
    assert entry["pipelines"]["legacy"]["metrics"] is None
    assert entry["parsers"]["canonical"]["quality"]["table_checks"]["checks"]["identified_header"] == "FAIL"
    assert entry["pipelines"]["heading-aware"]["status"] == "DEGRADED"
    assert entry["pipelines"]["heading-aware"]["metrics"]["table_header"]["status"] == "NOT_APPLICABLE"
    assert entry["pipelines"]["recursive"]["metrics"]["parent_child"]["status"] == "NOT_EVALUATED"


def test_all_heading_aware_children_keep_bidirectional_links(evaluated):
    metrics = [entry["pipelines"]["heading-aware"]["metrics"]["parent_child"]
               for entry in evaluated["files"].values()]
    assert sum(value["numerator"] for value in metrics) == sum(value["denominator"] for value in metrics) == 41


def test_rates_percentiles_and_noise_keep_denominators():
    assert _rate(0, 9)["rate"] == 0
    assert _rate(0, 0)["rate"] is None
    assert _lengths([100, 50, 90, 80]) == {"mean": 80.0, "p50": 80, "p95": 100}
    assert _lengths([]) is None
    noise = _physical_noise(["Page 2 of 2\n\n actual text", "body"], ["Page 2 of 2"])
    assert (noise["numerator"], noise["denominator"]) == (1, 3)


@pytest.mark.parametrize("defect", ("wrong_page", "wrong_header_page", "wrong_row"))
def test_f02_requires_row_values_and_both_source_pages(defect):
    document = CanonicalDocument.from_json((FROZEN_PARSERS / "F02_continued_table.canonical.json").read_bytes())
    expected = _read(FIXTURES / "expected/F02.json")
    chunks = chunk_document(document, "table-aware")
    assert _matched_f02(document, chunks, expected)["numerator"] == 1
    target = next(chunk for chunk in chunks if "MAT-206" in chunk.text)
    part, = target.metadata.source_slices
    wrong_page = SourceLocator(precision="partial", spans=[PDFSpan(kind="pdf", page_number=1)])
    replacement = {
        "wrong_page": {"source_locator": wrong_page},
        "wrong_header_page": {"metadata": target.metadata.model_copy(update={
            "source_slices": [part.model_copy(update={"header_source_locator": wrong_page})]})},
        "wrong_row": {"text": target.text.replace('"MAT-206","14"', '"MAT-206","9"')},
    }[defect]
    audit = _matched_f02(document, [target.model_copy(update=replacement)], expected)
    assert audit["numerator"] == 0 and audit["denominator"] == 1


def test_report_does_not_equate_support_or_quality_with_retrieval(evaluated):
    rendered = render_report(evaluated)
    assert "未测 Recall@K" in rendered
    assert "共同可解析的 5 份" in rendered
    assert "标题 13/13" in rendered
    assert "F04_merged_table.docx | legacy | NOT_RUN" in rendered
