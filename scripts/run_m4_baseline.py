"""Capture M4-00 using an owned loopback Ollama instance and isolated Docker services."""

import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import monotonic, perf_counter, sleep
from urllib.error import URLError
from urllib.request import urlopen

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import embedding_client
from app.rag_config import EMBEDDING_DIGEST, EMBEDDING_DIMENSION, EMBEDDING_MODEL
from m4_baseline_inputs import ROOT, digest, prepare, read_json, write_json


DOCKER = ("docker", "--context", "desktop-linux")
LABEL = "orderflow.m4-00"
MODEL_MANIFEST = Path("manifests/registry.ollama.ai/library/qwen3-embedding/0.6b")
REVISIONS = (
    "j49c1e2b4006_m3_index_dispatch.py", "k50c1e2b4007_m3_index_publication.py",
    "l51c1e2b4008_m3_index_disable.py",
)


def stop_owned_process(process):
    if process.poll() is None:
        subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"], check=True, capture_output=True)
    process.wait(timeout=10)


def model_store(source, target):
    manifest = source / MODEL_MANIFEST
    if digest(manifest) != EMBEDDING_DIGEST:
        # Ollama may store a local wrapper around the original pinned registry manifest.
        manifest = source / "blobs" / f"sha256-{EMBEDDING_DIGEST}"
    if digest(manifest) != EMBEDDING_DIGEST:
        raise ValueError("missing or changed pinned Ollama model manifest")
    original = read_json(manifest)
    (target / MODEL_MANIFEST).parent.mkdir(parents=True)
    shutil.copyfile(manifest, target / MODEL_MANIFEST)
    (target / "blobs").mkdir()
    for descriptor in (original["config"], *original["layers"]):
        name = descriptor["digest"]
        if re.fullmatch(r"sha256:[0-9a-f]{64}", name) is None:
            raise ValueError("invalid model blob descriptor")
        basename = name.replace(":", "-")
        blob = source / "blobs" / basename
        copy = target / "blobs" / basename
        shutil.copyfile(blob, copy)
        if copy.stat().st_size != descriptor["size"] or digest(copy) != name.split(":")[1]:
            raise ValueError("pinned Ollama model blob failed verification")


def local_json(url):
    with urlopen(url, timeout=3) as response:
        return json.load(response)


@contextmanager
def ollama(source, scratch):
    directory = scratch / "ollama-model"
    model_store(source, directory)
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    address = f"127.0.0.1:{port}"
    base = f"http://{address}"
    env = {**os.environ, "OLLAMA_HOST": address, "OLLAMA_MODELS": str(directory), "OLLAMA_NO_CLOUD": "1"}
    log_path = scratch / "ollama.log"
    with log_path.open("wb") as log:
        process = subprocess.Popen(["ollama", "serve"], env=env, stdout=log, stderr=subprocess.STDOUT,
                                   creationflags=subprocess.CREATE_NO_WINDOW)
        try:
            deadline = monotonic() + 28
            while monotonic() < deadline and process.poll() is None:
                try:
                    runtime = local_json(base + "/api/version")["version"]
                except (URLError, TimeoutError):
                    sleep(0.2)
                    continue
                if local_json(base + "/api/tags")["models"][0]["digest"] != EMBEDDING_DIGEST:
                    raise RuntimeError("isolated Ollama did not advertise the pinned model")
                yield base, runtime
                return
            raise RuntimeError("isolated Ollama failed to start")
        finally:
            stop_owned_process(process)


def docker(*args, check=True, env=None):
    return subprocess.run([*DOCKER, *args], check=check, env=env, capture_output=True,
                          encoding="utf-8", errors="replace").stdout.strip()


def embed(base, runtime, sources, cases):
    embedding_client.EMBEDDING_BASE_URL = base

    def vectors(texts):
        return embedding_client.embed_texts(texts, EMBEDDING_MODEL, EMBEDDING_DIGEST, EMBEDDING_DIMENSION,
                                           timeout_seconds=45)

    texts = list(dict.fromkeys(chunk["text"] for source in sources for chunk in source["chunks"]))
    documents = {}
    for start in range(0, len(texts), 8):
        batch = texts[start:start + 8]
        documents.update(zip(batch, vectors(batch), strict=True))
    vectors([cases[0]["question"]])
    queries, timings = {}, {}
    for case in cases:
        if case.get("expect_empty"):
            continue
        start = perf_counter()
        queries[case["id"]], = vectors([case["question"]])
        timings[case["id"]] = (perf_counter() - start) * 1000
    return {
        "documents": documents, "queries": queries, "embedding_ms": timings,
        "embedding": {"name": EMBEDDING_MODEL, "digest": EMBEDDING_DIGEST, "dimension": EMBEDDING_DIMENSION,
                      "ollama": runtime, "unique_document_inputs": len(texts), "timed_queries": len(timings)},
    }


def mount(path, target, *, writable=False):
    flags = "" if writable else ",readonly"
    return ["--mount", f"type=bind,source={path.resolve()},target={target}{flags}"]


