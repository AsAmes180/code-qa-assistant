"""token 用量拆分（输入/输出）+ 轮数上限留痕 + 收敛存量轮数配置

Revision ID: b7c3e5a91m13
Revises: a9b4c7d16m12

背景：
    一条 30 轮的提问可能花掉几十万 token，而其中绝大部分不是「回答长」，
    而是**每一轮都把 system + 全部历史工具结果重发一遍**——近似平方增长。
    要定位成本，只看 tokens_used 一个总数不够，必须拆成：

    - questions.prompt_tokens    输入（上下文）消耗，高 = 历史在重复重发
    - questions.completion_tokens 输出（含思考）消耗，高 = 模型输出开销大
    - questions.round_limit      本轮实际允许的最大检索轮数（收敛后的值），
                                 rounds_used >= round_limit 即为「被轮数截断」

    计量口径刻意保持**纯计数**：不统计任何厂商的缓存命中/折扣字段，
    换模型后数字依然可比（这是本项目的既定约束）。

同时把 llm_configs.max_agent_rounds 里超出硬上限的值收敛到上限：
    硬上限 = 50（llm_service.MAX_AGENT_ROUNDS_CAP），默认值仍是 12。
    只处理 >50 的异常值（误填 100/999），12~50 之间的配置一律保留——
    复杂提问确实可能要用满 20~30 轮，把 30 改成 12 会抹掉管理员的选择。
    管理员仍可在「大模型配置」里自行调整（1~50）。

幂等性：
    启动时 ensure_schema 会先补列（老库直启场景），因此加列前先查 inspector；
    重复执行本迁移不会报 DuplicateColumn。
"""
import logging

import sqlalchemy as sa
from alembic import op

revision = "b7c3e5a91m13"
down_revision = "a9b4c7d16m12"
branch_labels = None
depends_on = None

log = logging.getLogger(__name__)

# 新列：SQLite 与 PostgreSQL 都接受「ADD COLUMN + 常量默认值」的原生语法
_NEW_COLUMNS = (
    ("prompt_tokens", "INTEGER NOT NULL DEFAULT 0"),
    ("completion_tokens", "INTEGER NOT NULL DEFAULT 0"),
    ("round_limit", "INTEGER NOT NULL DEFAULT 0"),
)

# 存量轮数收敛：只把「超过硬上限」的异常值拉回到上限，不动 12~50 之间的正常配置
# （早期版本有人在界面里填过 30/40，那是有意为之，不该被抹成默认 12）
_ROUNDS_CLAMP_OVER = 50
_ROUNDS_CLAMP_TO = 50


def _question_columns(conn) -> set[str]:
    return {c["name"] for c in sa.inspect(conn).get_columns("questions")}


def upgrade() -> None:
    conn = op.get_bind()

    existing = _question_columns(conn)
    for name, ddl in _NEW_COLUMNS:
        if name in existing:
            log.info("m13: questions.%s already exists (ensure_schema 补过), skip", name)
            continue
        op.execute(sa.text(f"ALTER TABLE questions ADD COLUMN {name} {ddl}"))

    # 存量提问无法回溯拆分：两项留 0，total 保持原值不变（历史报表口径不动）
    tables = set(sa.inspect(conn).get_table_names())
    if "llm_configs" in tables:
        op.execute(sa.text(
            f"UPDATE llm_configs SET max_agent_rounds = {_ROUNDS_CLAMP_TO} "
            f"WHERE max_agent_rounds > {_ROUNDS_CLAMP_OVER}"
        ))


def downgrade() -> None:
    conn = op.get_bind()
    existing = _question_columns(conn)
    for name, _ddl in _NEW_COLUMNS:
        if name not in existing:
            continue
        # SQLite 不支持 DROP COLUMN（老版本），统一走 batch
        with op.batch_alter_table("questions") as batch:
            batch.drop_column(name)
