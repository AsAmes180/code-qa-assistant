# 项目管理：Gitea 仓库接入、连通测试、同步、分支刷新、SSH 公钥、保鲜检查。
#
# URL 前缀不统一（/products/{id}/projects 与 /projects/{id}）是因为「创建项目」必须先有产品，
# 而后续操作只认项目 id。
#
# 同步的三种触发方式与互斥（都走 per-project 锁）：
# - sync-now   管理端手动，同步等待结果；
# - sync       后台线程执行，立即返回；
# - ensure-sync「去提问」前的保鲜检查：服务端时间判断是否过期，超时就同步，
#              拿不到锁/失败都**不阻塞提问**（沿用旧镜像）。
# 另有定时同步线程（services/scheduler.py）走同一把锁。

from datetime import datetime, timezone

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
from sqlalchemy.orm import Session

from ..config import settings
from ..database import SessionLocal, get_db
from ..deps import get_current_user, get_product_or_403, require_admin
from ..models import (
    Branch,
    CodeChunk,
    CodeSymbol,
    Conversation,
    IndexState,
    Project,
    Question,
    QuestionFeedback,
    TestCase,
    TestRun,
    TestRunItem,
    User,
)
from ..schemas import (
    BranchOut, EnsureSyncOut, ProjectIn, ProjectOut, ProjectPatchIn, SshKeyOut,
    TestResult,
)
from ..locks import project_lock as _project_lock
from ..services import git_service
from ..services.git_url import parse_git_url, url_type
from ..services.ssh_service import generate_keypair
from ..crypto import encrypt_str

router = APIRouter(tags=["projects"])

def _aware(dt: datetime | None) -> datetime | None:
    """SQLite 读回的时间是 naive（数值为 UTC），补上时区后才能和服务端时间相减。"""
    if dt is None:
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


# 把「距今多少秒」说成人话（刚刚 / N 分钟前 / N 小时前 / N 天前），仅用于提示文案。
def _age_text(seconds: int) -> str:
    if seconds < 60:
        return f"{seconds} 秒"
    if seconds < 3600:
        return f"{seconds // 60} 分钟"
    if seconds < 86400:
        return f"{seconds // 3600} 小时"
    return f"{seconds // 86400} 天"


def _project_out(p: Project) -> dict:
    out = ProjectOut.model_validate(p).model_dump(mode="json")
    out["url_type"] = url_type(p.git_url)
    out["has_auth"] = bool(p.auth_user or p.auth_token_enc)
    return out


