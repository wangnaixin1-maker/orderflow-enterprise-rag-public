"""Reproduce M4-04 on the frozen follow-up questions and local isolated services."""

import argparse
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory

from run_m4_baseline import DOCKER, REVISIONS, ROOT, digest, docker, embed, mount, ollama, read_json, write_json
from run_m4_parent_child import prepare_sources, verify_previous

from app.chunking import ChunkingConfig, chunk_document
from app.parent_child import build_parent_child
from app.parser_adapter import ExistingParserAdapter


LABEL = "orderflow.m4-04"
FROZEN = ROOT / "exports/m4_03_parent_child"
OUTPUTS = ("summary.json", "cases.jsonl", "f02_followup_evidence.json")
PROTOCOL = "docs/enterprise-rag/m4/00_baseline_protocol.json"
EXPECTED_QUERIES = {
    "M4-FOLLOW-01": "订单已经发货后取消，需要怎么处理？",
    "M4-FOLLOW-02": "LAB-F-006 的数量是多少？",
}


def verify_inputs():
    verify_previous()
    freeze = read_json(FROZEN / "freeze.json")
    for directory, field in ((ROOT, "files_sha256"), (ROOT, "m2_inputs_sha256"), (FROZEN, "outputs_sha256")):
        for name, expected in freeze[field].items():
            if digest(directory / name) != expected:
                raise RuntimeError(f"frozen M4-03 input changed: {name}")
    return digest(FROZEN / "freeze.json")


def prepare():
    protocol = read_json(ROOT / PROTOCOL)
    cases = [case for case in protocol["supplemental_cases"] if case["id"] in EXPECTED_QUERIES]
    assert [case["split"] for case in cases] == ["dev", "holdout"]
    for case in cases:
        case["history"] = [{"role": "user", "content": question} for question in case["history"]]
        case["planned_query"] = EXPECTED_QUERIES[case["id"]]
    selected = {name for case in cases for name in case["scope"]}
    frozen, _ = prepare_sources()
    f02 = {**next(item for item in frozen if item["document"] == "F02"), "document": "f02"}
    sources = [f02]
    checks = read_json(ROOT / "exports/m4_00_baseline/freeze.json")["files_sha256"]
    expected = {PROTOCOL: checks[PROTOCOL]}
    for item in protocol["sources"]:
        if item["document"] not in selected - {"f02"}:
            continue
        path = ROOT / item["file"]
        expected[item["file"]] = checks[item["file"]]
        assert digest(path) == expected[item["file"]]
        version, document = 110 + len(sources), 10 + len(sources)
        canonical = ExistingParserAdapter().parse(path, document_id=item["document"], document_version_id=f"v{version}")
        children = chunk_document(canonical, "heading-aware", ChunkingConfig(max_tokens=480, overlap_tokens=48))
        batch = build_parent_child(canonical, children, section_level=2)
        sources.append({
            **item, "id": version, "parse_id": version, "document_id": document, "sha256": digest(path),
            "size": path.stat().st_size, "chunks": [{"text": child.retrieval_text} for child in children],
            "envelope": {"protocol": "m4-canonical-parent-child-v1", "document_id": document,
                         "document_version_id": version, "canonical": canonical.model_dump(mode="json"),
                         "batch": batch.model_dump(mode="json")},
        })
    assert {source["document"] for source in sources} == selected
    return cases, sources, expected


