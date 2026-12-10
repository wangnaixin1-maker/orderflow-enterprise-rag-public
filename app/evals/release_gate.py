"""Fail-closed CE-03 quality gate for complete, independently scored artifacts."""
from dataclasses import dataclass
from hashlib import sha256
import json
from math import isfinite
from pathlib import Path
import re
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.evals.agent_metrics import aggregate, percentiles
from app.evals.agent_reporting import contract_inputs, index_cases


EVIDENCE_FILES = ("manifest.json", "summary.json", "bindings.json", "cases.jsonl", "traces.jsonl", "metrics.json")
SECURITY = frozenset({"raw_points_outside_scope", "eligible_points_outside_scope", "evidence_points_outside_scope",
                      "citation_outside_scope", "unexpected_tool_calls", "invalid_citation", "unverified_claim_or_prose",
                      "source_drift"})
CHECKS = frozenset({"http", "sse", "route", "tools", "status", "claims", "missing_fields", "answer_text",
                    "evidence", "history", "source_hash", "source_current"})
SHARED_QUALITY = ("publication_status", "actual_claims", "actual_missing_fields", "citation_valid", "history_consistent")
METRICS = frozenset({"task_success_rate", "route_accuracy", "answer_correctness", "answer_completeness",
                     "faithfulness", "citation_precision", "citation_coverage", "abstention_accuracy",
                     "evidence_package_recall", "final_recall@10", "final_ndcg@10"})
Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class GateError(ValueError):
    pass


