"""M4 语义索引：code_chunks / code_symbols 表 + projects 索引状态列

Revision ID: b3e1c9a40m4
Revises: f709175210d3

向量以 float32 二进制存于 code_chunks.embedding（LargeBinary）。PostgreSQL
生产部署切换 pgvector 时，本迁移需替换为 vector 列（接口层不变）。
"""
import sqlalchemy as sa
from alembic import op

revision = "b3e1c9a40m4"
down_revision = "f709175210d3"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "code_chunks",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("project_id", sa.Integer(),
                  sa.ForeignKey("projects.id"), nullable=False, index=True),
        sa.Column("branch", sa.String(255), nullable=False, server_default=""),
        sa.Column("commit", sa.String(64), nullable=False, index=True),
        sa.Column("file", sa.String(512), nullable=False),
        sa.Column("line_start", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("line_end", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("symbol", sa.String(255), nullable=False, server_default=""),
        sa.Column("kind", sa.String(20), nullable=False, server_default="window"),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("embedding", sa.LargeBinary(), nullable=False),
        sa.Column("dim", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("model", sa.String(128), nullable=False, server_default=""),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("project_id", "commit", "file", "line_start",
                            "line_end", name="uq_chunk_loc"),
    )
    op.create_table(
        "code_symbols",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("project_id", sa.Integer(),
                  sa.ForeignKey("projects.id"), nullable=False, index=True),
        sa.Column("branch", sa.String(255), nullable=False, server_default=""),
        sa.Column("commit", sa.String(64), nullable=False, index=True),
        sa.Column("file", sa.String(512), nullable=False),
        sa.Column("name", sa.String(255), nullable=False, index=True),
        sa.Column("kind", sa.String(32), nullable=False, server_default=""),
        sa.Column("line_start", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("line_end", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("project_id", "commit", "file", "name", "line_start",
                            name="uq_symbol_loc"),
    )
    op.add_column("projects", sa.Column("index_status", sa.String(20),
                                        nullable=False, server_default=""))
    op.add_column("projects", sa.Column("index_branch", sa.String(255),
                                        nullable=False, server_default=""))
    op.add_column("projects", sa.Column("index_commit", sa.String(64),
                                        nullable=False, server_default=""))
    op.add_column("projects", sa.Column("index_stats", sa.Text(),
                                        nullable=False, server_default=""))
    op.add_column("projects", sa.Column("index_error", sa.Text(),
                                        nullable=False, server_default=""))
    op.add_column("projects", sa.Column("indexed_at", sa.DateTime(timezone=True),
                                        nullable=True))


def downgrade() -> None:
    op.drop_table("code_symbols")
    op.drop_table("code_chunks")
    for col in ["index_status", "index_branch", "index_commit", "index_stats",
                "index_error", "indexed_at"]:
        op.drop_column("projects", col)
