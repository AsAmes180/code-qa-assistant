"""Git 操作服务：mirror 克隆/更新、分支列表、worktree 工作副本。全程只读。

支持 SSH（Deploy Key）与 HTTP(S)（可选 用户名+令牌，经 http.extraheader 注入，
凭据只存在于单次命令的内存中，不写入 .git/config，不进日志）。
"""
import base64
import logging
import os
import subprocess
import threading
from pathlib import Path

from sqlalchemy.orm import Session

from ..config import REPOS_DIR, WORKTREES_DIR, settings
from ..crypto import decrypt_str
from ..models import Branch, Project
from .git_url import url_type
from .ssh_service import write_temp_private_key


# 子进程输出统一按 UTF-8 解码。
# 背景：Windows 中文版 Python 的 subprocess 在 text=True 且未指定 encoding 时，
# 会用系统 ANSI 代码页（cp936/GBK）解码子进程输出；而 git 输出的是 UTF-8
# （分支名、路径、以及本地化消息里的中文）。一旦遇到 GBK 解不了的字节，
# 读取线程直接抛 UnicodeDecodeError，且**整个 stdout 会变成 None**（不是截断），
# 下游 proc.stdout.splitlines() 就报 AttributeError，同步任务莫名失败。
# errors="replace" 是双保险：将来遇到非 UTF-8 的野字节也不会再崩。
_PROC_TEXT_KW = {"capture_output": True, "text": True,
                 "encoding": "utf-8", "errors": "replace"}

# 让 git 用英文输出消息（LC_ALL=C）。否则中文 Windows 上 git 会打印中文提示，
# 这些提示的字节编码并不稳定（UTF-8 / GBK 混杂），是上面那个崩法最常见的触发源。
_MSG_ENV = {"LC_ALL": "C", "LANG": "C"}


# ---- worktree 引用计数（进程内） ----
# 同一 (project, commit) 的工作副本可能被并发的分析线程 / 索引线程同时使用。
# _wt_refs 记录每个路径的使用者数量；_wt_locks 给每个路径一把建/删用的锁，
# 保证「检查存在 → git worktree add」这段不会有两个线程同时进入。
# 局限与 locks.py 相同：只在一个进程内有效（当前单实例部署足够）。
_wt_refs_guard = threading.Lock()
_wt_refs: dict[str, int] = {}
_wt_locks_guard = threading.Lock()
_wt_locks: dict[str, threading.Lock] = {}


def _wt_lock_for(key: str) -> threading.Lock:
    with _wt_locks_guard:
        return _wt_locks.setdefault(key, threading.Lock())


def _run(cmd: list[str], env: dict, cwd: str | None = None,
         timeout: int | None = None):
    return subprocess.run(
        cmd, env=env, cwd=cwd,
        timeout=timeout if timeout is not None else settings.GIT_TIMEOUT,
        **_PROC_TEXT_KW,
    )


def _out(proc) -> str:
    """stdout（解码失败的极端情况下可能是 None，兜底为空串）。"""
    return proc.stdout or ""


def _err(proc) -> str:
    """优先报错输出，其次普通输出；同样兜底 None。"""
    return (proc.stderr or proc.stdout or "").strip()


def _git_env(project: Project, key_file: Path | None) -> dict:
    # 继承父环境（保留代理、语言等系统配置），再覆盖 git 需要的项
    env = os.environ.copy()
    env.update({
        "GIT_TERMINAL_PROMPT": "0",  # 禁止交互式输入账号密码
        "HOME": str(WORKTREES_DIR.parent),
        "GIT_CONFIG_NOSYSTEM": "1",
        **_MSG_ENV,                   # git 消息统一英文，规避中文编码不稳定
    })
    # 回环地址永远直连（追加上，不覆盖用户已有的 NO_PROXY）
    loopback = ("localhost", "127.0.0.1", "::1")
    for var in ("NO_PROXY", "no_proxy"):
        parts = [p.strip() for p in env.get(var, "").split(",") if p.strip()]
        env[var] = ",".join(parts + [h for h in loopback if h not in parts])
    if key_file:
        ssh_cmd = (
            f'ssh -i "{key_file}" -o IdentitiesOnly=yes '
            "-o StrictHostKeyChecking=accept-new -o BatchMode=yes"
        )
        env["GIT_SSH_COMMAND"] = ssh_cmd
    return env


