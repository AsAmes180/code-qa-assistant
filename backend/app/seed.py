"""初始化默认超级管理员账号（仅当系统中没有任何用户时执行）。"""
import sys

from sqlalchemy.orm import Session

from .crypto import hash_password
from .models import User


# 仅在「一个用户都没有」时创建初始超管，因此可安全地在每次启动时调用。
# must_change_password=True：初始口令可能出现在交付文档/环境变量里，必须首次登录改掉。
def seed_admin(db: Session):
    if db.query(User).count() > 0:
        return

    from .config import settings

    username = settings.ADMIN_USERNAME
    password = settings.ADMIN_PASSWORD
    if password == "admin123":
        print("=" * 60, file=sys.stderr)
        print(
            "警告：正在使用默认管理员密码 admin123。首次登录会被强制要求修改，"
            "也可在环境变量 ADMIN_PASSWORD 中预先设置强密码。",
            file=sys.stderr,
        )
        print("=" * 60, file=sys.stderr)
    db.add(
        User(
            username=username,
            password_hash=hash_password(password),
            role="super_admin",
            # 初始口令由部署者设定，可能出现在环境变量/交付文档里，必须首次登录自行改掉
            must_change_password=True,
        )
    )
    db.commit()
    print(f"已创建初始超级管理员：{username}（首次登录需修改密码）", file=sys.stderr)