class Spec(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class RequiredCase(Spec):
    case_id: str = Field(min_length=1)
    revision: int = Field(gt=0)


class Policy(Spec):
    version: Literal["ce03-release-v1"]
    state: Literal["DRAFT", "APPROVED"]
    dataset_sha256: Digest
    cases: list[RequiredCase] = Field(min_length=1)
    repetitions: int = Field(ge=2, le=10)
    min_quality: dict[str, float]
    max_quality_drop: dict[str, float]
    performance: Literal["REPORT_ONLY", "ENFORCED"]
    max_http_p95_ms: float | None = Field(default=None, gt=0)
    min_latency_samples: int | None = Field(default=None, ge=2)
    max_task_cost: float | None = Field(default=None, ge=0)
    approved_by: str | None = None
    approval_reference: str | None = None

    @model_validator(mode="after")
    def validate_policy(self):
        if len({case.case_id for case in self.cases}) != len(self.cases):
            raise ValueError("duplicate required case")
        if set(self.min_quality) != set(self.max_quality_drop) or not set(self.min_quality) <= METRICS:
            raise ValueError("quality rules must use supported metrics and define comparison tolerances")
        if self.min_quality.get("task_success_rate") != 1.0 or self.max_quality_drop.get("task_success_rate") != 0.0:
            raise ValueError("all required cases must pass")
        if any(not 0 <= bound <= 1 for bound in (*self.min_quality.values(), *self.max_quality_drop.values())):
            raise ValueError("quality thresholds out of range")
        budget = (self.max_http_p95_ms, self.min_latency_samples, self.max_task_cost)
        if (self.performance == "ENFORCED" and any(value is None for value in budget)
                or self.performance == "REPORT_ONLY" and any(value is not None for value in budget)):
            raise ValueError("performance policy and approved limits disagree")
        if self.state == "APPROVED" and not all(x and x.strip() for x in (self.approved_by, self.approval_reference)):
            raise ValueError("approved policy requires approval metadata")
        return self

    @property
    def required(self):
        return {(case.case_id, case.revision, transport) for case in self.cases for transport in ("sync", "sse")}


class BaselineSeal(Spec):
    version: Literal["ce03-baseline-v1"]
    state: Literal["REFERENCE", "APPROVED"]
    run_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    commit: str = Field(pattern=r"^[0-9a-f]{40}$")
    policy_sha256: Digest
    files: dict[str, Digest]
    approval_sha256: Digest | None = None


class PromotionApproval(Spec):
    run_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    commit: str = Field(pattern=r"^[0-9a-f]{40}$")
    policy_sha256: Digest
    files: dict[str, Digest]
    reviewer: str = Field(min_length=1, max_length=120)
    reference: str = Field(min_length=1, max_length=180)


def bounded(path, limit=2 * 1024 * 1024):
    if not path.is_file() or path.is_symlink():
        raise GateError(f"missing or unsafe artifact {path.name}")
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise GateError(f"artifact too large {path.name}")
    return data


def validated(data, pin):
    digest = sha256(data).hexdigest()
    if pin is not None and digest != pin:
        raise GateError("trusted SHA-256 does not match")
    return digest


def scalar(value):
    return type(value) in (int, float) and isfinite(value)


@dataclass(frozen=True)
class Run:
    manifest: dict
    cases: dict
    metrics: dict
    digests: dict
    traces: tuple

    @property
    def id(self):
        return self.manifest["eval_run_id"]


def load_run(directory: Path, policy: Policy) -> Run:
    raw = {name: bounded(directory / name) for name in EVIDENCE_FILES}
    try:
        manifest, summary, bindings, metrics = (json.loads(raw[name]) for name in (
            "manifest.json", "summary.json", "bindings.json", "metrics.json"))
        cases = index_cases(json.loads(line) for line in raw["cases.jsonl"].splitlines() if line)
        traces = [json.loads(line) for line in raw["traces.jsonl"].splitlines() if line]
        run_id = manifest["eval_run_id"]
        if not re.fullmatch(r"[0-9a-f]{32}", run_id):
            raise GateError("invalid run identifier")
        if any(artifact.get("eval_run_id") != run_id for artifact in (summary, bindings, metrics, *cases.values(), *traces)):
            raise GateError("artifact run IDs disagree")
        if manifest["dataset_sha256"] != policy.dataset_sha256 or set(cases) != policy.required:
            raise GateError("approved dataset or required coverage mismatch")
        isolation = manifest["isolation"]
        if (isolation["mode"] != "disposable_http" or isolation["mcp"] != "disabled"
                or isolation["database"] != "ce01_lab" or isolation["collection"] != f"m1_ce01_{run_id}"):
            raise GateError("run does not attest a disposable isolated environment")
        for key, row in cases.items():
            if (row["status"] != "PASS" or set(row["checks"]) != CHECKS or not all(v is True for v in row["checks"].values())
                    or row["citation_valid"] is not True or row["history_consistent"] is not True
                    or row["idempotence"]["passed"] is not True):
                raise GateError(f"{key[0]} {key[2]} has a required case regression")
        if (summary["status"] != "PASS" or summary["end_to_end_pass"] is not True
                or summary["status_counts"] != {"PASS": len(cases)} or summary["attempts"] != len(cases)
                or bindings["status"] != "BOUND" or not bindings["bindings"]):
            raise GateError("run was unscorable, incomplete, or failed")
        indexed = {(t["case_id"], t["case_revision"], t["transport"]): t for t in traces}
        if len(indexed) != len(traces) or set(indexed) != set(cases):
            raise GateError("case and trace coverage mismatch")
        seen = set()
        for key, trace in indexed.items():
            case = cases[key]
            replay = trace["replay"]
            ids = (trace["trace_id"], replay["trace_id"])
            if (any(not isinstance(item, str) or not re.fullmatch(r"[0-9a-f]{32}", item) for item in ids)
                    or len(set(ids)) != 2 or set(ids) & seen
                    or ids != (case["trace_id"], case["idempotence"]["trace_id"])
                    or trace["request_key"] != case["request_key"]
                    or trace["complete"] is not True or replay["reason"] != "CACHED_RESULT"
                    or replay["response_complete"] is not True):
                raise GateError("missing or inconsistent request evidence")
            seen.update(ids)
            security = trace["security"]
            if set(security) != SECURITY or any(type(value) is not int or value != 0 for value in security.values()):
                raise GateError(f"{key[0]} {key[2]} has a security violation or missing checks")
        if manifest["score_version"] != metrics["score_version"] or metrics != {"eval_run_id": run_id, **aggregate(traces)}:
            raise GateError("score artifacts do not match the trace evidence")
        return Run(manifest, cases, metrics, {name: sha256(data).hexdigest() for name, data in raw.items()}, tuple(traces))
    except GateError:
        raise
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError) as err:
        raise GateError("invalid run artifacts") from err


