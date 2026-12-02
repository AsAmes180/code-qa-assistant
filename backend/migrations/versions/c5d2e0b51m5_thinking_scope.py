"""M5 提问级模型选择 + 会话级思考档位

Revision ID: c5d2e0b51m5
Revises: b3e1c9a40m4

本次迁移做两件事：
1. questions 补提问级模型留痕三列（llm_config_id / model_name / thinking）。
   这三列此前只由 ensure_schema 在启动时补齐，纳入迁移后新库一次建好。
2. conversations 新增 thinking：会话记住用户最近一次选定的思考档位，
   换设备/换浏览器打开会话时据此恢复下拉默认值。
   「自动」档已下线，补列时按会话最后一轮提问的真实档位回填，
   历史档位名统一收敛到当前四档（auto/minimal→low，medium→high）。

每一步都先探测列是否已存在，因此对「已被 ensure_schema 补过的老库」重复
执行也不会报错（幂等）。
"""
import sqlalchemy as sa
from alembic import op

revision = "c5d2e0b51m5"
down_revision = "b3e1c9a40m4"
branch_labels = None
depends_on = None


def _columns(table: str) -> set[str]:
    insp = sa.inspect(op.get_bind())
    return {c["name"] for c in insp.get_columns(table)}


def upgrade() -> None:
    qcols = _columns("questions")
    if "llm_config_id" not in qcols:
        op.add_column("questions", sa.Column("llm_config_id", sa.Integer(), nullable=True))
    if "model_name" not in qcols:
        op.add_column("questions", sa.Column(
            "model_name", sa.String(128), nullable=False, server_default=""
        ))
    if "thinking" not in qcols:
        op.add_column("questions", sa.Column(
            "thinking", sa.String(16), nullable=False, server_default=""
        ))

    if "thinking" not in _columns("conversations"):
        op.add_column("conversations", sa.Column(
            "thinking", sa.String(16), nullable=False, server_default="low"
        ))
        # 按会话内最后一轮的真实档位回填，让老会话也能恢复上次的选择
        op.execute(
            "UPDATE conversations SET thinking = COALESCE(("
            " SELECT q.thinking FROM questions q"
            " WHERE q.conversation_id = conversations.id AND q.thinking != ''"
            " ORDER BY q.seq DESC LIMIT 1), 'low')"
        )
        op.execute(
            "UPDATE conversations SET thinking = 'low'"
            " WHERE thinking IN ('', 'auto', 'minimal')"
        )
        op.execute("UPDATE conversations SET thinking = 'high' WHERE thinking = 'medium'")


def downgrade() -> None:
    op.drop_column("conversations", "thinking")
    qcols = _columns("questions")
    for col in ("thinking", "model_name", "llm_config_id"):
        if col in qcols:
            op.drop_column("questions", col)
