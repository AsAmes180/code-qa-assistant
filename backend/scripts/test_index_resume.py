"""索引构建的断点续建 / 分批落库 / 进度 验证脚本（自包含，不碰真实库）。

用假向量替换 embed_texts：追加新文件后 force 重建，跑到中途抛异常模拟
中断，重跑应复用已落库的块（reused>0）从断点继续，且最终状态为 ok。

要点：落库批次 embed_group 固定 max(200, ...)（indexer.py 的设计下限），
所以块数必须超过 200 才能触发多批落库——首建 25 个文件约 250 块，
再追加 22 个新文件（约 220 块新内容）后中断，才能留下真正的半成品。

与 test_dense_schema.py 同一套模式：临时 SQLite + 临时 git 仓库 + 假向量，
不改任何全局环境（DATA_DIR / DATABASE_URL 在导入 app.* 前注入本进程）。

运行：cd backend && python scripts/test_index_resume.py
"""
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

# 必须在导入 app.* 之前强制切库/切数据目录（与 test_dense_schema.py 同理）
_DIR = Path(tempfile.mkdtemp(prefix="index_resume_"))
os.environ["DATA_DIR"] = str(_DIR / "data")
os.environ["DATABASE_URL"] = f"sqlite:///{str(_DIR / 'smoke.db').replace(chr(92), '/')}"
os.environ["APP_ENV"] = "dev"
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.database import Base, SessionLocal, engine  # noqa: E402
from app.models import CodeChunk, Product, Project  # noqa: E402
from app.services import embedding_service, indexer  # noqa: E402

DIM = 8
PASS = FAIL = 0
STATE = {"calls": 0, "fail_after": None}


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
    dim = DIM
    batch_size = 5
    concurrency = 1


def fake_embed(es, texts, **kwargs):
    """确定性假向量（按文本哈希），可设定第 N 次调用后抛异常模拟中断。"""
    import hashlib

    out = []
    for t in texts:
        STATE["calls"] += 1
        if STATE["fail_after"] and STATE["calls"] > STATE["fail_after"]:
            raise RuntimeError("模拟中断：上游 500")
        h = hashlib.sha1(t.encode("utf-8")).digest()
        out.append([(h[i] / 255.0) for i in range(DIM)])
    return out


embedding_service.get_embedding_settings = lambda db: FakeSettings()
embedding_service.embed_texts = fake_embed


def write_module(src: Path, m: str, n_funcs: int = 10) -> None:
    lines = []
    for i in range(n_funcs):
        lines.append(
            f"def func_{m}_{i}(x):\n"
            f"    \"\"\"文档 {m}-{i}。\"\"\"\n"
            f"    y = x + {i}\n"
            f"    if y > {i}:\n"
            f"        return y * 2\n"
            f"    return y - 1\n\n"
        )
    (src / f"mod_{m}.py").write_text("".join(lines), encoding="utf-8")


def git_commit(src: Path, msg: str) -> None:
    sh(["git", "add", "."], src)
    sh(["git", "commit", "-q", "-m", msg], src)


def rows_for(db, pid: int) -> int:
    return db.query(CodeChunk).filter_by(project_id=pid, branch="main").count()