def _http_auth_header(project: Project) -> str | None:
    """HTTP(S) 仓库的 Basic 凭据头（Gitea / GitLab 的令牌均可作为密码使用）。"""
    if url_type(project.git_url) != "http":
        return None
    token = ""
    if project.auth_token_enc:
        try:
            token = decrypt_str(project.auth_token_enc)
        except ValueError:
            token = ""
    if not project.auth_user and not token:
        return None  # 匿名访问（公开仓库）
    # Gitea 支持「令牌当用户名、密码留空」；没填用户名时按这种方式试，避免 Basic 认证空用户名被拒
    user = project.auth_user or token
    password = token if project.auth_user else ""
    cred = f"{user}:{password}"
    return "Basic " + base64.b64encode(cred.encode()).decode()


# git 在 HTTP 认证失败时会转去交互式询问账号密码，而服务端禁用了交互，
# 于是只抛 "could not read Username ... terminal prompts disabled"，对使用者毫无指引。
_AUTH_FAIL_MARKS = (
    "could not read username",
    "terminal prompts disabled",
    "authentication failed",
    "failed to authenticate",
    "401 unauthorized",
    "invalid credentials",
)


def _explain_error(project: Project, raw: str) -> str:
    """把 git 的认证类报错翻译成可操作的提示。"""
    if url_type(project.git_url) != "http":
        return raw
    low = raw.lower()
    if not any(m in low for m in _AUTH_FAIL_MARKS):
        return raw
    if not project.auth_user:
        return (
            "仓库要求 HTTP 认证，但该项目没有填写用户名 —— Gitea 的 Basic 认证必须同时提供"
            "用户名与令牌（只有令牌过不了）。请到「编辑项目」补上 Gitea 用户名，"
            "并填写有效的访问令牌（Gitea：设置 → 应用 → 生成令牌，勾选 repo 读权限）。"
        )
    return (
        f"HTTP 认证未通过：用户名「{project.auth_user}」或令牌/密码无效（Gitea 返回 401）。"
        "请确认令牌未过期且具备 repo 读权限，然后到「编辑项目」重新填写；"
        "若仓库已改为公开，也可清空凭据改用匿名访问。"
    )


def _git_cmd(project: Project, key_file: Path | None) -> list[str]:
    """git 命令前缀：按需附加 http 认证头（-c 只作用于本次命令，不持久化）。"""
    # core.quotepath=false：分支名/路径里的中文按原样输出，不转成 \344\270\255 八进制
    cmd = ["git", "-c", "core.quotepath=false"]
    header = _http_auth_header(project)
    if header:
        cmd += ["-c", f"http.extraheader=Authorization: {header}"]
    return cmd


def _local_env() -> dict:
    """本地仓库操作（不联网）用的最小环境：禁交互 + 英文消息。

    刻意保持"最小环境"而不继承 os.environ：worktree 相关命令在继承环境 +
    收窄 PATH 的组合下会报 `cannot spawn git`（父环境里的 MSYS/EXEPATH 干扰
    git 查找自身子命令），历史上就是靠最小环境跑通的。
    """
    return {"GIT_TERMINAL_PROMPT": "0", **_MSG_ENV}


# 镜像仓库路径：data/repos/<project_id>.git，按项目 id 而不是名字，改名不受影响。
def bare_repo_path(project_id: int) -> Path:
    return REPOS_DIR / f"{project_id}.git"


def with_private_key(project: Project):
    """上下文辅助：解密私钥写临时文件，返回 key_file（SSH 仓库才需要）。"""
    key_file = None
    if url_type(project.git_url) == "ssh" and project.ssh_private_key_enc:
        try:
            pem = decrypt_str(project.ssh_private_key_enc)
            key_file = write_temp_private_key(pem, token=str(project.id))
        except ValueError:
            key_file = None
    return key_file


# 连通性测试：ls-remote 只读探测，不 clone、不落盘，因此可以频繁点。
# 失败时经 _explain_error 翻译成人话（尤其 HTTP 401 的指引）。
def test_connection(project: Project) -> tuple[bool, str]:
    key_file = with_private_key(project)
    try:
        env = _git_env(project, key_file)
        cmd = _git_cmd(project, key_file) + ["ls-remote", project.git_url, "HEAD"]
        proc = _run(cmd, env, timeout=60)
        if proc.returncode == 0:
            return True, "连接成功：" + (_out(proc).strip() or "(空仓库)")
        return False, "连接失败：" + _explain_error(project, _err(proc)[:500])
    except subprocess.TimeoutExpired:
        return False, "连接超时（60s）"
    except FileNotFoundError:
        return False, "未找到 git 命令，请确认服务器已安装 git"
    finally:
        if key_file:
            key_file.unlink(missing_ok=True)


