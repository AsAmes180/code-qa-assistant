"""pgvector 链路自检（容器内执行，不调 LLM、不动数据）。

用法（容器内执行）：
    docker compose exec backend python scripts/verify_pgvector.py

检查项：
    1) 当前库是否为 PostgreSQL、vector 扩展是否已安装；
    2) 检索表 code_chunk_vectors 是否存在、各分支向量条数 vs chunk 条数；
    3) 用某个已索引块自身的向量做一次 `<=>` 查询：命中第一应是它自己、
       得分≈1.0 —— 这条能证明扩展、类型转换、SQL 语法、数据全部可用。
"""

import sys

sys.path.insert(0, "/app")  # 容器内工作目录；本地执行时由调用方保证 path

from sqlalchemy import text  # noqa: E402

from app.database import SessionLocal, engine  # noqa: E402
from app.models import CodeChunk, Project  # noqa: E402
from app.services import vector_store  # noqa: E402


def main() -> int:
    print(f"[1] dialect = {engine.dialect.name}")
    if engine.dialect.name != "postgresql":
        print("    非 PostgreSQL（本地 SQLite），pgvector 不适用，属正常降级。")
        return 0

    db = SessionLocal()
    try:
        ext = db.execute(text(
            "SELECT extversion FROM pg_extension WHERE extname = 'vector'"
        )).first()
        if not ext:
            print("    ✗ vector 扩展未安装：db 镜像还是 postgres:16-alpine？")
            return 1
        print(f"    ✓ vector 扩展已安装，版本 {ext[0]}")

        has_table = db.execute(text(
            "SELECT to_regclass('code_chunk_vectors') IS NOT NULL"
        )).scalar()
        print(f"[2] code_chunk_vectors 存在 = {has_table}")
        if not has_table:
            print("    ✗ 表不存在：重启 backend 会自动建（vector_store.ensure_schema）")
            return 1

        total_v = db.execute(text(
            "SELECT count(*) FROM code_chunk_vectors")).scalar()
        print(f"    向量行数 = {total_v}")

        rows = db.execute(text(
            """
            SELECT c.project_id, c.branch,
                   count(*) AS chunks,
                   count(v.chunk_id) AS vectors
            FROM code_chunks c
            LEFT JOIN code_chunk_vectors v ON v.chunk_id = c.id
            GROUP BY c.project_id, c.branch
            ORDER BY c.project_id, c.branch
            """
        )).all()
        for pid, branch, chunks, vectors in rows:
            flag = "✓" if vectors >= chunks else "… 未回填（首次检索会自动补齐）"
            print(f"    project={pid} branch={branch}: chunks={chunks} "
                  f"vectors={vectors} {flag}")

        row = db.query(CodeChunk).filter(
            CodeChunk.embedding.isnot(None)).first()
        if row is None:
            print("[3] 库里没有索引块，跳过检索验证")
            return 0

        import numpy as np

        qvec = np.frombuffer(row.embedding, dtype=np.float32)
        proj = db.get(Project, row.project_id)
        print(f"[3] 用块 #{row.id}（{row.file}:{row.line_start}，"
              f"项目 {getattr(proj, 'name', row.project_id)}）自身向量检索…")
        # 该块可能还没进向量表：先按 scope 回填一次（幂等、零 API）
        if vector_store.count_scope(
            db, project_id=row.project_id, branch=row.branch,
            commit=row.commit, model=row.model,
        ) == 0:
            n = vector_store.backfill_scope(
                db, project_id=row.project_id, branch=row.branch,
                commit=row.commit, model=row.model,
            )
            print(f"    已回填 {n} 条向量")

        hits = vector_store.search(
            db, project_id=row.project_id, branch=row.branch,
            commit=row.commit, model=row.model, qvec=qvec, top_k=3,
        )
        if not hits:
            print("    ✗ 查询返回空：检查 code_chunks.model 与向量表是否一致")
            return 1
        top_id, top_score = hits[0]
        print(f"    top1 chunk_id={top_id} score={top_score:.4f}")
        ok = top_id == row.id and top_score > 0.99
        print("    ✓ 自检通过：命中自身且得分≈1" if ok
              else "    ! 未命中自身（数据可能只写入了一部分，可重建索引）")
        return 0 if ok else 2
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
