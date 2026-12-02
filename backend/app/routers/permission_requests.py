# 权限申请与审批：用户申请 → 管理员审批（通过即写入 user_products）。
#
# 状态机：pending → approved / rejected / cancelled（后两者终态）。
# 约束：同一用户对同一产品同时只能有一条 pending（接口层校验）；
# 历史记录不删除，保留「谁在什么时候、以什么理由批的」以便审计。
# 审批通过时用 upsert 写授权，重复批准不会产生重复行。

"""产品权限申请-审批流。

普通用户在产品列表对无权限的产品提交申请（附理由），管理员在「权限审批」页
通过或拒绝；通过即写入 user_products（等同于管理员在用户管理里直接授权）。
所有状态变化都保留记录，审批人、时间、备注可追溯。
"""

from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from ..database import get_db
from ..deps import get_current_user, require_admin, user_has_product_access
from ..models import PermissionRequest, Product, User, UserProduct
from ..timeutil import to_iso_utc

router = APIRouter(prefix="/permission-requests", tags=["permission-requests"])

STATUSES = ("pending", "approved", "rejected", "cancelled")


class RequestIn(BaseModel):
    product_id: int
    reason: str = Field(default="", max_length=1000)


class ReviewIn(BaseModel):
    action: str = Field(pattern="^(approve|reject)$")
    note: str = Field(default="", max_length=1000)


def _out(r: PermissionRequest, product_name: str, username: str,
         reviewer: str | None) -> dict:
    return {
        "id": r.id,
        "user_id": r.user_id,
        "username": username,
        "product_id": r.product_id,
        "product_name": product_name,
        "reason": r.reason,
        "status": r.status,
        "created_at": to_iso_utc(r.created_at),
        "reviewed_by": r.reviewed_by,
        "reviewer_name": reviewer,
        "reviewed_at": to_iso_utc(r.reviewed_at),
        "review_note": r.review_note,
    }


def _names(db: Session, rows: list[PermissionRequest]) -> dict:
    """批量取用户名/产品名/审批人名，避免逐行查库。"""
    user_ids = {r.user_id for r in rows} | {r.reviewed_by for r in rows if r.reviewed_by}
    prod_ids = {r.product_id for r in rows}
    users = (
        {u.id: u.username for u in db.query(User).filter(User.id.in_(user_ids)).all()}
        if user_ids else {}
    )
    prods = (
        {p.id: p.name for p in db.query(Product).filter(Product.id.in_(prod_ids)).all()}
        if prod_ids else {}
    )
    return {"users": users, "products": prods}


# 提交申请：已授权 / 已有待审批的重复申请会被拒（前端按钮也应相应置灰）。
@router.post("", status_code=201)
def create_request(
    body: RequestIn,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    product = db.get(Product, body.product_id)
    if not product:
        raise HTTPException(status_code=404, detail="产品不存在")
    if user_has_product_access(db, user, product.id):
        raise HTTPException(status_code=400, detail="你已拥有该产品权限，无需申请")
    pending = (
        db.query(PermissionRequest)
        .filter_by(user_id=user.id, product_id=product.id, status="pending")
        .first()
    )
    if pending:
        raise HTTPException(
            status_code=400, detail="已提交过申请，请等待管理员审批（可在产品列表查看进度）"
        )
    r = PermissionRequest(
        user_id=user.id, product_id=product.id, reason=body.reason.strip()
    )
    db.add(r)
    db.commit()
    return {
        "message": "申请已提交，请等待管理员审批",
        "request": _out(r, product.name, user.username, None),
    }


@router.get("/mine")
def my_requests(
    db: Session = Depends(get_db), user: User = Depends(get_current_user)
):
    """我的申请（产品列表据此展示「审批中 / 已拒绝」状态）。"""
    rows = (
        db.query(PermissionRequest)
        .filter_by(user_id=user.id)
        .order_by(PermissionRequest.created_at.desc())
        .limit(200)
        .all()
    )
    meta = _names(db, rows)
    return [
        _out(r, meta["products"].get(r.product_id, ""), user.username,
             meta["users"].get(r.reviewed_by) if r.reviewed_by else None)
        for r in rows
    ]


@router.delete("/{request_id}")
def cancel_request(
    request_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """撤回自己尚在审批中的申请。"""
    r = db.get(PermissionRequest, request_id)
    if not r or r.user_id != user.id:
        raise HTTPException(status_code=404, detail="申请不存在")
    if r.status != "pending":
        raise HTTPException(status_code=400, detail="该申请已被处理，无法撤回")
    r.status = "cancelled"
    db.commit()
    return {"message": "已撤回申请"}


@router.get("")
def list_requests(
    status: str | None = None,
    keyword: str = "",
    page: int = 1,
    page_size: int = 20,
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
):
    """审批列表（分页）。status 缺省表示全部。"""
    if status and status not in STATUSES:
        raise HTTPException(status_code=400, detail="状态参数不合法")
    page = max(1, page)
    page_size = min(max(1, page_size), 100)

    q = (
        db.query(PermissionRequest)
        .join(User, User.id == PermissionRequest.user_id)
        .join(Product, Product.id == PermissionRequest.product_id)
    )
    if status:
        q = q.filter(PermissionRequest.status == status)
    kw = keyword.strip()
    if kw:
        like = f"%{kw}%"
        q = q.filter(or_(User.username.ilike(like), Product.name.ilike(like)))

    total = q.count()
    rows = (
        q.order_by(PermissionRequest.created_at.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
        .all()
    )
    meta = _names(db, rows)
    items = [
        _out(r, meta["products"].get(r.product_id, ""),
             meta["users"].get(r.user_id, ""),
             meta["users"].get(r.reviewed_by) if r.reviewed_by else None)
        for r in rows
    ]
    return {"items": items, "total": total, "page": page, "page_size": page_size}


@router.get("/pending-count")
def pending_count(
    db: Session = Depends(get_db), _: User = Depends(require_admin)
):
    """待审批数量（导航角标用）。"""
    n = (
        db.query(func.count(PermissionRequest.id))
        .filter(PermissionRequest.status == "pending")
        .scalar()
        or 0
    )
    return {"count": n}


# 审批：通过 → 写授权 + 状态 approved；拒绝 → 必填备注说明原因。
@router.post("/{request_id}/review")
def review_request(
    request_id: int,
    body: ReviewIn,
    db: Session = Depends(get_db),
    reviewer: User = Depends(require_admin),
):
    r = db.get(PermissionRequest, request_id)
    if not r:
        raise HTTPException(status_code=404, detail="申请不存在")
    if r.status != "pending":
        raise HTTPException(status_code=400, detail="该申请已被处理")

    note = body.note.strip()
    if body.action == "reject" and not note:
        raise HTTPException(status_code=400, detail="拒绝时需要填写原因")

    if body.action == "approve":
        exists = (
            db.query(UserProduct)
            .filter_by(user_id=r.user_id, product_id=r.product_id)
            .first()
        )
        if not exists:
            db.add(
                UserProduct(
                    user_id=r.user_id, product_id=r.product_id,
                    granted_by=reviewer.id,
                )
            )
        r.status = "approved"
    else:
        r.status = "rejected"

    r.reviewed_by = reviewer.id
    r.reviewed_at = datetime.now(timezone.utc)
    r.review_note = note
    db.commit()

    product = db.get(Product, r.product_id)
    applicant = db.get(User, r.user_id)
    return {
        "message": "已通过，用户已获得该产品权限" if body.action == "approve" else "已拒绝",
        "request": _out(r, product.name if product else "",
                        applicant.username if applicant else "", reviewer.username),
    }
