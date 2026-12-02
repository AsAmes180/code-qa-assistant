"""dense 编码口径保护验证（临时 git 仓库 + 假向量，不碰真实库）。

验证：编码口径发生变化（结构头版本 → 纯正文版本）时，
重建必须强制全量重算，不能静默复用旧口径向量。

复用哈希键是 content，无法区分向量是用 embed_text 还是 content 编码的——
若不加口径标记，改了编码却全是旧向量，检索行为不变且不报错。本脚本用
「把旧向量替换成可识别的哨兵值」证明口径变化时它们没被复用。

运行：cd backend && ./.venv/Scripts/python.exe scripts/test_dense_schema.py
"""
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

# 必须在导入 app.* 之前强制切库/切数据目录（与 smoke_local_repo.py 同理）
_DIR = Path(tempfile.mkdtemp(prefix="dense_schema_"))
os.environ["DATA_DIR"] = str(_DIR / "data")
os.environ["DATABASE_URL"] = f"sqlite:///{str(_DIR / 'smoke.db').replace(chr(92), '/')}"
os.environ["APP_ENV"] = "dev"
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import numpy as np  # noqa: E402

from app.database import Base, SessionLocal, engine  # noqa: E402
from app.models import CodeChunk, IndexState, Product, Project  # noqa: E402
from app.services import embedding_service, git_service, indexer  # noqa: E402

PASS = FAIL = 0


def check(name: str, cond: bool) -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  [OK] {name}")
    else:
        FAIL += 1
        print(f"  [FAIL] {name}")


def sh(cmd, cwd=None):
    r = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True,
                       encoding="utf-8", errors="replace")
    if r.returncode != 0:
        raise RuntimeError(r.stderr)
    return r.stdout.strip()


class FakeSettings:
    model = "fake"
    dim = 4
    batch_size = 10
    concurrency = 1


# 每次向量化都返回「可识别」的向量：全 0.5，与哨兵旧向量（全 -9）明显不同。
def fake_embed(es, texts, **kwargs):
    return [[0.5, 0.5, 0.5, 0.5] for _ in texts]


# build_index 内部从库读 embedding 配置；测试里直接 patch 掉，省去造加密 key
_es = FakeSettings()
embedding_service.get_embedding_settings = lambda db: _es


def main():
    Base.metadata.create_all(bind=engine)
    src = _DIR / "src"
    (src / "pkg").mkdir(parents=True)
    (src / "pkg" / "auth.py").write_text(
        "def verify_token(token):\n    return token.upper()\n\n"
        "def check_role(role):\n    return role == 'admin'\n",
        encoding="utf-8",
    )
    sh(["git", "init", "-q", "-b", "main"], src)
    sh(["git", "config", "user.email", "t@t.com"], src)
    sh(["git", "config", "user.name", "t"], src)
    sh(["git", "add", "."], src)
    sh(["git", "commit", "-q", "-m", "init"], src)

    db = SessionLocal()
    try:
        pr = Product(name="p", description="")
        db.add(pr)
        db.commit()
        p = Project(name="p", default_branch="main", git_url=str(src),
                    language_hint="", product_id=pr.id)
        db.add(p)
        db.commit()
        embedding_service.embed_texts = fake_embed
        es = FakeSettings()

        print("== 1) 首次构建：stats 写入当前口径标记 ==")
        r = indexer.build_index(p.id, "main", force=True, trigger="manual")
        check("首次构建成功", r.get("ok") is True)
        st = indexer.get_state(db, p.id, "main")
        stats = json.loads(st.stats or "{}")
        check("stats 写入 dense_schema=当前版本",
              stats.get("dense_schema") == indexer.DENSE_SCHEMA)
        n1 = db.query(CodeChunk).filter_by(project_id=p.id).count()
        check("首次构建落库了块", n1 > 0)

        print("== 2) 模拟旧口径索引：stats 标成结构头口径 + 向量换成哨兵 ==")
        sentinel = np.asarray([-9.0, -9.0, -9.0, -9.0], dtype="float32").tobytes()
        for c in db.query(CodeChunk).filter_by(project_id=p.id).all():
            c.embedding = sentinel
        st.stats = json.dumps({"stage": "ok", "dense_schema": "embed_text-v1",
                               "files": 1, "chunks": n1})
        st.status = "ok"
        st.commit = git_service.branch_head_commit(p, "main")
        db.commit()
        check("哨兵向量已注入",
              all(c.embedding == sentinel
                  for c in db.query(CodeChunk).filter_by(project_id=p.id).all()))

        print("== 3) 口径变化后重建：必须全量重算，不复用哨兵 ==")
        r2 = indexer.build_index(p.id, "main", force=True, trigger="manual")
        check("重建成功", r2.get("ok") is True)
        # build_index 用独立 session 删除并重建了块，SQLite 自增 id 会复用
        # (1,2,3)；本 session 的 identity map 仍缓存着旧对象（值是哨兵），
        # 必须 expire 强制重新查询，否则读到的是缓存而非库里的新向量。
        db.expire_all()
        st2 = indexer.get_state(db, p.id, "main")
        stats2 = json.loads(st2.stats or "{}")
        check("重建后 stats 口径已更新为当前版本",
              stats2.get("dense_schema") == indexer.DENSE_SCHEMA)
        reused = stats2.get("reused", -1)
        check("复用块数为 0（旧向量被拒绝）", reused == 0)
        blocks3 = [(c.id, bytes(c.embedding), c.file, c.symbol)
                   for c in db.query(CodeChunk).filter_by(project_id=p.id).all()]
        vecs = [v for _, v, _, _ in blocks3]
        check("没有哨兵向量残留（全部重算）",
              bool(vecs) and all(v != sentinel for v in vecs))

        print("== 4) 口径一致时重建：正常复用（保护不误伤） ==")
        # 把当前向量换成新哨兵（全 7），stats 保持当前口径；重建应复用它们
        new_sentinel = np.asarray([7.0, 7.0, 7.0, 7.0], dtype="float32").tobytes()
        for c in db.query(CodeChunk).filter_by(project_id=p.id).all():
            c.embedding = new_sentinel
        db.commit()
        r3 = indexer.build_index(p.id, "main", force=True, trigger="manual")
        check("再次重建成功", r3.get("ok") is True)
        db.expire_all()
        st3 = indexer.get_state(db, p.id, "main")
        stats3 = json.loads(st3.stats or "{}")
        check("口径一致时复用块数 > 0（未误伤）", stats3.get("reused", 0) > 0)
        vecs3 = [bytes(c.embedding) for c in
                 db.query(CodeChunk).filter_by(project_id=p.id).all()]
        check("口径一致时新哨兵被保留（确实复用了）",
              all(v == new_sentinel for v in vecs3))
    finally:
        db.close()

    print(f"\n结果：{PASS} 通过 / {FAIL} 失败")
    sys.exit(0 if FAIL == 0 else 1)


if __name__ == "__main__":
    main()