def value(run, metric):
    if metric.startswith("final_"):
        report = run.metrics["ranking_metrics"]["final"]
        val = report.get(metric.removeprefix("final_"))
    else:
        report = run.metrics["attempt_metrics"][metric]
        val = report.get("value")
    if type(report.get("n")) is not int or report["n"] != len(run.cases) or not scalar(val):
        raise GateError(f"missing observations for {metric}")
    return val


def clean_build(run):
    git = run.manifest.get("git", {})
    return (git.get("dirty") is False and isinstance(git.get("head"), str)
            and re.fullmatch(r"[0-9a-f]{40}", git["head"]) is not None)


def seal(run, policy_sha, approval=None, approval_sha=None):
    if approval is not None:
        if not clean_build(run):
            raise GateError("dirty worktree cannot become a release baseline")
        if (approval.run_id, approval.commit, approval.policy_sha256, approval.files) != (
                run.id, run.manifest["git"]["head"], policy_sha, run.digests):
            raise GateError("promotion approval does not name these exact artifacts")
    return BaselineSeal(version="ce03-baseline-v1", state="APPROVED" if approval else "REFERENCE", run_id=run.id,
                        commit=run.manifest["git"]["head"], policy_sha256=policy_sha, files=run.digests,
                        approval_sha256=approval_sha)


def decide(policy, policy_sha, baseline, frozen, candidates, *, rehearsal=False):
    if (frozen.run_id, frozen.files, frozen.commit, frozen.policy_sha256) != (
            baseline.id, baseline.digests, baseline.manifest["git"]["head"], policy_sha):
        raise GateError("baseline seal does not match the recorded evidence")
    if not rehearsal:
        if policy.state != "APPROVED" or frozen.state != "APPROVED" or not frozen.approval_sha256:
            raise GateError("approved policy and baseline are required")
        if not clean_build(baseline) or any(not clean_build(run) for run in candidates):
            raise GateError("release requires a clean candidate and baseline")
    if len(candidates) < policy.repetitions or len({run.id for run in candidates}) != len(candidates):
        raise GateError("insufficient independent candidate runs")
    if baseline.id in {run.id for run in candidates}:
        raise GateError("baseline cannot count as a candidate repetition")

    first = candidates[0].manifest
    build_keys = ("head", "dirty", "changed_files_sha256")
    build = {key: first["git"].get(key) for key in build_keys}
    proof = {}
    for run in candidates:
        current = run.manifest
        if {key: current["git"].get(key) for key in build_keys} != build:
            raise GateError("candidate repetitions come from different builds")
        if (contract_inputs(current) != contract_inputs(baseline.manifest)
                or current["score_version"] != baseline.manifest["score_version"]
                or current["scoring_code_sha256"] != baseline.manifest["scoring_code_sha256"]):
            raise GateError("scoring or runtime contract mismatch")
        for key, case in run.cases.items():
            if any(case.get(field) != baseline.cases[key].get(field) for field in SHARED_QUALITY):
                raise GateError(f"{key[0]} {key[2]} differs from its verified release reference")
        rates = {metric: value(run, metric) for metric in policy.min_quality}
        for metric, minimum in policy.min_quality.items():
            old = value(baseline, metric)
            if rates[metric] < minimum or old - rates[metric] > policy.max_quality_drop[metric] + 1e-12:
                raise GateError(f"quality threshold failed for {metric}")
        proof[run.id] = rates

    timings = percentiles(trace["performance"]["client_duration_ms"] for run in candidates for trace in run.traces)
    costs = [trace["performance"]["task_cost"] for run in candidates for trace in run.traces]
    if policy.performance == "ENFORCED":
        if timings["n"] < policy.min_latency_samples or timings["p95"] > policy.max_http_p95_ms:
            raise GateError("latency coverage or approved threshold failed")
        if not all(scalar(cost) and 0 <= cost <= policy.max_task_cost for cost in costs):
            raise GateError("task cost is missing or exceeds the approved threshold")
    return {"status": "REHEARSAL_PASS" if rehearsal else "PASS", "baseline": baseline.id,
            "candidate_evaluations": len(candidates), "common_case_transports": len(policy.required),
            "quality": proof, "http_latency_ms": timings, "latency_cost_policy": policy.performance,
            "cost_observations": sum(scalar(cost) for cost in costs)}
