"""pgvector 向量检索层（Postgres + vector 扩展可用时启用）。

定位：**只是检索加速层，不是数据源**。
`code_chunks.embedding`（float32 bytea）仍是唯一事实来源——跨分支向量复用、
断点续建、换模型重建都依赖它；本表随时可以清空重建，不影响任何业务数据。

为什么单独一张表而不是给 code_chunks 加列：
- 本地开发用 SQLite，没有 vector 类型，模型里加列会让 SQLite 建表失败；
- 独立表可按 (project_id, branch, commit, model, dim) 建普通 B-tree 索引，
  过滤条件下推，向量列不参与。

为什么向量列不锁维度、默认不建 HNSW：
- `vector(1024)` 会把模型维度写死，换 embedding 模型就得 ALTER + 全量重建；
- 2 万块级别的精确扫描（`ORDER BY embedding <=> q`）在 PG 里是毫秒~几十毫秒，
  比「Python 全量载入 + numpy 余弦」少搬 100MB 数据，已经解决主要问题；
- 规模涨到 10 万+ 时再按当时固定维度建 HNSW（一条 CREATE INDEX）。
"""

from __future__ import annotations

import logging
import threading

import numpy as np
from sqlalchemy import text
from sqlalchemy.orm import Session

logger = logging.getLogger(__name__)
TABLE = "code_chunk_vectors"

# 扩展是否可用按 engine 缓存：pg_extension 查询没必要每次检索都做
_available_cache: dict[str, bool] = {}


def available(db: Session) -> bool:
    """当前库是否支持 pgvector（Postgres 且已安装 vector 扩展）。"""
    engine = db.get_bind()
    key = str(engine.url)
    if key in _available_cache:
        return _available_cache[key]
    ok = False
    if engine.dialect.name == "postgresql":
        try:
            ok = bool(db.execute(text(
                "SELECT 1 FROM pg_extension WHERE extname = 'vector'"
            )).first())
        except Exception:  # noqa: BLE001 —— 查询失败按不可用处理，走降级
            ok = False
    _available_cache[key] = ok
    return ok


