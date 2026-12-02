"""分支级语义索引：index_states 表 + 存量单份索引回填

Revision ID: a9c6d4e95m9
Revises: f8a5b3e84m8

需求：不同工程人员会对同一 Git 项目的不同发行分支并行提问，旧设计
「一个项目一份索引（冗余在 projects.index_* 上）」导致分支间互相覆盖，
且非默认分支提问时语义检索因 commit 对不上而永远落空。

实现：
- 新增 index_states 表，唯一键 (project_id, branch)，一分支一份索引状态；
- 存量迁移：projects.index_status='ok' 的单份索引按其 index_branch 回填一行，
  code_chunks / code_symbols 本就带 branch + commit 列，无需动数据；
- projects.index_* 列保留但不再维护（遗留列，见 models.Project 注释）。

幂等：表已存在 / 行已回填时跳过。
"""
import sqlalchemy as sa
from alembic import op

revision = "a9c6d4e95m9"
down_revision = "f8a5b3e84m8"
branch_labels = None
depends_on = None


def _tables() -> set[str]:
    return set(sa.inspect(op.get_bind()).get_table_names())


def upgrade() -> None:
    if "index_states" not in _tables():
        op.create_table(
            "index_states",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("project_id", sa.Integer(), nullable=False, index=True),
            sa.Column("branch", sa.String(length=255), nullable=False),
            sa.Column("commit", sa.String(length=64), nullable=False,
                      server_default="", index=True),
            sa.Column("status", sa.String(length=20), nullable=False,
                      server_default=""),
            sa.Column("stats", sa.Text(), nullable=False, server_default=""),
            sa.Column("error", sa.Text(), nullable=False, server_default=""),
            sa.Column("indexed_at", sa.DateTime(), nullable=True),
            sa.Column("last_used_at", sa.DateTime(), nullable=True),
            sa.Column("updated_at", sa.DateTime(), nullable=False,
                      server_default=sa.func.now()),
            sa.UniqueConstraint("project_id", "branch", name="uq_index_branch"),
        )

    # 存量回填：旧的单份索引 → 对应分支的一行状态（仅 status=ok 的有效索引）
    # 注意 commit 是 SQLite 保留字，裸 SQL 里必须加引号
    bind = op.get_bind()
    exists = bind.execute(sa.text(
        "SELECT COUNT(*) FROM index_states"
    )).scalar()
    if not exists:
        bind.execute(sa.text(
            'INSERT INTO index_states'
            ' (project_id, branch, "commit", status, stats, error, indexed_at,'
            '  last_used_at, updated_at)'
            ' SELECT id, index_branch, index_commit, index_status,'
            '        index_stats, index_error, indexed_at, indexed_at, CURRENT_TIMESTAMP'
            ' FROM projects'
            " WHERE index_status = 'ok' AND index_branch != '' AND index_commit != ''"
        ))


def downgrade() -> None:
    if "index_states" in _tables():
        op.drop_table("index_states")
