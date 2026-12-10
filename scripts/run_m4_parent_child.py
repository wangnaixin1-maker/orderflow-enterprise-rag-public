"""Reproduce M4-03 on frozen M2 data and disposable MySQL/Qdrant services."""

import argparse
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory

from run_m4_baseline import DOCKER, REVISIONS, ROOT, digest, docker, embed, mount, ollama, read_json, write_json
from run_m4_fusion import verify_inputs


LABEL = "orderflow.m4-03"
PREVIOUS = ROOT / "exports/m4_02_fusion"
OUTPUTS = ("summary.json", "cases.jsonl", "f02_evidence.json")
FIXTURES = (
    ("F01_policy_multipage", "A"), ("F02_continued_table", "A"),
    ("F03_structured", "B"), ("F04_merged_table", "A"),
)
CASES = [
    {"id": "M4-PC-MAT206", "scope": ["F02"], "question": "MAT-206 的采购数量是多少？"},
    {"id": "M4-PC-SKU", "scope": ["F02"], "question": "查找 SKU LAB-F-006 的物料编码和数量。"},
    {"id": "M4-PC-TWO-ROWS", "scope": ["F02"], "question": "MAT-202 和 MAT-205 的数量各是多少？"},
    {"id": "M4-PC-PARAPHRASE", "scope": ["F02"], "question": "续页最后一笔批准购买了几件？"},
    {"id": "M4-PC-CHAPTER", "scope": ["F01"],
     "question": "When a confirmed order is canceled, how do we release the reserved quantity?"},
    {"id": "M4-PC-F04", "scope": ["F04"], "question": "Inspection Findings Valve V-02 Repair"},
    {"id": "M4-PC-PRIVATE", "scope": ["F03"], "question": "请查看私有文档的内容", "expect_empty": True},
]


def frozen_files():
    hashes = {}
    for name in ("M2-03_freeze_record.md", "M2-05_freeze_record.md"):
        record = (ROOT / "docs" / name).read_text(encoding="utf-8")
        hashes.update(re.findall(r"\| `([^`]+)` \| `([0-9a-f]{64})` \|", record))
    return hashes


def verify_previous():
    verify_inputs()
    freeze = read_json(PREVIOUS / "freeze.json")
    for root, key in ((ROOT, "files_sha256"), (PREVIOUS, "outputs_sha256")):
        for name, expected in freeze[key].items():
            if digest(root / name) != expected:
                raise RuntimeError(f"frozen M4-02 artifact changed: {name}")


def prepare_sources():
    hashes, checked, sources = frozen_files(), {}, []
    for index, (stem, owner) in enumerate(FIXTURES, 1):
        canonical = f"exports/m2_03_parser_reacceptance/{stem}.canonical.json"
        relation = f"exports/m2_05_parent_child/{stem}.parent-child.json"
        for filename in (canonical, relation):
            observed = digest(ROOT / filename)
            if observed != hashes[filename]:
                raise RuntimeError(f"M2 snapshot changed: {filename}")
            checked[filename] = observed
        document, batch = read_json(ROOT / canonical), read_json(ROOT / relation)
        ref = document["document_ref"]
        source_path = f"tests/fixtures/document_intelligence/source/{ref['filename']}"
        source_sha = digest(ROOT / source_path)
        if ref["content_hash"] != "sha256:" + source_sha:
            raise RuntimeError("frozen artifact does not bind the original source bytes")
        checked[source_path] = source_sha
        sources.append({
            "document": stem[:3], "version": 1, "owner": owner, "id": 100 + index, "parse_id": 100 + index,
            "document_id": index, "file": source_path, "size": (ROOT / source_path).stat().st_size, "sha256": source_sha,
            "envelope": {"protocol": "m4-canonical-parent-child-v1", "document_id": index,
                         "document_version_id": 100 + index, "canonical": document, "batch": batch},
            "chunks": [{"text": child["retrieval_text"]} for child in batch["children"]],
        })
    return sources, checked


