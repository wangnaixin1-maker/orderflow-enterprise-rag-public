"""Small, scrubbed per-run evidence artifacts. The case journal is append-only."""
from collections import Counter
from datetime import datetime, timezone
from hashlib import file_digest, sha256
import json
import os
from pathlib import Path
import subprocess

from app.evals.agent_metrics import aggregate
from app.evals.agent_reporting import compare


def git_metadata(root):
    env = {**os.environ, "GIT_OPTIONAL_LOCKS": "0"}

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=root, env=env, stderr=subprocess.DEVNULL)

    status = git("status", "--porcelain=v1", "-z", "--untracked-files=all")
    tracked = git("diff", "--binary", "HEAD")
    changed = sorted(set(git("diff", "--name-only", "-z", "HEAD").split(b"\0")
                         + git("ls-files", "--others", "--exclude-standard", "-z").split(b"\0")) - {b""})
    identity = sha256()
    for name in changed:
        path = root / name.decode("utf-8")
        identity.update(name + b"\0")
        if path.is_file():
            with path.open("rb") as stream:
                identity.update(file_digest(stream, "sha256").digest())
        else:
            identity.update(b"MISSING")
    return {"head": git("rev-parse", "HEAD").decode().strip(), "branch": git("branch", "--show-current").decode().strip(),
            "dirty": bool(status), "status_sha256": sha256(status).hexdigest(),
            "tracked_diff_sha256": sha256(tracked).hexdigest(), "changed_files_sha256": identity.hexdigest()}


class Artifacts:
    def __init__(self, directory, run_id, metadata):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=False)
        self.run_id = run_id
        self.metadata = {"eval_run_id": run_id, "started_at": datetime.now(timezone.utc).isoformat(), **metadata}
        self.rows = []
        self.observations = []
        if self.metadata.get("score_version"):
            (self.directory / "traces.jsonl").touch(exist_ok=False)
        self.write("manifest.json", self.metadata)
        self.write("bindings.json", {"eval_run_id": run_id, "status": "UNBOUND", "bindings": []})
        (self.directory / "cases.jsonl").touch(exist_ok=False)

    def write(self, name, data):
        path = self.directory / name
        scratch = path.with_suffix(path.suffix + ".tmp")
        scratch.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        scratch.replace(path)

    def save_binding(self, binding):
        self.write("bindings.json", {"eval_run_id": self.run_id, "status": "BOUND", "bindings": [binding.wire()]})

    def append(self, row):
        row = {"eval_run_id": self.run_id, "dataset_version": self.metadata.get("dataset_version"),
               "git_head": self.metadata["git"]["head"], **row}
        with (self.directory / "cases.jsonl").open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(row, ensure_ascii=False) + "\n")
        self.rows.append(row)

    def observe(self, observation):
        entry = {"eval_run_id": self.run_id, **observation}
        with (self.directory / "traces.jsonl").open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(entry, ensure_ascii=False, allow_nan=False) + "\n")
        self.observations.append(entry)

    def finish(self, *, problem=None, stage=None, blocked_status="INFRA_ERROR", reference=None):
        counts = Counter(row["status"] for row in self.rows)
        if counts["FAIL"]:
            state = "FAIL"
        elif problem:
            state = blocked_status
        elif counts["INFRA_ERROR"]:
            state = "INFRA_ERROR"
        elif len(self.rows) != 2 or counts["UNSCORABLE"]:
            state = "UNSCORABLE"
        else:
            state = "PASS"
        self.metadata["finished_at"] = datetime.now(timezone.utc).isoformat()
        self.write("manifest.json", self.metadata)
        self.write("summary.json", {"eval_run_id": self.run_id, "status": state, "attempts": len(self.rows),
                                    "status_counts": dict(counts), "problem": problem, "failed_stage": stage,
                                    "end_to_end_pass": state == "PASS"})
        stage_name = "CE-02" if self.metadata.get("score_version") else "CE-01"
        metrics = None
        if stage_name == "CE-02":
            metrics = {"eval_run_id": self.run_id, **aggregate(self.observations)}
            self.write("metrics.json", metrics)
        comparison = compare(self.run_id, self.metadata, self.rows, metrics, reference)
        self.write("comparison.json", comparison)
        lines = [f"# {stage_name} Evaluation Run", "", f"- Run ID {self.run_id}", f"- Status {state}",
                 f"- Recorded transports {len(self.rows)}", f"- Comparison {comparison['status']}"]
        if stage_name == "CE-02":
            lines.append(f"- Complete initial traces {sum(row['complete'] for row in self.observations)}")
        if problem:
            lines.append(f"- Failed stage {stage} ({problem})")
        lines.extend(f"- {row['case_id']} {row['transport']} {row['status']}" for row in self.rows)
        (self.directory / "report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
        return state