def sync_project(
    db: Session, project: Project, timeout: int | None = None,
    auto_index: bool = True,
) -> tuple[bool, str]:
    """mirror 克隆/更新仓库并刷新分支表。

    timeout 为单条 git 命令的等待上限（秒），None 用全局 GIT_TIMEOUT。
    自动同步会传更小的值，避免用户点「去提问」时被长时间的 fetch 卡住。
    auto_index=False 供「构建前预同步」等场景使用：调用方自己马上就要建索引，
    不需要同步钩子再触发一轮 start_build（会与本分支的构建锁互斥白跑一趟）。
    """
    repo = bare_repo_path(project.id)
    key_file = with_private_key(project)
    try:
        env = _git_env(project, key_file)
        git = _git_cmd(project, key_file)
        if not (repo / "HEAD").exists():
            proc = _run(
                git + ["clone", "--mirror", project.git_url, str(repo)], env, timeout=timeout
            )
        else:
            # 管理员可能修改过仓库地址：镜像里的 origin 还指向克隆时的旧地址，
            # 而 remote update 只认镜像里的 URL（连接测试用的才是数据库里的新地址）。
            # 因此同步前先对齐，避免「测试通过但同步仍连旧地址」的错位。
            cur = _run(["git", "remote", "get-url", "origin"], env, cwd=str(repo), timeout=15)
            if cur.returncode == 0 and _out(cur).strip() != project.git_url:
                realign = _run(
                    git + ["remote", "set-url", "origin", project.git_url],
                    env, cwd=str(repo), timeout=15,
                )
                if realign.returncode == 0:
                    logging.getLogger(__name__).info(
                        "项目 %s 仓库地址已变更，镜像 origin 已对齐为 %s",
                        project.id, project.git_url,
                    )
            proc = _run(
                git + ["remote", "update", "--prune"], env, cwd=str(repo), timeout=timeout
            )
        if proc.returncode != 0:
            msg = _explain_error(project, _err(proc)[:800])
            project.status = "error"
            project.last_error = msg
            # 必须落库：调用方有的用请求级 session（sync-now）、有的在后台线程里
            # db.close()，不 commit 的话「失败状态 / 失败原因」全被丢弃，
            # 前端只看到旧状态，同步失败像没发生过（超时分支一直是对的）。
            db.commit()
            return False, msg

        # 解析分支（用 git 前缀而非裸 "git"，以带上 -c core.quotepath=false）
        proc = _run(
            git + [
                "for-each-ref",
                "--format=%(refname:short)%09%(objectname)",
                "refs/heads",
            ],
            env,
            cwd=str(repo),
        )
        if proc.returncode != 0:
            msg = _explain_error(project, _err(proc)[:800])
            project.status = "error"
            project.last_error = msg
            db.commit()  # 同上：失败状态必须落库，否则前端看不到
            return False, msg

        remote_branches = []
        for line in _out(proc).splitlines():
            if "\t" not in line:
                continue
            name, commit = line.split("\t", 1)
            name = name.removeprefix("refs/heads/")
            if name:
                remote_branches.append((name, commit))

        existing = {b.name: b for b in project.branches}
        seen = set()
        for name, commit in remote_branches:
            seen.add(name)
            b = existing.get(name)
            if b:
                b.head_commit = commit
                b.is_default = name == project.default_branch
            else:
                db.add(
                    Branch(
                        project_id=project.id,
                        name=name,
                        head_commit=commit,
                        is_default=name == project.default_branch,
                    )
                )
        for name, b in existing.items():
            if name not in seen:
                db.delete(b)

        from datetime import datetime, timezone

        project.status = "ok"
        project.last_error = ""
        project.last_synced_at = datetime.now(timezone.utc)
        db.commit()
        # 同步成功后按系统设置决定是否自动重建语义索引（后台线程，不阻塞同步）
        if auto_index:
            _maybe_auto_index(project.id)
        if not remote_branches:
            return True, "同步完成，但远端没有任何分支（可能是空仓库）"
        return True, f"同步完成，共 {len(remote_branches)} 个分支"
    except subprocess.TimeoutExpired:
        msg = "同步超时"
        project.status = "error"
        project.last_error = msg
        db.commit()
        return False, msg
    finally:
        if key_file:
            key_file.unlink(missing_ok=True)


# 取分支 head commit。**返回 None 表示分支不存在或镜像尚未同步**，
# 所有调用方都必须处理这个 None（索引构建直接 return 会让状态卡在「排队」）。
def branch_head_commit(project: Project, branch: str) -> str | None:
    repo = bare_repo_path(project.id)
    proc = _run(
        ["git", "rev-parse", f"refs/heads/{branch}"],
        _local_env(),
        cwd=str(repo),
        timeout=30,
    )
    if proc.returncode == 0:
        return _out(proc).strip() or None
    return None


