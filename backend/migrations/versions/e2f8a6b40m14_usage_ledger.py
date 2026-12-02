"""用量台账 token_usages：消耗即落账，并从 questions 幂等回填历史。

Revision ID: e2f8a6b40m14
Revises: b7c3e5a91m13

为什么需要这张表：
    token 消耗在产生那一刻就是既成事实。此前用量只能从 questions 现算，
    而删除提问/会话/产品会把 questions 行删掉——账跟着数据一起丢。
    台账 append-only、无外键、无级联：上游删什么，账都在。

回填策略（幂等）：
    INSERT INTO ... SELECT ... WHERE NOT EXISTS(...)。
    判重键是 (kind='analysis', question_id)——重复执行迁移不会产生重复行；
    回填行同样固化，之后删除这些提问，历史用量仍在报表里。

    embedding 历史用量无从回填（此前从未记录），台账从本迁移执行时刻起算，
    页面会注明口径起点。
"""
import logging

import sqlalchemy as sa
from alembic import op

revision = "e2f8a6b40m14"
down_revision = "b7c3e5a91m13"
branch_labels = None
depends_on = None

log = logging.getLogger(__name__)


def _table_exists(conn, name: str) -> bool:
    return name in sa.inspect(conn).get_table_names()


def upgrade() -> None:
    conn = op.get_bind()

    # ensure_schema（老库直启）会先 create_all 建好新表，这里先查再建，幂等。
    if not _table_exists(conn, "token_usages"):
        op.create_table(
            "token_usages",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("kind", sa.String(length=16), nullable=False,
                      server_default="analysis"),
            sa.Column("detail", sa.String(length=32), nullable=False,
                      server_default=""),
            sa.Column("source", sa.String(length=16), nullable=False,
                      server_default="normal"),
            sa.Column("user_id", sa.Integer(), nullable=True),
            sa.Column("username", sa.String(length=64), nullable=False,
                      server_default=""),
            sa.Column("model_name", sa.String(length=128), nullable=False,
                      server_default=""),
            sa.Column("thinking", sa.String(length=16), nullable=False,
                      server_default=""),
            sa.Column("prompt_tokens", sa.Integer(), nullable=False,
                      server_default="0"),
            sa.Column("completion_tokens", sa.Integer(), nullable=False,
                      server_default="0"),
            sa.Column("tokens_used", sa.Integer(), nullable=False,
                      server_default="0"),
            sa.Column("rounds_used", sa.Integer(), nullable=False,
                      server_default="0"),
            sa.Column("status", sa.String(length=20), nullable=False,
                      server_default="done"),
            sa.Column("question_id", sa.Integer(), nullable=True),
            sa.Column("conversation_id", sa.Integer(), nullable=True),
            sa.Column("project_id", sa.Integer(), nullable=True),
            sa.Column("project_name", sa.String(length=128), nullable=False,
                      server_default=""),
            sa.Column("items", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("content_excerpt", sa.String(length=200), nullable=False,
                      server_default=""),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=True),
        )
        op.create_index("ix_token_usages_kind", "token_usages", ["kind"])
        op.create_index("ix_token_usages_user_id", "token_usages", ["user_id"])
        op.create_index("ix_token_usages_created_at", "token_usages", ["created_at"])

    # 历史回填：只处理台账里还没有的 question（反连接判重，重复执行零副作用）。
    # 老数据的 prompt/completion 为 0、tokens_used 有值——拆分不可回溯，
    # 总量保持原值（报表口径不变）。content_excerpt 取正文前 200 字。
    backfilled = conn.execute(sa.text("""
        INSERT INTO token_usages
            (kind, detail, source, user_id, username, model_name, thinking,
             prompt_tokens, completion_tokens, tokens_used, rounds_used,
             status, question_id, conversation_id, project_id, project_name,
             items, content_excerpt, created_at)
        SELECT
            'analysis', '', q.source, q.user_id,
            COALESCE(u.username, ''),
            COALESCE(q.model_name, ''), COALESCE(q.thinking, ''),
            COALESCE(q.prompt_tokens, 0), COALESCE(q.completion_tokens, 0),
            COALESCE(q.tokens_used, 0), COALESCE(q.rounds_used, 0),
            COALESCE(q.status, 'done'), q.id, q.conversation_id, q.project_id,
            COALESCE(p.name, ''),
            0, SUBSTR(q.content, 1, 200), q.created_at
        FROM questions q
        LEFT JOIN users u ON u.id = q.user_id
        LEFT JOIN projects p ON p.id = q.project_id
        WHERE COALESCE(q.tokens_used, 0) > 0
          AND NOT EXISTS (
              SELECT 1 FROM token_usages t
              WHERE t.kind = 'analysis' AND t.question_id = q.id
          )
    """)).rowcount
    log.info("m14: 从 questions 回填 %s 行用量台账", backfilled)


def downgrade() -> None:
    conn = op.get_bind()
    if _table_exists(conn, "token_usages"):
        op.drop_index("ix_token_usages_created_at", table_name="token_usages")
        op.drop_index("ix_token_usages_user_id", table_name="token_usages")
        op.drop_index("ix_token_usages_kind", table_name="token_usages")
        op.drop_table("token_usages")
