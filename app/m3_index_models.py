"""Additive M3 lifecycle records; legacy tasks do not use them."""

from sqlalchemy import JSON, Column, DateTime, ForeignKey, Index, Integer, String, UniqueConstraint

from app.models import Bass


class IndexRequest(Bass):
    __tablename__ = "m3_index_requests"
    __table_args__ = (
        UniqueConstraint("version_id", "intent_key", name="uq_m3_version_intent"),
        Index("ix_m3_request_version", "version_id", "id"),
    )

    id = Column(Integer, primary_key=True)
    version_id = Column(Integer, ForeignKey("document_versions.id"), nullable=False)
    source_id = Column(Integer, ForeignKey("document_processing_runs.id"), nullable=False)
    source_path = Column(String(500), nullable=False)
    source_sha256 = Column(String(64), nullable=False)
    intent_key = Column(String(64), nullable=False)
    profile = Column(JSON, nullable=False)
    profile_sha256 = Column(String(64), nullable=False)
    policy = Column(JSON, nullable=False)
    state = Column(String(20), nullable=False)
    current_run_id = Column(Integer, ForeignKey("document_index_runs.id"), nullable=True)


class IndexDispatch(Bass):
    __tablename__ = "m3_index_dispatches"
    __table_args__ = (
        UniqueConstraint("request_id", "attempt", name="uq_m3_request_attempt"),
        Index("ix_m3_dispatch_due", "state", "due_at", "run_id"),
        Index("ix_m3_dispatch_lease", "state", "lease_until", "run_id"),
    )

    run_id = Column(Integer, ForeignKey("document_index_runs.id"), primary_key=True, autoincrement=False)
    request_id = Column(Integer, ForeignKey("m3_index_requests.id"), nullable=False)
    attempt = Column(Integer, nullable=False)
    state = Column(String(20), nullable=False)
    send_count = Column(Integer, nullable=False)
    send_token = Column(String(32), nullable=True)
    due_at = Column(DateTime, nullable=True)
    execution_token = Column(String(32), nullable=True)
    lease_until = Column(DateTime, nullable=True)
    last_error = Column(String(48), nullable=True)


class IndexManifest(Bass):
    __tablename__ = "m3_index_manifests"

    run_id = Column(Integer, ForeignKey("document_index_runs.id"), primary_key=True, autoincrement=False)
    manifest = Column(JSON, nullable=False)
    sha256 = Column(String(64), nullable=False)
    verified_at = Column(DateTime, nullable=True)


class IndexPublication(Bass):
    __tablename__ = "m3_index_publications"

    version_id = Column(Integer, ForeignKey("document_versions.id"), primary_key=True, autoincrement=False)
    run_id = Column(Integer, ForeignKey("m3_index_manifests.run_id"), nullable=False)
    manifest_sha256 = Column(String(64), nullable=False)


class IndexDisabledDocument(Bass):
    __tablename__ = "m3_index_disabled_documents"

    document_id = Column(Integer, ForeignKey("documents.id"), primary_key=True, autoincrement=False)
    actor_user_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    disabled_at = Column(DateTime, nullable=False)


class IndexDisabledGeneration(Bass):
    __tablename__ = "m3_index_disabled_generations"

    run_id = Column(Integer, ForeignKey("document_index_runs.id"), primary_key=True, autoincrement=False)
    actor_user_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    disabled_at = Column(DateTime, nullable=False)
