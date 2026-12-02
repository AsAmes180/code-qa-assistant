"""认证路由。这里有三套互相配合的机制，读代码时别混在一起。

① 登录失败限制（进程内滑动窗口）
   两个维度同时计数：同一 (用户名, IP) 达 LOGIN_MAX_FAILURES 锁定；
   同一用户名跨 IP 汇总达 LOGIN_IP_MAX_FAILURES 也锁定（防撞库换 IP）。

② 刷新令牌（库内只存 SHA-256 摘要，HttpOnly Cookie 承载）
   登录 → 新家族 family_id；每次刷新 → 旋转（旧令牌作废、同族发新）；
   已吊销令牌再次出现 = 被复制 → 整族吊销并记审计。

③ 登录唯一性（单账号单会话）
   每次「新登录」换 session_epoch 并写进访问令牌的 ep 声明；
   其它设备的旧令牌 ep 不符 → 立即失效；被顶掉的家族按 login_superseded 吊销，
   与「令牌被复制」区分开，避免审计误报。
"""


import hashlib
import secrets
import threading
import time
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from ..audit import record
from ..config import settings
from ..crypto import hash_password, verify_password
from ..database import SessionLocal, get_db
from ..deps import get_current_user_any, superseded_error
from ..models import RefreshToken, User
from ..schemas import ChangePasswordIn, LoginIn, UserOut
from ..security import create_access_token
from ..timeutil import to_iso_utc, utcnow

router = APIRouter(prefix="/auth", tags=["auth"])

# ---------- 登录失败限制（进程内滑动窗口，单 worker 部署约定见设计文档 §10） ----------

_fail_lock = threading.Lock()
# key -> 窗口内的失败时间戳列表
_failures: dict[str, list[float]] = {}
# key -> 锁定截止时间戳
_locked_until: dict[str, float] = {}


def _client_ip(request: Request) -> str:
    """取直连 IP；反代场景下优先 X-Forwarded-For 的第一跳。"""
    fwd = request.headers.get("x-forwarded-for", "")
    if fwd:
        return fwd.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def _prune(now: float) -> None:
    """清掉过期数据，避免字典无限增长。"""
    cutoff = now - settings.LOGIN_WINDOW_SECONDS
    for k in [k for k, v in _failures.items() if not v or v[-1] < cutoff]:
        _failures.pop(k, None)
    for k in [k for k, v in _locked_until.items() if v <= now]:
        _locked_until.pop(k, None)


def _assert_not_locked(request: Request, username: str) -> None:
    """命中锁定直接 429，并告知剩余等待时间（计入审计）。"""
    ip = _client_ip(request)
    now = time.time()
    with _fail_lock:
        _prune(now)
        for key in (f"u:{username.lower()}", f"uip:{username.lower()}|{ip}"):
            until = _locked_until.get(key)
            if until and until > now:
                db = SessionLocal()
                try:
                    record(
                        db, user_id=None, username=username, action="auth.locked",
                        method="POST", target="/api/auth/login",
                        detail="登录失败次数过多被临时锁定",
                        status_code=429, ip=ip,
                    )
                finally:
                    db.close()
                raise HTTPException(
                    status_code=429,
                    detail=f"登录失败次数过多，请 {int((until - now) // 60) + 1} 分钟后再试",
                )


def _record_failure(request: Request, username: str) -> None:
    ip = _client_ip(request)
    now = time.time()
    with _fail_lock:
        _prune(now)
        cutoff = now - settings.LOGIN_WINDOW_SECONDS
        for key, limit in (
            (f"uip:{username.lower()}|{ip}", settings.LOGIN_MAX_FAILURES),
            (f"u:{username.lower()}", settings.LOGIN_IP_MAX_FAILURES),
        ):
            lst = [t for t in _failures.setdefault(key, []) if t >= cutoff]
            lst.append(now)
            _failures[key] = lst
            if len(lst) >= limit:
                _locked_until[key] = now + settings.LOGIN_LOCK_SECONDS


def _clear_failures(username: str) -> None:
    with _fail_lock:
        _failures.pop(f"u:{username.lower()}", None)
        for k in [k for k in _failures if k.startswith(f"uip:{username.lower()}|")]:
            _failures.pop(k, None)


# ---------- 刷新令牌辅助 ----------


