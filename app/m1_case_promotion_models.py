"""Candidate revisions, independent decisions, and immutable dataset assets."""

import sqlalchemy as sa
from sqlalchemy.dialects import mysql

from app.models import Bass


class CandidateCase(Bass):
    __tablename__ = "m1_candidate_cases"
    __table_args__ = (
        sa.UniqueConstraint("source_feedback_id", name="uq_candidate_source_feedback"),
        sa.Index("ix_candidate_issue", "organization_id", "issue_key"),
        {"mysql_charset": "utf8mb4"},
    )

    case_id = sa.Column(sa.String(40), primary_key=True)
    organization_id = sa.Column(sa.Integer, sa.ForeignKey("organizations.id"), nullable=False)
    source_feedback_id = sa.Column(sa.String(32), sa.ForeignKey("m1_feedback_reports.feedback_id"), nullable=False)
    created_by = sa.Column(sa.Integer, sa.ForeignKey("users.id"), nullable=False)
    created_at = sa.Column(sa.DateTime, nullable=False)
    status = sa.Column(sa.String(20), nullable=False)
    revision = sa.Column(sa.Integer, nullable=False)
    event_version = sa.Column(sa.Integer, nullable=False)
    issue_key = sa.Column(sa.String(64))


class CandidateRevision(Bass):
    __tablename__ = "m1_candidate_revisions"

    case_id = sa.Column(sa.String(40), sa.ForeignKey("m1_candidate_cases.case_id"), primary_key=True)
    revision = sa.Column(sa.Integer, primary_key=True, autoincrement=False)
    author_id = sa.Column(sa.Integer, sa.ForeignKey("users.id"), nullable=False)
    draft = sa.Column(sa.JSON, nullable=False)
    assessment = sa.Column(sa.JSON, nullable=False)


class CandidateEvent(Bass):
    __tablename__ = "m1_candidate_events"

    case_id = sa.Column(sa.String(40), sa.ForeignKey("m1_candidate_cases.case_id"), primary_key=True)
    event_version = sa.Column(sa.Integer, primary_key=True, autoincrement=False)
    revision = sa.Column(sa.Integer, nullable=False)
    actor_id = sa.Column(sa.Integer, sa.ForeignKey("users.id"), nullable=False)
    previous_status = sa.Column(sa.String(20))
    status = sa.Column(sa.String(20), nullable=False)
    reason = sa.Column(sa.Text, nullable=False)
    evidence = sa.Column(sa.JSON, nullable=False)
    created_at = sa.Column(sa.DateTime, nullable=False)


class DatasetVersion(Bass):
    __tablename__ = "m1_golden_dataset_versions"
    __table_args__ = (
        sa.UniqueConstraint("organization_id", "version", name="uq_golden_dataset_version"),
        sa.UniqueConstraint("case_id", "case_revision", name="uq_golden_case_revision"),
    )

    id = sa.Column(sa.BigInteger, primary_key=True)
    organization_id = sa.Column(sa.Integer, sa.ForeignKey("organizations.id"), nullable=False)
    version = sa.Column(sa.String(32), nullable=False)
    case_id = sa.Column(sa.String(40), nullable=False)
    case_revision = sa.Column(sa.Integer, nullable=False)
    manifest_sha256 = sa.Column(sa.String(64), nullable=False)
    manifest_bytes = sa.Column(sa.LargeBinary().with_variant(mysql.MEDIUMBLOB(), "mysql", "mariadb"), nullable=False)
    record = sa.Column(sa.JSON, nullable=False)


class DatasetAsset(Bass):
    __tablename__ = "m1_golden_dataset_assets"

    organization_id = sa.Column(sa.Integer, sa.ForeignKey("organizations.id"), primary_key=True, autoincrement=False)
    sha256 = sa.Column(sa.String(64), primary_key=True)
    data = sa.Column(sa.LargeBinary().with_variant(mysql.MEDIUMBLOB(), "mysql", "mariadb"), nullable=False)


def _immutable(*_):
    raise ValueError("candidate history and published dataset records are immutable")


for model in (CandidateRevision, CandidateEvent, DatasetVersion, DatasetAsset):
    sa.event.listen(model, "before_update", _immutable)
    sa.event.listen(model, "before_delete", _immutable)