def capture(work):
    if docker("context", "inspect", "desktop-linux", "--format", "{{.Endpoints.docker.Host}}") != (
            "npipe:////./pipe/dockerDesktopLinuxEngine"):
        raise RuntimeError("M4-04 requires the local Docker Desktop Linux engine")
    nonce = secrets.token_hex(6)
    label, name = f"{LABEL}={nonce}", f"orderflow-m4-04-{nonce}"
    env = {**os.environ, "MYSQL_PASSWORD": secrets.token_hex(20), "MYSQL_ROOT_PASSWORD": secrets.token_hex(20)}
    env["ORDERFLOW_DB_PASSWORD"] = env["MYSQL_PASSWORD"]
    network = docker("network", "create", "--internal", "--label", label, name)
    owned = []
    try:
        def start(role, *args):
            container = docker("run", "-d", "--pull=never", "--label", label, "--network", network,
                               "--name", f"{name}-{role}", *args, env=env)
            owned.append(container)
            return container

        start("mysql", "--network-alias", "mysql", "--tmpfs", "/var/lib/mysql:rw,size=768m",
              "-e", "MYSQL_DATABASE=m4_followup_lab", "-e", "MYSQL_USER=m4_fixture",
              "-e", "MYSQL_PASSWORD", "-e", "MYSQL_ROOT_PASSWORD", "mysql:8.0")
        start("qdrant", "--network-alias", "qdrant", "--tmpfs", "/qdrant/storage:rw,size=128m", "qdrant/qdrant:v1.20.0")
        mounts = mount(ROOT / "app", "/app/app") + mount(work, "/work", writable=True)
        mounts += mount(ROOT / "practice_132_outcome.py", "/app/practice_132_outcome.py")
        for script in ("probe_m4_query_understanding.py", "probe_m4_parent_child.py", "probe_m4_baseline.py",
                       "probe_m3_publication.py", "run_m3_index_dispatch.py"):
            mounts += mount(ROOT / "scripts" / script, f"/app/scripts/{script}")
        for revision in REVISIONS:
            mounts += mount(ROOT / "alembic/versions" / revision, f"/app/alembic/versions/{revision}")
        for package in ("alembic", "mako", "markupsafe"):
            mounts += mount(Path(sys.prefix) / "Lib/site-packages" / package, f"/m4deps/{package}")
        probe = start("probe", *mounts, "-e", "PYTHONPATH=/m4deps:/app", "-e", "ORDERFLOW_DB_HOST=mysql",
                      "-e", "ORDERFLOW_DB_NAME=m4_followup_lab", "-e", "ORDERFLOW_DB_USER=m4_fixture",
                      "-e", "ORDERFLOW_DB_PASSWORD", "orderflow-worker:latest", "sleep", "180")
        assert docker("network", "inspect", network, "--format", "{{.Internal}} {{len .Containers}}") == "true 3"
        for container in owned:
            assert docker("container", "inspect", container, "--format",
                          "{{len .NetworkSettings.Networks}} {{len .HostConfig.PortBindings}}") == "1 0"
        subprocess.run([*DOCKER, "exec", probe, "python", "-B", "/app/scripts/probe_m4_query_understanding.py", "/work"],
                       check=True)
    finally:
        for container in reversed(owned):
            if docker("container", "inspect", container, "--format",
                      '{{index .Config.Labels "orderflow.m4-04"}}', check=False) == nonce:
                docker("container", "rm", "-f", "-v", container)
        if docker("network", "inspect", network, "--format", '{{index .Labels "orderflow.m4-04"}}') == nonce:
            docker("network", "rm", network)
    if docker("ps", "-aq", "--filter", f"label={label}") or docker("network", "ls", "-q", "--filter", f"label={label}"):
        raise RuntimeError("M4-04 lab resources remain")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model-store", type=Path, default=os.environ.get("OLLAMA_MODELS"))
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if not args.model_store or os.name != "nt" or args.output.exists():
        parser.error("use Windows, a local Ollama model store and a fresh output directory")
    previous_hash = verify_inputs()
    cases, sources, input_hashes = prepare()
    queries = [{"id": f"{case['id']}-{arm}", "question": question} for case in cases
               for arm, question in (("raw", case["question"]), ("planned", case["planned_query"]))]
    queries += [{"id": "exact-f02", "question": "MAT-206 的采购数量是多少？"},
                {"id": "exact-kit", "question": "那 KIT-A-0100 用什么颜色的周转箱？"}]
    with TemporaryDirectory(prefix="orderflow-m4-04-") as folder:
        scratch = Path(folder).resolve()
        work = scratch / "data"
        work.mkdir()
        with ollama(args.model_store, scratch) as (base, runtime):
            vectors = embed(base, runtime, sources, queries)
        print(f"real embeddings ready for {len(sources)} published inputs and {len(queries)} queries", flush=True)
        write_json(work / "pack.json", {"cases": cases, "sources": sources, "qdrant_version": "1.20.0",
                                      "frozen_f02": read_json(FROZEN / "f02_evidence.json"), **vectors})
        capture(work)
        assert verify_inputs() == previous_hash
        assert all(digest(ROOT / name) == expected for name, expected in input_hashes.items())
        output = args.output.resolve()
        output.mkdir(parents=True, exist_ok=False)
        for filename in OUTPUTS:
            shutil.copyfile(work / filename, output / filename)
        files = ("app/m4_query_understanding.py", "scripts/run_m4_query_understanding.py",
                 "scripts/probe_m4_query_understanding.py", "tests/test_m4_query_understanding.py")
        write_json(output / "freeze.json", {"m4_03_freeze_sha256": previous_hash, "additional_inputs_sha256": input_hashes,
                                            "files_sha256": {name: digest(ROOT / name) for name in files},
                                            "outputs_sha256": {name: digest(output / name) for name in OUTPUTS}})
    print("cleanup=verified")


if __name__ == "__main__":
    main()