class RefreshIn(BaseModel):
    # 兼容手工调试（curl）与旧客户端；浏览器走 HttpOnly Cookie，不传 body
    refresh_token: str | None = Field(default=None, max_length=128)


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _naive_utc(dt: datetime) -> datetime:
    """统一成 naive UTC 再比较（SQLite 读回的时间没有 tzinfo）。"""
    if dt.tzinfo is None:
        return dt
    return dt.astimezone(timezone.utc).replace(tzinfo=None)


def ua_fingerprint(user_agent: str) -> str:
    """把 UA 压成「浏览器家族|平台」的粗指纹，用于刷新时比对。

    为什么不比完整 UA：Chrome 每次升级版本号都会变（140→141），
    严格比对会让全体用户升级浏览器后集体掉登录。只看家族+平台，
    既能挡住「令牌被复制到另一台设备/另一个浏览器」，又能容忍版本升级。
    """
    ua = (user_agent or "").lower()
    if not ua:
        return "unknown"
    if "edg/" in ua:
        browser = "edge"
    elif "opr/" in ua or "opera" in ua:
        browser = "opera"
    elif "firefox" in ua:
        browser = "firefox"
    elif "chrome" in ua or "crios" in ua:
        browser = "chrome"
    elif "safari" in ua:
        browser = "safari"
    elif "curl" in ua or "python" in ua or "httpx" in ua or "okhttp" in ua:
        # 脚本/移动端：按原样截断，避免「所有脚本同一个指纹」
        return ua[:60]
    else:
        browser = "other"

    if "windows" in ua:
        platform = "windows"
    elif "android" in ua:
        platform = "android"
    elif "iphone" in ua or "ipad" in ua or "ios" in ua:
        platform = "ios"
    elif "mac os" in ua or "macintosh" in ua:
        platform = "macos"
    elif "linux" in ua:
        platform = "linux"
    else:
        platform = "other"
    return f"{browser}|{platform}"


def _new_refresh_token(
    db: Session,
    user: User,
    user_agent: str,
    family_id: str | None = None,
    epoch: str | None = None,
) -> str:
    """签发并落库一个刷新令牌（明文仅此一次返回）。

    family_id 为空表示「新登录」，生成新家族；刷新时传入原家族继续沿用。
    epoch 为空表示沿用账号当前的登录纪元（旋转时显式传入原值，保证同族一致）。
    """
    raw = secrets.token_urlsafe(48)
    db.add(
        RefreshToken(
            user_id=user.id,
            token_hash=_hash_token(raw),
            user_agent=user_agent[:255],
            ua_fingerprint=ua_fingerprint(user_agent)[:64],
            family_id=family_id or secrets.token_hex(16),
            session_epoch=epoch if epoch is not None else (user.session_epoch or ""),
            expires_at=utcnow() + timedelta(days=settings.REFRESH_TOKEN_EXPIRE_DAYS),
        )
    )
    return raw


def _find_token(db: Session, raw: str) -> RefreshToken | None:
    """按摘要找令牌（不论是否已吊销，便于区分「过期」和「被复用」）。"""
    if not raw:
        return None
    return db.query(RefreshToken).filter_by(token_hash=_hash_token(raw)).first()


def _active_token(db: Session, raw: str) -> RefreshToken | None:
    r = _find_token(db, raw)
    if not r or r.revoked_at is not None:
        return None
    if _naive_utc(r.expires_at) < _naive_utc(utcnow()):
        return None
    return r


def _revoke_family(db: Session, family_id: str, reason: str) -> int:
    """吊销整个登录家族（一次登录及其全部旋转产物），返回受影响条数。"""
    if not family_id:
        return 0
    return (
        db.query(RefreshToken)
        .filter(
            RefreshToken.family_id == family_id,
            RefreshToken.revoked_at.is_(None),
        )
        .update({"revoked_at": utcnow(), "revoked_reason": reason}, synchronize_session=False)
    )


def revoke_user_tokens(
    db: Session, user_id: int, reason: str = "password_changed", bump_epoch: bool = True
) -> None:
    """吊销某用户全部刷新令牌（改密 / 禁用 / 重置密码时调用）。

    bump_epoch 默认开启：顺带换掉登录纪元，让已经发出、尚未过期的访问令牌
    也立刻失效（否则最长还有 ACCESS_TOKEN_EXPIRE_MINUTES 的窗口）。
    调用方若要「本机保持登录」，可传 False 并自行设置新纪元后换发令牌。
    """
    db.query(RefreshToken).filter(
        RefreshToken.user_id == user_id, RefreshToken.revoked_at.is_(None)
    ).update(
        {"revoked_at": utcnow(), "revoked_reason": reason},
        synchronize_session=False,
    )
    if bump_epoch:
        target = db.get(User, user_id)
        if target is not None:
            target.session_epoch = secrets.token_hex(16)


