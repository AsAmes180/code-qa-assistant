"""本地仓库冒烟脚本：验证 Git 同步、工作副本、代码检索链路（不依赖 Gitea / 大模型）。

用法（在 backend 目录下）：
    python scripts/smoke_local_repo.py
"""
import os
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# 【必须】仓库目录与数据库都隔离到临时目录。
# 1) 仓库目录：本脚本会删光项目重建，新项目会复用 id=1；若与真实后端共用
#    data/repos，sync_project 会把真实项目 1 的镜像 origin 改成本脚本的临时仓库
#    并 prune 掉其全部分支（不隔离就会真实发生，不是理论风险）。
# 2) 数据库：这里必须**强制赋值**，不能用 setdefault——README 教用户
#    `export DATABASE_URL=postgresql://...`，setdefault 会原样继承，脚本随后
#    删表重建，直接打到真实库上（与上面那次事故同源的风险）。
_smoke_dir = Path(tempfile.mkdtemp(prefix="smoke_local_"))
os.environ["DATA_DIR"] = str(_smoke_dir / "data")
os.environ["DATABASE_URL"] = f"sqlite:///{(_smoke_dir / 'smoke.db').as_posix()}"
os.environ["APP_ENV"] = "dev"

from app.crypto import encrypt_str  # noqa: E402
from app.database import Base, SessionLocal, engine  # noqa: E402
from app.models import Branch, Product, Project  # noqa: E402
from app.services import git_service  # noqa: E402


def sh(cmd, cwd=None):
    # 显式 UTF-8：中文 Windows 默认 GBK 解码，git 输出中文时会乱码/报错
    r = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True,
                       encoding="utf-8", errors="replace")
    if r.returncode != 0:
        raise RuntimeError(r.stderr)
    return r.stdout.strip()


def main():
    Base.metadata.create_all(bind=engine)
    tmp = Path(tempfile.mkdtemp(prefix="localrepo_"))
    src = tmp / "src"
    (src / "src" / "views").mkdir(parents=True)

    (src / "src" / "views" / "DeviceList.vue").write_text(
        """<template>
  <a-button :disabled="!canDeploy" @click="deploy">下发配置</a-button>
</template>
<script setup>
import { computed } from 'vue'
const props = defineProps({ device: Object })
const canDeploy = computed(() => props.device.online && props.device.status === 'idle')
function deploy() { /* ... */ }
</script>
""",
        encoding="utf-8",
    )
    (src / "README.md").write_text("# demo\n", encoding="utf-8")

    sh(["git", "init", "-q", "-b", "main"], src)
    sh(["git", "config", "user.email", "t@t.com"], src)
    sh(["git", "config", "user.name", "t"], src)
    sh(["git", "add", "."], src)
    sh(["git", "commit", "-q", "-m", "init"], src)

    db = SessionLocal()
    try:
        db.query(Project).delete()
        db.query(Product).delete()
        db.commit()
        p = Product(name="本地测试产品", description="")
        db.add(p)
        db.commit()
        proj = Project(
            product_id=p.id,
            name="demo-web",
            git_url=str(src),
            default_branch="main",
            ssh_private_key_enc=encrypt_str(""),
        )
        db.add(proj)
        db.commit()

        ok, msg = git_service.sync_project(db, proj)
        print(f"[1] 同步: ok={ok} msg={msg}")
        branches = db.query(Branch).filter_by(project_id=proj.id).all()
        print(f"[2] 分支: {[(b.name, b.head_commit[:8]) for b in branches]}")
        assert ok and branches, "同步或分支解析失败"

        head = git_service.branch_head_commit(proj, "main")
        assert head, "获取 commit 失败"
        root = git_service.prepare_worktree(proj, head)
        print(f"[3] 工作副本: {root.name}")

        from app.services.search_service import list_files, read_file, search_code

        hits = search_code(root, "canDeploy")
        print(f"[4] 检索 canDeploy: {len(hits)} 条，首条={hits[0] if hits else None}")
        assert hits, "代码检索失败"

        content = read_file(root, "src/views/DeviceList.vue", 1, 12)
        print(f"[5] 读文件: {content.get('line_start')}-{content.get('line_end')} 行，共 {content.get('total_lines')} 行")
        assert "canDeploy" in content.get("content", ""), "读取内容异常"

        print(f"[6] 目录: {list_files(root)[:5]}")
        git_service.cleanup_worktree(proj, root)
        print("\n✅ 本地链路验证通过（Git 同步 / 分支 / 工作副本 / 检索 / 读文件）")
    finally:
        db.close()


if __name__ == "__main__":
    main()