def main():
    Base.metadata.create_all(bind=engine)
    src = _DIR / "src"
    src.mkdir(parents=True)
    sh(["git", "init", "-q", "-b", "main"], src)
    sh(["git", "config", "user.email", "t@t.com"], src)
    sh(["git", "config", "user.name", "t"], src)
    for m in range(25):
        write_module(src, f"a{m:02d}")
    git_commit(src, "init")

    db = SessionLocal()
    try:
        pr = Product(name="p", description="")
        db.add(pr)
        db.commit()
        p = Project(name="p", default_branch="main", git_url=str(src),
                    language_hint="python", product_id=pr.id)
        db.add(p)
        db.commit()
        pid = p.id
    finally:
        db.close()

    print("== 0) 首建：确定旧内容块数 ==")
    STATE["calls"] = 0
    STATE["fail_after"] = None
    r = indexer.build_index(pid, "main", force=True, trigger="manual")
    check("首次构建成功", r.get("ok") is True)
    db = SessionLocal()
    try:
        db.expire_all()
        st = indexer.get_state(db, pid, "main")
        base_total = json.loads(st.stats or "{}").get("chunks", 0)
    finally:
        db.close()
    check(f"首建块数超过一个落库批次（{base_total} > 200）", base_total > 200)
    check(f"首建真实调了 embedding（{STATE['calls']} 次）",
          STATE["calls"] == base_total)

    print("\n== 1) 追加新内容后 force 重建：中途中断，旧内容复用、新内容留半成品 ==")
    # 追加约 220 块新内容：旧 250 块全部复用（不走 embedding），新内容分
    # 两个批次（200 + 20）落库。fail_after=210 → 第 2 批（第 211 次调用）
    # 抛异常，整批丢弃 → 已落库 = 旧复用 250 + 第 1 批 200 = 450 < 470。
    for m in range(22):
        write_module(src, f"b{m:02d}")
    git_commit(src, "append")
    STATE["calls"] = 0
    STATE["fail_after"] = 210
    r = indexer.build_index(pid, "main", force=True, trigger="manual")
    check("中断构建返回失败", r.get("ok") is not True)
    db = SessionLocal()
    try:
        db.expire_all()
        st = indexer.get_state(db, pid, "main")
        check("状态已置 error（不会卡假进度）", st is not None and st.status == "error")
        check("错误信息带断点提示（已完成 X 块已保存）",
              "已保存" in (st.error or ""))
        saved = rows_for(db, pid)
        total2 = json.loads(st.stats or "{}").get("chunks", 0)
        check(f"旧内容全部保留（{saved} ≥ {base_total}）", saved >= base_total)
        check(f"中断时留了半成品（0 < {saved} < {total2}）", 0 < saved < total2)
    finally:
        db.close()

    print("\n== 2) 重跑续建：复用已落库块 + 补齐剩余 ==")
    STATE["calls"] = 0
    STATE["fail_after"] = None
    r = indexer.build_index(pid, "main", force=True, trigger="manual")
    check("续建成功", r.get("ok") is True)
    db = SessionLocal()
    try:
        db.expire_all()
        st = indexer.get_state(db, pid, "main")
        stats = json.loads(st.stats or "{}")
        check("状态回到 ok", st.status == "ok")
        check(f"续建复用了断点块（reused={stats.get('reused')} == 半成品数）",
              stats.get("reused") == saved)
        check(f"只补算了剩余块（embed 调用 {STATE['calls']} == total-reused）",
              STATE["calls"] == stats.get("chunks", 0) - stats.get("reused", 0))
        check("全部块落库", rows_for(db, pid) == stats.get("chunks"))
    finally:
        db.close()

    print("\n== 3) 同 commit 非强制重建：直接跳过 ==")
    STATE["calls"] = 0
    r = indexer.build_index(pid, "main", force=False, trigger="manual")
    check("返回「已有索引无需重建」", "已有索引" in r.get("message", ""))
    check("跳过路径零 embedding 调用", STATE["calls"] == 0)

    print("\n== 4) force 重建：全部复用，零 API 调用 ==")
    STATE["calls"] = 0
    r = indexer.build_index(pid, "main", force=True, trigger="manual")
    check("重建成功", r.get("ok") is True)
    check(f"全部复用（{STATE['calls']} 次 embedding 调用）", STATE["calls"] == 0)
    db = SessionLocal()
    try:
        db.expire_all()
        stats = json.loads(indexer.get_state(db, pid, "main").stats or "{}")
        check(f"reused == total（{stats.get('reused')}/{stats.get('chunks')}）",
              stats.get("reused") == stats.get("chunks"))
    finally:
        db.close()

    print(f"\n结果：{PASS} 通过 / {FAIL} 失败")
    sys.exit(0 if FAIL == 0 else 1)


if __name__ == "__main__":
    main()
