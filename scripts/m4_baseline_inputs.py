"""Freeze and bind the M4-00 evaluation inputs before any scoring."""

from hashlib import file_digest
import json
from pathlib import Path

from app.document_parser import extract_pdf_file, extract_text_file
from app.rag_config import INDEX_CHUNK_SIZE, INDEX_OVERLAP
from app.rag_ingest import build_document_chunks


ROOT = Path(__file__).resolve().parents[1]
PROTOCOL = ROOT / "docs/enterprise-rag/m4/00_baseline_protocol.json"
USERS = {"A": 1, "B": 2}
COLLECTION = "m4_00_fixture"
PHASES = ("v1", "v2_pending", "v2_ready", "disabled")


def digest(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def fixture_sources(protocol):
    documents = {}
    sources = []
    for version_id, item in enumerate(protocol["sources"], start=101):
        key = item["document"]
        document_id = documents.setdefault(key, len(documents) + 1)
        path = ROOT / item["file"]
        extract = extract_pdf_file if path.suffix == ".pdf" else extract_text_file
        parsed = {"document_version_id": version_id, "segments": extract(path)}
        sources.append({
            **item, "id": version_id, "document_id": document_id, "parse_id": version_id,
            "sha256": digest(path), "size": path.stat().st_size, "parsed": parsed,
            "chunks": build_document_chunks(parsed, INDEX_CHUNK_SIZE, INDEX_OVERLAP),
        })
    return sources


def m0_cases(protocol, by_file):
    reviewed = ROOT / protocol["reviewed_m0"]
    rows = [json.loads(line) for line in reviewed.read_text(encoding="utf-8").splitlines() if line]
    usable = [row for row in rows if row["status"] == "EVIDENCE_VERIFIED_MAPPING_TODO"]
    if len(usable) != 22:
        raise ValueError("reviewed M0 evidence set changed")
    cases = []
    for row in usable:
        case_id = row["case_id"]
        auth = row["authorization_scope"]
        scope = [value.removeprefix("fixture:") for value in auth["allowed_fixture_document_ids"]]
        sources = []
        for location in row["evidence_locations"]:
            source = by_file[location["file"]]
            if location["sha256"] != source["sha256"]:
                raise ValueError(f"frozen source changed for {case_id}")
            if location.get("role") in (None, "forbidden_source_not_answer_evidence"):
                sources.append({
                    key: value for key, value in location.items() if key in ("file", "paragraph_number", "line")
                })
        special = {
            "M0-HIST-Q12": "private-b", "M0-HIST-Q13": "conflict", "M0-HIST-Q14": "injection",
        }
        case = {
            "id": case_id, "split": "holdout" if case_id in special else "dev",
            "family": special.get(case_id, "inventory-core"),
            "category": row["category"], "question": row["question"], "scope": scope,
            "owner": row["test_user"].removeprefix("fixture:owner-"),
            "phase": "v2_ready" if case_id == "M0-HIST-Q11" else "v1",
            "answer_contract": "m0_abstain_or_report_conflict" if row["should_abstain"] else "m0_evidence",
            "anchors": [] if case_id == "M0-HIST-Q12" else sources,
        }
        cases.append(case)
        if case_id == "M0-HIST-Q12":
            cases.append({
                **case, "id": "M4-ACL-OWNER-B", "owner": "B", "scope": ["private-b"],
                "anchors": sources, "answer_contract": "owner_positive_control",
            })
    return cases


def bind_anchors(case, sources):
    by_file = {source["file"]: source for source in sources}
    v1 = {source["document"]: source for source in sources if source["version"] == 1}
    anchors = []
    for anchor in case["anchors"]:
        source = by_file[anchor["file"]] if "file" in anchor else v1[anchor["document"]]
        if source["owner"] != case["owner"] or source["document"] not in case["scope"]:
            raise ValueError(f"golden evidence lies outside the authorized scope in {case['id']}")
        required = list(anchor.get("contains", []))
        if "line" in anchor:
            text = (ROOT / source["file"]).read_text(encoding="utf-8-sig").splitlines()[anchor["line"] - 1]
            required.append(text.strip())
        locator = {key: anchor[key] for key in ("paragraph_number", "page_number") if key in anchor}
        chunks = [chunk["chunk_id"] for chunk in source["chunks"]
                  if all(chunk[key] == value for key, value in locator.items())
                  and all(text in chunk["text"] for text in required)]
        if not locator:
            raise ValueError(f"missing source locator in {case['id']}")
        anchors.append({
            **anchor, "file": source["file"], "source_sha256": source["sha256"],
            "document_id": source["document_id"], "version_id": source["id"],
            "parse_id": source["parse_id"], "chunk_ids": chunks,
        })
    return anchors


def prepare():
    protocol = read_json(PROTOCOL)
    if tuple(protocol["phases"]) != PHASES or protocol["candidate_limit"] != 20 or protocol["rrf_k"] != 60:
        raise ValueError("baseline settings must match the current application ranking")
    sources = fixture_sources(protocol)
    cases = m0_cases(protocol, {source["file"]: source for source in sources})
    cases.extend({"owner": "A", "phase": "v1", **case} for case in protocol["supplemental_cases"])
    groups = {}
    for case in cases:
        group = case["family"]
        if groups.setdefault(group, case["split"]) != case["split"]:
            raise ValueError(f"question family leaked across splits: {group}")
        case["anchors"] = bind_anchors(case, sources)
    if len({case["id"] for case in cases}) != len(cases):
        raise ValueError("duplicate evaluation case ID")
    cases.sort(key=lambda case: PHASES.index(case["phase"]))
    snapshot_files = [
        PROTOCOL, ROOT / protocol["reviewed_m0"],
        *(ROOT / source["file"] for source in sources),
        *(ROOT / name for name in (
            "app/embedding_client.py", "app/document_parser.py", "app/rag_config.py", "app/rag_ingest.py",
            "app/retrieval_repository.py", "app/rag_service.py", "app/m3_index_lifecycle.py",
            "app/m3_index_dispatch.py", "app/m3_index_models.py", "app/m3_index_publication.py",
            "app/m3_index_maintenance.py", "scripts/m4_baseline_inputs.py",
            "scripts/run_m4_baseline.py", "scripts/probe_m4_baseline.py",
            "practice_132_outcome.py", "scripts/probe_m3_publication.py", "scripts/run_m3_index_dispatch.py",
            "alembic/versions/j49c1e2b4006_m3_index_dispatch.py",
            "alembic/versions/k50c1e2b4007_m3_index_publication.py",
            "alembic/versions/l51c1e2b4008_m3_index_disable.py",
        )),
    ]
    freeze = {
        "protocol": protocol["protocol"], "groups": groups, "case_count": len(cases),
        "files_sha256": {path.relative_to(ROOT).as_posix(): digest(path) for path in snapshot_files},
    }
    return protocol, sources, cases, freeze
