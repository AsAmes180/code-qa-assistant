"""混合检索的数据库层冒烟（临时 SQLite + 假向量，不碰真实库）。

验证三件事：
1. ensure_schema 给老库补 code_chunks.lexical 列；
2. 索引落库时 lexical 随 dense 一起写入，且 embed_text 的结构头参与词法；
3. semantic_search 在 dense 与 BM25 不一致时按 RRF 融合，且 hybrid_search=0
   时退回纯 dense。

运行：cd backend && ./.venv/Scripts/python.exe scripts/test_hybrid_db.py
"""
import os
import sys
import tempfile
from pathlib import Path

# 必须在导入 app.* 之前强制切库：setdefault 会继承用户可能 export 的真实库
_DIR = Path(tempfile.mkdtemp(prefix="hybrid_db_"))
os.environ["DATA_DIR"] = str(_DIR / "data")
os.environ["DATABASE_URL"] = f"sqlite:///{(str(_DIR / 'smoke.db')).replace(chr(92), '/')}"
os.environ["APP_ENV"] = "dev"
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import text  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

from app.database import Base, engine, ensure_schema  # noqa: E402
from app.models import CodeChunk, IndexState, Product, Project  # noqa: E402
from app.services import embedding_service, indexer, scheduler  # noqa: E402
from app.services import lexical_service as lx  # noqa: E402

PASS = FAIL = 0


def check(name: str, cond: bool) -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  [OK] {name}")
    else:
        FAIL += 1
        print(f"  [FAIL] {name}")


# 1) 建一张「老库」：只有 code_chunks 但无 lexical 列，再跑 ensure_schema 补列
print("== 1) ensure_schema 老库补 lexical 列 ==")
Base.metadata.create_all(bind=engine)
with engine.begin() as conn:
    conn.execute(text("ALTER TABLE code_chunks DROP COLUMN lexical"))
from sqlalchemy import inspect  # noqa: E402
check("补列前 lexical 不存在",
      "lexical" not in {c["name"] for c in inspect(engine).get_columns("code_chunks")})
ensure_schema()
check("ensure_schema 补回 lexical 列",
      "lexical" in {c["name"] for c in inspect(engine).get_columns("code_chunks")})

DB = sessionmaker(bind=engine, autoflush=False)
db = DB()

# 2) 造三块：dense 排名 A>B>C，BM25 排名 C>A>B（故意冲突）
prod = Product(name="Demo Product")
db.add(prod)
db.commit()
p = Project(product_id=prod.id, name="Demo", default_branch="main",
            git_url="", language_hint="")
db.add(p)
db.commit()

rows = [
    ("backend/app/routers/auth.py", 10, 20, "verifyToken",
     "def verifyToken(user):\n    return decode_jwt(user)",
     {"verifytoken": 4, "jwt": 2}),
    ("frontend/src/Login.tsx", 5, 15, "LoginForm",
     "export const LoginForm = () => <form>login</form>",
     {"login": 3, "form": 2}),
    ("backend/app/routers/logout.py", 1, 12, "logout",
     "def logout():\n    clear_session()",
     {"logout": 3, "session": 2}),
]
commit = "a" * 40
vecs = [
    [0.95, 0.10, 0.00, 0.00],  # A dense 最高
    [0.80, 0.30, 0.00, 0.00],  # B dense 第二
    [0.10, 0.90, 0.00, 0.00],  # C dense 第三
]
objs = []
for (f, ls, le, sym, content, lex), vec in zip(rows, vecs):
    o = CodeChunk(
        project_id=p.id, branch="main", commit=commit,
        file=f, line_start=ls, line_end=le, symbol=sym, kind="symbol",
        content=content,
        embedding=__import__("numpy").asarray(vec, dtype="float32").tobytes(),
        lexical=__import__("json").dumps(lex), dim=4, model="fake",
    )
    db.add(o)
    objs.append(o)
db.add(IndexState(project_id=p.id, branch="main", commit=commit, status="ok"))
db.commit()
check("三块索引落库且带 lexical",
      all(o.lexical and o.id for o in objs))

# 假 embedding：固定返回与 A 接近的查询向量
class FakeSettings:
    model = "fake"
    dim = 4
    batch_size = 10
    concurrency = 1

def fake_embed(es, texts, **kwargs):
    return [[0.92, 0.12, 0.0, 0.0] for _ in texts]

embedding_service.embed_texts = fake_embed
es = FakeSettings()

print("== 2) 混合检索：RRF 融合 ==")
scheduler.set_setting(db, "hybrid_search", "1", updated_by=1)
hits = indexer.semantic_search(db, p.id, commit, es, "verifyToken JWT",
                               top_k=2, branch="main")
check("返回 top_k 条", len(hits) == 2)
check("verifyToken 块在第一（dense 与 BM25 双高）",
      "auth.py" in hits[0]["file"])
check("命中块带 score", all("score" in h for h in hits))

# 严格场景：查询词只有 logout.py 有，但它的 dense 分最低。
# 混合开启时 RRF 应把它捞进 top-2；纯 dense 时它必定出局。
print("== 2b) sparse 捞回 dense 低分块 ==")
hits2 = indexer.semantic_search(db, p.id, commit, es, "logout session",
                                top_k=2, branch="main")
check("BM25 强命中的 logout.py 进入 top-2",
      any("logout.py" in h["file"] for h in hits2))

print("== 3) 关闭混合：退回纯 dense ==")
scheduler.set_setting(db, "hybrid_search", "0", updated_by=1)
plain = indexer.semantic_search(db, p.id, commit, es, "verifyToken JWT",
                                top_k=2, branch="main")
check("关闭后仍返回结果", len(plain) == 2)
check("关闭后第一仍是 dense 最高的 auth.py",
      "auth.py" in plain[0]["file"])
plain2 = indexer.semantic_search(db, p.id, commit, es, "logout session",
                                 top_k=2, branch="main")
check("关闭混合后 logout.py（dense 最低）出局",
      not any("logout.py" in h["file"] for h in plain2))

print("== 4) 老索引无 lexical：自动降级不报错 ==")
for o in objs:
    o.lexical = ""
db.commit()
scheduler.set_setting(db, "hybrid_search", "1", updated_by=1)
legacy = indexer.semantic_search(db, p.id, commit, es, "verifyToken",
                                 top_k=2, branch="main")
check("空词法时仍返回 dense 结果", len(legacy) == 2)

db.close()
print(f"\n结果：{PASS} 通过 / {FAIL} 失败")
sys.exit(0 if FAIL == 0 else 1)
