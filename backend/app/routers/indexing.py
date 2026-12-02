# 语义索引管理（管理端）：状态列表、构建/强制重建、按分支清除、检索试跑。
#
# 列表结构是「项目 → 分支」两层：每个项目一行，内含 branches[]（默认分支排最前），
# 因为同一项目不同发行分支各有独立索引（index_states）。
#
# 重建是**异步**的：start_build 立即返回，界面靠 3 秒轮询看 running/进度。
# 触发后状态马上被写成 running(stage=queued)，所以列表能立刻看到变化。

"""语义索引管理（管理端，分支级）：
状态总览 / 手动重建（可选分支）/ 按分支清除 / 检索试跑。
"""

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from ..database import get_db
from ..deps import require_admin
from ..models import Branch, CodeChunk, IndexState, Product, Project, User
from ..settings_util import as_bool
from ..services import embedding_service, indexer
from ..timeutil import to_iso_utc

router = APIRouter(prefix="/admin/indexing", tags=["semantic-index"])


def _branch_row(db: Session, p: Project, st: IndexState) -> dict:
    chunk_count = (
        db.query(CodeChunk.id)
        .filter_by(project_id=p.id, branch=st.branch, commit=st.commit)
        .count()
        if st.commit else 0
    )
    stats: dict | None = None
    if st.stats:
        import json

        try:
            stats = json.loads(st.stats)
        except json.JSONDecodeError:
            stats = None
    return {
        "branch": st.branch,
        "is_default": st.branch == p.default_branch,
        "status": st.status or "none",
        "commit": st.commit,
        "stats": stats,
        "error": (st.error or "")[:500],
        "chunk_count": chunk_count,
        "indexed_at": to_iso_utc(st.indexed_at),
        "last_used_at": to_iso_utc(st.last_used_at),
    }


def _row(db: Session, p: Project) -> dict:
    product_name = ""
    if p.product_id:
        prod = db.get(Product, p.product_id)
        product_name = prod.name if prod else ""
    states = (
        db.query(IndexState)
        .filter_by(project_id=p.id)
        .order_by(IndexState.id)
        .all()
    )
    # 默认分支排最前，其余按构建顺序
    states.sort(key=lambda s: (s.branch != p.default_branch, s.id))
    return {
        "project_id": p.id,
        "project_name": p.name,
        "product_name": product_name,
        "default_branch": p.default_branch,
        "branches": [_branch_row(db, p, st) for st in states],
        "repo_status": p.status,
        "last_synced_at": to_iso_utc(p.last_synced_at),
    }


@router.get("")
def list_status(
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
):
    projects = db.query(Project).order_by(Project.id).all()
    return {
        "embedding_enabled": scheduler_flag(db),
        "max_branches": indexer.max_branches(db),
        "items": [_row(db, p) for p in projects],
    }


def scheduler_flag(db: Session) -> bool:
    from ..services.scheduler import get_setting

    return as_bool(get_setting(db, "auto_index_enabled"))


class RebuildIn(BaseModel):
    branch: str | None = Field(default=None, max_length=255)
    force: bool = False


# 构建/强制重建。force=True 表示即使 commit 没变也重算（正常情况下会复用向量，几乎零成本）。
# 分支存在性只在「已同步过（有分支快照）」时校验，避免刚建项目就报误导性错误。
@router.post("/{project_id}/rebuild")
def rebuild(
    project_id: int,
    body: RebuildIn,
    db: Session = Depends(get_db),
    user: User = Depends(require_admin),
):
    p = db.get(Project, project_id)
    if not p:
        raise HTTPException(status_code=404, detail="项目不存在")
    if embedding_service.get_embedding_settings(db) is None:
        raise HTTPException(
            status_code=400,
            detail="语义检索未启用或 embedding 配置不完整，请先在「系统设置」中配置",
        )
    branch = body.branch or p.default_branch
    # 仓库已同步过的项目，分支列表非空时校验分支存在性，给出更明确的错误
    known = {b.name for b in db.query(Branch).filter_by(project_id=project_id)}
    if known and branch not in known:
        raise HTTPException(status_code=400, detail=f"分支 {branch} 不存在（可先同步仓库）")
    result = indexer.start_build(project_id, branch=branch, force=body.force,
                                 trigger="manual", trigger_user_id=user.id)
    if not result.get("ok"):
        raise HTTPException(status_code=409, detail=result.get("message", "无法开始构建"))
    return {"message": result.get("message", "已开始构建")}


# 清除索引：带 branch 只清该分支，不带则清全部分支（含状态行）。
@router.post("/{project_id}/clear")
def clear(
    project_id: int,
    branch: str | None = None,
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
):
    p = db.get(Project, project_id)
    if not p:
        raise HTTPException(status_code=404, detail="项目不存在")
    n = indexer.clear_index(db, project_id, branch)
    scope = f"分支 {branch}" if branch else "全部分支"
    return {"message": f"已清除{scope}的索引（{n} 个代码块）"}


# 检索试跑：用一段自然语言直接查该分支索引，返回命中块与相似度，用于验证索引质量。
@router.get("/{project_id}/search")
def search_test(
    project_id: int,
    q: str,
    branch: str | None = None,
    top_k: int = 8,
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
):
    """检索试跑：用指定分支当前索引 commit 验证语义检索效果。"""
    p = db.get(Project, project_id)
    if not p:
        raise HTTPException(status_code=404, detail="项目不存在")
    branch = branch or p.default_branch
    st = indexer.get_state(db, project_id, branch)
    if st is None or not st.commit:
        raise HTTPException(status_code=400, detail=f"分支 {branch} 尚未建立索引")
    es = embedding_service.get_embedding_settings(db)
    if es is None:
        raise HTTPException(status_code=400, detail="语义检索未启用或配置不完整")
    query = q.strip()
    if not query:
        raise HTTPException(status_code=400, detail="缺少查询内容 q")
    try:
        hits = indexer.semantic_search(db, project_id, st.commit, es, query,
                                       top_k=max(1, min(top_k, 20)),
                                       branch=branch)
    except RuntimeError as e:
        raise HTTPException(status_code=409, detail=str(e))
    indexer.touch_state(db, project_id, branch)
    return {
        "branch": branch,
        "commit": st.commit,
        "items": [
            {
                "file": h["file"],
                "line_start": h["line_start"],
                "line_end": h["line_end"],
                "symbol": h["symbol"],
                "score": round(h["score"], 4),
                "content": h["content"][:600],
            }
            for h in hits
        ],
    }
