"""就地重置/创建管理员密码，不需要删库。

用法（在 backend 目录下）：

    # 把 admin 的密码改成指定值
    python scripts/reset_admin_password.py --password 你的新密码

    # 改别的账号
    python scripts/reset_admin_password.py --username support01 --password xxx

    # 不指定密码：自动生成一个强随机口令并打印出来
    python scripts/reset_admin_password.py

    # 只看会改谁，不落库
    python scripts/reset_admin_password.py --password xxx --dry-run

注意：
- 使用的数据库与后端一致（读同一个 DATABASE_URL / .env），脚本会先把目标库打印出来，请核对。
- 只改密码哈希与启用状态，不动账号的其它数据（产品授权、提问记录等）。
- 若账号不存在，会新建为超级管理员。
"""
import argparse
import secrets
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.config import settings  # noqa: E402
from app.crypto import hash_password  # noqa: E402
from app.database import SessionLocal  # noqa: E402
from app.models import User  # noqa: E402

ALPHABET = "abcdefghijkmnopqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789"


def gen_password(n: int = 16) -> str:
    return "".join(secrets.choice(ALPHABET) for _ in range(n))


def main() -> int:
    ap = argparse.ArgumentParser(description="重置管理员密码（不删库）")
    ap.add_argument("--username", default=settings.ADMIN_USERNAME, help="账号名，默认取 ADMIN_USERNAME")
    ap.add_argument("--password", default=None, help="新密码；不填则自动生成")
    ap.add_argument("--create", action="store_true", help="账号不存在时创建（默认也会创建，加此参数无副作用）")
    ap.add_argument("--dry-run", action="store_true", help="只显示将要做的事，不写库")
    args = ap.parse_args()

    password = args.password or gen_password()
    if len(password) < 6:
        print("错误：密码至少 6 位（后端校验为 6-64 位）", file=sys.stderr)
        return 2

    print(f"数据库：{settings.DATABASE_URL}")
    print(f"目标账号：{args.username}")

    db = SessionLocal()
    try:
        user = db.query(User).filter_by(username=args.username).first()
        if user is None:
            print(f"账号不存在 → 将新建为超级管理员")
            if args.dry_run:
                print("[dry-run] 未写入")
                return 0
            user = User(
                username=args.username,
                password_hash=hash_password(password),
                role="super_admin",
            )
            db.add(user)
            db.commit()
            print(f"已创建：{args.username} / {password}")
            return 0

        print(
            f"账号存在：id={user.id} role={user.role} is_active={user.is_active}"
        )
        if args.dry_run:
            print("[dry-run] 未写入")
            return 0

        user.password_hash = hash_password(password)
        was_inactive = not user.is_active
        user.is_active = True  # 顺手解锁被停用的账号
        db.commit()
        print(f"已重置密码：{args.username} / {password}")
        if was_inactive:
            print("（该账号此前被停用，已一并启用）")
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
