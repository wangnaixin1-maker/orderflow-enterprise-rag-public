"""Discardable CE-01 resources and loopback-only HTTP clients."""
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
import json
import os
import re
import socket
import subprocess
from tempfile import TemporaryDirectory
from threading import Thread
from time import monotonic, sleep

import httpx
import uvicorn


class PreflightError(RuntimeError):
    pass


DOCKER = ("docker", "--context", "desktop-linux")
DOCKER_HOST = "npipe:////./pipe/dockerDesktopLinuxEngine"
LABEL = "orderflow.ce01"
RELAY_PORTS = (13306, 16333)


def loopback_port(url: str) -> int:
    match = re.fullmatch(r"http://127\.0\.0\.1:([1-9][0-9]{3,4})", url)
    if not match or not 1024 <= int(match[1]) <= 65535 or int(match[1]) in {11434, 6333, 3306, 5173, 8000, 8001}:
        raise PreflightError("expected an isolated ephemeral loopback endpoint")
    return int(match[1])


def local_client(origin, *, headers=None):
    loopback_port(origin)
    return httpx.Client(base_url=origin, headers=headers, trust_env=False, follow_redirects=False, timeout=65)


def docker(*args, env=None, timeout=60):
    result = subprocess.run([*DOCKER, *args], env=env, capture_output=True, text=True, encoding="utf-8",
                            errors="replace", timeout=timeout, check=False)
    if result.returncode:
        raise PreflightError(f"isolated Docker operation failed ({args[0]})")
    return result.stdout.strip()


def docker_preflight():
    if docker("context", "inspect", "desktop-linux", "--format", "{{.Endpoints.docker.Host}}") != DOCKER_HOST:
        raise PreflightError("unexpected Docker context endpoint")
    try:
        server = docker("version", "--format", "{{.Server.Version}}")
    except (OSError, subprocess.TimeoutExpired, PreflightError):
        raise PreflightError("Docker Desktop Linux engine unavailable") from None
    if not server:
        raise PreflightError("Docker server version unavailable")
    return server


@dataclass(frozen=True)
class Services:
    run_key: str
    database_port: int
    database_password: str
    vector_origin: str
    mysql_id: str
    qdrant_id: str
    network_id: str
    relay_id: str
    relay_network_id: str

    @property
    def collection(self):
        return f"m1_ce01_{self.run_key}"

    def public(self):
        return {"mysql_container": self.mysql_id, "qdrant_container": self.qdrant_id, "network": self.network_id,
                "relay_container": self.relay_id, "relay_network": self.relay_network_id,
                "database": "ce01_lab", "collection": self.collection, "mysql_port": self.database_port,
                "qdrant_port": loopback_port(self.vector_origin), "label": f"{LABEL}={self.run_key}"}


def _published_port(container, port):
    address = docker("port", container, f"{port}/tcp")
    return loopback_port("http://" + address)


def _check_network(network, run_key, *, internal, containers):
    status = json.loads(docker("network", "inspect", network, "--format", "{{json .}}"))
    if (status.get("Internal") is not internal or status.get("Driver") != "bridge"
            or (status.get("Labels") or {}).get(LABEL) != run_key or set(status.get("Containers") or {}) != containers):
        raise PreflightError("isolated network ownership mismatch")


def _start_relay(name, edge, tag):
    mysql_port, qdrant_port = RELAY_PORTS
    config = (
        "pid /tmp/nginx.pid; error_log stderr warn; events { worker_connections 64; } "
        "stream { proxy_connect_timeout 3s; proxy_timeout 90s; "
        f"server {{ listen {mysql_port}; proxy_pass {name}-mysql:3306; }} "
        f"server {{ listen {qdrant_port}; proxy_pass {name}-qdrant:6333; }} }}"
    )
    # The Windows host reaches only these two TCP proxies. Both data stores stay
    # exclusively on the internal bridge; the relay cannot route IP traffic.
    return docker(
        "run", "-d", "--pull=never", "--label", tag, "--name", f"{name}-relay",
        "--network", f"name={edge},gw-priority=1", "--network", name,
        "--publish", f"127.0.0.1::{mysql_port}", "--publish", f"127.0.0.1::{qdrant_port}",
        "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--sysctl", "net.ipv4.ip_forward=0",
        "--user", "101:101", "--read-only", "--tmpfs", "/tmp", "--entrypoint", "sh", "nginx:1.27-alpine",
        "-c", 'printf "%s\n" "$1" > /tmp/ce01.conf; exec nginx -c /tmp/ce01.conf -g "daemon off;"',
        "ce01-relay", config,
    )


