# 配置中心：全部配置从环境变量读取（本地开发可由项目根 .env 提供），进程内单例。
#
# 阅读顺序建议：settings（各项配置及其安全含义）→ fernet_key（加密密钥来源）→ 目录常量。
# 关键约定：
# 1) 访问令牌短效（30 分钟）+ 刷新令牌长效（HttpOnly Cookie），access 的有效期只有
#    ACCESS_TOKEN_EXPIRE_MINUTES 这一个来源，避免签发与声明不一致；
# 2) 刷新令牌 Cookie 限定 path=/api/auth、SameSite=Strict，天然免疫 CSRF；
# 3) ENCRYPTION_KEY 缺省时由 SECRET_KEY 派生（开箱可用），生产应显式配置。

import base64
import hashlib
import os
from pathlib import Path

try:  # 本地开发时读取项目根目录 .env；docker compose 直接用环境变量注入，二者都支持
    from dotenv import find_dotenv, load_dotenv

    load_dotenv(find_dotenv(usecwd=True))
except ImportError:  # pragma: no cover
    pass


class Settings:
    SECRET_KEY: str = os.getenv("SECRET_KEY", "change-me-in-production-please")
    # Fernet key：优先用环境变量 ENCRYPTION_KEY（32字节 urlsafe base64），
    # 否则从 SECRET_KEY 派生（保证开箱可用，生产建议显式配置）
    ENCRYPTION_KEY: str = os.getenv("ENCRYPTION_KEY", "")
    DATABASE_URL: str = os.getenv(
        "DATABASE_URL", "postgresql+psycopg://codeqa:codeqa@localhost:5432/codeqa"
    )
    DATA_DIR: Path = Path(os.getenv("DATA_DIR", "./data")).resolve()
    # 访问令牌短效（默认 30 分钟）+ 刷新令牌长效（默认 7 天）。
    # ACCESS_TOKEN_EXPIRE_MINUTES 是唯一权威来源：security.py 签发与响应体的
    # expires_in 都取它，避免「声明 30 分钟、实际签发 12 小时」这类不一致。
    ACCESS_TOKEN_EXPIRE_MINUTES: int = int(os.getenv("ACCESS_TOKEN_EXPIRE_MINUTES", "30"))
    REFRESH_TOKEN_EXPIRE_DAYS: int = int(os.getenv("REFRESH_TOKEN_EXPIRE_DAYS", "7"))
    # 刷新令牌以 HttpOnly Cookie 承载（前端 JS 读不到，降低 XSS 窃取风险）：
    # - path 限定到 /api/auth，业务请求不会携带，缩小暴露面；
    # - SameSite=Strict，跨站请求带不上 Cookie，天然免疫 CSRF；
    # - Secure 在 https 下必须开启；本地 http 调试需置 0，否则浏览器拒收。
    REFRESH_COOKIE_NAME: str = os.getenv("REFRESH_COOKIE_NAME", "codeqa_rt")
    REFRESH_COOKIE_PATH: str = os.getenv("REFRESH_COOKIE_PATH", "/api/auth")
    COOKIE_DOMAIN: str = os.getenv("COOKIE_DOMAIN", "")
    COOKIE_SECURE: bool = os.getenv(
        "COOKIE_SECURE", "1" if os.getenv("APP_ENV", "dev").lower() == "prod" else "0"
    ).strip() in ("1", "true", "True", "yes", "on")
    # 登录失败限制：同一 (用户名, IP) 在窗口内失败 N 次锁定；同一用户名跨 IP 汇总上限更高
    LOGIN_MAX_FAILURES: int = int(os.getenv("LOGIN_MAX_FAILURES", "5"))
    LOGIN_IP_MAX_FAILURES: int = int(os.getenv("LOGIN_IP_MAX_FAILURES", "20"))
    LOGIN_WINDOW_SECONDS: int = int(os.getenv("LOGIN_WINDOW_SECONDS", "600"))
    LOGIN_LOCK_SECONDS: int = int(os.getenv("LOGIN_LOCK_SECONDS", "900"))
    ADMIN_USERNAME: str = os.getenv("ADMIN_USERNAME", "admin")
    ADMIN_PASSWORD: str = os.getenv("ADMIN_PASSWORD", "admin123")
    CORS_ORIGINS: list = [
        o.strip() for o in os.getenv("CORS_ORIGINS", "*").split(",") if o.strip()
    ]
    GIT_TIMEOUT: int = int(os.getenv("GIT_TIMEOUT", "300"))
    # ---- MCP 工具通道 ----
    # local：Agent 直接调用本进程内的工具函数（默认）；
    # mcp：Agent 通过 /mcp 的 JSON-RPC 调用同一批工具（工具实现只有一份）。
    # 默认 local 的理由：MCP 多一跳序列化，收益在于「工具可被外部复用」，
    # 内网自用场景下没必要让它成为默认路径。
    #
    # 主开关在「系统设置 → Agent 工具通道」（system_settings 优先）；
    # 这几个环境变量只作「没设置过时的初始值」，compose 不透传它们，
    # 因此仅在非容器部署（直接跑 uvicorn）或自行加回 environment 时生效。
    TOOL_TRANSPORT: str = os.getenv("TOOL_TRANSPORT", "local").strip().lower()
    # Agent 调用自己 /mcp 的地址。默认走 loopback：同一容器、同一进程，
    # 走真实 HTTP 而不是进程内直调，才能真实验证协议链路（延迟 ~1ms）。
    MCP_INTERNAL_URL: str = os.getenv("MCP_INTERNAL_URL", "http://127.0.0.1:8000/mcp")
    # 作用域句柄有效期：一次提问通常几分钟内结束，30 分钟是兜底上限，
    # 超时由下次 open_scope 时的清理顺带回收（含 worktree 引用计数）。
    MCP_SCOPE_TTL_SECONDS: int = int(os.getenv("MCP_SCOPE_TTL_SECONDS", "1800"))
    # 单次工具调用超时。要大于 search_code 自己的 30s 内部超时，
    # 否则 MCP 先超时会掩盖「检索超时」这个更有信息量的错误。
    MCP_CALL_TIMEOUT: float = float(os.getenv("MCP_CALL_TIMEOUT", "60"))
    # 「去提问」时的自动同步策略（时间比对一律用服务端 UTC 时间，不看客户端时钟）：
    # 距上次同步 >= SYNC_MAX_AGE 秒就先同步一次；同步最长等待 AUTO_SYNC_TIMEOUT 秒，
    # 超时/失败不阻塞提问（继续用上一次的镜像）。
    # 任务队列：inline=进程内执行（本地/单机默认）；celery=Celery+Redis（多 worker）
    TASK_QUEUE: str = os.getenv("TASK_QUEUE", "inline")
    REDIS_URL: str = os.getenv("REDIS_URL", "redis://localhost:6379/0")
    SYNC_MAX_AGE: int = int(os.getenv("SYNC_MAX_AGE", "300"))
    AUTO_SYNC_TIMEOUT: int = int(os.getenv("AUTO_SYNC_TIMEOUT", "60"))
    AUTO_SYNC_WAIT: int = int(os.getenv("AUTO_SYNC_WAIT", "20"))
    # prod 时对弱配置（默认 SECRET_KEY / 弱管理员口令）直接拒绝启动
    ENV: str = os.getenv("APP_ENV", "dev").lower()
    DEFAULT_SECRET = "change-me-in-production-please"


