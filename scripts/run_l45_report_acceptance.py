"""Fixed L45 acceptance entry. Owns all temporary containers and child processes."""

from datetime import datetime
from hashlib import sha256
import ast
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import socket
import subprocess
import sys
from time import monotonic, sleep
from uuid import uuid4
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
PYTHON = ROOT / ".venv/Scripts/python.exe"
if __name__ == "__main__" and Path(sys.executable).resolve() != PYTHON.resolve():
    raise SystemExit(subprocess.call([str(PYTHON), "-X", "utf8", str(Path(__file__).resolve())], cwd=ROOT))
sys.path.insert(0, str(ROOT))
from scripts.run_l40_review_acceptance import docker


def student_hashes():
    source = (ROOT / "app/order_report_service.py").read_text(encoding="utf-8")
    return {node.name: sha256(ast.get_source_segment(source, node).encode()).hexdigest()
            for node in ast.parse(source).body if isinstance(node, ast.FunctionDef)}


def stop_owned_process(process):
    """Stop only a Popen-owned process, including the Windows venv launcher's child."""
    if process.poll() is None:
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"], capture_output=True, timeout=15, check=False)
        else:
            process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)


def main(*, label="l45", run_regression=True, configure=None, api_command=None, extension=None,
         fixture_command=None, external_call_counts=None):
    suffix = uuid4().hex[:12]
    stamp = datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y%m%d_%H%M%S")
    output = ROOT / "docs/acceptance_files" / f"{label}_full_{stamp}_{suffix}"
    output.mkdir(parents=True)
    env = dict(os.environ, PYTHONIOENCODING="utf-8", ORDERFLOW_L45_OUTPUT=str(output),
               LANGSMITH_TRACING="false", ORDERFLOW_OBSERVABILITY_ENABLED="0")
    before = student_hashes()
    (output / "student_before.json").write_text(json.dumps(before, indent=2), encoding="utf-8")
    for name, args in [("git_status", ["status", "--porcelain=v1"]), ("index", ["ls-files", "--stage"]),
                       ("head", ["rev-parse", "HEAD"])]:
        (output / (name + ".txt")).write_text(subprocess.run(["git", *args], cwd=ROOT, capture_output=True,
                                                          text=True, check=True).stdout, encoding="utf-8")
    containers, stages, processes, log_handles = [], [], [], []
    code = 1

    def run_stage(name, args, timeout):
        print(json.dumps({"stage": name, "evidence": str(output)}), flush=True)
        with (output / (name + ".txt")).open("w", encoding="utf-8") as log:
            result = subprocess.run([str(PYTHON), "-X", "utf8", *args], cwd=ROOT, env=env,
                                    stdout=log, stderr=subprocess.STDOUT, timeout=timeout)
        passed = re.findall(r"(\d+) passed", (output / (name + ".txt")).read_text(encoding="utf-8"))
        stages.append(dict(stage=name, exit_code=result.returncode, tests_passed=sum(map(int, passed))))
        print(json.dumps(stages[-1]), flush=True)
        if result.returncode:
            raise RuntimeError("stage_failed_" + name)

    try:
        if run_regression:
            run_stage("isolated", ["-m", "pytest", "-q", "test/test_l45_report_service.py"], 60)
            run_stage("model_migration_regression", [str(ROOT / "scripts/run_l45_report_model_acceptance.py")], 150)
        import pymysql
        import redis
        for image in ["mysql:8.0", "redis:7-alpine"]:
            docker("image", "inspect", image, "--format", "{{.Id}}")
        db_name = "orderflow_l45_" + suffix
        mysql_env = dict(env, MYSQL_ROOT_PASSWORD=secrets.token_urlsafe(32), MYSQL_DATABASE=db_name,
                         MYSQL_USER="orderflow_l45", MYSQL_PASSWORD=secrets.token_urlsafe(32))
        mysql_id = docker("run", "--rm", "--detach", "--pull", "never", "--name", "orderflow-l45-mysql-" + suffix,
                          "--publish", "127.0.0.1::3306", "--env", "MYSQL_ROOT_PASSWORD", "--env", "MYSQL_DATABASE",
                          "--env", "MYSQL_USER", "--env", "MYSQL_PASSWORD", "mysql:8.0", env=mysql_env).stdout.strip()
        assert re.fullmatch("[a-f0-9]{64}", mysql_id)
        containers.append(mysql_id)
        redis_id = docker("run", "--rm", "--detach", "--pull", "never", "--name", "orderflow-l45-redis-" + suffix,
                          "--publish", "127.0.0.1::6379", "redis:7-alpine").stdout.strip()
        assert re.fullmatch("[a-f0-9]{64}", redis_id)
        containers.append(redis_id)

        def port(container, target):
            match = re.fullmatch(r"127\.0\.0\.1:(\d+)", docker("port", container, target).stdout.strip())
            assert match
            return int(match[1])

        mysql_port, redis_port = port(mysql_id, "3306/tcp"), port(redis_id, "6379/tcp")
        deadline = monotonic() + 60
        while True:
            try:
                with pymysql.connect(host="127.0.0.1", port=mysql_port, user="orderflow_l45", database=db_name,
                                     password=mysql_env["MYSQL_PASSWORD"], connect_timeout=2, read_timeout=2, write_timeout=2):
                    break
            except pymysql.MySQLError:
                if monotonic() >= deadline:
                    raise TimeoutError("isolated mysql readiness") from None
                sleep(.4)
        broker = f"redis://127.0.0.1:{redis_port}/0"
        assert redis.Redis.from_url(broker, socket_timeout=3).ping()
        env.update(ORDERFLOW_DB_USER="orderflow_l45", ORDERFLOW_DB_PORT=str(mysql_port), ORDERFLOW_DB_HOST="127.0.0.1",
                   ORDERFLOW_DB_NAME=db_name, ORDERFLOW_DB_PASSWORD=mysql_env["MYSQL_PASSWORD"],
                   ORDERFLOW_JWT_SECRET=secrets.token_urlsafe(48), ORDERFLOW_MCP_SECRET_KEY=secrets.token_urlsafe(48),
                   ORDERFLOW_CELERY_BROKER_URL=broker, ORDERFLOW_CELERY_RESULT_BACKEND=f"redis://127.0.0.1:{redis_port}/1",
                   ORDERFLOW_REPORT_QUEUE="l45_reports_" + suffix, ORDERFLOW_REPORT_ROOT=str(output / "runtime_reports"),
                   ORDERFLOW_L45_FIXTURE="1")
        (output / "resources.json").write_text(json.dumps({"database": db_name, "db_user": "orderflow_l45",
            "db_host": "127.0.0.1", "db_port": mysql_port, "broker_port": redis_port,
            "queue": env["ORDERFLOW_REPORT_QUEUE"], "report_root": env["ORDERFLOW_REPORT_ROOT"],
            "container_ids": containers}, indent=2), encoding="utf-8")
        run_stage("fixture_migration", fixture_command or ["-m", "scripts.l45_report_fixture"], 60)
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            api_port = listener.getsockname()[1]
        env["ORDERFLOW_L45_API"] = f"http://127.0.0.1:{api_port}"
        if configure is not None:
            configure(env, output)
        commands = [
            ("api", api_command or ["-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(api_port), "--log-level", "warning"]),
            ("worker", ["-m", "celery", "-A", "app.celery_app:celery_app", "worker", "-P", "solo", "-c", "1",
                        "-Q", env["ORDERFLOW_REPORT_QUEUE"], "--hostname", "l45-" + suffix + "@%h", "--loglevel", "INFO",
                        "--without-gossip", "--without-mingle", "--without-heartbeat"]),
        ]
        for name, args in commands:
            log = (output / (name + ".log")).open("w", encoding="utf-8")
            log_handles.append(log)
            process = subprocess.Popen([str(PYTHON), "-X", "utf8", *args], cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT)
            processes.append((name, process))
        import httpx
        deadline = monotonic() + 40
        while True:
            if any(process.poll() is not None for name, process in processes):
                raise RuntimeError("api_or_worker_startup_failed")
            try:
                ready = httpx.get(env["ORDERFLOW_L45_API"] + "/health", timeout=1, trust_env=False).status_code == 200
            except httpx.HTTPError:
                ready = False
            worker_ready = " ready." in (output / "worker.log").read_text(encoding="utf-8", errors="replace")
            if ready and worker_ready:
                break
            if monotonic() >= deadline:
                raise RuntimeError("api_worker_readiness_timeout")
            sleep(.3)
        (output / "processes.json").write_text(json.dumps({"api_url": env["ORDERFLOW_L45_API"],
            "processes": [{"name": name, "pid": process.pid} for name, process in processes]}, indent=2), encoding="utf-8")
        if extension is not None:
            extension(env, output, run_stage)
        else:
            run_stage("mysql_broker_http_files", ["-m", "pytest", "-q", "-s", "--tb=short", "test/test_l45_report_integration.py"], 240)
        code = 0
    except (OSError, RuntimeError, AssertionError, subprocess.SubprocessError) as error:
        stages.append(dict(stage="blocked_or_failed", error_type=type(error).__name__, error=str(error) if isinstance(error, RuntimeError) else None))
    finally:
        cleanup = []
        for name, process in reversed(processes):
            stop_owned_process(process)
            cleanup.append(dict(process=name, pid=process.pid, stopped=process.poll() is not None))
        for log in log_handles:
            log.close()
        for container in reversed(containers):
            try:
                docker("stop", "--time", "5", container, check=False)
                present = docker("ps", "-aq", "--no-trunc", "--filter", "id=" + container).stdout.strip()
                deadline = monotonic() + 15
                while present and monotonic() < deadline:
                    sleep(.2)
                    present = docker("ps", "-aq", "--no-trunc", "--filter", "id=" + container).stdout.strip()
                cleanup.append(dict(container_id=container, removed=not present))
                if present:
                    code = 1
            except Exception as error:
                cleanup.append(dict(container_id=container, error_type=type(error).__name__))
                code = 1
        reports = (output / "runtime_reports").resolve()
        if reports.is_relative_to(output.resolve()) and reports.is_dir():
            shutil.rmtree(reports)
        after = student_hashes()
        if before != after:
            code = 1
        index = subprocess.run(["git", "ls-files", "--stage"], cwd=ROOT, capture_output=True, text=True, check=True).stdout
        index_unchanged = index == (output / "index.txt").read_text(encoding="utf-8")
        if not index_unchanged:
            code = 1
        summary = dict(exit_code=code, stages=stages, cleanup=cleanup, student_before=before, student_after=after,
                       student_unchanged=before == after, index_unchanged=index_unchanged,
                       tests_passed=sum(stage.get("tests_passed", 0) for stage in stages),
                       external_calls=external_call_counts(output) if external_call_counts else dict(model=0, embedding=0, mcp=0), output=str(output))
        (output / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps(summary, ensure_ascii=False), flush=True)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
