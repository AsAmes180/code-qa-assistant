"""bad case 运营三件套 + 换措辞重问信号：questions 加四列（m15）。

Revision ID: f4b7e9c20m15
Revises: e2f8a6b40m14

背景（业界质量闭环对标后的四项增强，见设计文档 §2.7）：
- rephrase_sim      与同会话上一条提问的内容余弦相似度。NULL=未计算（单轮提问/
                    未配置 embedding/计算失败）。是最强的隐性不满信号，只作
                    辅助证据聚合展示，不落硬标签；
- badcase_status    坏例状态机：""(未处理)/open/triaged/converted/ignored；
- badcase_cause     归因：index_stale/retrieval_miss/generation_error/
                    context_trim/other；
- badcase_note      管理员备注。

全部可空或带默认值，升级零回填、降级丢列不丢业务数据（处置记录会丢，
但源数据 question_feedbacks / questions 本体都在）。
"""
import sqlalchemy as sa
from alembic import op

revision = "f4b7e9c20m15"
down_revision = "e2f8a6b40m14"
branch_labels = None
depends_on = None

# (列名, 类型, 是否可空)
_COLUMNS = [
    ("rephrase_sim", sa.Float(), True),
    ("badcase_status", sa.String(length=20), False),
    ("badcase_cause", sa.String(length=20), False),
    ("badcase_note", sa.Text(), False),
]


def _existing(conn, table: str) -> set[str]:
    return {c["name"] for c in sa.inspect(conn).get_columns(table)}


def upgrade() -> None:
    conn = op.get_bind()
    have = _existing(conn, "questions")
    for name, coltype, nullable in _COLUMNS:
        if name in have:
            continue  # ensure_schema(create_all) 路径已建好，幂等
        kwargs = {"nullable": nullable}
        if not nullable:
            # 旧库表里已有数据：非空列必须给服务器默认值（SQLite/PG 均接受 ''）
            kwargs["server_default"] = ""
        op.add_column("questions", sa.Column(name, coltype, **kwargs))


def downgrade() -> None:
    conn = op.get_bind()
    have = _existing(conn, "questions")
    for name, _, _ in reversed(_COLUMNS):
        if name in have:
            op.drop_column("questions", name)
