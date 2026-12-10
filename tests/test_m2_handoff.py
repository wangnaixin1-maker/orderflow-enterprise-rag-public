import base64
from contextlib import closing
from copy import deepcopy
from dataclasses import replace
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
from threading import Thread

from docx import Document
from openpyxl import Workbook
from pypdf import PdfReader, PdfWriter
import pytest
from qdrant_client import QdrantClient
from test_document_index_task import lab

from app.canonical_schemas import CanonicalDocument
from app.m2_index_compat import IndexBinding, prepare_index_chunks
from app.parent_child import ParentChildBatch
from app.retrieval_repository import build_index_point_id, save_chunk_vectors, verify_chunk_vectors
from scripts.serve_m2_live import Handler, UPLOAD_TYPE, analyze

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests/fixtures/document_intelligence/source"
CANONICAL = ROOT / "exports/m2_03_parser_reacceptance"
RELATIONS = ROOT / "exports/m2_05_parent_child"


def _new_source(tmp_path, kind):
    path = tmp_path / f"现场演示.{kind}"
    if kind == "docx":
        document = Document()
        document.add_heading("New purchase review", level=1)
        table = document.add_table(rows=2, cols=2)
        table.cell(0, 0).text = "Material"
        table.cell(0, 1).text = "Quantity"
        table.cell(1, 0).text = "DEMO-NEW-421"
        table.cell(1, 1).text = "73"
        document.save(path)
    elif kind == "xlsx":
        workbook = Workbook()
        sheet = workbook.active
        sheet.title = "Live stock"
        sheet.append(["Material", "Quantity"])
        sheet.append(["DEMO-NEW-421", 73])
        workbook.save(path)
        workbook.close()
    else:
        original = PdfReader(FIXTURES / "F02_continued_table.pdf")
        writer = PdfWriter()
        writer.append_pages_from_reader(original)
        writer.add_metadata({"/Title": "Fresh reconstruction for local execution"})
        with path.open("wb") as output:
            writer.write(output)
        assert path.read_bytes() != (FIXTURES / "F02_continued_table.pdf").read_bytes()
    return path


@pytest.mark.parametrize("kind", ("pdf", "docx", "xlsx"))
def test_live_http_runs_all_three_strategies_on_new_files(tmp_path, kind):
    path = _new_source(tmp_path, kind)
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        client = HTTPConnection("127.0.0.1", server.server_port, timeout=45)
        try:
            client.request("POST", "/analyze", path.read_bytes(), {
                "Origin": f"http://127.0.0.1:{server.server_port}", "Content-Type": UPLOAD_TYPE,
                "X-File-Name": base64.b64encode(path.name.encode()).decode(),
            })
            response = client.getresponse()
            payload = json.loads(response.read())
            assert response.status == 200, payload
        finally:
            client.close()
            server.shutdown()
            thread.join()
    document = CanonicalDocument.model_validate(payload["document"])
    assert document.document_ref.filename == path.name
    assert all(payload["chunks"][name] and payload["strategies"][name]["status"] == "完成"
               for name in ("recursive", "heading-aware", "table-aware"))
    literal = "MAT-206" if kind == "pdf" else "DEMO-NEW-421"
    evidence = next(chunk for chunk in payload["chunks"]["heading-aware"] if literal in chunk["text"])
    assert any(link["chunk_id"] == evidence["chunk_id"] for link in payload["links"])
    assert evidence["source_locator"]["spans"][0]["kind"] == kind
    if kind == "pdf":
        assert evidence["page_start"] == evidence["page_end"] == 2
        assert len(payload["pdf_images"]) == 2
        assert base64.b64decode(payload["pdf_images"][1]).startswith(b"\x89PNG\r\n\x1a\n")
    elif kind == "xlsx":
        assert evidence["source_locator"]["spans"][0]["sheet_name"] == "Live stock"


def test_live_http_rejects_foreign_origin_before_parsing():
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.handle_request, daemon=True)
        thread.start()
        client = HTTPConnection("127.0.0.1", server.server_port, timeout=3)
        try:
            client.request("POST", "/analyze", b"data", {"Origin": "https://other.example"})
            response = client.getresponse()
            assert response.status == 403
            response.read()
        finally:
            client.close()
            thread.join()


@pytest.mark.parametrize("name", ("../outside.pdf", "folder\\outside.docx", "test.exe"))
def test_live_rejects_invalid_filenames(name):
    with pytest.raises(ValueError, match="文件名"):
        analyze(name, b"not a document")


@pytest.fixture
def index_case():
    sample = "F02_continued_table"
    document = CanonicalDocument.from_json((CANONICAL / f"{sample}.canonical.json").read_bytes())
    batch = ParentChildBatch.model_validate_json((RELATIONS / f"{sample}.parent-child.json").read_bytes())
    ref = document.document_ref
    binding = IndexBinding(41, 42, 43, 44, ref.document_id, ref.document_version_id, ref.content_hash)
    return document, batch, binding