@router.get("/products/{product_id}/projects", response_model=list[ProjectOut])
def list_projects(
    product_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    get_product_or_403(db, user, product_id)
    projects = db.query(Project).filter_by(product_id=product_id).order_by(Project.name).all()
    return [_project_out(p) for p in projects]


# 新建项目：解析 git 地址（剥离 URL 内嵌凭据）→ SSH 项目自动生成密钥对 →
# 首次同步放到后台（大仓库 clone 很慢，不能卡住表单提交）。
@router.post("/products/{product_id}/projects", status_code=201)
def create_project(
    product_id: int,
    body: ProjectIn,
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
):
    from ..models import Product

    if not db.get(Product, product_id):
        raise HTTPException(status_code=404, detail="产品不存在")
    try:
        git_url, auth_user, token, _ = parse_git_url(body.git_url)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    # 输入里直接带了凭据时，与独立字段合并（独立字段优先）
    auth_user = body.auth_user or auth_user
    token = body.auth_token or token

    pub, priv = generate_keypair()
    project = Project(
        product_id=product_id,
        name=body.name,
        description=body.description or "",
        git_url=git_url,
        auth_user=auth_user if url_type(git_url) == "http" else "",
        auth_token_enc=encrypt_str(token) if token and url_type(git_url) == "http" else "",
        default_branch=body.default_branch or "main",
        language_hint=body.language_hint or "",
        ssh_public_key=pub,
        ssh_private_key_enc=encrypt_str(priv),
        status="pending",
    )
    db.add(project)
    db.commit()
    return _project_out(project)


# 编辑项目：只改传入字段；改了仓库地址后，下次同步会自动对齐镜像的 origin，
# 否则会「测试连通用的是新地址、同步却还连旧地址」。
@router.patch("/projects/{project_id}", response_model=ProjectOut)
def update_project(
    project_id: int,
    body: ProjectPatchIn,
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
):
    """编辑项目：可改地址（切换 SSH/HTTP）、分支、语言提示与 HTTP 凭据。"""
    project = db.get(Project, project_id)
    if not project:
        raise HTTPException(status_code=404, detail="项目不存在")

    if body.git_url is not None:
        try:
            git_url, auth_user, token, _ = parse_git_url(body.git_url)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        project.git_url = git_url
        if auth_user:
            project.auth_user = auth_user
        if token:
            project.auth_token_enc = encrypt_str(token)

    if body.name is not None:
        project.name = body.name
    if body.description is not None:
        project.description = body.description
    if body.default_branch is not None and body.default_branch.strip():
        project.default_branch = body.default_branch.strip()
    if body.language_hint is not None:
        project.language_hint = body.language_hint
    # 空字符串视为「不修改」：编辑弹窗里该框可能留空，
    # 若无条件写入会把已保存的用户名抹掉，导致 HTTP 认证项目全部失败。
    # 需要清空凭据请显式传 clear_auth。
    if body.auth_user is not None and body.auth_user.strip():
        project.auth_user = body.auth_user.strip()
    if body.auth_token is not None and body.auth_token != "":
        project.auth_token_enc = encrypt_str(body.auth_token)
    if body.clear_auth:
        project.auth_user = ""
        project.auth_token_enc = ""

    if url_type(project.git_url) != "http":
        project.auth_user = ""
        project.auth_token_enc = ""

    # 地址变了：旧的镜像按新地址更新即可，但先清掉可能失效的同步状态
    db.commit()
    return _project_out(project)


@router.get("/projects/{project_id}", response_model=ProjectOut)
def get_project(
    project_id: int, db: Session = Depends(get_db), user: User = Depends(get_current_user)
):
    project = db.get(Project, project_id)
    if not project:
        raise HTTPException(status_code=404, detail="项目不存在")
    get_product_or_403(db, user, project.product_id)
    return _project_out(project)


# 分支列表（来自最近一次同步的快照，不实时访问远端）。
@router.get("/projects/{project_id}/branches", response_model=list[BranchOut])
def list_branches(
    project_id: int, db: Session = Depends(get_db), user: User = Depends(get_current_user)
):
    project = db.get(Project, project_id)
    if not project:
        raise HTTPException(status_code=404, detail="项目不存在")
    get_product_or_403(db, user, project.product_id)
    branches = (
        db.query(Branch)
        .filter_by(project_id=project_id)
        .order_by(Branch.is_default.desc(), Branch.name)
        .all()
    )
    return [BranchOut.model_validate(b).model_dump(mode="json") for b in branches]


# 取 SSH 公钥：给用户复制到 Gitea 的「部署密钥」。私钥永不出库、不出服务端。
@router.get("/projects/{project_id}/ssh-key", response_model=SshKeyOut)
def get_ssh_key(
    project_id: int, db: Session = Depends(get_db), _: User = Depends(require_admin)
):
    project = db.get(Project, project_id)
    if not project:
        raise HTTPException(status_code=404, detail="项目不存在")
    return {"public_key": project.ssh_public_key}


# 连通测试：ls-remote 只读探测（不 clone），失败时把 401 翻译成可操作的中文提示。
@router.post("/projects/{project_id}/test-connection", response_model=TestResult)
def test_connection(
    project_id: int, db: Session = Depends(get_db), _: User = Depends(require_admin)
):
    project = db.get(Project, project_id)
    if not project:
        raise HTTPException(status_code=404, detail="项目不存在")
    ok, msg = git_service.test_connection(project)
    return {"ok": ok, "message": msg}


# 后台同步的线程体：自己开 Session、自己加锁、自己写状态。
# 异常一律吞掉并落到 project.last_error，避免线程里的异常无人可见。
def _do_sync(project_id: int):
    lock = _project_lock(project_id)
    if not lock.acquire(blocking=False):
        return  # 已有同步在进行，不重复触发
    db = SessionLocal()
    try:
        project = db.get(Project, project_id)
        if project:
            git_service.sync_project(db, project)
    finally:
        db.close()
        lock.release()


# 后台同步（立即返回）：适合分支多、仓库大的项目，前端靠列表轮询看状态。
@router.post("/projects/{project_id}/sync")
def sync_project(
    project_id: int,
    background: BackgroundTasks,
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
):
    project = db.get(Project, project_id)
    if not project:
        raise HTTPException(status_code=404, detail="项目不存在")
    if url_type(project.git_url) == "ssh" and not project.ssh_private_key_enc:
        raise HTTPException(status_code=400, detail="项目尚未生成 SSH 密钥")
    background.add_task(_do_sync, project_id)
    return {"message": "同步任务已启动，请稍后刷新查看状态"}


# 同步并等待结果（有超时）：适合管理员点一下就想知道成败的场景。
@router.post("/projects/{project_id}/sync-now", response_model=TestResult)
def sync_now(
    project_id: int, db: Session = Depends(get_db), _: User = Depends(require_admin)
):
    """同步执行（管理端手动触发，等待结果）。"""
    project = db.get(Project, project_id)
    if not project:
        raise HTTPException(status_code=404, detail="项目不存在")
    lock = _project_lock(project_id)
    if not lock.acquire(timeout=settings.GIT_TIMEOUT + 5):
        raise HTTPException(status_code=409, detail="该项目正在同步中，请稍后再试")
    try:
        ok, msg = git_service.sync_project(db, project)
    finally:
        lock.release()
    return {"ok": ok, "message": msg}


# 实现要点：拿锁前先判一次新鲜度（快速路径），拿到锁后再判一次——
# 排队等待期间别人可能已经同步完了，第二次判断能避免重复 fetch。
@router.post("/projects/{project_id}/ensure-sync", response_model=EnsureSyncOut)
def ensure_sync(
    project_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """「去提问」前的保鲜检查：距上次同步超过阈值就先同步一次。

    时间比对只用服务端时间（UTC），完全不依赖浏览器时钟——客户端时间可能错误或被篡改。
    同步失败/繁忙都不阻塞提问：沿用上一次同步好的镜像，由前端给出非阻断提示。
    """
    project = db.get(Project, project_id)
    if not project:
        raise HTTPException(status_code=404, detail="项目不存在")
    get_product_or_403(db, user, project.product_id)
    if url_type(project.git_url) == "ssh" and not project.ssh_private_key_enc:
        raise HTTPException(status_code=400, detail="项目尚未生成 SSH 密钥")

    max_age = settings.SYNC_MAX_AGE

    def snapshot() -> tuple[datetime | None, int | None]:
        last = _aware(project.last_synced_at)
        age = int((datetime.now(timezone.utc) - last).total_seconds()) if last else None
        return last, age

    def fresh_result(last: datetime | None, age: int | None) -> EnsureSyncOut:
        return EnsureSyncOut(
            synced=False,
            reason="fresh",
            ok=True,
            message=f"上次同步于 {_age_text(age)}前，缓存仍然新鲜",
            server_time=datetime.now(timezone.utc),
            last_synced_at=last,
            age_seconds=age,
            max_age_seconds=max_age,
        )

    last, age = snapshot()
    if age is not None and age < max_age:
        return fresh_result(last, age)

    lock = _project_lock(project_id)
    if not lock.acquire(timeout=settings.AUTO_SYNC_WAIT):
        last, age = snapshot()
        return EnsureSyncOut(
            synced=False, reason="busy", ok=True,
            message="该项目正在同步中，本次直接使用当前已同步的代码",
            server_time=datetime.now(timezone.utc),
            last_synced_at=last, age_seconds=age, max_age_seconds=max_age,
        )
    try:
        # 拿到锁后再从库里读一次：等待期间别人可能已经同步完了，避免重复同步
        db.refresh(project)
        last, age = snapshot()
        if age is not None and age < max_age:
            return fresh_result(last, age)

        # 同步失败时保留上一次可用镜像（否则按钮会变灰，用户反而问不了）
        prev_status, prev_error = project.status, project.last_error
        ok, msg = git_service.sync_project(
            db, project, timeout=settings.AUTO_SYNC_TIMEOUT
        )
        if not ok:
            project.status, project.last_error = prev_status, prev_error
            db.commit()

        now = datetime.now(timezone.utc)
        if ok:
            text = (
                f"该项目尚未同步过，已自动同步完成：{msg}"
                if age is None
                else f"距上次同步已 {_age_text(age)}（阈值 {_age_text(max_age)}），已自动同步完成：{msg}"
            )
        else:
            text = (
                f"距上次同步已 {_age_text(age)}，自动同步失败：{msg}；本次继续使用上次同步的代码"
                if age is not None
                else f"自动同步失败：{msg}"
            )
        return EnsureSyncOut(
            synced=True,
            reason="synced" if ok else "failed",
            ok=ok,
            message=text,
            server_time=now,
            last_synced_at=_aware(project.last_synced_at),
            age_seconds=age,
            max_age_seconds=max_age,
        )
    finally:
        lock.release()


@router.delete("/projects/{project_id}")
def delete_project(
    project_id: int, db: Session = Depends(get_db), _: User = Depends(require_admin)
):
    project = db.get(Project, project_id)
    if not project:
        raise HTTPException(status_code=404, detail="项目不存在")
    repo = git_service.bare_repo_path(project.id)
    # 显式清理引用该项目的子表。
    # 只靠 ORM 的 cascade 删 branches 是不够的：SQLite 默认不开外键，于是
    # conversations / questions / index_states / code_chunks / code_symbols
    # 会全被留成孤儿——「我的会话」里点进去 404，索引状态永远停在旧 commit。
    # 而在 PostgreSQL（以及开启外键的连接）上，不清理会直接报外键冲突。
    # 删项目 = 连带删除其派生数据与历史提问，顺序：questions 先删
    # （它引用 conversations）。
    # 删行前收集附件 id（行删完就查不到了），并记录 worktree 前缀用于清理磁盘。
    from .attachments import delete_attachments, ids_from_json

    att_ids: list[str] = []
    for (att_raw,) in (
        db.query(Question.attachments).filter_by(project_id=project_id).all()
    ):
        att_ids.extend(ids_from_json(att_raw))
    # 反馈引用提问，必须赶在删提问之前（PG 立即校验外键，SQLite 默认不校验）
    db.query(QuestionFeedback).filter(
        QuestionFeedback.question_id.in_(
            db.query(Question.id).filter(Question.project_id == project_id)
        )
    ).delete(synchronize_session=False)
    db.query(Question).filter_by(project_id=project_id).delete()
    db.query(Conversation).filter_by(project_id=project_id).delete()
    db.query(CodeChunk).filter_by(project_id=project_id).delete()
    db.query(CodeSymbol).filter_by(project_id=project_id).delete()
    db.query(IndexState).filter_by(project_id=project_id).delete()
    # 跑批数据同样是 projects 的外键子表（最容易被漏掉，PostgreSQL 上会报
    # ForeignKeyViolation: test_cases_project_id_fkey）。顺序：明细先删
    # （它引用 test_cases）；llm_config_id 只存 id、没有外键约束，不用管。
    db.query(TestRunItem).filter(
        TestRunItem.run_id.in_(db.query(TestRun.id).filter_by(project_id=project_id))
    ).delete(synchronize_session=False)
    db.query(TestRun).filter_by(project_id=project_id).delete()
    db.query(TestCase).filter_by(project_id=project_id).delete()
    db.query(Branch).filter_by(project_id=project_id).delete()
    db.delete(project)
    db.commit()
    import shutil

    from ..config import WORKTREES_DIR

    shutil.rmtree(repo, ignore_errors=True)
    # 工作副本按 p{项目id}_{commit} 命名：不同步清理会一直占盘
    for wt in WORKTREES_DIR.glob(f"p{project_id}_*"):
        shutil.rmtree(wt, ignore_errors=True)
    delete_attachments(att_ids)
    return {"message": "已删除"}
