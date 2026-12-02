# 访问令牌的签发与解析（JWT，HS256）。
#
# 为什么刷新令牌不走 JWT：刷新令牌是随机串，库里只存 SHA-256 摘要，可吊销、可旋转、
# 复用即判定泄露；JWT 只承担 30 分钟内的访问凭证，泄露窗口有限。
# payload 字段：sub=用户 id、role=角色、typ=access、exp=过期时间、ep=登录纪元（可缺省）。

from datetime import datetime, timedelta, timezone

import jwt

from .config import settings

# 对称签名算法：密钥就是 SECRET_KEY，服务端单方签发与校验。
ALGORITHM = "HS256"


# 签发访问令牌。session_epoch 为空时不写 ep 声明（兼容历史账号，见 deps._load_user）。
def create_access_token(user_id: int, role: str, session_epoch: str = "") -> str:
    payload = {
        "sub": str(user_id),
        "role": role,
        # 令牌类型：refresh 走独立的随机串 + 库内摘要，JWT 只用于访问令牌。
        # 旧令牌无该字段，deps 按缺省 access 处理以兼容已登录会话。
        "typ": "access",
        # 有效期唯一来源就是 ACCESS_TOKEN_EXPIRE_MINUTES（与响应体 expires_in 一致）。
        # 短效的意义：令牌一旦泄露，可用窗口只有分钟级；长效部分交给 HttpOnly Cookie
        # 里的刷新令牌（可吊销、可旋转、复用即告警）。
        "exp": datetime.now(timezone.utc)
        + timedelta(minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES),
    }
    # 登录纪元：与 users.session_epoch 比对，判断这次登录是否已被别处的新登录顶掉。
    # 空串（历史账号尚未登录过）时不放该声明，deps 侧见到缺失即跳过比对。
    if session_epoch:
        payload["ep"] = session_epoch
    return jwt.encode(payload, settings.SECRET_KEY, algorithm=ALGORITHM)


# 内部服务令牌：仅用于「本进程的 Agent → 本进程的 /mcp 端点」这一跳。
# 为什么不复用用户访问令牌：分析跑在后台线程里，手上没有、也不该长期持有用户的
# 登录凭证；而重新签发「用户令牌」又要跟着 session_epoch 走，后台线程拿不到最新纪元。
# 所以单独一种 typ=internal 的短效令牌，只被 /mcp 接受，作用域严格限定在工具调用。
# 权限不靠令牌本身：服务端每次都按 sub 重新查库校验账号状态与产品授权。
def create_internal_token(user_id: int, minutes: int = 10) -> str:
    # 刻意不写 aud 声明：PyJWT 见到 aud 就强制要求 decode 侧传 audience，
    # 而 decode_token 是和用户访问令牌共用的（那边没有 aud）。用 typ 区分足够。
    payload = {
        "sub": str(user_id),
        "typ": "internal",
        "exp": datetime.now(timezone.utc) + timedelta(minutes=minutes),
    }
    return jwt.encode(payload, settings.SECRET_KEY, algorithm=ALGORITHM)


# 解析并验签；过期或非法一律返回 None，由调用方决定抛 401 还是忽略。
def decode_token(token: str) -> dict | None:
    try:
        return jwt.decode(token, settings.SECRET_KEY, algorithms=[ALGORITHM])
    except jwt.ExpiredSignatureError:
        return None
    except jwt.InvalidTokenError:
        return None
