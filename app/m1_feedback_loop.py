"""Generate and read sealed feedback loop reports through the existing M1 admin scope."""

from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
import json
from pathlib import Path
from typing import Annotated, Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import JSONResponse, PlainTextResponse
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator
from sqlalchemy.orm import Session

from app.evals.feedback_loop_metrics import build_metrics
from app.evals.feedback_loop_sources import DATA_CLASSES, RUN_ID, database_snapshot, replay_snapshot
from app.evals.replay_binding import digest, json_bytes
from app.m1_access import not_found, require_document, require_organization_admin
from app.m1_feedback import FeedbackRoute


ROOT = Path(__file__).resolve().parents[1]
SCHEMA_VERSION = "ce04-05-feedback-loop-v1"
METRIC_VERSION = "ce04-05-metrics-v1"


@dataclass(frozen=True)
class FeedbackLoopStorage:
    report_root: Path
    replay_root: Path
    business_source_class: str = "UNKNOWN"

    def __post_init__(self):
        reports, runs = self.report_root.resolve(), self.replay_root.resolve()
        if (reports.is_relative_to(ROOT) or runs.is_relative_to(ROOT) or reports.is_relative_to(runs)
                or runs.is_relative_to(reports) or self.business_source_class not in DATA_CLASSES):
            raise ValueError("feedback loop requires separate controlled report and replay roots outside the worktree")
        object.__setattr__(self, "report_root", reports)
        object.__setattr__(self, "replay_root", runs)


class ReportFilters(BaseModel):
    model_config = ConfigDict(extra="forbid")

    start_at: AwareDatetime | None = None
    end_at: AwareDatetime | None = None
    dataset_version: str | None = Field(default=None, pattern=r"^ce01-\d{4}-\d{2}-\d{2}\.[1-9][0-9]{0,5}$")
    case_id: str | None = Field(default=None, pattern=r"^(?:F02-PARTIAL|CE04-[a-f0-9]{32})$")
    feedback_id: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")

    @model_validator(mode="after")
    def check_period(self):
        if self.start_at and self.end_at and self.start_at >= self.end_at:
            raise ValueError("end_at must be later than start_at")
        return self


class ReportQuery(ReportFilters):
    organization_id: int


def _organization_directory(root, org_id):
    path = root / str(org_id)
    if path.is_symlink() or path.resolve().parent != root:
        raise not_found()
    return path


def _report_path(root, org_id, report_id):
    if not RUN_ID.fullmatch(report_id):
        raise not_found()
    organization = _organization_directory(root, org_id)
    path = organization / report_id
    if path.is_symlink() or path.resolve().parent != organization:
        raise not_found()
    return path


def _write_once(path, raw):
    with path.open("xb") as handle:
        handle.write(raw)


def _save(storage, org_id, report, documents):
    path = _report_path(storage.report_root, org_id, report["report_id"])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.mkdir()
    payload = json_bytes({"report": report, "document_ids": documents})
    _write_once(path / "snapshot.json", payload)
    _write_once(path / "report.md", _markdown(report).encode("utf-8"))
    _write_once(path / "snapshot.sha256", (digest(payload) + "\n").encode("ascii"))


def _read(storage, org_id, report_id):
    path = _report_path(storage.report_root, org_id, report_id)
    try:
        raw = (path / "snapshot.json").read_bytes()
        if digest(raw) != (path / "snapshot.sha256").read_text(encoding="ascii").strip():
            raise ValueError("report digest mismatch")
        payload = json.loads(raw)
        report = payload["report"]
        if (report["organization_id"] != org_id or report["report_id"] != report_id
                or report["report_schema_version"] != SCHEMA_VERSION):
            raise ValueError("report scope or schema mismatch")
        material = {key: value for key, value in report.items()
                    if key not in {"report_id", "content_sha256", "generated_at", "data_snapshot_at"}}
        if digest(json_bytes(material)) != report["content_sha256"]:
            raise ValueError("report metric snapshot digest mismatch")
        markdown = (path / "report.md").read_text(encoding="utf-8")
        if markdown != _markdown(report):
            raise ValueError("rendered report mismatch")
        return report, markdown, payload["document_ids"]
    except FileNotFoundError:
        raise not_found() from None
    except (OSError, ValueError, TypeError, KeyError):
        raise HTTPException(409, "REPORT_INTEGRITY_ERROR") from None


