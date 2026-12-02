"""bad case 反馈 + 测试集（用例/跑批/结果）+ questions.source 列

Revision ID: a9b4c7d16m12
Revises: d1a7c3b28m11

背景：
    工程人员使用中碰到的坏例（答错 / 引用幻觉 / 分析失败）此前没有留痕通道，
    更没有沉淀为回归用例的路径。本次补齐：
    - question_feedbacks：用户对答案的标注（有帮助/部分/有误 + 原因 + 备注），
      唯一约束在 question_id 上，重复提交覆盖更新；
    - test_cases / test_runs / test_run_items：测试集三件套；
    - questions.source：normal=用户提问 / test=跑批生成的提问。
      跑批提问走完整分析链路但不算用户提问（不占配额、不进质量报表口径）。

兼容性：
    questions.source 加列在 SQLite 下走 batch_alter_table（SQLite 不支持
    直接 ALTER），PostgreSQL 直接 ADD COLUMN。两库统一用 server_default
    让存量行立即拿到 'normal'，避免升级瞬间口径判定错乱。

幂等性（重要）：
    新版 backend 容器启动时会执行 Base.metadata.create_all（补建缺失的新表）
    与 ensure_schema（补 questions.source 列）。若部署时「先起了新容器、后跑
    alembic upgrade」，本迁移的 CREATE TABLE 会撞 DuplicateTable。
    因此建表/建索引前一律用 inspector 判断是否已存在，已存在则跳过——
    schema 已就位时本迁移只负责把 alembic_version 推进到 m12。
"""
import logging

import sqlalchemy as sa
from alembic import op

revision = "a9b4c7d16m12"
down_revision = "d1a7c3b28m11"
branch_labels = None
depends_on = None

log = logging.getLogger(__name__)

# (表名, [(索引名, 列, unique)])——upgrade 按此幂等建表建索引
_TABLES = {
    "question_feedbacks": [
        ("ix_question_feedbacks_question_id", ["question_id"], True),
        ("ix_question_feedbacks_user_id", ["user_id"], False),
        ("ix_question_feedbacks_verdict", ["verdict"], False),
    ],
    "test_cases": [
        ("ix_test_cases_project_id", ["project_id"], False),
        ("ix_test_cases_source", ["source"], False),
    ],
    "test_runs": [
        ("ix_test_runs_project_id", ["project_id"], False),
        ("ix_test_runs_status", ["status"], False),
    ],
    "test_run_items": [
        ("ix_test_run_items_run_id", ["run_id"], False),
        ("ix_test_run_items_verdict", ["verdict"], False),
    ],
}

_TABLE_DDL = {
    "question_feedbacks": """
        CREATE TABLE question_feedbacks (
            id SERIAL NOT NULL PRIMARY KEY,
            question_id INTEGER NOT NULL REFERENCES questions (id),
            user_id INTEGER NOT NULL REFERENCES users (id),
            verdict VARCHAR(16) NOT NULL,
            reason_tags TEXT DEFAULT '[]',
            comment TEXT DEFAULT '',
            created_at TIMESTAMP WITH TIME ZONE,
            updated_at TIMESTAMP WITH TIME ZONE
        )""",
    "test_cases": """
        CREATE TABLE test_cases (
            id SERIAL NOT NULL PRIMARY KEY,
            project_id INTEGER NOT NULL REFERENCES projects (id),
            branch VARCHAR(255) DEFAULT '',
            title VARCHAR(255) DEFAULT '',
            content TEXT NOT NULL,
            expect_json TEXT DEFAULT '{}',
            source VARCHAR(16) DEFAULT 'manual',
            source_question_id INTEGER,
            enabled BOOLEAN DEFAULT TRUE,
            created_by INTEGER NOT NULL REFERENCES users (id),
            created_at TIMESTAMP WITH TIME ZONE,
            updated_at TIMESTAMP WITH TIME ZONE
        )""",
    "test_runs": """
        CREATE TABLE test_runs (
            id SERIAL NOT NULL PRIMARY KEY,
            project_id INTEGER NOT NULL REFERENCES projects (id),
            branch VARCHAR(255) NOT NULL,
            base_commit VARCHAR(64) DEFAULT '',
            llm_config_id INTEGER,
            model_name VARCHAR(128) DEFAULT '',
            thinking VARCHAR(16) DEFAULT '',
            status VARCHAR(20) DEFAULT 'running',
            total INTEGER DEFAULT 0,
            passed INTEGER DEFAULT 0,
            partial INTEGER DEFAULT 0,
            failed INTEGER DEFAULT 0,
            tokens_used INTEGER DEFAULT 0,
            error TEXT DEFAULT '',
            created_by INTEGER NOT NULL REFERENCES users (id),
            created_at TIMESTAMP WITH TIME ZONE,
            finished_at TIMESTAMP WITH TIME ZONE
        )""",
    "test_run_items": """
        CREATE TABLE test_run_items (
            id SERIAL NOT NULL PRIMARY KEY,
            run_id INTEGER NOT NULL REFERENCES test_runs (id) ON DELETE CASCADE,
            case_id INTEGER NOT NULL REFERENCES test_cases (id),
            -- 不设外键：测试提问被删除后，历史 run 的结果记录仍应可读
            question_id INTEGER,
            verdict VARCHAR(16) DEFAULT '',
            checks_json TEXT DEFAULT '[]',
            error TEXT DEFAULT '',
            tokens_used INTEGER DEFAULT 0,
            rounds_used INTEGER DEFAULT 0,
            duration_seconds INTEGER DEFAULT 0,
            created_at TIMESTAMP WITH TIME ZONE
        )""",
}

