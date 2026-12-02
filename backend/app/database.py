# 数据库层：引擎/会话工厂 + 两级结构演进兜底。
#
# 为什么有两套：Alembic（migrations/）负责「版本化建表与升级」，
# ensure_schema() 负责「老库补列」——因为 create_all 只建缺失的表、不会给已有表加列，
# 而演示环境常直接拿旧 demo.db 启动，缺列会立刻报 OperationalError。
# 启动顺序见 main.lifespan：migrate_if_needed → create_all → ensure_schema。

import logging

from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import DeclarativeBase, sessionmaker

from .config import settings

logger = logging.getLogger(__name__)

# pool_pre_ping：取连接前先探活，避免长连接被数据库/中间件掐断后报「server closed the connection」。
# autoflush=False：查询不隐式 flush，写入时机由代码显式控制（配合长事务里的分批判更可控）。
engine = create_engine(settings.DATABASE_URL, pool_pre_ping=True)
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)


# 所有 ORM 模型的基类（SQLAlchemy 2.0 风格；models.py 里的表都继承它）。
class Base(DeclarativeBase):
    pass


# ---- 兜底补列清单 ----------------------------------------------------------
# 只描述「表 / 列 / 类型与默认值」，执行逻辑统一在 ensure_schema 里。
# 新增一列只需在这里加一行；需要配套回填或建索引时写进 _FOLLOWUP。
# 注意：这里用的是老库直启（不走 alembic）时的兜底路径，正常升级仍以迁移为准。
_ADD_COLUMNS: list[tuple[str, str, str]] = [
    # projects：HTTP 凭据、描述、以及已废弃但仍需占位的索引状态列
    ("projects", "auth_user", "VARCHAR(128) NOT NULL DEFAULT ''"),
    ("projects", "auth_token_enc", "TEXT NOT NULL DEFAULT ''"),
    ("projects", "description", "TEXT NOT NULL DEFAULT ''"),
    ("projects", "index_status", "VARCHAR(20) NOT NULL DEFAULT ''"),
    ("projects", "index_branch", "VARCHAR(255) NOT NULL DEFAULT ''"),
    ("projects", "index_commit", "VARCHAR(64) NOT NULL DEFAULT ''"),
    ("projects", "index_stats", "TEXT NOT NULL DEFAULT ''"),
    ("projects", "index_error", "TEXT NOT NULL DEFAULT ''"),
    ("projects", "indexed_at", "TIMESTAMP"),
    # questions：过程快照、多轮会话、截图、来源、模型留痕、用量拆分、坏例处置
    ("questions", "progress_json", "TEXT"),
    ("questions", "conversation_id", "INTEGER"),
    ("questions", "seq", "INTEGER NOT NULL DEFAULT 1"),
    ("questions", "attachments", "TEXT"),
    ("questions", "source", "VARCHAR(16) NOT NULL DEFAULT 'normal'"),
    ("questions", "llm_config_id", "INTEGER"),
    ("questions", "model_name", "VARCHAR(128) NOT NULL DEFAULT ''"),
    ("questions", "thinking", "VARCHAR(16) NOT NULL DEFAULT ''"),
    ("questions", "prompt_tokens", "INTEGER NOT NULL DEFAULT 0"),
    ("questions", "completion_tokens", "INTEGER NOT NULL DEFAULT 0"),
    ("questions", "round_limit", "INTEGER NOT NULL DEFAULT 0"),
    ("questions", "rephrase_sim", "FLOAT"),
    ("questions", "badcase_status", "VARCHAR(20) NOT NULL DEFAULT ''"),
    ("questions", "badcase_cause", "VARCHAR(20) NOT NULL DEFAULT ''"),
    ("questions", "badcase_note", "TEXT NOT NULL DEFAULT ''"),
    # code_chunks：词法稀疏向量（空串 = 该索引未建词法，检索侧降级为纯 dense）
    ("code_chunks", "lexical", "TEXT NOT NULL DEFAULT ''"),
    # conversations：会话级思考档位与模型选择（换设备打开时恢复）
    ("conversations", "thinking", "VARCHAR(16) NOT NULL DEFAULT 'low'"),
    ("conversations", "llm_config_id", "INTEGER"),
    # llm_configs：视觉能力探测结果
    ("llm_configs", "vision_support", "VARCHAR(10) NOT NULL DEFAULT 'unknown'"),
    ("llm_configs", "vision_note", "TEXT NOT NULL DEFAULT ''"),
    # users：首登改密标记、登录纪元
    ("users", "must_change_password", "BOOLEAN NOT NULL DEFAULT 0"),
    ("users", "session_epoch", "VARCHAR(32) NOT NULL DEFAULT ''"),
    # refresh_tokens：令牌家族、指纹、吊销原因、签发时的登录纪元
    ("refresh_tokens", "family_id", "VARCHAR(32) NOT NULL DEFAULT ''"),
    ("refresh_tokens", "ua_fingerprint", "VARCHAR(64) NOT NULL DEFAULT ''"),
    ("refresh_tokens", "revoked_reason", "VARCHAR(32) NOT NULL DEFAULT ''"),
    ("refresh_tokens", "session_epoch", "VARCHAR(32) NOT NULL DEFAULT ''"),
]