def _as_rate(metric):
    value = f"{metric['rate']:.2%}" if metric["rate"] is not None else "N/A"
    return f"{value} ({metric['numerator']}/{metric['denominator']})"


def _markdown(report):
    f, p, r = (report[key] for key in ("feedback", "promotion", "regression"))
    trace = report["traceability"]
    summary = {
        "反馈记录": f["feedback_total"], "独立问题": f["feedback_unique_issue_count"],
        "审核通过率": _as_rate(f["review_approved_rate"]), "正式晋升 Case": p["promoted_case_total"],
        "回归批次": r["regression_run_total"], "回归通过率": _as_rate(r["pass_rate"]),
        "已验证修复的独立 Case": r["verified_repair_count"], "冻结旧用例退化": r["old_case_regression_count"],
    }
    lines = ["# CE-04-05 反馈闭环报告", "", f"报告 `{report['report_id']}` · 组织 `{report['organization_id']}`",
             f"快照 `{report['data_snapshot_at']}` · 生成于 `{report['generated_at']}`",
             f"统计范围 `{report['reporting_period']['start_at'] or 'ALL'}` 至 `{report['reporting_period']['end_at'] or 'ALL'}`",
             f"数据快照摘要 `{report['content_sha256']}`", "", "## 概览", ""]
    lines.extend(f"- {label} {value}" for label, value in summary.items())
    lines += ["", "## 反馈与人工审核", "",
              f"- 重复反馈 {f['feedback_duplicate_count']} · 待审核 {f['pending_review_count']} · 待补充 {f['needs_info_count']}",
              f"- 未完整定位请求或 Trace {f['feedback_unlinked_count']} · 审核事件 {f['review_event_total']}",
              f"- 审核耗时中位数（秒） `{json.dumps(f['review_duration_seconds'], sort_keys=True)}`"]
    for key, label in (("status", "状态"), ("types", "类型"), ("data_class", "来源分类"), ("review_events", "审核事件类型")):
        lines.append(f"- {label} `{json.dumps(f[key], sort_keys=True)}`")
    lines += ["", "## 候选和正式晋升", "",
              f"- 候选 {p['candidate_case_total']} · 当前修订获批 {p['candidate_case_approved']} · 拒绝 {p['candidate_case_rejected']} · 阻断 {p['candidate_case_blocked']}",
              f"- 正式 Case 修订 {p['promoted_case_revision_total']} · Dataset 修订 {p['dataset_revision_total']} · 来源反馈 {p['source_feedback_total']}",
              f"- 未晋升分布（相对本报告窗口） `{json.dumps(p['unpromoted_reasons'], sort_keys=True)}`"]
    for stage in ("feedback", "accepted", "candidate", "approved", "promoted"):
        lines.append(f"- 漏斗 `{stage}` {_as_rate(p['funnel'][stage])}")
    lines += ["", "## 回归与修复", "",
              f"- 用例运行 {r['regression_case_run_total']} · 独立 Case {r['regression_case_total']} · 已观察到运行 Trace 的独立 Case {r['runner_independent_case_count']}",
              f"- 执行状态 `{json.dumps(r['execution_status'], sort_keys=True)}`",
              f"- 可比 {r['comparable_count']} · 不可比 {r['regression_not_comparable_count']} · 初始基线 {r['initial_baseline_count']}",
              f"- 可比运行转换 `{json.dumps(r['transitions'], sort_keys=True)}`", "", "## 关联记录", ""]
    for row in trace["feedback"]:
        current = row["latest_replay"]
        lines.append(f"- Feedback [`{row['feedback_id']}`]({row['review_history_url']}) · 问题 `{row['issue_id']}` · "
                     f"Case {', '.join(row['case_ids']) or 'UNLINKED'} · 最近回归 {current['status'] if current else 'UNLINKED'}")
    for row in trace["dataset_versions"]:
        lines.append(f"- Dataset [`{row['dataset_version']}`]({row['manifest_url']}) · Case `{row['promoted_case_id']}@{row['promoted_case_revision']}` · `{row['manifest_hash']}`")
    for row in trace["replay_cases"]:
        case = row["selection"]
        comparison = row["comparison"]
        lines.append(f"- 回归 `{row['regression_run_id']}` · `{case['case_id']}@{case['case_revision']}` · `{case['dataset_version']}` · "
                     f"`{row['status']} / {comparison['regression_status']}` · `{row['link_status']}`")
        lines.append(f"  - Before `{row['before_eval_run_id'] or 'UNAVAILABLE'}` · After `{row['after_eval_run_id'] or 'NOT_RUN'}`")
        if comparison.get("quality_deltas") is not None:
            lines.append(f"  - 适用质量指标差额 `{json.dumps(comparison['quality_deltas'], sort_keys=True)}`")
    gaps = Counter(item["kind"] for item in report["data_gaps"])
    lines += ["", "## 数据缺口", "", f"- 缺口分布 `{json.dumps(dict(gaps), sort_keys=True)}`", ""]
    return "\n".join(lines)


