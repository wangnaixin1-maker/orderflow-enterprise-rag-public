"""Compare M4-02 with frozen retrieval on a disposable real-service fixture."""

import argparse
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory

from run_m4_baseline import DOCKER, REVISIONS, ROOT, digest, docker, embed, mount, ollama, prepare, read_json, write_json
from run_m4_lexical import FROZEN, verify_frozen


LABEL = "orderflow.m4-02"
PREVIOUS = ROOT / "exports/m4_01_lexical"
OUTPUTS = ("summary.json", "cases.jsonl", "retained_points.json")


def verify_inputs():
    verify_frozen()
    freeze = read_json(PREVIOUS / "freeze.json")
    if digest(FROZEN / "freeze.json") != freeze["baseline_freeze_sha256"]:
        raise RuntimeError("the M4-01 baseline reference changed")
    for directory, key in ((ROOT, "files_sha256"), (PREVIOUS, "outputs_sha256")):
        for name, expected in freeze[key].items():
            if digest(directory / name) != expected:
                raise RuntimeError(f"frozen M4-01 input or output changed: {name}")


def capture(work):
    endpoint = docker("context", "inspect", "desktop-linux", "--format", "{{.Endpoints.docker.Host}}")
    if endpoint != "npipe:////./pipe/dockerDesktopLinuxEngine":
        raise RuntimeError("M4-02 requires the local Docker Desktop Linux engine")
    nonce = secrets.token_hex(6)
    label = f"{LABEL}={nonce}"
    name = f"orderflow-m4-02-{nonce}"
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
                "-e", "MYSQL_DATABASE=m4_fusion_lab", "-e", "MYSQL_USER=m4_fixture",
                "-e", "MYSQL_PASSWORD", "-e", "MYSQL_ROOT_PASSWORD", "mysql:8.0")
        service("qdrant", "--network-alias", "qdrant", "--tmpfs", "/qdrant/storage:rw,size=192m",
                "qdrant/qdrant:v1.20.0")
        mounts = mount(ROOT / "app", "/app/app") + mount(work, "/work", writable=True)
        mounts += mount(ROOT / "practice_132_outcome.py", "/app/practice_132_outcome.py")
        for script in ("probe_m4_fusion.py", "probe_m4_lexical.py", "probe_m4_baseline.py",
                       "probe_m3_publication.py", "run_m3_index_dispatch.py"):
            mounts += mount(ROOT / "scripts" / script, f"/app/scripts/{script}")
        for revision in REVISIONS:
            mounts += mount(ROOT / "alembic/versions" / revision, f"/app/alembic/versions/{revision}")
        for package in ("alembic", "mako", "markupsafe"):
            mounts += mount(Path(sys.prefix) / "Lib/site-packages" / package, f"/m4deps/{package}")
        probe = service("probe", *mounts, "-e", "PYTHONPATH=/m4deps:/app", "-e", "ORDERFLOW_DB_HOST=mysql",
                        "-e", "ORDERFLOW_DB_NAME=m4_fusion_lab", "-e", "ORDERFLOW_DB_USER=m4_fixture",
                        "-e", "ORDERFLOW_DB_PASSWORD", "orderflow-worker:latest", "sleep", "220")
        if docker("network", "inspect", network, "--format", "{{.Internal}} {{len .Containers}}") != "true 3":
            raise RuntimeError("unexpected lab network")
        for container in owned:
            if docker("container", "inspect", container, "--format",
                      "{{len .NetworkSettings.Networks}} {{len .HostConfig.PortBindings}}") != "1 0":
                raise RuntimeError("unexpected lab container binding")
        subprocess.run([*DOCKER, "exec", probe, "python", "-B", "/app/scripts/probe_m4_fusion.py", "/work"], check=True)
    finally:
        for container in reversed(owned):
            if docker("container", "inspect", container, "--format",
                      '{{index .Config.Labels "orderflow.m4-02"}}', check=False) == nonce:
                docker("container", "rm", "-f", "-v", container)
        if docker("network", "inspect", network, "--format", '{{index .Labels "orderflow.m4-02"}}') == nonce:
            docker("network", "rm", network)
    if docker("ps", "-aq", "--filter", f"label={label}") or docker("network", "ls", "-q", "--filter", f"label={label}"):
        raise RuntimeError("M4-02 lab resources remain")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model-store", type=Path, default=os.environ.get("OLLAMA_MODELS"))
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    if os.name != "nt" or not args.model_store or args.output.exists():
        parser.error("use Windows, an existing Ollama model store, and a fresh output directory")
    verify_inputs()
    protocol, sources, cases, _ = prepare()
    with TemporaryDirectory(prefix="orderflow-m4-02-") as temp:
        scratch = Path(temp).resolve()
        work = scratch / "data"
        work.mkdir()
        with ollama(args.model_store, scratch) as (base, runtime):
            vectors = embed(base, runtime, sources, cases)
        print(f"real embeddings ready for {len(cases)} frozen cases", flush=True)
        write_json(work / "pack.json", {"protocol": protocol, "sources": sources, "cases": cases,
                                       "frozen_summary": read_json(PREVIOUS / "summary.json"), **vectors})
        capture(work)
        verify_inputs()
        output = args.output.resolve()
        output.mkdir(parents=True, exist_ok=False)
        for file in OUTPUTS:
            shutil.copyfile(work / file, output / file)
        write_json(output / "freeze.json", {
            "m4_00_freeze_sha256": digest(FROZEN / "freeze.json"),
            "m4_01_freeze_sha256": digest(PREVIOUS / "freeze.json"),
            "files_sha256": {file: digest(ROOT / file) for file in (
                "app/m4_fusion.py", "scripts/run_m4_fusion.py", "scripts/probe_m4_fusion.py", "tests/test_m4_fusion.py",
            )},
            "outputs_sha256": {path.name: digest(path) for path in output.iterdir()},
        })
    print("cleanup=verified")


if __name__ == "__main__":
    main()