# ---------- 刷新令牌的 Cookie 承载 ----------


def _cookie_kwargs() -> dict:
    kw = {
        "key": settings.REFRESH_COOKIE_NAME,
        # 前端 JS 读不到（防 XSS 直接偷走长效凭证）
        "httponly": True,
        "samesite": "strict",
        "secure": settings.COOKIE_SECURE,
        # 只发给认证接口：业务请求不携带，减少暴露面
        "path": settings.REFRESH_COOKIE_PATH,
    }
    if settings.COOKIE_DOMAIN:
        kw["domain"] = settings.COOKIE_DOMAIN
    return kw


def set_refresh_cookie(resp: Response, raw: str) -> None:
    resp.set_cookie(
        value=raw,
        max_age=settings.REFRESH_TOKEN_EXPIRE_DAYS * 24 * 3600,
        **_cookie_kwargs(),
    )


def clear_refresh_cookie(resp: Response) -> None:
    resp.delete_cookie(**_cookie_kwargs())


def _read_refresh_token(request: Request, body_token: str | None) -> str:
    """优先取 Cookie（浏览器正常路径），其次 body（curl / 旧客户端）。"""
    return request.cookies.get(settings.REFRESH_COOKIE_NAME) or (body_token or "")


def _token_expired(r: RefreshToken) -> bool:
    return _naive_utc(r.expires_at) < _naive_utc(utcnow())


def _rotate(db: Session, r: RefreshToken) -> str:
    """在同一个家族内旋转：旧令牌作废，签发新令牌。"""
    r.revoked_at = utcnow()
    r.revoked_reason = "rotated"
    new_raw = _new_refresh_token(
        db,
        db.get(User, r.user_id),
        r.user_agent,
        family_id=r.family_id,
        # 同族沿用签发时的纪元，不跟着账号当前值走（否则被顶掉的家族会「自愈」）
        epoch=r.session_epoch or "",
    )
    return new_raw



# 登录。顺序很重要：
# 1) 先查锁定（命中直接 429，不再验口令，避免爆破）；
# 2) 用户不存在与口令错误返回同一句话（不泄露账号是否存在），但审计里区分；
# 3) 成功后先判断「本次请求是否已带着同账号的有效刷新 Cookie」，决定沿用还是新建纪元；
# 4) 顶掉其它家族的令牌，再签发访问令牌 + 新刷新 Cookie。
@router.post("/login")
def login(body: LoginIn, request: Request, response: Response,
          db: Session = Depends(get_db)):
    _assert_not_locked(request, body.username)
    ip = _client_ip(request)
    user = db.query(User).filter_by(username=body.username).first()
    if not user or not user.is_active:
        _record_failure(request, body.username)
        record(db, user_id=user.id if user else None, username=body.username,
               action="auth.login_failed", method="POST", target="/api/auth/login",
               detail="用户名不存在或账号被禁用" if not user else "账号被禁用",
               status_code=401, ip=ip)
        raise HTTPException(status_code=401, detail="用户名或密码错误")
    if not user.password_hash or not verify_password(body.password, user.password_hash):
        _record_failure(request, body.username)
        record(db, user_id=user.id, username=body.username,
               action="auth.login_failed", method="POST", target="/api/auth/login",
               detail="口令错误", status_code=401, ip=ip)
        raise HTTPException(status_code=401, detail="用户名或密码错误")
    _clear_failures(body.username)

    # ---------- 登录唯一性：同一账号全局只保留一处在线 ----------
    # ① 若本次请求本就带着「同一账号仍然有效的刷新 Cookie」（同浏览器重新登录、
    #    登录页刷新后再提交等），沿用它的登录纪元并保留该家族，
    #    这样一个浏览器的多个标签页不会被自己顶掉；
    # ② 否则生成新纪元：账号在其它设备上手里的访问/刷新令牌全部立即作废。
    current = _active_token(db, _read_refresh_token(request, None))
    keep_family, epoch = "", ""
    if current and current.user_id == user.id:
        keep_family = current.family_id
        epoch = current.session_epoch or user.session_epoch or ""
    if not epoch:
        epoch = secrets.token_hex(16)
    user.session_epoch = epoch

    stale_q = db.query(RefreshToken.family_id).filter(
        RefreshToken.user_id == user.id, RefreshToken.revoked_at.is_(None)
    )
    if keep_family:
        stale_q = stale_q.filter(RefreshToken.family_id != keep_family)
    superseded = {f for (f,) in stale_q.distinct().all() if f}
    if superseded:
        db.query(RefreshToken).filter(
            RefreshToken.user_id == user.id,
            RefreshToken.revoked_at.is_(None),
            RefreshToken.family_id.in_(superseded),
        ).update(
            {"revoked_at": utcnow(), "revoked_reason": "login_superseded"},
            synchronize_session=False,
        )

    token = create_access_token(user.id, user.role, epoch)
    # 每次登录开一个新家族（= 设备列表里的一行）
    refresh = _new_refresh_token(
        db, user, request.headers.get("user-agent", ""), epoch=epoch
    )
    _prune_expired_tokens(db)
    db.commit()
    record(db, user_id=user.id, username=user.username,
           action="auth.login", method="POST", target="/api/auth/login",
           detail=(
               f"登录成功；按登录唯一性策略使 {len(superseded)} 个旧会话下线"
               if superseded else "登录成功"
           ),
           status_code=200, ip=ip)
    # 刷新令牌只走 HttpOnly Cookie，不进响应体（前端 JS 拿不到）
    set_refresh_cookie(response, refresh)
    return {
        "access_token": token,
        "token_type": "bearer",
        "expires_in": settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60,
        # 本次登录顶掉了几处旧会话（前端据此提示「已使其它设备退出」）
        "superseded_count": len(superseded),
        "user": UserOut.model_validate(user).model_dump(mode="json"),
    }


