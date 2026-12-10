"""Run lesson 40 on a fresh, loopback-only MySQL 8.0 container."""

import json
import os
from pathlib import Path
import re
import secrets
import subprocess
from time import monotonic, sleep
from uuid import uuid4

import pymysql


ROOT = Path(__file__).resolve().parents[1]
PYTHON = ROOT / ".venv" / "Scripts" / "python.exe"
IMAGE = "mysql:8.0"


def docker(*args, env=None, timeout=25, check=True):
    return subprocess.run(["docker", *args], env=env, timeout=timeout, check=check,
                          capture_output=True, text=True, encoding="utf-8")


def wait_for_database(port, database, password):
    deadline = monotonic() + 60
    last_error = None
    while monotonic() < deadline:
        try:
            with pymysql.connect(host="127.0.0.1", port=port, user="orderflow_l40", database=database,
                                 password=password, connect_timeout=2, read_timeout=2, write_timeout=2):
                return
        except pymysql.MySQLError as error:
            last_error = error
            sleep(0.4)
    raise TimeoutError("isolated MySQL did not become ready") from last_error


def main(test_file="test/test_l40_purchase_order_review_mysql.py", *, test_timeout=100):
    suffix = uuid4().hex[:12]
    name = f"orderflow-l40-{suffix}"
    database = f"orderflow_l40_{suffix}"
    docker_env = dict(os.environ)
    docker_env.update(MYSQL_ROOT_PASSWORD=secrets.token_urlsafe(32), MYSQL_DATABASE=database,
                      MYSQL_USER="orderflow_l40", MYSQL_PASSWORD=secrets.token_urlsafe(32))
    container_id = None
    stage = "local-image"
    exit_code = 1
    try:
        docker("image", "inspect", IMAGE, "--format", "{{.Id}}")
        stage = "create-fixture-container"
        created = docker(
            "run", "--rm", "--detach", "--pull", "never", "--name", name,
            "--publish", "127.0.0.1::3306", "--env", "MYSQL_ROOT_PASSWORD", "--env", "MYSQL_DATABASE",
            "--env", "MYSQL_USER", "--env", "MYSQL_PASSWORD", IMAGE, env=docker_env,
        )
        container_id = created.stdout.strip()
        if not re.fullmatch(r"[a-f0-9]{64}", container_id):
            container_id = None
            raise RuntimeError("unexpected fixture container identifier")
        stage = "fixture-database-readiness"
        mapping = docker("port", container_id, "3306/tcp").stdout.strip()
        port_match = re.fullmatch(r"127\.0\.0\.1:(\d+)", mapping)
        if port_match is None:
            raise RuntimeError("fixture port must be bound to loopback")
        port = int(port_match[1])
        print(json.dumps({"fixture_container": name, "database": database, "port": port, "image": IMAGE}), flush=True)
        wait_for_database(port, database, docker_env["MYSQL_PASSWORD"])
        test_env = dict(os.environ)
        test_env.update(ORDERFLOW_L40_DB_PORT=str(port), ORDERFLOW_L40_DB_NAME=database,
                        ORDERFLOW_L40_DB_PASSWORD=docker_env["MYSQL_PASSWORD"])
        stage = "migration-and-service-tests"
        result = subprocess.run(
            [str(PYTHON), "-X", "utf8", "-m", "pytest", "-q", "-s", test_file],
            cwd=ROOT, env=test_env, timeout=test_timeout,
        )
        exit_code = result.returncode
    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
        print(json.dumps({"stage": stage, "status": "failed", "error_type": type(error).__name__}), flush=True)
    finally:
        if container_id is not None:
            try:
                docker("stop", "--time", "10", container_id, check=False)
                deadline = monotonic() + 5
                while True:
                    present = docker("ps", "-aq", "--no-trunc", "--filter", f"id={container_id}").stdout.strip()
                    if not present or monotonic() >= deadline:
                        break
                    sleep(0.2)
                print(json.dumps({"fixture_container": name, "removed": not present}), flush=True)
                if present:
                    exit_code = 1
            except (OSError, subprocess.SubprocessError) as error:
                print(json.dumps({"fixture_container": name, "cleanup_error_type": type(error).__name__}), flush=True)
                exit_code = 1
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
