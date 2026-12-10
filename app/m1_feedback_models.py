"""Storage for M1 feedback and the trace that committed an answer."""

import sqlalchemy as sa
from sqlalchemy.dialects import mysql

from app.models import Bass


class FeedbackTraceLink(Bass):
    __tablename__ = "m1_feedback_trace_links"
    __table_args__ = {"mysql_charset": "utf8mb4"}

    run_id = sa.Column(sa.Integer, sa.ForeignKey("ai_runs.id"), primary_key=True, autoincrement=False)
    trace_id = sa.Column(sa.String(32), nullable=False, unique=True)


class FeedbackReport(Bass):
    __tablename__ = "m1_feedback_reports"
    __table_args__ = (
        sa.Index("ix_m1_feedback_dedupe", "organization_id", "reporter_user_id", "duplicate_key"),
        sa.Index("ix_m1_feedback_review_queue", "organization_id", "review_status", "created_at", "feedback_id"),
        {"mysql_charset": "utf8mb4"},
    )

    feedback_id = sa.Column(sa.String(32), primary_key=True)
    organization_id = sa.Column(sa.Integer, sa.ForeignKey("organizations.id"), nullable=False)
    reporter_user_id = sa.Column(sa.Integer, sa.ForeignKey("users.id"), nullable=False)
    source = sa.Column(sa.String(16), nullable=False)
    feedback_type = sa.Column(sa.String(24), nullable=False)
    description = sa.Column(sa.Text, nullable=False)
    conversation_id = sa.Column(sa.Integer, sa.ForeignKey("ai_conversations.id"))
    request_id = sa.Column(sa.String(36))
    linked_run_id = sa.Column(sa.Integer, sa.ForeignKey("ai_runs.id"))
    answer_message_id = sa.Column(sa.Integer, sa.ForeignKey("ai_messages.id"))
    reported_trace_id = sa.Column(sa.String(32))
    trace_id = sa.Column(sa.String(32), sa.ForeignKey("m1_feedback_trace_links.trace_id"))
    eval_run_id = sa.Column(sa.String(32))
    case_id = sa.Column(sa.String(128))
    link_status = sa.Column(sa.String(24), nullable=False)
    review_status = sa.Column(sa.String(16), nullable=False, server_default="NEW")
    duplicate_key = sa.Column(sa.String(64), nullable=False)
    duplicate_of_id = sa.Column(sa.String(32), sa.ForeignKey("m1_feedback_reports.feedback_id"))
    created_at = sa.Column(sa.DateTime, nullable=False)


class FeedbackReviewContext(Bass):
    __tablename__ = "m1_feedback_review_contexts"
    __table_args__ = {"mysql_charset": "utf8mb4"}

    run_id = sa.Column(sa.Integer, sa.ForeignKey("ai_runs.id"), primary_key=True, autoincrement=False)
    snapshot = sa.Column(sa.JSON, nullable=False)


class FeedbackReviewEvent(Bass):
    __tablename__ = "m1_feedback_review_events"
    __table_args__ = (
        sa.UniqueConstraint("feedback_id", "version", name="uq_m1_feedback_event_version"),
        {"mysql_charset": "utf8mb4"},
    )

    audit_event_id = sa.Column(sa.BigInteger, primary_key=True)
    feedback_id = sa.Column(sa.String(32), sa.ForeignKey("m1_feedback_reports.feedback_id"), nullable=False)
    organization_id = sa.Column(sa.Integer, sa.ForeignKey("organizations.id"), nullable=False)
    version = sa.Column(sa.Integer, nullable=False)
    event_type = sa.Column(sa.String(24), nullable=False)
    previous_status = sa.Column(sa.String(16), nullable=False)
    new_status = sa.Column(sa.String(16), nullable=False)
    reviewer_id = sa.Column(sa.Integer, sa.ForeignKey("users.id"), nullable=False)
    review_reason = sa.Column(sa.Text, nullable=False)
    classification = sa.Column(sa.String(24), nullable=False)
    evidence_references = sa.Column(sa.JSON, nullable=False)
    duplicate_of_feedback_id = sa.Column(sa.String(32), sa.ForeignKey("m1_feedback_reports.feedback_id"))
    request_id = sa.Column(sa.String(36))
    created_at = sa.Column(sa.DateTime().with_variant(mysql.DATETIME(fsp=6), "mysql", "mariadb"), nullable=False)


@sa.event.listens_for(FeedbackReviewEvent, "before_update")
@sa.event.listens_for(FeedbackReviewEvent, "before_delete")
def _protect_review_event(*_):
    raise ValueError("feedback review events are append-only")
