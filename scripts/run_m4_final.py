"""Run final M4 retrieval and reranking against the frozen 36-case protocol."""

import argparse
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory

from run_m4_baseline import DOCKER, REVISIONS, ROOT, digest, docker, embed, mount, ollama, read_json, write_json
from m4_baseline_inputs import prepare
from run_m4_parent_child import prepare_sources
from run_m4_query_understanding import EXPECTED_QUERIES, verify_inputs as verify_m4_03
from score_m4_reranker import run_comparison

from app.chunking import ChunkingConfig, chunk_document
from app.parent_child import build_parent_child
from app.parser_adapter import ExistingParserAdapter


LABEL = "orderflow.m4-05"
M4_04 = ROOT / "exports/m4_04_query_understanding"
M4_00 = ROOT / "exports/m4_00_baseline"
RERANK_MODEL = "qwen3:1.7b"
RERANK_DIGEST = "8f68893c685c3ddff2aa3fffce2aa60a30bb2da65ca488b61fff134a4d1730e7"
RERANK_MANIFEST = Path("manifests/registry.ollama.ai/library/qwen3/1.7b")
OUTPUTS = ("summary.json", "cases.jsonl", "routing.json", "f02_evidence.json")


def verify_previous():
    previous = verify_m4_03()
    snapshot = read_json(M4_04 / "freeze.json")
    assert snapshot["m4_03_freeze_sha256"] == previous
    for directory, field in ((ROOT, "files_sha256"), (ROOT, "additional_inputs_sha256"), (M4_04, "outputs_sha256")):
        for name, expected in snapshot[field].items():
            if digest(directory / name) != expected:
                raise ValueError(f"frozen M4-04 artifact changed: {name}")
    return digest(M4_04 / "freeze.json")


def canonical_sources(legacy):
    fixtures, _ = prepare_sources()
    pdf = next(source for source in fixtures if source["document"] == "F02")["envelope"]
    for source in legacy:
        source_path = ROOT / source["file"]
        version, document = source["id"], source["document_id"]
        if source["document"] == "f02":
            canonical, batch = pdf["canonical"], pdf["batch"]
        else:
            parsed = ExistingParserAdapter().parse(source_path, document_id=source["document"],
                                                  document_version_id=f"v{source['version']}")
            children = chunk_document(parsed, "heading-aware", ChunkingConfig(max_tokens=480, overlap_tokens=48))
            canonical = parsed.model_dump(mode="json")
            batch = build_parent_child(parsed, children, section_level=2).model_dump(mode="json")
        assert canonical["document_ref"]["content_hash"] == f"sha256:{source['sha256']}"
        source["chunks"] = [{"text": child["retrieval_text"]} for child in batch["children"]]
        source["envelope"] = {"protocol": "m4-canonical-parent-child-v1", "document_id": document,
                              "document_version_id": version, "canonical": canonical, "batch": batch}


def prepare_pack():
    protocol, sources, cases, _ = prepare()
    by_id = {source["id"]: source for source in sources}
    for case in cases:
        case["effective_query"] = EXPECTED_QUERIES.get(case["id"], case["question"])
        for anchor in case["anchors"]:
            source = by_id[anchor["version_id"]]
            if "line" in anchor:
                anchor["reference_text"] = (ROOT / source["file"]).read_text(
                    encoding="utf-8-sig").splitlines()[anchor["line"] - 1].strip()
            elif "paragraph_number" in anchor:
                paragraph, = [part["text"] for part in source["parsed"]["segments"]
                              if part["paragraph_number"] == anchor["paragraph_number"]]
                anchor["reference_text"] = paragraph.strip()
    canonical_sources(sources)
    return {"protocol": protocol, "sources": sources, "cases": cases}


def install_reranker(source, directory):
    observed = source / RERANK_MANIFEST
    if digest(observed) != RERANK_DIGEST:
        observed = source / "blobs" / f"sha256-{RERANK_DIGEST}"
    if digest(observed) != RERANK_DIGEST:
        raise ValueError("missing or changed pinned reranker manifest")
    manifest = read_json(observed)
    target = directory / RERANK_MANIFEST
    target.parent.mkdir(parents=True)
    size = 0
    for descriptor in (manifest["config"], *manifest["layers"]):
        algorithm, digest_hex = descriptor["digest"].split(":")
        if algorithm != "sha256" or len(digest_hex) != 64 or any(c not in "0123456789abcdef" for c in digest_hex):
            raise ValueError("invalid reranker model digest")
        filename = f"sha256-{digest_hex}"
        blob = directory / "blobs" / filename
        if not blob.exists():
            shutil.copyfile(source / "blobs" / filename, blob)
        if blob.stat().st_size != descriptor["size"] or digest(blob) != digest_hex:
            raise ValueError("reranker model blob failed verification")
        size += blob.stat().st_size
    shutil.copyfile(observed, target)
    return size