def run_docker(work):
    endpoint = docker("context", "inspect", "desktop-linux", "--format", "{{.Endpoints.docker.Host}}")
    if endpoint != "npipe:////./pipe/dockerDesktopLinuxEngine":
        raise RuntimeError("M4-00 requires the local Docker Desktop Linux engine")
    suffix = secrets.token_hex(6)
    name = f"orderflow-m4-00-{suffix}"
    tag = f"{LABEL}={suffix}"
    password = secrets.token_hex(20)
    environment = {**os.environ, "MYSQL_PASSWORD": password, "MYSQL_ROOT_PASSWORD": secrets.token_hex(20),
                   "ORDERFLOW_DB_PASSWORD": password}
    network = docker("network", "create", "--internal", "--label", tag, name)
    owned = []
    try:
        options = ["-d", "--pull=never", "--label", tag, "--network", network]
        owned.append(docker("run", *options, "--name", name + "-mysql", "--network-alias", "mysql",
                            "--tmpfs", "/var/lib/mysql:rw,size=768m", "-e", "MYSQL_DATABASE=m4_baseline_lab",
                            "-e", "MYSQL_USER=m4_fixture", "-e", "MYSQL_PASSWORD",
                            "-e", "MYSQL_ROOT_PASSWORD", "mysql:8.0", env=environment))
        owned.append(docker("run", *options, "--name", name + "-qdrant", "--network-alias", "qdrant",
                            "--tmpfs", "/qdrant/storage:rw,size=128m", "qdrant/qdrant:v1.20.0"))
        mounts = mount(ROOT / "app", "/app/app") + mount(work, "/work", writable=True)
        mounts += mount(ROOT / "practice_132_outcome.py", "/app/practice_132_outcome.py")
        for name_on_disk in ("probe_m4_baseline.py", "probe_m3_publication.py", "run_m3_index_dispatch.py"):
            mounts += mount(ROOT / "scripts" / name_on_disk, f"/app/scripts/{name_on_disk}")
        for revision in REVISIONS:
            mounts += mount(ROOT / "alembic/versions" / revision, f"/app/alembic/versions/{revision}")
        site_packages = Path(sys.prefix) / "Lib/site-packages"
        for package in ("alembic", "mako", "markupsafe"):
            mounts += mount(site_packages / package, f"/m4deps/{package}")
        probe = docker("run", *options, "--name", name + "-probe", *mounts, "-e", "PYTHONPATH=/m4deps:/app",
                       "-e", "ORDERFLOW_DB_HOST=mysql", "-e", "ORDERFLOW_DB_NAME=m4_baseline_lab",
                       "-e", "ORDERFLOW_DB_USER=m4_fixture", "-e", "ORDERFLOW_DB_PASSWORD",
                       "orderflow-worker:latest", "sleep", "140", env=environment)
        owned.append(probe)
        assert docker("network", "inspect", network, "--format", "{{.Internal}} {{len .Containers}}") == "true 3"
        for container in owned:
            assert docker("container", "inspect", container, "--format",
                          "{{len .NetworkSettings.Networks}} {{len .HostConfig.PortBindings}}") == "1 0"
        result = subprocess.run([*DOCKER, "exec", probe, "python", "-B", "/app/scripts/probe_m4_baseline.py", "/work"])
        result.check_returncode()
    finally:
        for container in reversed(owned):
            if docker("container", "inspect", container, "--format",
                      '{{index .Config.Labels "orderflow.m4-00"}}', check=False) == suffix:
                docker("container", "rm", "-f", "-v", container)
        if docker("network", "inspect", network, "--format", '{{index .Labels "orderflow.m4-00"}}') == suffix:
            docker("network", "rm", network)
    if docker("ps", "-aq", "--filter", f"label={tag}") or docker("network", "ls", "-q", "--filter", f"label={tag}"):
        raise RuntimeError("M4-00 lab resources remain")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model-store", type=Path, default=os.environ.get("OLLAMA_MODELS"))
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if os.name != "nt" or not args.model_store:
        parser.error("the desktop lab requires Windows and an existing Ollama model store")
    if args.output.exists():
        parser.error("choose a fresh output directory")
    protocol, sources, cases, freeze = prepare()
    print(f"frozen {len(cases)} cases, {len(sources)} source versions", flush=True)
    with TemporaryDirectory(prefix="orderflow-m4-00-") as temp:
        scratch = Path(temp).resolve()
        work = scratch / "data"
        work.mkdir()
        with ollama(args.model_store, scratch) as (base, runtime):
            embedding = embed(base, runtime, sources, cases)
        print(f"real embeddings ready from Ollama {runtime}", flush=True)
        pack = {"protocol": protocol, "cases": cases, "sources": sources, **embedding}
        write_json(work / "pack.json", pack)
        run_docker(work)
        output = args.output.resolve()
        output.mkdir(parents=True, exist_ok=False)
        for artifact in ("summary.json", "cases.jsonl", "cases.tsv", "bindings.json"):
            shutil.copyfile(work / artifact, output / artifact)
        write_json(output / "freeze.json", {
            **freeze, "service_isolation": "owned Ollama loopback and disposable internal Docker network",
            "outputs_sha256": {path.name: digest(path) for path in output.iterdir()},
        })
    print("cleanup=verified", flush=True)


if __name__ == "__main__":
    main()
