"""刷新令牌家族 / 客户端指纹 / 吊销原因

Revision ID: e7f4a2d73m7
Revises: d6e3f1c62m6

安全加固：把「一次登录」建模成令牌家族，让刷新令牌被复制后能被发现并整族吊销。

- family_id：登录时生成，后续每次旋转沿用；复用检测命中时按家族批量吊销。
  老数据用 token_hash 前 32 位派生（每行自成一族），既保证唯一性、
  又能让升级前的 Redis/浏览器会话继续刷新，不会把所有人一次性踢下线。
- ua_fingerprint：浏览器家族 + 平台的粗指纹，刷新时比对；老数据留空表示不校验。
- revoked_reason：吊销原因（logout / rotated / reuse_detected / ua_mismatch /
  password_changed / admin_reset / user_disabled / manual_revoke），用于审计与设备列表。

幂等：列已存在则跳过（ensure_schema 可能先行补过）。
"""
import sqlalchemy as sa
from alembic import op

revision = "e7f4a2d73m7"
down_revision = "d6e3f1c62m6"
branch_labels = None
depends_on = None


def _cols() -> set[str]:
    insp = sa.inspect(op.get_bind())
    return {c["name"] for c in insp.get_columns("refresh_tokens")}


def upgrade() -> None:
    cols = _cols()
    if "family_id" not in cols:
        op.add_column(
            "refresh_tokens",
            sa.Column("family_id", sa.String(32), nullable=False, server_default=""),
        )
        op.execute(
            "UPDATE refresh_tokens SET family_id = substr(token_hash, 1, 32)"
            " WHERE family_id = ''"
        )
        op.create_index("ix_refresh_tokens_family_id", "refresh_tokens", ["family_id"])
    if "ua_fingerprint" not in cols:
        op.add_column(
            "refresh_tokens",
            sa.Column("ua_fingerprint", sa.String(64), nullable=False, server_default=""),
        )
    if "revoked_reason" not in cols:
        op.add_column(
            "refresh_tokens",
            sa.Column("revoked_reason", sa.String(32), nullable=False, server_default=""),
        )


def downgrade() -> None:
    cols = _cols()
    if "revoked_reason" in cols:
        op.drop_column("refresh_tokens", "revoked_reason")
    if "ua_fingerprint" in cols:
        op.drop_column("refresh_tokens", "ua_fingerprint")
    if "family_id" in cols:
        op.drop_index("ix_refresh_tokens_family_id", table_name="refresh_tokens")
        op.drop_column("refresh_tokens", "family_id")