def resolve_branch_commit(project: Project, branch: str, fallback: str = "") -> str:
    """取分支当前 head，失败时退回 fallback（不抛错）。

    用于「创建会话时冻结 base_commit」：这一步只是顺手取一个最新值，
    不能因为镜像仓库还没建好、或 git 偶发超时，就把「新建会话」打成 500。
    """
    try:
        if not bare_repo_path(project.id).exists():
            return fallback
        return branch_head_commit(project, branch) or fallback
    except (OSError, subprocess.SubprocessError):
        return fallback


def commit_exists(project: Project, commit: str) -> bool:
    """镜像仓库里是否还留着这个 commit 的对象。

    会话冻结的 base_commit 全靠它：正常 fetch 不会删对象（代码里没有 gc --prune），
    但远端强推 + 人工 gc 之后旧 commit 可能就没了。这时必须改用分支最新提交，
    否则 worktree add 直接失败、整轮分析报错——对用户来说是「翻旧会话突然全坏」。
    """
    if not commit or len(commit) < 7:
        return False
    repo = bare_repo_path(project.id)
    if not repo.exists():
        return False
    proc = _run(
        ["git", "cat-file", "-e", f"{commit}^{{commit}}"],
        _local_env(),
        cwd=str(repo),
        timeout=30,
    )
    return proc.returncode == 0


def prepare_worktree(project: Project, commit: str) -> Path:
    """在指定 commit 上建立只读工作副本，返回路径。

    同一个 (项目, commit) 的副本会被**并发复用**（两个用户同时问同一分支、
    或分析线程与索引线程撞在一起），因此这里必须做引用计数：
    先到者建目录，后到者只 +1；清理时减到 0 才真正 remove。
    否则会出现「A 还在读文件，B 的 finally 把目录删了」——工具全部报文件不存在，
    引用校验也全变「未核实」。
    """
    repo = bare_repo_path(project.id)
    wt = WORKTREES_DIR / f"p{project.id}_{commit[:12]}"
    key = str(wt)
    with _wt_lock_for(key):
        if not wt.exists():
            proc = _run(
                ["git", "worktree", "add", "--detach", str(wt), commit],
                {
                    **_local_env(),
                    # 刻意收窄 PATH：让 git 走自身 exec-path，避免撞上环境里别的 git
                    "PATH": "/usr/local/bin:/usr/bin:/bin:C:\\Windows\\System32:C:\\Windows",
                },
                cwd=str(repo),
                timeout=180,
            )
            if proc.returncode != 0:
                raise RuntimeError("建立工作副本失败: " + _err(proc)[:500])
        with _wt_refs_guard:
            _wt_refs[key] = _wt_refs.get(key, 0) + 1
    return wt


# 清理工作副本：先 remove --force（目录可能被占用/有改动），再 prune 掉失效登记。
# 调用方一律放在 finally 里，否则分析异常会残留目录占满磁盘。
def cleanup_worktree(project: Project, wt: Path):
    key = str(wt)
    with _wt_lock_for(key):
        with _wt_refs_guard:
            left = _wt_refs.get(key, 0) - 1
            if left > 0:
                # 还有别的使用者在读这份副本，最后一个人负责删
                _wt_refs[key] = left
                return
            _wt_refs.pop(key, None)
    repo = bare_repo_path(project.id)
    _run(
        ["git", "worktree", "remove", "--force", str(wt)],
        _local_env(),
        cwd=str(repo),
        timeout=60,
    )
    _run(
        ["git", "worktree", "prune"],
        _local_env(),
        cwd=str(repo),
        timeout=60,
    )


def _maybe_auto_index(project_id: int) -> None:
    """同步成功后按系统设置触发自动索引（绝不抛错、绝不阻塞同步流程）。

    分支级策略：刷新「默认分支」+「已有索引的分支」（按
    index_states 中 status=ok 的行），让正在被使用的发行分支保持新鲜；
    从未建过索引的分支不自动建，避免把仓库几十个分支全建一遍。
    增量策略：目标 commit 已有索引时 build_index 会直接跳过，
    只有代码真的更新（head 变化）才会产生 embedding 调用。
    """
    try:
        from ..database import SessionLocal
        from ..models import IndexState
        from . import embedding_service, indexer

        db = SessionLocal()
        try:
            if not indexer.auto_index_enabled(db):
                return
            if embedding_service.get_embedding_settings(db) is None:
                return
            project = db.get(Project, project_id)
            if not project:
                return
            targets = {project.default_branch}
            for st in (
                db.query(IndexState)
                .filter_by(project_id=project_id, status="ok")
                .all()
            ):
                targets.add(st.branch)
        finally:
            db.close()
        for branch in sorted(targets):
            # 同步后的自动索引没有明确的触发人（定时任务/手动同步都可能走到这），
            # 台账记为系统触发（user_id=NULL，界面显示「系统」）
            indexer.start_build(project_id, branch=branch, trigger="sync")
    except Exception:  # noqa: BLE001
        pass
