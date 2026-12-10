"""add order pagination index

Revision ID: 2cef9b098fdb
Revises: 4ff8d31ea7cc
Create Date: 2026-10-20 19:42:25.182435

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '2cef9b098fdb'
down_revision: Union[str, Sequence[str], None] = '4ff8d31ea7cc'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    index_name = "idx_orders_user_status_id"
    expected_columns = ["user_id", "status", "id"]

    # 检查当前数据库已有的索引
    inspector = sa.inspect(op.get_bind())
    indexes = inspector.get_indexes("orders")

    for index in indexes:
        if index["name"] == index_name:
            # 同名索引必须符合预期，避免错误地跳过
            if (
                index["column_names"] != expected_columns
                or index["unique"]
            ):
                raise RuntimeError("同名订单索引的定义与预期不一致")

            # 演练库已经手动创建过，保留现有索引
            return

    # 尚未建立索引的环境，在这里创建
    op.create_index(
        index_name,
        "orders",
        expected_columns,
        unique=False,
    )


def downgrade() -> None:
    """删除会话表。"""
    op.drop_table("ai_conversations")