# 刷新。判断顺序是安全设计的核心（顺序错了会把正常登录当成攻击）：
# 登录唯一性 → 令牌存在性 → 账号状态 → 过期 → 指纹 → 是否已吊销（复用检测）。
@router.post("/refresh")
def refresh(request: Request, response: Response,
            body: RefreshIn | None = None, db: Session = Depends(get_db)):
    """用刷新令牌换新访问令牌。

    安全策略（任何一个环节异常都直接 401，并要求重新登录）：
    1. **旋转**：每次刷新都作废旧令牌、签发同家族新令牌；
    2. **复用检测**：已吊销的令牌再次出现 → 说明被复制过 → 吊销整个家族；
    3. **指纹校验**：UA 家族/平台与签发时不一致 → 吊销该令牌（可能是异地使用）；
    4. **账号状态**：账号被禁用则家族全部作废。
    """
    ip = _client_ip(request)
    raw = _read_refresh_token(request, body.refresh_token if body else None)
    r = _find_token(db, raw)
    if r is None:
        clear_refresh_cookie(response)
        raise HTTPException(status_code=401, detail="登录已过期，请重新登录")

    user = db.get(User, r.user_id)

    # ⓪ 登录唯一性：该家族已被「本账号在别处的新登录」顶掉。
    #    必须放在复用检测之前判断，否则会被误报成「刷新令牌被复制」的安全事件
    #    ——那不是攻击，而是同一账号在两处登录的正常结果。
    current_epoch = (user.session_epoch or "") if user else ""
    if current_epoch and (r.session_epoch or "") != current_epoch:
        _revoke_family(db, r.family_id, "login_superseded")
        db.commit()
        record(
            db,
            user_id=r.user_id,
            username=user.username if user else "",
            action="auth.session_superseded",
            method="POST",
            target="/api/auth/refresh",
            detail=(
                f"该登录家族（{r.family_id}）已被账号在其它地方的登录顶下线，"
                f"刷新请求被拒绝并吊销该家族"
            ),
            status_code=401,
            ip=ip,
        )
        clear_refresh_cookie(response)
        raise superseded_error()

    # ① 已吊销令牌被再次使用 = 复用（典型场景：令牌被复制，两边各自刷新）
    if r.revoked_at is not None:
        # 被新登录顶掉后浏览器仍拿着旧令牌来刷新：属于预期行为，不算异常
        if r.revoked_reason == "login_superseded":
            clear_refresh_cookie(response)
            raise superseded_error()
        killed = _revoke_family(db, r.family_id, "reuse_detected")
        db.commit()
        record(
            db,
            user_id=r.user_id,
            username=user.username if user else "",
            action="auth.refresh_reuse",
            method="POST",
            target="/api/auth/refresh",
            detail=(
                f"检测到已吊销的刷新令牌被复用（家族 {r.family_id}，"
                f"首次吊销原因 {r.revoked_reason or 'unknown'}），"
                f"已吊销该家族 {killed} 个令牌并要求重新登录"
            ),
            status_code=401,
            ip=ip,
        )
        clear_refresh_cookie(response)
        raise HTTPException(status_code=401, detail="登录状态异常，请重新登录")

    # ② 过期
    if _token_expired(r):
        clear_refresh_cookie(response)
        raise HTTPException(status_code=401, detail="登录已过期，请重新登录")

    # ③ 账号不可用
    if not user or not user.is_active:
        _revoke_family(db, r.family_id, "user_disabled")
        db.commit()
        clear_refresh_cookie(response)
        raise HTTPException(status_code=401, detail="账号不可用，请重新登录")

    # ④ 客户端指纹不一致（令牌被搬到别的浏览器/系统；同浏览器升级版本号不会误伤）
    ua_now = request.headers.get("user-agent", "")
    fp_now = ua_fingerprint(ua_now)
    if r.ua_fingerprint and fp_now != r.ua_fingerprint:
        r.revoked_at = utcnow()
        r.revoked_reason = "ua_mismatch"
        db.commit()
        record(
            db,
            user_id=user.id,
            username=user.username,
            action="auth.refresh_ua_mismatch",
            method="POST",
            target="/api/auth/refresh",
            detail=(
                f"刷新令牌签发时指纹 {r.ua_fingerprint}，本次 {fp_now}，"
                f"已吊销该令牌（家族 {r.family_id}）"
            ),
            status_code=401,
            ip=ip,
        )
        clear_refresh_cookie(response)
        raise HTTPException(status_code=401, detail="登录环境已变化，请重新登录")

    # ⑤ 正常旋转（沿用家族与签发时的 UA）
    new_refresh = _rotate(db, r)
    db.commit()
    set_refresh_cookie(response, new_refresh)
    return {
        "access_token": create_access_token(
            user.id, user.role, user.session_epoch or ""
        ),
        "token_type": "bearer",
        "expires_in": settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60,
        "user": UserOut.model_validate(user).model_dump(mode="json"),
    }


