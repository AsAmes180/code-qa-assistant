# 鉴权依赖：从 Authorization 头解析用户，并做三层校验。
#
# 层级关系（路由按需选用）：
# get_current_user      普通业务接口：要求令牌有效 + 账号启用 + 已完成首次改密
# get_current_user_any  仅「查看自己 / 改密」：允许 must_change_password 的账号进来，否则改不了密
# require_admin         管理端只读类接口（admin 与 super_admin）
# require_super_admin   敏感写操作（LLM 配置、授予管理员）
#
# 另外 user_has_product_access / get_product_or_403 统一了「产品级授权」的判定，
# 避免各路由各写一遍导致口径不一致（管理员视为拥有全部产品权限）。

from fastapi import Depends, HTTPException, Request
from sqlalchemy.orm import Session

from .database import get_db
from .models import Product, User, UserProduct
from .security import decode_token

# 401 的业务错误码：账号已在别处登录（登录唯一性校验命中）。
# 前端据此弹「您的账号已在其他地方登录」而不是笼统的「登录已失效」。
SESSION_SUPERSEDED = "session_superseded"


def superseded_error(
    message: str = "当前登录已失效：账号可能已在其他地方登录，或密码已被修改，请重新登录",
) -> HTTPException:
    """构造带错误码的 401，供前端区分「被顶下线」与普通过期。"""
    return HTTPException(
        status_code=401, detail={"code": SESSION_SUPERSEDED, "message": message}
    )


# 解析并校验访问令牌，返回用户实体。任一步失败都抛 401（不泄露具体是哪一步）。
# 最后一段是「登录唯一性」：令牌里的 ep（登录纪元）必须与库里 session_epoch 一致，
# 不一致说明该账号已在别处重新登录，本设备的令牌立即作废。
def _load_user(request: Request, db: Session) -> User:
    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="未登录")
    payload = decode_token(auth[7:])
    if not payload:
        raise HTTPException(status_code=401, detail="登录已过期，请重新登录")
    # 只接受访问令牌；刷新令牌是独立随机串（不经过 JWT），天然进不来
    if payload.get("typ", "access") != "access":
        raise HTTPException(status_code=401, detail="登录已过期，请重新登录")
    user = db.get(User, int(payload["sub"]))
    if not user or not user.is_active:
        raise HTTPException(status_code=401, detail="账号不存在或已被禁用")
    # 登录唯一性：同一账号最近一次登录会刷新 session_epoch，
    # 其它设备旧令牌里的 ep 与本值不一致 → 立即判「已在别处登录」。
    # epoch 为空（历史账号还没在本版本登录过）时跳过，避免升级即全员掉线。
    current_epoch = user.session_epoch or ""
    if current_epoch and payload.get("ep") != current_epoch:
        raise superseded_error()
    return user


def get_current_user(request: Request, db: Session = Depends(get_db)) -> User:
    """受保护的业务接口统一用这个：未改初始密码的账号会被挡在门外。"""
    user = _load_user(request, db)
    if user.must_change_password:
        raise HTTPException(status_code=403, detail="首次登录需先修改初始密码")
    return user


def get_current_user_any(request: Request, db: Session = Depends(get_db)) -> User:
    """仅用于「查看自己」与「改密」两个接口，允许尚待改密的账号访问。"""
    return _load_user(request, db)


# 管理员及以上（admin / super_admin）。
def require_admin(user: User = Depends(get_current_user)) -> User:
    if user.role not in ("admin", "super_admin"):
        raise HTTPException(status_code=403, detail="需要管理员权限")
    return user


# 仅超级管理员：用于 LLM 配置写入、授予/回收管理员角色等敏感操作。
def require_super_admin(user: User = Depends(get_current_user)) -> User:
    if user.role != "super_admin":
        raise HTTPException(status_code=403, detail="需要超级管理员权限")
    return user


# 是否有某个产品的访问权：管理员直接放行，普通用户查 user_products 关联表。
def user_has_product_access(db: Session, user: User, product_id: int) -> bool:
    if user.role in ("admin", "super_admin"):
        return True
    return (
        db.query(UserProduct)
        .filter_by(user_id=user.id, product_id=product_id)
        .first()
        is not None
    )


# 取产品并校验权限（不存在 404、无权限 403），返回实体供后续使用。
def get_product_or_403(db: Session, user: User, product_id: int) -> Product:
    product = db.get(Product, product_id)
    if not product:
        raise HTTPException(status_code=404, detail="产品不存在")
    if not user_has_product_access(db, user, product_id):
        raise HTTPException(status_code=403, detail="没有该产品的访问权限")
    return product
