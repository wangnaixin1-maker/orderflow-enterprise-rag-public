from sqlalchemy import Integer, String,Numeric,ForeignKey,Boolean,text

from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
from decimal import Decimal
from sqlalchemy import Index, UniqueConstraint
from datetime import datetime, timezone

from sqlalchemy import DateTime, JSON, Text
from sqlalchemy.dialects.mysql import DATETIME
from sqlalchemy.types import TypeDecorator
class Bass(DeclarativeBase):
    pass
class Product(Bass):
    __tablename__ = "products"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    sku:Mapped[str]=mapped_column(String(32),nullable=False,unique=True)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    price: Mapped[Decimal] = mapped_column(Numeric(10, 2), nullable=False)
    stock:Mapped[int]=mapped_column(Integer,nullable=False)
    is_active: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        server_default=text("1"),
    )

class InventoryMovement(Bass):
    __tablename__ = "inventory_movements"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    product_id:Mapped[int]=mapped_column(Integer,ForeignKey("products.id"),nullable=False)
    change_quantity:Mapped[int]=mapped_column(Integer,nullable=False)
    reason:Mapped[str]=mapped_column(String(100),nullable=False)
class User(Bass):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    username:Mapped[str]=mapped_column(String(50),nullable=False,unique=True)
    hashed_password:Mapped[str]=mapped_column(String(255),nullable=False)
    role:Mapped[str]=mapped_column(String(20),nullable=False,server_default="employee")
class Order(Bass):
    __tablename__ = "orders"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id:Mapped[int]=mapped_column(Integer, ForeignKey("users.id"),nullable=False)
    status:Mapped[str]=mapped_column(String(20),nullable=False,server_default="PENDING")
    total_amount:Mapped[Decimal]=mapped_column(Numeric(12, 2),nullable=False)
    source_document_version_id: Mapped[int | None] = mapped_column(
        ForeignKey("document_versions.id", name="fk_orders_source_document_version_id"), nullable=True,
    )
    source_review_revision_id: Mapped[int | None] = mapped_column(
        ForeignKey("purchase_order_review_revisions.id", name="fk_orders_source_review_revision_id"), nullable=True,
    )
    __table_args__ = (
        UniqueConstraint("source_document_version_id", name="uq_orders_source_document_version_id"),
        Index(
            "idx_orders_user_status_id",
            "user_id",
            "status",
            "id",
        ),
    )
class OrderItem(Bass):
    __tablename__ = "order_items"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    order_id:Mapped[int]=mapped_column(Integer,ForeignKey("orders.id"),nullable=False)
    product_id:Mapped[int]=mapped_column(Integer, ForeignKey("products.id"),nullable=False)
    quantity:Mapped[int]=mapped_column(Integer,nullable=False)
    unit_price:Mapped[Decimal]=mapped_column(Numeric(10, 2),nullable=False)
class _UTCDateTime(TypeDecorator[datetime]):
    """Store UTC in DATETIME and return timezone-aware values."""

    impl = DateTime().with_variant(DATETIME(fsp=6), "mysql")
    cache_ok = True

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        if value.utcoffset() is None:
            raise ValueError("expires_at 必须包含时区")
        return value.astimezone(timezone.utc).replace(tzinfo=None)

    def process_result_value(self, value, dialect):
        return value.replace(tzinfo=timezone.utc) if value is not None else None


class OrderActionProposal(Bass):
    __tablename__ = "order_action_proposals"
    id:Mapped[int]=mapped_column(Integer,primary_key=True)
    requester_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", name="fk_order_action_proposals_requester_id"), nullable=False,
    )
    order_id: Mapped[int] = mapped_column(
        ForeignKey("orders.id", name="fk_order_action_proposals_order_id"), nullable=False,
    )
    action: Mapped[str] = mapped_column(String(16), nullable=False)
    expected_status: Mapped[str] = mapped_column(String(24), nullable=False)
    status: Mapped[str] = mapped_column(
        String(24), nullable=False, server_default="PENDING_APPROVAL"
    )
    snapshot: Mapped[dict] = mapped_column(JSON, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(_UTCDateTime(), nullable=False)


class OrderReportRun(Bass):
    __tablename__ = "order_report_runs"
    __table_args__ = (
        UniqueConstraint("requester_id", "request_key", name="uq_order_report_runs_request"),
        UniqueConstraint("task_id", name="uq_order_report_runs_task_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    requester_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", name="fk_order_report_runs_requester_id"), nullable=False,
    )
    request_key: Mapped[str] = mapped_column(String(36), nullable=False)
    request_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    filters: Mapped[dict] = mapped_column(JSON, nullable=False)
    task_id: Mapped[str] = mapped_column(String(36), nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False, server_default="PENDING")
    execution_version: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("1"))
    attempt_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    max_attempts: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("3"))
    row_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    file_path: Mapped[str | None] = mapped_column(String(255), nullable=True)
    file_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        _UTCDateTime(), nullable=False, default=lambda: datetime.now(timezone.utc),
    )
    started_at: Mapped[datetime | None] = mapped_column(_UTCDateTime(), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(_UTCDateTime(), nullable=True)


class OrderReportDispatch(Bass):
    __tablename__ = "order_report_dispatches"
    __table_args__ = (
        UniqueConstraint("report_run_id", name="uq_order_report_dispatches_run"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    report_run_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("order_report_runs.id", name="fk_order_report_dispatches_run"), nullable=False,
    )
    status: Mapped[str] = mapped_column(String(24), nullable=False, server_default="PENDING")
    attempt_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    max_attempts: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("3"))
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        _UTCDateTime(), nullable=False, default=lambda: datetime.now(timezone.utc),
    )
    last_attempt_at: Mapped[datetime | None] = mapped_column(_UTCDateTime(), nullable=True)
    next_attempt_at: Mapped[datetime | None] = mapped_column(_UTCDateTime(), nullable=True)
    published_at: Mapped[datetime | None] = mapped_column(_UTCDateTime(), nullable=True)


class OrderReportIntent(Bass):
    """A model proposal; only a human decision may create the report application."""
    __tablename__ = "order_report_intents"
    __table_args__ = (
        UniqueConstraint("requester_id", "request_key", name="uq_report_intents_request"),
        UniqueConstraint("report_run_id", name="uq_report_intents_run"),
        UniqueConstraint("requester_id", "external_request_key", name="uq_report_intents_external"),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    requester_id: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False)
    origin_type: Mapped[str] = mapped_column(String(24), nullable=False, server_default="AI_RUN")
    external_request_key: Mapped[str | None] = mapped_column(String(36), nullable=True)
    ai_run_id: Mapped[int | None] = mapped_column(ForeignKey("ai_runs.id"), nullable=True)
    model_call_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    tool_call_index: Mapped[int | None] = mapped_column(Integer, nullable=True)
    request_key: Mapped[str] = mapped_column(String(36), nullable=False)
    request_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    filters: Mapped[dict] = mapped_column(JSON, nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False, server_default="PENDING_CONFIRMATION")
    report_run_id: Mapped[int | None] = mapped_column(ForeignKey("order_report_runs.id"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(_UTCDateTime(), nullable=False, default=lambda: datetime.now(timezone.utc))
    expires_at: Mapped[datetime] = mapped_column(_UTCDateTime(), nullable=False)
    decided_at: Mapped[datetime | None] = mapped_column(_UTCDateTime(), nullable=True)



if __name__ == "__main__":
    result=Product(id=100,sku="TEST001",name="测试商品",price=Decimal("19.90"),stock=6)
    print(result.id,result.sku,result.name,result.price,result.stock)
    print(type(result.price))

