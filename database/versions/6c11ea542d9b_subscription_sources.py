"""
为影视订阅保存来源顺序和当前授权的范围。历史仅记录选择过的来源。
"""

import sqlalchemy as sa
from alembic import op

revision = "6c11ea542d9b"
down_revision = "9b7c4d2e1f60"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """
    升级前的记录保留空值，不能因安装了插件或修改默认规则而自动加入新来源。
    """
    inspector = sa.inspect(op.get_bind())
    for table in ("subscribe", "subscribehistory"):
        columns = {column["name"] for column in inspector.get_columns(table)}
        if "resource_sources" not in columns:
            op.add_column(table, sa.Column("resource_sources", sa.JSON(), nullable=True))
        if table == "subscribe" and "resource_binding" not in columns:
            op.add_column(table, sa.Column("resource_binding", sa.JSON(), nullable=True))


def downgrade() -> None:
    """
    仅移除本次新增字段，保留订阅与原有分组设置。
    """
    op.drop_column("subscribe", "resource_binding")
    for table in ("subscribe", "subscribehistory"):
        op.drop_column(table, "resource_sources")
