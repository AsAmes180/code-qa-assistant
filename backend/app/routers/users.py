# 用户管理（管理员）：建号、启停、重置口令、产品授权、超管授予/回收管理员。
#
# 两条不可越界的安全线：
# 1) 只有 super_admin 能改变角色（admin 不能把别人或自己提成超管）；
# 2) 管理员重置他人口令后，该账号 must_change_password=True，下次登录必须自行改密。

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import func
from sqlalchemy.orm import Session

from ..crypto import hash_password
from ..database import get_db
from ..routers.auth import revoke_user_tokens
from ..deps import require_admin
from ..models import Product, User, UserProduct
from ..schemas import ProductOut, UserOut

router = APIRouter(prefix="/users", tags=["users"])


class UserCreateIn(BaseModel):
    username: str = Field(min_length=2, max_length=64)
    password: str = Field(min_length=6, max_length=64)
    role: str = "user"


class UserPatchIn(BaseModel):
    is_active: bool | None = None
    new_password: str | None = Field(default=None, min_length=6, max_length=64)
    role: str | None = None


class GrantIn(BaseModel):
    product_id: int


@router.get("")
def list_users(
    db: Session = Depends(get_db), _: User = Depends(require_admin)
):
    users = db.query(User).order_by(User.id).all()
    out = []
    for u in users:
        d = UserOut.model_validate(u).model_dump(mode="json")
        d["product_count"] = (
            db.query(func.count(UserProduct.product_id))
            .filter(UserProduct.user_id == u.id)
            .scalar()
            or 0
        )
        out.append(d)
    return out


# 创建账号：初始口令由管理员设定，因此强制首次登录改密。
@router.post("", status_code=201)
def create_user(
    body: UserCreateIn,
    db: Session = Depends(get_db),
    current: User = Depends(require_admin),
):
    if body.role not in ("user", "admin"):
        raise HTTPException(status_code=400, detail="角色只能为 user 或 admin")
    if body.role == "admin" and current.role != "super_admin":
        raise HTTPException(status_code=403, detail="只有超级管理员可以创建管理员账号")
    if db.query(User).filter_by(username=body.username).first():
        raise HTTPException(status_code=400, detail="用户名已存在")
    user = User(
        username=body.username,
        password_hash=hash_password(body.password),
        role=body.role,
        # 初始口令由管理员设定并口头/书面传递，用户首次登录须自行改掉
        must_change_password=True,
    )
    db.add(user)
    db.commit()
    return UserOut.model_validate(user).model_dump(mode="json")


# 改账号：启停 / 重置口令 / 改角色。禁用与重置口令都会吊销该用户全部刷新令牌。
@router.patch("/{user_id}")
def patch_user(
    user_id: int,
    body: UserPatchIn,
    db: Session = Depends(get_db),
    current: User = Depends(require_admin),
):
    user = db.get(User, user_id)
    if not user:
        raise HTTPException(status_code=404, detail="用户不存在")
    if body.role is not None:
        if current.role != "super_admin":
            raise HTTPException(status_code=403, detail="只有超级管理员可以变更角色")
        if user.id == current.id:
            raise HTTPException(status_code=400, detail="不能修改自己的角色")
        if user.role == "super_admin":
            raise HTTPException(status_code=400, detail="不能修改超级管理员的角色")
        if body.role not in ("admin", "user"):
            raise HTTPException(status_code=400, detail="角色只能为 admin 或 user")
        admin_count = db.query(User).filter_by(role="super_admin").count()
        user.role = body.role
        _ = admin_count
    if body.is_active is not None:
        if user.id == current.id:
            raise HTTPException(status_code=400, detail="不能禁用自己")
        if user.role == "super_admin":
            raise HTTPException(status_code=400, detail="不能禁用超级管理员")
        user.is_active = body.is_active
        if not body.is_active:
            # 禁用账号：其所有已登录会话的刷新令牌一并吊销
            revoke_user_tokens(db, user.id, reason="user_disabled")
    if body.new_password:
        # 与「禁用 / 改角色」同一道防线：只有超管能重置超管的口令。
        # 少了这一条，任意 admin 都能重置超管口令并顺带吊销其全部会话，
        # 等于绕过角色体系直接提权（临时口令由调用方指定，登录后即是超管）。
        if user.role == "super_admin" and current.role != "super_admin":
            raise HTTPException(
                status_code=403, detail="只有超级管理员可以重置超级管理员的口令"
            )
        user.password_hash = hash_password(body.new_password)
        # 管理员重置的临时口令同样要求用户下次登录自行修改
        user.must_change_password = True
        # 口令被他人重置：其他已登录会话全部失效
        revoke_user_tokens(db, user.id, reason="admin_reset")
    db.commit()
    return UserOut.model_validate(user).model_dump(mode="json")


@router.get("/{user_id}/products", response_model=list[ProductOut])
def user_products(
    user_id: int, db: Session = Depends(get_db), _: User = Depends(require_admin)
):
    user = db.get(User, user_id)
    if not user:
        raise HTTPException(status_code=404, detail="用户不存在")
    return (
        db.query(Product)
        .join(UserProduct, UserProduct.product_id == Product.id)
        .filter(UserProduct.user_id == user_id)
        .all()
    )


# 授予产品权限（直接授权；申请-审批流在 permission_requests 路由）。
@router.post("/{user_id}/products", status_code=201)
def grant_product(
    user_id: int,
    body: GrantIn,
    db: Session = Depends(get_db),
    current: User = Depends(require_admin),
):
    user = db.get(User, user_id)
    if not user:
        raise HTTPException(status_code=404, detail="用户不存在")
    product = db.get(Product, body.product_id)
    if not product:
        raise HTTPException(status_code=404, detail="产品不存在")
    exists = (
        db.query(UserProduct).filter_by(user_id=user_id, product_id=product.id).first()
    )
    if not exists:
        db.add(UserProduct(user_id=user_id, product_id=product.id, granted_by=current.id))
        db.commit()
    return {"message": "授权成功"}


@router.delete("/{user_id}/products/{product_id}")
def revoke_product(
    user_id: int,
    product_id: int,
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
):
    row = (
        db.query(UserProduct).filter_by(user_id=user_id, product_id=product_id).first()
    )
    if row:
        db.delete(row)
        db.commit()
    return {"message": "已取消授权"}