def capture(work):
    endpoint = docker("context", "inspect", "desktop-linux", "--format", "{{.Endpoints.docker.Host}}")
    if endpoint != "npipe:////./pipe/dockerDesktopLinuxEngine":
        raise RuntimeError("M4-03 requires the local Docker Desktop Linux engine")
    nonce = secrets.token_hex(6)
    label, name = f"{LABEL}={nonce}", f"orderflow-m4-03-{nonce}"
    env = {**os.environ, "MYSQL_PASSWORD": secrets.token_hex(20), "MYSQL_ROOT_PASSWORD": secrets.token_hex(20)}
    env["ORDERFLOW_DB_PASSWORD"] = env["MYSQL_PASSWORD"]
    network = docker("network", "create", "--internal", "--label", label, name)
    owned = []
    try:
        def service(role, *args):
            container = docker("run", "-d", "--pull=never", "--label", label, "--network", network,
                               "--name", f"{name}-{role}", *args, env=env)
            owned.append(container)
            return container

        service("mysql", "--network-alias", "mysql", "--tmpfs", "/var/lib/mysql:rw,size=768m",
                "-e", "MYSQL_DATABASE=m4_parent_lab", "-e", "MYSQL_USER=m4_fixture",
                "-e", "MYSQL_PASSWORD", "-e", "MYSQL_ROOT_PASSWORD", "mysql:8.0")
        service("qdrant", "--network-alias", "qdrant", "--tmpfs", "/qdrant/storage:rw,size=128m",
                "qdrant/qdrant:v1.20.0")
        mounts = mount(ROOT / "app", "/app/app") + mount(work, "/work", writable=True)
        mounts += mount(ROOT / "practice_132_outcome.py", "/app/practice_132_outcome.py")
        for script in ("probe_m4_parent_child.py", "probe_m4_baseline.py", "probe_m3_publication.py",
                       "run_m3_index_dispatch.py"):
            mounts += mount(ROOT / "scripts" / script, f"/app/scripts/{script}")
        for revision in REVISIONS:
            mounts += mount(ROOT / "alembic/versions" / revision, f"/app/alembic/versions/{revision}")
        for package in ("alembic", "mako", "markupsafe"):
            mounts += mount(Path(sys.prefix) / "Lib/site-packages" / package, f"/m4deps/{package}")
        probe = service("probe", *mounts, "-e", "PYTHONPATH=/m4deps:/app", "-e", "ORDERFLOW_DB_HOST=mysql",
                        "-e", "ORDERFLOW_DB_NAME=m4_parent_lab", "-e", "ORDERFLOW_DB_USER=m4_fixture",
                        "-e", "ORDERFLOW_DB_PASSWORD", "orderflow-worker:latest", "sleep", "180")
        if docker("network", "inspect", network, "--format", "{{.Internal}} {{len .Containers}}") != "true 3":
            raise RuntimeError("unexpected lab network")
        for container in owned:
            if docker("container", "inspect", container, "--format",
                      "{{len .NetworkSettings.Networks}} {{len .HostConfig.PortBindings}}") != "1 0":
                raise RuntimeError("unexpected lab container binding")
        subprocess.run([*DOCKER, "exec", probe, "python", "-B", "/app/scripts/probe_m4_parent_child.py", "/work"],
                       check=True)
    finally:
        for container in reversed(owned):
            if docker("container", "inspect", container, "--format",
                      '{{index .Config.Labels "orderflow.m4-03"}}', check=False) == nonce:
                docker("container", "rm", "-f", "-v", container)
        if docker("network", "inspect", network, "--format", '{{index .Labels "orderflow.m4-03"}}') == nonce:
            docker("network", "rm", network)
    if docker("ps", "-aq", "--filter", f"label={label}") or docker("network", "ls", "-q", "--filter", f"label={label}"):
        raise RuntimeError("M4-03 lab resources remain")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model-store", type=Path, default=os.environ.get("OLLAMA_MODELS"))
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if os.name != "nt" or not args.model_store or args.output.exists():
        parser.error("use Windows, an existing Ollama model store, and a fresh output directory")
    verify_previous()
    sources, frozen_m2 = prepare_sources()
    with TemporaryDirectory(prefix="orderflow-m4-03-") as folder:
        scratch = Path(folder).resolve()
        work = scratch / "data"
        work.mkdir()
        with ollama(args.model_store, scratch) as (base, runtime):
            vectors = embed(base, runtime, sources, CASES)
        print(f"real embeddings ready for {len(sources)} frozen M2 artifacts", flush=True)
        pack = {"sources": sources, "cases": CASES, "qdrant_version": "1.20.0", **vectors}
        write_json(work / "pack.json", pack)
        capture(work)
        verify_previous()
        if any(digest(ROOT / name) != expected for name, expected in frozen_m2.items()):
            raise RuntimeError("an M2 input changed during the experiment")
        output = args.output.resolve()
        output.mkdir(parents=True, exist_ok=False)
        for name in OUTPUTS:
            shutil.copyfile(work / name, output / name)
        write_json(output / "freeze.json", {
            "m4_02_freeze_sha256": digest(PREVIOUS / "freeze.json"), "m2_inputs_sha256": frozen_m2,
            "files_sha256": {name: digest(ROOT / name) for name in (
                "app/m4_parent_child.py", "scripts/run_m4_parent_child.py", "scripts/probe_m4_parent_child.py",
                "tests/test_m4_parent_child.py",
            )},
            "outputs_sha256": {path.name: digest(path) for path in output.iterdir()},
        })
    print("cleanup=verified")


if __name__ == "__main__":
    main()