@contextmanager
def isolated_services(run_key: str):
    from secrets import token_hex
    if not re.fullmatch(r"[0-9a-f]{32}", run_key):
        raise PreflightError("invalid run key")
    docker_preflight()
    name = f"orderflow-ce01-{run_key}"
    edge = f"{name}-relay-edge"
    tag = f"{LABEL}={run_key}"
    password = token_hex(24)
    environment = {**os.environ, "MYSQL_PASSWORD": password, "MYSQL_ROOT_PASSWORD": token_hex(24)}
    networks = []
    owned = []
    try:
        network = docker("network", "create", "--internal", "--label", tag, name)
        networks.append(network)
        relay_network = docker("network", "create", "--label", tag, edge)
        networks.append(relay_network)
        options = ("-d", "--pull=never", "--label", tag, "--network", name)
        mysql = docker("run", *options, "--name", f"{name}-mysql",
                       "--tmpfs", "/var/lib/mysql:rw,size=768m", "-e", "MYSQL_DATABASE=ce01_lab",
                       "-e", "MYSQL_USER=ce01_fixture", "-e", "MYSQL_PASSWORD", "-e", "MYSQL_ROOT_PASSWORD",
                       "mysql:8.0", env=environment)
        owned.append(mysql)
        qdrant = docker("run", *options, "--name", f"{name}-qdrant",
                        "--tmpfs", "/qdrant/storage:rw,size=128m", "qdrant/qdrant:v1.20.0")
        owned.append(qdrant)
        relay = _start_relay(name, edge, tag)
        owned.append(relay)
        _check_network(network, run_key, internal=True, containers={mysql, qdrant, relay})
        _check_network(relay_network, run_key, internal=False, containers={relay})
        for resource in owned:
            if docker("container", "inspect", resource,
                      "--format", f'{{{{index .Config.Labels "{LABEL}"}}}}') != run_key:
                raise PreflightError("isolated container ownership mismatch")
        for resource in (mysql, qdrant):
            status = json.loads(docker("container", "inspect", resource, "--format", "{{json .NetworkSettings}}"))
            if set(status["Networks"]) != {name} or any((status["Ports"] or {}).values()):
                raise PreflightError("data store must only attach to the unpublished internal network")
        mysql_port, qdrant_port = (_published_port(relay, port) for port in RELAY_PORTS)
        yield Services(run_key, mysql_port, password, f"http://127.0.0.1:{qdrant_port}", mysql, qdrant, network,
                       relay, relay_network)
    finally:
        cleanup_ok = True
        for resource in reversed(owned):
            try:
                if docker("container", "inspect", resource,
                          "--format", f'{{{{index .Config.Labels "{LABEL}"}}}}') != run_key:
                    cleanup_ok = False
                    continue
                docker("container", "rm", "-f", "-v", resource)
            except (PreflightError, OSError, subprocess.TimeoutExpired):
                cleanup_ok = False
        for network in reversed(networks):
            try:
                if docker("network", "inspect", network, "--format", f'{{{{index .Labels "{LABEL}"}}}}') == run_key:
                    docker("network", "rm", network)
                else:
                    cleanup_ok = False
            except (PreflightError, OSError, subprocess.TimeoutExpired):
                cleanup_ok = False
        if not cleanup_ok:
            raise PreflightError("could not confirm disposal of all tagged CE-01 resources")


@contextmanager
def model_service(model_store: Path):
    # Reuse the verified model copies and owned-process lifecycle from M4.
    from run_m4_baseline import ollama
    from run_m4_final import RERANK_DIGEST, RERANK_MODEL, install_reranker
    from app import embedding_client
    from app.rag_config import EMBEDDING_DIGEST, EMBEDDING_MODEL
    previous_embedding = embedding_client.EMBEDDING_BASE_URL

    with TemporaryDirectory(prefix="orderflow-ce01-model-") as folder:
        scratch = Path(folder)
        original = os.environ.copy()
        try:
            # The M4 readiness probe uses urllib. Keep it off inherited proxies.
            for key in list(os.environ):
                if key.lower().endswith("_proxy"):
                    del os.environ[key]
            with ollama(model_store, scratch) as (origin, runtime):
                loopback_port(origin)
                install_reranker(model_store, scratch / "ollama-model")
                with local_client(origin) as client:
                    reply = client.get("/api/tags")
                    reply.raise_for_status()
                    tags = {entry["name"]: entry["digest"] for entry in reply.json()["models"]}
                if tags != {EMBEDDING_MODEL: EMBEDDING_DIGEST, RERANK_MODEL: RERANK_DIGEST}:
                    raise PreflightError("isolated model digest mismatch")
                os.environ.update(ORDERFLOW_MODEL_HOST=origin, ORDERFLOW_MODEL_NAME=RERANK_MODEL,
                                  ORDERFLOW_EMBEDDING_BASE_URL=origin)
                embedding_client.EMBEDDING_BASE_URL = origin
                yield {"runtime": runtime, "generation": RERANK_MODEL, "generation_digest": RERANK_DIGEST,
                       "embedding": EMBEDDING_MODEL, "embedding_digest": EMBEDDING_DIGEST}
        finally:
            embedding_client.EMBEDDING_BASE_URL = previous_embedding
            os.environ.clear()
            os.environ.update(original)


@contextmanager
def serve(app):
    # Pass the already-bound socket to Uvicorn. No discovery on default ports.
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        origin = f"http://127.0.0.1:{listener.getsockname()[1]}"
        loopback_port(origin)
        server = uvicorn.Server(uvicorn.Config(app, access_log=False, log_level="critical", timeout_graceful_shutdown=5))
        thread = Thread(target=lambda: server.run(sockets=[listener]), daemon=True)
        thread.start()
        try:
            deadline = monotonic() + 10
            while not server.started and thread.is_alive() and monotonic() < deadline:
                sleep(0.025)
            if not server.started:
                raise PreflightError("isolated M1 HTTP server failed to start")
            yield origin
        finally:
            server.should_exit = True
            thread.join(10)
            if thread.is_alive():
                raise PreflightError("isolated M1 HTTP server did not stop")