def capture(work):
    endpoint = docker("context", "inspect", "desktop-linux", "--format", "{{.Endpoints.docker.Host}}")
    if endpoint != "npipe:////./pipe/dockerDesktopLinuxEngine":
        raise RuntimeError("M4-05 requires the local Docker Desktop Linux engine")
    nonce = secrets.token_hex(6)
    label, name = f"{LABEL}={nonce}", f"orderflow-m4-05-{nonce}"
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
              "-e", "MYSQL_DATABASE=m4_final_lab", "-e", "MYSQL_USER=m4_fixture",
              "-e", "MYSQL_PASSWORD", "-e", "MYSQL_ROOT_PASSWORD", "mysql:8.0")
        start("qdrant", "--network-alias", "qdrant", "--tmpfs", "/qdrant/storage:rw,size=128m", "qdrant/qdrant:v1.20.0")
        mounts = mount(ROOT / "app", "/app/app") + mount(work, "/work", writable=True)
        mounts += mount(ROOT / "practice_132_outcome.py", "/app/practice_132_outcome.py")
        for script in ("probe_m4_final.py", "probe_m4_parent_child.py", "probe_m4_baseline.py",
                       "probe_m3_publication.py", "run_m3_index_dispatch.py"):
            mounts += mount(ROOT / "scripts" / script, f"/app/scripts/{script}")
        for revision in REVISIONS:
            mounts += mount(ROOT / "alembic/versions" / revision, f"/app/alembic/versions/{revision}")
        for package in ("alembic", "mako", "markupsafe"):
            mounts += mount(Path(sys.prefix) / "Lib/site-packages" / package, f"/m4deps/{package}")
        probe = start("probe", *mounts, "-e", "PYTHONPATH=/m4deps:/app", "-e", "ORDERFLOW_DB_HOST=mysql",
                      "-e", "ORDERFLOW_DB_NAME=m4_final_lab", "-e", "ORDERFLOW_DB_USER=m4_fixture",
                      "-e", "ORDERFLOW_DB_PASSWORD", "orderflow-worker:latest", "sleep", "210")
        assert docker("network", "inspect", network, "--format", "{{.Internal}} {{len .Containers}}") == "true 3"
        for container in owned:
            assert docker("container", "inspect", container, "--format",
                          "{{len .NetworkSettings.Networks}} {{len .HostConfig.PortBindings}}") == "1 0"
        subprocess.run([*DOCKER, "exec", probe, "python", "-B", "/app/scripts/probe_m4_final.py", "/work"], check=True)
    finally:
        for container in reversed(owned):
            if docker("container", "inspect", container, "--format",
                      '{{index .Config.Labels "orderflow.m4-05"}}', check=False) == nonce:
                docker("container", "rm", "-f", "-v", container)
        if docker("network", "inspect", network, "--format", '{{index .Labels "orderflow.m4-05"}}') == nonce:
            docker("network", "rm", network)
    assert not docker("ps", "-aq", "--filter", f"label={label}")
    assert not docker("network", "ls", "-q", "--filter", f"label={label}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model-store", type=Path, default=os.environ.get("OLLAMA_MODELS"))
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if os.name != "nt" or not args.model_store or args.output.exists():
        parser.error("use Windows, a local model store and a fresh output directory")
    frozen = verify_previous()
    pack = prepare_pack()
    with TemporaryDirectory(prefix="orderflow-m4-05-") as folder:
        scratch = Path(folder)
        work = scratch / "work"
        work.mkdir()
        queries = [{**case, "question": case["effective_query"]} for case in pack["cases"]]
        queries.append({"id": "M4-ROUTE-POLICY", "question": "LAB-A 的最低备货标准是多少？"})
        with ollama(args.model_store, scratch) as (base, runtime):
            pack.update(embed(base, runtime, pack["sources"], queries))
            write_json(work / "pack.json", pack)
            print("real embeddings prepared for the final M4 corpus", flush=True)
            capture(work)
            model_bytes = install_reranker(args.model_store, scratch / "ollama-model")
            run_comparison(work, base, RERANK_MODEL, RERANK_DIGEST, model_bytes, read_json(M4_00 / "summary.json"))
        assert verify_previous() == frozen
        output = args.output.resolve()
        output.mkdir(parents=True, exist_ok=False)
        for filename in OUTPUTS:
            shutil.copyfile(work / filename, output / filename)
        files = ("scripts/run_m4_final.py", "scripts/probe_m4_final.py", "scripts/score_m4_reranker.py", "app/m4_final_retrieval.py",
                 "app/m4_chat_plan.py", "tests/test_m4_final.py", "app/ai_client.py", "app/chat_routing.py")
        write_json(output / "freeze.json", {"m4_04_freeze_sha256": frozen,
                                            "files_sha256": {name: digest(ROOT / name) for name in files},
                                            "outputs_sha256": {name: digest(output / name) for name in OUTPUTS}})
    print("cleanup=verified")


if __name__ == "__main__":
    main()