# 全局单例：模块导入时即完成读取，运行期不再变化（改配置需重启进程）。
settings = Settings()


# 返回 Fernet 对称加密密钥（加密 LLM API Key、SSH 私钥）。
# 优先读 ENCRYPTION_KEY（必须是 32 字节 urlsafe base64，44 字符带 '='），
# 未配置时用 sha256(SECRET_KEY) 派生——代价是换 SECRET_KEY 会导致旧密文全部解不开。
# 注意：这里做格式校验是为了把错误暴露在启动阶段，而不是等到第一次解密才炸。
def fernet_key() -> bytes:
    raw = (settings.ENCRYPTION_KEY or "").strip().strip('"').strip("'")
    if raw:
        try:
            from cryptography.fernet import Fernet

            Fernet(raw.encode())  # 仅做格式校验
        except Exception as e:  # noqa: BLE001
            raise RuntimeError(
                "ENCRYPTION_KEY 格式不正确（当前长度 %d）。它必须是 32 字节的 urlsafe base64，"
                "通常为 44 个字符并以 '=' 结尾；不能填 SECRET_KEY 那种十六进制串。\n"
                "生成命令：python backend/scripts/gen_keys.py\n"
                "原始错误：%s" % (len(raw), e)
            )
        return raw.encode()
    digest = hashlib.sha256(settings.SECRET_KEY.encode()).digest()
    return base64.urlsafe_b64encode(digest)


# 数据目录布局（都在 DATA_DIR 下，容器部署时挂载一个卷即可）：
# repos/      git 裸镜像（每个项目一个 <project_id>.git，同步的落点）
# worktrees/  分析时按 commit 检出的临时只读工作副本
# tmpkeys/    临时 SSH 私钥文件（用完即删）
# uploads/    提问截图等附件
# 下面的 mkdir 保证首次启动目录就绪，省去部署脚本手工创建。
REPOS_DIR = settings.DATA_DIR / "repos"
WORKTREES_DIR = settings.DATA_DIR / "worktrees"
TMPKEYS_DIR = settings.DATA_DIR / "tmpkeys"
# 提问截图等附件：内网落盘，不对外暴露路径；文件名用随机 id
UPLOADS_DIR = settings.DATA_DIR / "uploads"
for _d in (settings.DATA_DIR, REPOS_DIR, WORKTREES_DIR, TMPKEYS_DIR, UPLOADS_DIR):
    _d.mkdir(parents=True, exist_ok=True)
