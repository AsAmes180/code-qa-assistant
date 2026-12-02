# 应用入口：装配中间件、路由与启动/关闭生命周期。
#
# 启动流程（lifespan，顺序不能乱）：
# 1) _check_secrets        生产环境拒绝默认密钥/弱口令启动
# 2) migrate_if_needed     Alembic 纳管（空库建表 / 老库 stamp）
# 3) create_all            兜底建缺失的表
# 4) ensure_schema         给老库补列
# 5) reset_stale_running   复位上次进程被杀时残留的「构建中」索引状态
# 6) seed_admin            无任何用户时创建初始超管
# 7) scheduler.start       定时同步后台线程
# 关闭时只做 scheduler.stop（其余资源随进程释放）。

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from .audit import install_audit_middleware
from .config import settings
from .database import Base, SessionLocal, ensure_schema, engine, migrate_if_needed
from .routers import (
    admin_search,
    admin_settings,
    admin_testsets,
    attachments,
    auth,
    conversations,
    indexing,
    llm_configs,
    mcp,
    permission_requests,
    products,
    projects,
    questions,
    usage,
    users,
)
from .seed import seed_admin
from .services import scheduler, vector_store
from .services.indexer import reset_stale_running

logger = logging.getLogger(__name__)


def _check_secrets():
    """弱密钥检查：SECRET_KEY 同时用于签发 JWT 和派生加密密钥，
    一旦沿用默认值，API Key / SSH 私钥等同明文存储。"""
    problems = []
    key = settings.SECRET_KEY or ""
    weak_markers = ("change-me", "please-change", "changeme", "secret-key")
    if len(key) < 32 or any(m in key.lower() for m in weak_markers):
        problems.append(
            "SECRET_KEY 仍为默认值或长度不足 32 字符（它同时保护 JWT、LLM API Key、SSH 私钥）"
        )
    if settings.ENV == "prod" and settings.ADMIN_PASSWORD == "admin123":
        problems.append("ADMIN_PASSWORD 仍为默认的 admin123")
    if not problems:
        return
    msg = " | ".join(problems)
    if settings.ENV == "prod":
        raise RuntimeError("生产环境启动被拒绝：" + msg)
    logger.warning(
        "\n" + "=" * 70
        + f"\n[安全警告] {msg}\n"
        + "请设置 SECRET_KEY（如 python -c \"import secrets;print(secrets.token_hex(32))\"）\n"
        + "=" * 70
    )


@asynccontextmanager
# FastAPI 生命周期：yield 之前是启动逻辑，之后是关闭逻辑。
# 为什么在这里做数据库结构检查：本地/容器启动即自适应，不需要额外执行迁移命令。
async def lifespan(app: FastAPI):
    _check_secrets()
    migrate_if_needed()
    Base.metadata.create_all(bind=engine)
    ensure_schema(engine)  # 既有库补列 / 旧列名迁移
    db = SessionLocal()
    try:
        # pgvector 检索表：Postgres 换镜像后重启即自动建好；SQLite 自动跳过
        vector_store.ensure_schema(db)
        n_stale = reset_stale_running(db)
        if n_stale:
            logger.info(
                f"[启动检查] 复位 {n_stale} 个因服务重启而中断的索引构建状态"
            )
        seed_admin(db)
    finally:
        db.close()
    scheduler.start()  # 定时同步后台线程（读 system_settings 决定是否动作）
    yield
    scheduler.stop()


# 路由统一挂 /api 前缀：开发时由 vite 代理、生产由 nginx 反代，前后端同源。
app = FastAPI(title="代码逻辑问答助手", version="0.1.0", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.CORS_ORIGINS,
    # 刷新令牌走 Cookie，跨域场景必须允许携带凭证。
    # 但 CORS 规范禁止 allow_origins=["*"] 与凭证共存（浏览器会直接拒绝），
    # 所以只有管理员显式配置了具体来源时才开启；本地/dev 走 vite/nginx 同源代理，
    # 不经过 CORS，不受影响。
    allow_credentials="*" not in settings.CORS_ORIGINS,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(auth.router, prefix="/api")
app.include_router(users.router, prefix="/api")
app.include_router(products.router, prefix="/api")
app.include_router(projects.router, prefix="/api")
app.include_router(questions.router, prefix="/api")
app.include_router(usage.router, prefix="/api")
app.include_router(conversations.router, prefix="/api")
app.include_router(attachments.router, prefix="/api")
app.include_router(llm_configs.router, prefix="/api")
app.include_router(permission_requests.router, prefix="/api")
app.include_router(admin_search.router, prefix="/api")
app.include_router(admin_testsets.router, prefix="/api")
app.include_router(admin_settings.router, prefix="/api")
app.include_router(indexing.router, prefix="/api")
# MCP 端点不挂 /api：这是给 MCP 客户端用的标准路径，与前端 API 是两套消费者。
app.include_router(mcp.router)


install_audit_middleware(app)


@app.get("/api/health")
# 健康检查：给容器编排/负载均衡探活用，不查库（避免数据库抖动导致整个实例被判死）。
def health():
    return {"status": "ok"}
