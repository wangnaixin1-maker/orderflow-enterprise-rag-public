"""Add candidate review and immutable Golden Dataset versions."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import mysql


revision = "q56c1e2b4013"
down_revision = "p55c1e2b4012"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "m1_candidate_cases",
        sa.Column("case_id", sa.String(40), primary_key=True),
        sa.Column("organization_id", sa.Integer, sa.ForeignKey("organizations.id"), nullable=False),
        sa.Column("source_feedback_id", sa.String(32), sa.ForeignKey("m1_feedback_reports.feedback_id"), nullable=False),
        sa.Column("created_by", sa.Integer, sa.ForeignKey("users.id"), nullable=False),
        sa.Column("created_at", sa.DateTime, nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("revision", sa.Integer, nullable=False),
        sa.Column("event_version", sa.Integer, nullable=False),
        sa.Column("issue_key", sa.String(64)),
        sa.UniqueConstraint("source_feedback_id", name="uq_candidate_source_feedback"),
        mysql_charset="utf8mb4",
    )
    op.create_index("ix_candidate_issue", "m1_candidate_cases", ["organization_id", "issue_key"])
    op.create_table(
        "m1_candidate_revisions",
        sa.Column("case_id", sa.String(40), sa.ForeignKey("m1_candidate_cases.case_id"), primary_key=True),
        sa.Column("revision", sa.Integer, primary_key=True, autoincrement=False),
        sa.Column("author_id", sa.Integer, sa.ForeignKey("users.id"), nullable=False),
        sa.Column("draft", sa.JSON, nullable=False),
        sa.Column("assessment", sa.JSON, nullable=False),
    )
    op.create_table(
        "m1_candidate_events",
        sa.Column("case_id", sa.String(40), sa.ForeignKey("m1_candidate_cases.case_id"), primary_key=True),
        sa.Column("event_version", sa.Integer, primary_key=True, autoincrement=False),
        sa.Column("revision", sa.Integer, nullable=False),
        sa.Column("actor_id", sa.Integer, sa.ForeignKey("users.id"), nullable=False),
        sa.Column("previous_status", sa.String(20)),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("reason", sa.Text, nullable=False),
        sa.Column("evidence", sa.JSON, nullable=False),
        sa.Column("created_at", sa.DateTime, nullable=False),
        mysql_charset="utf8mb4",
    )
    op.create_table(
        "m1_golden_dataset_versions",
        sa.Column("id", sa.BigInteger, primary_key=True),
        sa.Column("organization_id", sa.Integer, sa.ForeignKey("organizations.id"), nullable=False),
        sa.Column("version", sa.String(32), nullable=False),
        sa.Column("case_id", sa.String(40), nullable=False),
        sa.Column("case_revision", sa.Integer, nullable=False),
        sa.Column("manifest_sha256", sa.String(64), nullable=False),
        sa.Column("manifest_bytes", mysql.MEDIUMBLOB, nullable=False),
        sa.Column("record", sa.JSON, nullable=False),
        sa.UniqueConstraint("organization_id", "version", name="uq_golden_dataset_version"),
        sa.UniqueConstraint("case_id", "case_revision", name="uq_golden_case_revision"),
    )
    op.create_table(
        "m1_golden_dataset_assets",
        sa.Column("organization_id", sa.Integer, sa.ForeignKey("organizations.id"), primary_key=True, autoincrement=False),
        sa.Column("sha256", sa.String(64), primary_key=True),
        sa.Column("data", mysql.MEDIUMBLOB, nullable=False),
    )


def downgrade():
    op.drop_table("m1_golden_dataset_assets")
    op.drop_table("m1_golden_dataset_versions")
    op.drop_table("m1_candidate_events")
    op.drop_table("m1_candidate_revisions")
    op.drop_table("m1_candidate_cases")
