"""会话级模型选择：conversations.llm_config_id

Revision ID: d6e3f1c62m6
Revises: c5d2e0b51m5

会话记住用户最近一次选定的模型配置，换设备/换浏览器进入会话时恢复下拉选中项。
与 conversations.thinking 同一套语义：
- NULL / 配置已删除 → 回落管理员配置的默认模型（历史会话不受影响）；
- 每轮实际使用的配置仍以 questions.llm_config_id 为准。

补列时用会话内最后一轮提问的配置回填，老会话也能恢复。
幂等：列已存在则跳过（ensure_schema 可能先行补过）。
"""
import sqlalchemy as sa
from alembic import op

revision = "d6e3f1c62m6"
down_revision = "c5d2e0b51m5"
branch_labels = None
depends_on = None


def upgrade() -> None:
    insp = sa.inspect(op.get_bind())
    if "llm_config_id" in {c["name"] for c in insp.get_columns("conversations")}:
        return
    op.add_column("conversations", sa.Column("llm_config_id", sa.Integer(), nullable=True))
    op.execute(
        "UPDATE conversations SET llm_config_id = ("
        " SELECT q.llm_config_id FROM questions q"
        " WHERE q.conversation_id = conversations.id"
        "   AND q.llm_config_id IS NOT NULL"
        " ORDER BY q.seq DESC LIMIT 1)"
    )


def downgrade() -> None:
    op.drop_column("conversations", "llm_config_id")