def ensure_schema(db: Session) -> None:
    """启动时幂等建表（幂等、失败不阻断启动）。

    为什么要这一步而不能只靠 Alembic：`migrate_if_needed` 对已纳管的库
    不会自动 upgrade，而部署时常见顺序是「先跑 upgrade，后换 db 镜像」——
    那一刻扩展还不存在，迁移里的 CREATE 会跳过并把版本记成已执行。
    启动钩子保证：**换了 pgvector 镜像、重启 backend 后，表一定在**。
    """
    engine = db.get_bind()
    if engine.dialect.name != "postgresql":
        return
    try:
        db.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
        db.execute(text(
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
        db.execute(text(
            "CREATE INDEX IF NOT EXISTS ix_ccv_scope "
            "ON code_chunk_vectors (project_id, branch, \"commit\", model)"
        ))
        db.commit()
        _available_cache.pop(str(engine.url), None)  # 让 available() 重新探测
    except Exception as e:  # noqa: BLE001
        db.rollback()
        # 镜像还没换（无扩展）/ 权限不足：降级到 numpy 扫描，不阻断启动
        logger.warning(f"[vector_store] pgvector 不可用，语义检索降级为 numpy 扫描：{e}")


def _vector_literal(vec) -> str:
    """转成 pgvector 文本字面量 '[0.1,0.2,...]'。

    7 位有效数字：float32 本身只有约 7 位十进制精度，再多只是无谓的体积。
    """
    vals = vec.tolist() if isinstance(vec, np.ndarray) else list(vec)
    return "[" + ",".join(f"{float(x):.7g}" for x in vals) + "]"


def insert_chunks(
    db: Session,
    *,
    project_id: int,
    branch: str,
    commit: str,
    model: str,
    items: list[tuple[int, object]],
    batch: int = 200,
) -> None:
    """批量写向量：items = [(chunk_id, 向量), ...]。

    scope 字段（项目/分支/commit/模型）由调用方直接传入——indexer 在落库时
    本来就知道这些值，比在 SQL 里子查询回查更快也更简单。
    用 executemany + 单条 INSERT：向量字面量走参数绑定，不拼 SQL。
    不可用（SQLite / 扩展缺失）时直接返回，调用方无需判断。
    """
    if not items or not available(db):
        return
    stmt = text(
        f"INSERT INTO {TABLE} "
        "(chunk_id, project_id, branch, \"commit\", model, dim, embedding) "
        "VALUES (:chunk_id, :project_id, :branch, :commit, :model, :dim,"
        " CAST(:vec AS vector)) "
        "ON CONFLICT (chunk_id) DO NOTHING"
    )
    for i in range(0, len(items), batch):
        part = items[i:i + batch]
        db.execute(stmt, [
            {
                "chunk_id": int(cid),
                "project_id": int(project_id),
                "branch": branch,
                "commit": commit,
                "model": model,
                "dim": len(vec),
                "vec": _vector_literal(vec),
            }
            for cid, vec in part
        ])


def search(
    db: Session,
    *,
    project_id: int,
    branch: str | None,
    commit: str,
    model: str,
    qvec,
    top_k: int,
) -> list[tuple[int, float]]:
    """余弦近邻查询，返回 [(chunk_id, score), ...]（score 越大越相近）。

    不可用或 SQL 异常时返回空列表，调用方据此降级到 numpy 全量扫描。
    """
    if not available(db):
        return []
    dim = len(qvec)
    where = ["project_id = :p", '"commit" = :c', "model = :m", "dim = :d"]
    params = {
        "p": project_id, "c": commit, "m": model, "d": dim,
        "q": _vector_literal(qvec), "k": max(1, int(top_k)),
    }
    if branch is not None:
        where.append("branch = :b")
        params["b"] = branch
    sql = (
        "SELECT chunk_id, 1 - (embedding <=> CAST(:q AS vector)) AS score "
        f"FROM {TABLE} WHERE {' AND '.join(where)} "
        "ORDER BY embedding <=> CAST(:q AS vector) LIMIT :k"
    )
    try:
        rows = db.execute(text(sql), params).all()
    except Exception:  # noqa: BLE001 —— 维度/扩展异常一律降级，不阻断提问
        return []
    return [(int(r[0]), float(r[1])) for r in rows]


def count_scope(db: Session, *, project_id: int, branch: str | None,
                commit: str, model: str) -> int:
    """该 scope 下已写入的向量条数（判断是否需要惰性回填）。"""
    if not available(db):
        return 0
    where = ["project_id = :p", '"commit" = :c', "model = :m"]
    params = {"p": project_id, "c": commit, "m": model}
    if branch is not None:
        where.append("branch = :b")
        params["b"] = branch
    try:
        return int(db.execute(text(
            f"SELECT count(*) FROM {TABLE} WHERE {' AND '.join(where)}"
        ), params).scalar() or 0)
    except Exception:  # noqa: BLE001
        return 0


def backfill_scope(db: Session, *, project_id: int, branch: str | None,
                   commit: str, model: str, batch: int = 500) -> int:
    """从 code_chunks.embedding(bytea) 回填向量表（零 API 成本）。

    老库升级后第一次检索时触发：把已有索引一次性搬进向量表，
    不用为了用上 pgvector 重跑整轮 embedding。
    """
    if not available(db):
        return 0
    from ..models import CodeChunk

    base = [
        CodeChunk.project_id == project_id,
        CodeChunk.commit == commit,
        CodeChunk.model == model,
    ]
    if branch is not None:
        base.append(CodeChunk.branch == branch)

    # 为什么用「主键分页」而不是 yield_per：
    # yield_per 在 Postgres 上走 psycopg 的服务端游标，每写完一批要 commit 落库，
    # 而 commit 会释放服务端游标 → 下一批 fetchmany 直接报
    # `InvalidCursorName: cursor does not exist`（NAS 的 Postgres 上必然复现）。
    # 改成 `id > last_id ORDER BY id LIMIT batch`：每批都是独立查询，
    # 内存只占一批（1000 行 ≈ 4MB），提交、续跑、断点都安全。
    last_id = 0
    n = 0
    while True:
        rows = (
            db.query(CodeChunk.id, CodeChunk.branch, CodeChunk.embedding)
            .filter(*base, CodeChunk.id > last_id)
            .order_by(CodeChunk.id)
            .limit(batch)
            .all()
        )
        if not rows:
            break
        last_id = int(rows[-1][0])
        # branch=None 时一批可能跨分支，按实际分支分组写入（向量表按 branch 过滤）
        groups: dict[str, list[tuple[int, object]]] = {}
        for cid, row_branch, raw in rows:
            if not raw:
                continue
            vec = np.frombuffer(raw, dtype=np.float32)
            groups.setdefault(row_branch, []).append((int(cid), vec))
        for b, items in groups.items():
            insert_chunks(db, project_id=project_id, branch=(branch or b),
                          commit=commit, model=model, items=items)
            n += len(items)
        db.commit()
    return n


# ---------- 后台回填（不阻塞提问） ----------
# 老库升级后向量表是空的；2 万块回填要几十秒，绝不能卡在用户的这次提问上。
# 做法：本次查询继续走 numpy 降级路径，同时起一个后台线程把数据搬进向量表；
# 下一次提问就走 pgvector。同一 scope 只跑一个回填线程。
_backfill_lock = threading.Lock()
_backfill_running: set[tuple] = set()


def schedule_backfill(*, project_id: int, branch: str | None,
                      commit: str, model: str) -> bool:
    """在后台线程回填指定 scope。已在进行中时返回 False。"""
    key = (project_id, branch or "", commit, model)
    with _backfill_lock:
        if key in _backfill_running:
            return False
        _backfill_running.add(key)

    def _run() -> None:
        # 线程内必须自建会话：不能复用请求的 Session（请求结束会 close）
        from ..database import SessionLocal

        db = SessionLocal()
        try:
            n = backfill_scope(
                db, project_id=project_id, branch=branch,
                commit=commit, model=model,
            )
            logger.info(f"[vector_store] 后台回填完成 project={project_id} "
                        f"branch={branch} commit={commit[:8]} 共 {n} 条")
        except Exception as e:  # noqa: BLE001 —— 回填失败不影响主流程
            db.rollback()
            logger.warning(f"[vector_store] 后台回填失败：{e}")
        finally:
            db.close()
            with _backfill_lock:
                _backfill_running.discard(key)

    threading.Thread(target=_run, daemon=True,
                     name=f"backfill-{project_id}-{branch}").start()
    return True
