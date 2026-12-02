"""登录唯一性（单会话）：登录纪元

Revision ID: f8a5b3e84m8
Revises: e7f4a2d73m7

需求：同一账号在第二个浏览器登录后，先登录的那一处要立刻被判定为「已在别处登录」。

实现：给账号加一个「登录纪元」session_epoch。
- 每次成功的新登录生成新值，并写进访问令牌的 ep 声明、刷新令牌行；
- 业务接口校验 ep 与 users.session_epoch 是否一致，不一致即 401（业务码
  session_superseded），不必等短效访问令牌自然过期；
- 登录同时吊销账号其它刷新令牌家族（revoked_reason=login_superseded），
  旧设备连静默续期都做不到。

兼容性：默认空串，表示「历史账号尚未在新版本登录过」，此时跳过比对，
避免升级瞬间把所有人踢下线；该账号下次登录起即生效。

幂等：列已存在则跳过（ensure_schema 可能先行补过）。
"""
import sqlalchemy as sa
from alembic import op

revision = "f8a5b3e84m8"
down_revision = "e7f4a2d73m7"
branch_labels = None
depends_on = None


def _cols(table: str) -> set[str]:
    insp = sa.inspect(op.get_bind())
    return {c["name"] for c in insp.get_columns(table)}


def upgrade() -> None:
    if "session_epoch" not in _cols("users"):
        op.add_column(
            "users",
            sa.Column("session_epoch", sa.String(32), nullable=False, server_default=""),
        )
    if "session_epoch" not in _cols("refresh_tokens"):
        op.add_column(
            "refresh_tokens",
            sa.Column("session_epoch", sa.String(32), nullable=False, server_default=""),
        )


def downgrade() -> None:
    if "session_epoch" in _cols("refresh_tokens"):
        op.drop_column("refresh_tokens", "session_epoch")
    if "session_epoch" in _cols("users"):
        op.drop_column("users", "session_epoch")