def test_real_index_writer_and_verifier_consume_canonical_payload_in_memory(index_case):
    document, batch, binding = index_case
    payloads = prepare_index_chunks(document, batch, binding)
    texts = [entry["text"] for entry in payloads]
    assert texts == [child.retrieval_text for child in batch.children]
    with closing(QdrantClient(":memory:")) as client:
        vectors = [[1.0, 0.0] for _ in texts]
        saved = save_chunk_vectors(client, "isolated_fixture", binding.user_id, binding.index_run_id,
                                   payloads, vectors, "fake-embed", "fixture-digest", 2)
        verified = verify_chunk_vectors(client, "isolated_fixture", binding.user_id, binding.index_run_id, payloads, 2)
        assert saved == verified == len(batch.children) == 8
        child = next(chunk for chunk in batch.children if "MAT-206" in chunk.text)
        point_id = build_index_point_id(binding.index_run_id, child.chunk_id)
        record, = client.retrieve("isolated_fixture", ids=[point_id], with_payload=True)
        assert (record.payload["document_id"], record.payload["document_version_id"], record.payload["user_id"],
                record.payload["index_run_id"]) == (41, 42, 43, 44)
        assert "MAT-206" in record.payload["text"] and "Quantity: 14" in record.payload["text"]
        assert record.payload["page_number"] == 2
        assert record.payload["source_locator"] == child.source_locator.model_dump(mode="json")
        assert record.payload["source_slices"][0]["header_rows"] == [4]
        assert record.payload["parent_chunk_id"] == batch.parent_for(child.chunk_id).parent_id
        assert {"segment_index", "paragraph_number", "start_char", "end_char"}.isdisjoint(record.payload)
        wrong = deepcopy(payloads)
        wrong[0]["document_version_id"] = 999
        with pytest.raises(RuntimeError, match="document_version_id"):
            verify_chunk_vectors(client, "isolated_fixture", binding.user_id, binding.index_run_id, wrong, 2)


@pytest.mark.parametrize("field,value", [("document_version_id", True), ("index_run_id", 0),
                                         ("canonical_version_id", "other"), ("content_hash", "other")])
def test_index_rejects_untrusted_binding_mismatch(index_case, field, value):
    document, batch, binding = index_case
    with pytest.raises(ValueError):
        prepare_index_chunks(document, batch, replace(binding, **{field: value}))


def test_existing_index_task_consumes_bound_canonical_chunks(lab, index_case, monkeypatch):
    from sqlalchemy.orm import Session
    from app.document_models import Document, DocumentVersion, DocumentIndexRun

    document, batch, binding = index_case
    with Session(lab.engine) as session:
        version = session.get(DocumentVersion, 11)
        owner = session.get(Document, version.document_id)
        run = session.get(DocumentIndexRun, 31)
        version.sha256 = document.document_ref.content_hash.removeprefix("sha256:")
        binding = replace(binding, document_id=owner.id, user_id=owner.user_id,
                          document_version_id=version.id, index_run_id=run.id,
                          content_hash="sha256:" + version.sha256)
        session.commit()
    envelope = {"document_version_id": binding.document_version_id, "canonical": document.model_dump(mode="json"),
                "relations": batch.model_dump(mode="json")}
    lab.file.write_text(json.dumps(envelope), encoding="utf-8")
    expected = prepare_index_chunks(document, batch, binding)
    ids = {payload["chunk_id"] for payload in expected}
    readback = []

    def adapted_chunks(parsed, _size, _overlap):
        assert parsed["document_version_id"] == binding.document_version_id
        return prepare_index_chunks(CanonicalDocument.model_validate(parsed["canonical"]),
                                    ParentChildBatch.model_validate(parsed["relations"]), binding)

    def canonical_id(payload):
        assert payload["chunk_id"] in ids
        return payload["chunk_id"]

    def verify(client, collection_name, user_id, index_run_id, chunks, dimension):
        count = verify_chunk_vectors(client, collection_name, user_id, index_run_id, chunks, dimension)
        points = [build_index_point_id(index_run_id, chunk["chunk_id"]) for chunk in chunks]
        readback.extend(record.payload for record in client.retrieve(collection_name, ids=points, with_payload=True))
        return count

    for name, replacement in {
        "build_document_chunks": adapted_chunks,
        "build_chunk_id": canonical_id,
        "QdrantClient": lambda **_: QdrantClient(":memory:"),
        "save_chunk_vectors": save_chunk_vectors,
        "verify_chunk_vectors": verify,
    }.items():
        monkeypatch.setattr(lab.tasks, name, replacement)
    result = lab.tasks.process_document_index.run(binding.document_version_id, binding.index_run_id)
    assert result["status"] == "SUCCESS" and result["indexed_count"] == 8
    assert lab.state.embed[0][0] == [child.retrieval_text for child in batch.children]
    assert sorted(readback, key=lambda row: row["chunk_id"]) == sorted(expected, key=lambda row: row["chunk_id"])
