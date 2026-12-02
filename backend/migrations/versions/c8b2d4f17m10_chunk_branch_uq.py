"""索引表唯一键补上 branch：code_chunks / code_symbols

Revision ID: c8b2d4f17m10
Revises: a9c6d4e95m9

背景：
    建表时唯一键是 (project_id, commit, file, line_start[, name])，漏了
    branch。而索引是分支级共存的：code_chunks.branch 一直存在，index_states
    也按 (project_id, branch) 组织。于是「两个分支指向同一个 commit」时
    （刚拉分支还没提交、或两个分支被合到同一提交），第二个分支构建到落库阶段会撞
    UNIQUE constraint failed: code_chunks.project_id, code_chunks.commit, ...
    结果该分支永远建不出索引，界面只能看到一句莫名其妙的构建失败。

修法：
    唯一键改为 (project_id, branch, commit, file, line_start[, line_end])。
    这是严格的放宽——原有数据一定仍然满足新约束，不会失败；只是允许同 commit
    在不同分支各存一份。

执行方式：
    SQLite 不支持 ALTER 已有约束，必须整表重建 → 用 batch_alter_table
    （migrations/env.py 已开 render_as_batch=True，PostgreSQL 下则直接
    ALTER TABLE ... DROP/ADD CONSTRAINT）。
    存量库需显式执行 `alembic upgrade head`（启动时的 migrate_if_needed
    只处理「全新库建表」与「老库 stamp」，不会自动升级已纳管的库）。
"""
import sqlalchemy as sa
from alembic import op

revision = "c8b2d4f17m10"
down_revision = "a9c6d4e95m9"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # code_chunks：唯一键补 branch（列顺序与模型保持一致，便于对比）
    with op.batch_alter_table("code_chunks", schema=None) as batch_op:
        batch_op.drop_constraint("uq_chunk_loc", type_="unique")
        batch_op.create_unique_constraint(
            "uq_chunk_loc",
            ["project_id", "branch", "commit", "file", "line_start", "line_end"],
        )

    # code_symbols：同上
    with op.batch_alter_table("code_symbols", schema=None) as batch_op:
        batch_op.drop_constraint("uq_symbol_loc", type_="unique")
        batch_op.create_unique_constraint(
            "uq_symbol_loc",
            ["project_id", "branch", "commit", "file", "name", "line_start"],
        )


def downgrade() -> None:
    # 回退到「唯一键不含 branch」：若库里已存在同 commit 的多分支索引行，回退会
    # 因数据冲突失败。回退前先清掉多余分支的索引（只保留每组的第一份）。
    # 注意 commit 是 SQL 保留字，SQLite / PostgreSQL 下都必须加双引号，
    # 否则 GROUP BY 直接语法错误。
    conn = op.get_bind()
    conn.execute(sa.text(
        """
        DELETE FROM code_chunks WHERE id NOT IN (
            SELECT MIN(id) FROM code_chunks
            GROUP BY project_id, "commit", file, line_start, line_end
        )
        """
    ))
    conn.execute(sa.text(
        """
        DELETE FROM code_symbols WHERE id NOT IN (
            SELECT MIN(id) FROM code_symbols
            GROUP BY project_id, "commit", file, name, line_start
        )
        """
    ))

    with op.batch_alter_table("code_chunks", schema=None) as batch_op:
        batch_op.drop_constraint("uq_chunk_loc", type_="unique")
        batch_op.create_unique_constraint(
            "uq_chunk_loc",
            ["project_id", "commit", "file", "line_start", "line_end"],
        )

    with op.batch_alter_table("code_symbols", schema=None) as batch_op:
        batch_op.drop_constraint("uq_symbol_loc", type_="unique")
        batch_op.create_unique_constraint(
            "uq_symbol_loc",
            ["project_id", "commit", "file", "name", "line_start"],
        )