# SQLite 的 SERIAL/TIMESTAMP 语法不兼容，SQLite 走 sa metadata（与原实现一致，
# batch_alter_table 本身也依赖 sa 类型）；PG 走上面的原生 DDL。
_SQLITE_TABLES = {
    "question_feedbacks": [
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("question_id", sa.Integer(),
                  sa.ForeignKey("questions.id"), nullable=False),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("verdict", sa.String(length=16), nullable=False),
        sa.Column("reason_tags", sa.Text(), server_default="[]"),
        sa.Column("comment", sa.Text(), server_default=""),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True),
    ],
    "test_cases": [
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("project_id", sa.Integer(),
                  sa.ForeignKey("projects.id"), nullable=False),
        sa.Column("branch", sa.String(length=255), server_default=""),
        sa.Column("title", sa.String(length=255), server_default=""),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("expect_json", sa.Text(), server_default="{}"),
        sa.Column("source", sa.String(length=16), server_default="manual"),
        sa.Column("source_question_id", sa.Integer(), nullable=True),
        sa.Column("enabled", sa.Boolean(), server_default=sa.true()),
        sa.Column("created_by", sa.Integer(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True),
    ],
    "test_runs": [
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("project_id", sa.Integer(),
                  sa.ForeignKey("projects.id"), nullable=False),
        sa.Column("branch", sa.String(length=255), nullable=False),
        sa.Column("base_commit", sa.String(length=64), server_default=""),
        sa.Column("llm_config_id", sa.Integer(), nullable=True),
        sa.Column("model_name", sa.String(length=128), server_default=""),
        sa.Column("thinking", sa.String(length=16), server_default=""),
        sa.Column("status", sa.String(length=20), server_default="running"),
        sa.Column("total", sa.Integer(), server_default="0"),
        sa.Column("passed", sa.Integer(), server_default="0"),
        sa.Column("partial", sa.Integer(), server_default="0"),
        sa.Column("failed", sa.Integer(), server_default="0"),
        sa.Column("tokens_used", sa.Integer(), server_default="0"),
        sa.Column("error", sa.Text(), server_default=""),
        sa.Column("created_by", sa.Integer(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
    ],
    "test_run_items": [
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("run_id", sa.Integer(),
                  sa.ForeignKey("test_runs.id", ondelete="CASCADE"), nullable=False),
        sa.Column("case_id", sa.Integer(), sa.ForeignKey("test_cases.id"), nullable=False),
        sa.Column("question_id", sa.Integer(), nullable=True),
        sa.Column("verdict", sa.String(length=16), server_default=""),
        sa.Column("checks_json", sa.Text(), server_default="[]"),
        sa.Column("error", sa.Text(), server_default=""),
        sa.Column("tokens_used", sa.Integer(), server_default="0"),
        sa.Column("rounds_used", sa.Integer(), server_default="0"),
        sa.Column("duration_seconds", sa.Integer(), server_default="0"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=True),
    ],
}


def _create_if_absent(conn, insp, table: str) -> None:
    if table in insp.get_table_names():
        log.info("m12: table %s already exists (startup create_all 建过), skip", table)
        return
    if conn.dialect.name == "sqlite":
        op.create_table(table, *_SQLITE_TABLES[table])
    else:
        op.execute(_TABLE_DDL[table])


def _create_indexes_if_absent(conn, table: str) -> None:
    existing = {ix["name"] for ix in sa.inspect(conn).get_indexes(table)}
    for name, cols, unique in _TABLES[table]:
        if name in existing:
            continue
        op.create_index(name, table, cols, unique=unique)


def upgrade() -> None:
    conn = op.get_bind()

    for table in _TABLES:
        _create_if_absent(conn, sa.inspect(conn), table)
    for table in _TABLES:
        _create_indexes_if_absent(conn, table)

    # questions.source：SQLite 不支持直接 ALTER ADD COLUMN + 非常量默认，
    # 统一走 batch_alter_table（PG 下等价普通 ADD COLUMN，代价可忽略）
    qcols = {c["name"] for c in sa.inspect(conn).get_columns("questions")}
    if "source" not in qcols:
        with op.batch_alter_table("questions") as batch:
            batch.add_column(
                sa.Column("source", sa.String(length=16),
                          nullable=False, server_default="normal")
            )
        # ensure_schema 兜底只补列不建索引，这里补齐
        if "ix_questions_source" not in {
            ix["name"] for ix in sa.inspect(conn).get_indexes("questions")
        }:
            op.create_index("ix_questions_source", "questions", ["source"])
    else:
        log.info("m12: questions.source already exists (ensure_schema 补过), skip")
        if "ix_questions_source" not in {
            ix["name"] for ix in sa.inspect(conn).get_indexes("questions")
        }:
            op.create_index("ix_questions_source", "questions", ["source"])


def downgrade() -> None:
    conn = op.get_bind()
    insp = sa.inspect(conn)
    if "source" in {c["name"] for c in insp.get_columns("questions")}:
        with op.batch_alter_table("questions") as batch:
            batch.drop_index("ix_questions_source")
            batch.drop_column("source")
    for table in reversed(list(_TABLES)):
        if table not in insp.get_table_names():
            continue
        for name, _cols, _u in _TABLES[table]:
            op.drop_index(name, table_name=table)
        op.drop_table(table)
