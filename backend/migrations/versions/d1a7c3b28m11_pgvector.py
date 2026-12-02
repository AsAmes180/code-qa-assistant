"""pgvector 检索加速表：code_chunk_vectors

Revision ID: d1a7c3b28m11
Revises: c8b2d4f17m10

背景：
    语义检索原本是「把该分支全部 embedding(bytea) 查出来 → numpy 拼矩阵 →
    余弦排序」。2 万块规模下，每次提问要搬约 80MB 向量 + 数十 MB 代码文本，
    还要创建两万个 ORM 实例——延迟几十~上百毫秒，backend 内存水位随索引线性
    上涨。换成 PG 内计算后只回传 top-k（几十 KB）。

设计：
    - 单独一张表，不往 code_chunks 加列：本地 SQLite 没有 vector 类型，
      加列会让 SQLite 建表失败（模型是跨库共用的）。
    - 向量列传 `vector`（不锁维度），不建 HNSW：换 embedding 模型不用
      ALTER TABLE；当前规模 PG 精确扫描已是毫秒级。上到 10 万块再按当时
      固定维度 `CREATE INDEX ... USING hnsw`。
    - chunk_id 外键 ON DELETE CASCADE：清分支/删项目时批量 DELETE 自动带走，
      不会残留脏向量。
    - `code_chunks.embedding` 保持原样，仍是唯一事实来源（跨分支复用、
      断点续建都靠它）；本表可随时 TRUNCATE 后从 bytea 回填
      （vector_store.backfill_scope，零 API 成本）。

执行方式：
    - 换镜像：postgres:16-alpine → pgvector/pgvector:pg16（同 PG 16，数据卷直挂）
    - 启动即生效：migrate_if_needed 会对已纳管库执行 upgrade；
      但**镜像没换时 CREATE EXTENSION 会失败**，所以整体包在 try 里——
      失败就跳过建表，应用自动降级回 numpy 扫描，不影响启动。
"""
import logging

import sqlalchemy as sa
from alembic import op

revision = "d1a7c3b28m11"
down_revision = "c8b2d4f17m10"
branch_labels = None
depends_on = None

log = logging.getLogger(__name__)


def upgrade() -> None:
    conn = op.get_bind()
    if conn.dialect.name != "postgresql":
        # 本地 SQLite：没有 pgvector，保留 numpy 全量扫描即可
        log.info("skip code_chunk_vectors: dialect=%s", conn.dialect.name)
        return
    try:
        conn.execute(sa.text("CREATE EXTENSION IF NOT EXISTS vector"))
    except Exception as e:  # noqa: BLE001
        # 典型场景：镜像还是 postgres:16-alpine（未装扩展）。
        # 这里绝不能让启动失败——降级到 numpy 扫描，换镜像后再升级即可。
        log.warning("pgvector 扩展不可用，跳过向量表创建：%s", e)
        return

    conn.execute(sa.text(
        """
        CREATE TABLE IF NOT EXISTS code_chunk_vectors (
            chunk_id INTEGER PRIMARY KEY
                REFERENCES code_chunks(id) ON DELETE CASCADE,
            project_id INTEGER NOT NULL,
            branch VARCHAR(255) NOT NULL,
            "commit" VARCHAR(64) NOT NULL,
            model VARCHAR(255) NOT NULL,
            dim INTEGER NOT NULL,
            embedding vector NOT NULL
        )
        """
    ))
    # 过滤条件（项目/分支/commit/模型）走 B-tree，向量列不参与索引。
    # commit 是保留字，索引定义里同样要加双引号。
    conn.execute(sa.text(
        "CREATE INDEX IF NOT EXISTS ix_ccv_scope "
        'ON code_chunk_vectors (project_id, branch, "commit", model)'
    ))


def downgrade() -> None:
    conn = op.get_bind()
    if conn.dialect.name != "postgresql":
        return
    conn.execute(sa.text("DROP TABLE IF EXISTS code_chunk_vectors"))
    # 不 DROP EXTENSION：可能还有别的东西在用；扩展本身无害