# 登出：吊销当前家族并清 Cookie。即使令牌已失效也返回成功（幂等）。
@router.post("/logout")
def logout(request: Request, response: Response,
           body: RefreshIn | None = None, db: Session = Depends(get_db)):
    """登出：吊销本次登录的整个家族（幂等，令牌无效也返回成功）。"""
    raw = _read_refresh_token(request, body.refresh_token if body else None)
    r = _find_token(db, raw)
    if r and r.revoked_at is None:
        _revoke_family(db, r.family_id, "logout")
        db.commit()
    clear_refresh_cookie(response)
    return {"message": "已退出登录"}


# 登录设备列表：一个家族 = 一行，标记当前设备（与请求携带的令牌同族）。
@router.get("/sessions")
def list_sessions(request: Request, db: Session = Depends(get_db),
                  user: User = Depends(get_current_user_any)):
    """我的登录设备：按家族聚合，只列仍有效的会话。"""
    current = _find_token(
        db, request.cookies.get(settings.REFRESH_COOKIE_NAME) or ""
    )
    rows = (
        db.query(RefreshToken)
        .filter(RefreshToken.user_id == user.id, RefreshToken.revoked_at.is_(None))
        .order_by(RefreshToken.id.desc())
        .all()
    )
    # 每个家族只保留最新一条（旋转会不断产生新行）
    seen: dict[str, RefreshToken] = {}
    for r in rows:
        if _token_expired(r):
            continue
        key = r.family_id or f"legacy-{r.id}"
        if key not in seen:
            seen[key] = r
    items = []
    for key, r in seen.items():
        items.append({
            "family_id": key,
            "user_agent": r.user_agent,
            "device": _device_label(r.ua_fingerprint or ua_fingerprint(r.user_agent)),
            # 时间必须走 to_iso_utc（带 Z）。这里返回的是裸 dict，不是 Pydantic 模型，
            # 原先直接给 datetime 会被 jsonable_encoder 序列化成不带时区的 naive 串，
            # 前端 new Date() 会按本地时区解释 → 设备列表时间整体偏 8 小时。
            "created_at": to_iso_utc(r.created_at),
            "expires_at": to_iso_utc(r.expires_at),
            "current": bool(current and current.family_id == key),
        })
    return {"items": items}