def build_feedback_loop_router(engine, storage, authenticate):
    router = APIRouter(route_class=FeedbackRoute)
    route = "/m1/organizations/{org_id}/feedback-loop-reports"
    snapshot_engine = engine.execution_options(isolation_level="REPEATABLE READ")
    headers = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}

    @router.post(route, status_code=201)
    def generate(org_id: int, filters: ReportFilters, actor: int = Depends(authenticate)):
        gaps = []
        with Session(snapshot_engine) as session, session.begin():
            org = require_organization_admin(session, actor, org_id)
            snapshot_at = datetime.now(timezone.utc)
            query = ReportQuery(organization_id=org.id, **filters.model_dump())
            database = database_snapshot(session, org, actor, storage.business_source_class, gaps)
            if query.feedback_id is not None and query.feedback_id not in database[0]:
                raise not_found()
        replay = replay_snapshot(ROOT, storage.replay_root, org_id, snapshot_at, gaps)
        metrics, documents = build_metrics(query, database, replay, gaps)
        payload = {"organization_id": org_id, "reporting_period": filters.model_dump(mode="json"),
                   "dataset_versions": sorted({row["dataset_version"] for row in metrics["traceability"]["dataset_versions"]}
                                              | {row["selection"]["dataset_version"] for row in metrics["traceability"]["replay_cases"]}),
                   "report_schema_version": SCHEMA_VERSION, "metrics_definition_version": METRIC_VERSION, **metrics}
        report = {**payload, "content_sha256": digest(json_bytes(payload)), "report_id": uuid4().hex,
                  "data_snapshot_at": snapshot_at.isoformat(), "generated_at": datetime.now(timezone.utc).isoformat()}
        try:
            with Session(engine) as session:
                org = require_organization_admin(session, actor, org_id)
                for document_id in documents:
                    require_document(session, org, actor, document_id)
                _save(storage, org_id, report, documents)
        except OSError:
            raise HTTPException(503, "REPORT_NOT_SAVED") from None
        return JSONResponse(report, status_code=201, headers=headers)

    @router.get(route + "/{report_id}")
    def detail(org_id: int, report_id: str, format: Annotated[Literal["json", "markdown"], Query()] = "json",
               actor: int = Depends(authenticate)):
        with Session(engine) as session:
            org = require_organization_admin(session, actor, org_id)
            report, markdown, documents = _read(storage, org.id, report_id)
            for document_id in documents:
                require_document(session, org, actor, document_id)
        if format == "markdown":
            return PlainTextResponse(markdown, media_type="text/markdown", headers=headers)
        return JSONResponse(report, headers=headers)

    return router
