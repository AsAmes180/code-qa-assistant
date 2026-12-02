"""词法稀疏向量列：code_chunks 加 lexical。

Revision ID: a1c2d3e40m16
Revises: f4b7e9c20m15

背景：dense 向量对「只知道功能含义」的查询擅长，但代码检索里
「精确标识符匹配」是很强的信号，纯 dense 会稀释它。给每个块存一份词法稀疏向量
（{token: 词频} 的 JSON），检索时用 BM25 召回，与 dense 结果做 RRF 融合。

升级零回填：lexical 空串表示「该索引未建词法」，检索侧自动降级为纯 dense，
不报错。管理员重建索引后逐块填充。降级丢列不碰业务数据。

无表结构之外的副作用：不加索引（lexical 检索是应用层全量 BM25，2 万块量级
几十毫秒），不动 vector_store 加速表。
"""
import sqlalchemy as sa
from alembic import op

revision = "a1c2d3e40m16"
down_revision = "f4b7e9c20m15"
branch_labels = None
depends_on = None


def _existing(conn, table: str) -> set[str]:
    return {c["name"] for c in sa.inspect(conn).get_columns(table)}


def upgrade() -> None:
    conn = op.get_bind()
    have = _existing(conn, "code_chunks")
    if "lexical" in have:
        return  # ensure_schema / create_all 路径已建好，幂等
    op.add_column(
        "code_chunks",
        sa.Column("lexical", sa.Text(), nullable=False, server_default=""),
    )


def downgrade() -> None:
    conn = op.get_bind()
    have = _existing(conn, "code_chunks")
    if "lexical" not in have:
        return
    op.drop_column("code_chunks", "lexical")