# 补列成功后才需要执行的配套语句（回填历史行 / 建索引）。
# 放在这里而不是每次启动都跑：只有「这一列是本次补上的」才说明库是旧的。
_FOLLOWUP: dict[tuple[str, str], tuple[str, ...]] = {
    ("questions", "conversation_id"): (
        "CREATE INDEX IF NOT EXISTS ix_questions_conversation_id "
        "ON questions (conversation_id)",
    ),
    ("conversations", "thinking"): (
        # 用会话内最后一轮提问的档位回填，老会话也能恢复选择
        "UPDATE conversations SET thinking = COALESCE(("
        " SELECT q.thinking FROM questions q"
        " WHERE q.conversation_id = conversations.id AND q.thinking != ''"
        " ORDER BY q.seq DESC LIMIT 1), 'low')",
        # 已下线的档位名归一到当前四档
        "UPDATE conversations SET thinking = 'low'"
        " WHERE thinking IN ('', 'auto', 'minimal')",
        "UPDATE conversations SET thinking = 'high' WHERE thinking = 'medium'",
    ),
    ("conversations", "llm_config_id"): (
        "UPDATE conversations SET llm_config_id = ("
        " SELECT q.llm_config_id FROM questions q"
        " WHERE q.conversation_id = conversations.id"
        "   AND q.llm_config_id IS NOT NULL"
        " ORDER BY q.seq DESC LIMIT 1)",
    ),
    ("refresh_tokens", "family_id"): (
        # 老数据每行自成一个家族：用 token_hash 前 32 位派生，天然唯一且可复现，
        # 这样老令牌仍能刷新，只是不具备「一次登录一组令牌」的家族语义
        "UPDATE refresh_tokens SET family_id = substr(token_hash, 1, 32)"
        " WHERE family_id = ''",
        "CREATE INDEX IF NOT EXISTS ix_refresh_tokens_family_id "
        "ON refresh_tokens (family_id)",
    ),
}

# 列改名（类型不变，只是语义扩展）：(表, 旧名, 新名)
_RENAME_COLUMNS: list[tuple[str, str, str]] = [
    ("projects", "git_ssh_url", "git_url"),
]


def _rename_columns(conn, insp, tables: set[str]) -> None:
    for table, old, new in _RENAME_COLUMNS:
        if table not in tables:
            continue
        cols = {c["name"] for c in insp.get_columns(table)}
        if old in cols and new not in cols:
            conn.execute(text(f"ALTER TABLE {table} RENAME COLUMN {old} TO {new}"))


def _add_missing_columns(conn, insp, tables: set[str]) -> None:
    """逐列补齐缺失字段；列集合按表缓存，避免反复反射。"""
    cache: dict[str, set[str]] = {}
    for table, column, ddl in _ADD_COLUMNS:
        if table not in tables:
            continue
        if table not in cache:
            cache[table] = {c["name"] for c in insp.get_columns(table)}
        if column in cache[table]:
            continue
        conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}"))
        cache[table].add(column)
        for sql in _FOLLOWUP.get((table, column), ()):
            conn.execute(text(sql))


def ensure_schema(engine=engine) -> None:
    """轻量兜底迁移：给既有库补缺失列 / 改列名（create_all 不会改已有表）。

    与 Alembic 的关系：正常升级以迁移为准，这里只保证「老库直启」也能跑——
    容器起来时若结构落后，至少不会因为缺列而整片报错。两边的列定义必须一致。
    """
    insp = inspect(engine)
    tables = set(insp.get_table_names())
    if not tables:
        return
    with engine.begin() as conn:
        _rename_columns(conn, insp, tables)
        _add_missing_columns(conn, insp, tables)


def migrate_if_needed() -> None:
    """Alembic 自动纳管（在 create_all / ensure_schema 之前执行）：

    - 全新库（无 alembic_version 且无 users 表）→ upgrade head 建全量表；
    - 既有老库（无 alembic_version 但有 users 表）→ stamp head：
      此时结构未必与模型一致，随后由 lifespan 里的 create_all（补表）与
      ensure_schema（补列/改列名）补齐到当前形态，再以 head 作为基线；
    - 已纳管的库不动，版本升级交给部署时显式执行 `alembic upgrade head`。
    """
    from pathlib import Path

    from alembic import command
    from alembic.config import Config
    from sqlalchemy import inspect

    with engine.connect() as conn:
        insp = inspect(conn)
        has_version = insp.has_table("alembic_version")
        has_users = insp.has_table("users")
    if has_version:
        return

    backend_dir = Path(__file__).resolve().parent.parent
    cfg = Config()
    cfg.set_main_option("script_location", str(backend_dir / "migrations"))
    if has_users:
        command.stamp(cfg, "head")
        logger.info("[migrate] 既有数据库已标记到基线版本（stamp head）")
    else:
        command.upgrade(cfg, "head")
        logger.info("[migrate] 全新数据库已按基线迁移建表（upgrade head）")


# FastAPI 依赖注入用的会话生成器：每个请求一个 Session，请求结束必定关闭。
# 用法：`db: Session = Depends(get_db)`。
def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
