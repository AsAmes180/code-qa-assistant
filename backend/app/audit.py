"""审计日志服务：统一落库入口 + HTTP 中间件。

- `record()`：显式记录认证事件（登录成功 / 失败 / 锁定）；
- `audit_middleware()`：对全部写请求（POST/PATCH/DELETE）自动落库，
  无需在各路由内埋点；失败请求（4xx/5xx）同样记录，便于追溯。
"""

from fastapi import FastAPI, Request
from sqlalchemy.orm import Session

from .database import SessionLocal
from .models import AuditLog, User
from .security import decode_token

# 这些路径由 auth 路由显式记录，中间件跳过（避免重复/记录口令相关内容）
SKIP_PATHS = {"/api/auth/login", "/api/auth/refresh"}
SKIP_PREFIXES = ("/api/attachments/upload",)  # 上传走业务接口正常记录，无特殊处理


# 取真实客户端 IP：优先 X-Forwarded-For 首个地址（nginx 反代场景），否则用直连地址。
def _client_ip(request: Request) -> str:
    fwd = request.headers.get("x-forwarded-for", "")
    if fwd:
        return fwd.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def record(
    db: Session,
    *,
    user_id: int | None,
    username: str,
    action: str,
    method: str = "",
    target: str = "",
    detail: str = "",
    status_code: int = 0,
    ip: str = "",
) -> None:
    """写一条审计日志；失败不影响业务（审计绝不能挡住正常请求）。"""
    try:
        db.add(
            AuditLog(
                user_id=user_id,
                username=username or "",
                action=action[:128],
                method=method[:10],
                target=target[:512],
                detail=detail[:2000],
                status_code=status_code,
                ip=ip[:64],
            )
        )
        db.commit()
    except Exception:  # noqa: BLE001
        db.rollback()


def _request_user(db: Session, request: Request) -> tuple[int | None, str]:
    """从 Authorization 头解析操作人；解析失败按未登录记录。"""
    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        return None, ""
    payload = decode_token(auth[7:])
    if not payload:
        return None, ""
    try:
        user = db.get(User, int(payload["sub"]))
    except (ValueError, TypeError):
        return None, ""
    if not user:
        return None, ""
    return user.id, user.username


# 挂载审计中间件。设计要点：
# 1) 先执行请求再记录，这样能带上真实 status_code（失败请求也要留痕）；
# 2) 只记 /api 下的写方法，读请求不记（否则日志量爆炸且无价值）；
# 3) 整个记录过程包在 try 里——审计绝不能影响业务响应。
def install_audit_middleware(app: FastAPI) -> None:
    @app.middleware("http")
    async def audit_middleware(request: Request, call_next):
        response = await call_next(request)
        try:
            path = request.url.path
            if (
                request.method in ("POST", "PATCH", "PUT", "DELETE")
                and path.startswith("/api")
                and path not in SKIP_PATHS
            ):
                db = SessionLocal()
                try:
                    user_id, username = _request_user(db, request)
                    record(
                        db,
                        user_id=user_id,
                        username=username,
                        action=f"{request.method} {path}",
                        method=request.method,
                        target=path,
                        status_code=response.status_code,
                        ip=_client_ip(request),
                    )
                finally:
                    db.close()
        except Exception:  # noqa: BLE001
            pass
        return response