# 踢掉指定设备（吊销该家族）。踢的是自己当前设备时同时清 Cookie。
@router.delete("/sessions/{family_id}")
def revoke_session(family_id: str, request: Request, response: Response,
                   db: Session = Depends(get_db),
                   user: User = Depends(get_current_user_any)):
    """踢掉指定设备（吊销该家族全部令牌）。"""
    own = (
        db.query(RefreshToken)
        .filter(RefreshToken.user_id == user.id, RefreshToken.family_id == family_id)
        .first()
    )
    if own is None:
        raise HTTPException(status_code=404, detail="会话不存在或已失效")
    killed = _revoke_family(db, family_id, "manual_revoke")
    db.commit()
    # 踢掉的正好是当前设备时顺手清 Cookie，前端下次请求会引导回登录页
    cur = _find_token(db, request.cookies.get(settings.REFRESH_COOKIE_NAME) or "")
    if cur and cur.family_id == family_id:
        clear_refresh_cookie(response)
    return {"ok": True, "revoked": killed}


# 退出其它全部设备：保留当前家族，其余全部吊销。
@router.delete("/sessions")
def revoke_other_sessions(request: Request, db: Session = Depends(get_db),
                          user: User = Depends(get_current_user_any)):
    """退出其他所有设备，保留当前这一台。"""
    current = _find_token(
        db, request.cookies.get(settings.REFRESH_COOKIE_NAME) or ""
    )
    keep = current.family_id if current else ""
    q = db.query(RefreshToken).filter(
        RefreshToken.user_id == user.id, RefreshToken.revoked_at.is_(None)
    )
    if keep:
        q = q.filter(RefreshToken.family_id != keep)
    killed = q.update(
        {"revoked_at": utcnow(), "revoked_reason": "manual_revoke"},
        synchronize_session=False,
    )
    db.commit()
    return {"ok": True, "revoked": killed}


def _device_label(fp: str) -> str:
    """把指纹转成人类可读的设备标签，供个人中心展示。"""
    names = {
        "chrome": "Chrome", "edge": "Edge", "firefox": "Firefox",
        "safari": "Safari", "opera": "Opera", "other": "其他浏览器",
    }
    plats = {
        "windows": "Windows", "macos": "macOS", "linux": "Linux",
        "android": "Android", "ios": "iOS", "other": "未知系统",
    }
    if "|" not in fp:
        return fp or "未知设备"
    b, p = fp.split("|", 1)
    return f"{names.get(b, b)} · {plats.get(p, p)}"


def _prune_expired_tokens(db: Session) -> None:
    """顺手清理早已过期的令牌行，避免表无限增长（只删过期 30 天以上的）。"""
    cutoff = utcnow() - timedelta(days=30)
    db.query(RefreshToken).filter(
        RefreshToken.expires_at < cutoff,
        RefreshToken.expires_at.isnot(None),
    ).delete(synchronize_session=False)



@router.get("/me")
def me(user: User = Depends(get_current_user_any)):
    return UserOut.model_validate(user).model_dump(mode="json")


# 改密：校验旧口令 → 换新哈希 → 清 must_change_password → 换登录纪元，
# 让所有已发出的访问令牌立即失效（含当前这一个，前端随后静默刷新）。
@router.post("/change-password")
def change_password(
    body: ChangePasswordIn,
    request: Request,
    response: Response,
    user: User = Depends(get_current_user_any),
    db: Session = Depends(get_db),
):
    if not verify_password(body.old_password, user.password_hash):
        raise HTTPException(status_code=400, detail="原密码不正确")
    # 强制改密的场景下必须真的换掉，不能拿原口令原地"改"一次
    if body.new_password == body.old_password:
        raise HTTPException(status_code=400, detail="新密码不能与原密码相同")
    user.password_hash = hash_password(body.new_password)
    user.must_change_password = False
    # 改密后其他设备一律掉线（旧口令可能已泄露）；但**当前这台**不该被自己踢掉。
    # 做法：先换登录纪元（其余设备的访问令牌也立即失效），吊销全部家族，
    # 再用新纪元为当前设备开一个新家族并换发 Cookie / 访问令牌。
    new_epoch = secrets.token_hex(16)
    user.session_epoch = new_epoch
    revoke_user_tokens(db, user.id, reason="password_changed", bump_epoch=False)
    new_refresh = _new_refresh_token(
        db, user, request.headers.get("user-agent", ""), epoch=new_epoch
    )
    db.commit()
    set_refresh_cookie(response, new_refresh)
    return {
        "message": "密码修改成功",
        "access_token": create_access_token(user.id, user.role, new_epoch),
        "expires_in": settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60,
        "user": UserOut.model_validate(user).model_dump(mode="json"),
    }
