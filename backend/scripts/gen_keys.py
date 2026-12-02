"""生成 .env 所需的密钥（只用标准库，任何 Python 3 环境都能跑，无需安装 cryptography）。

用法：
    python backend/scripts/gen_keys.py

输出可直接粘贴到项目根目录 .env 的四行：
    SECRET_KEY=...
    ENCRYPTION_KEY=...
    DB_PASSWORD=...
    ADMIN_PASSWORD=...
"""
import base64
import os
import secrets
import sys


def main():
    secret_key = secrets.token_hex(32)  # 64 位十六进制
    # Fernet 密钥 = 32 字节随机数的 urlsafe base64（44 字符，以 = 结尾）
    encryption_key = base64.urlsafe_b64encode(os.urandom(32)).decode()
    assert len(encryption_key) == 44 and encryption_key.endswith("=")
    # 数据库口令：用纯十六进制，避免 @ : / ? # 等字符破坏 DATABASE_URL
    db_password = secrets.token_hex(16)
    # 管理员初始口令：用无歧义字符集，且不含 $ / 引号，避免 shell 与 .env 转义问题
    alphabet = "abcdefghijkmnopqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    admin_password = "".join(secrets.choice(alphabet) for _ in range(16))

    lines = [
        "# 复制下面四行到项目根目录的 .env（不要加引号、不要留空格）",
        f"SECRET_KEY={secret_key}",
        f"ENCRYPTION_KEY={encryption_key}",
        f"DB_PASSWORD={db_password}",
        f"ADMIN_PASSWORD={admin_password}",
        "",
        "# 说明：",
        "# - SECRET_KEY 用于 JWT 签名；未设置 ENCRYPTION_KEY 时也由它派生加密密钥",
        "# - ENCRYPTION_KEY 用于加密 LLM API Key 与 SSH 私钥",
        "# - 一旦库里已存过密钥或仓库，不要再改 ENCRYPTION_KEY，否则旧密文无法解密（需重录）",
        "# - DB_PASSWORD 只需保持一致：db 服务据此初始化库，backend 用它连库；",
        "#   仅在数据库卷首次初始化时生效，卷已存在时改这里不会改掉库里的实际密码",
        "# - ADMIN_PASSWORD 是首次启动创建的超管口令，登录后请在个人中心修改",
        "",
    ]
    sys.stdout.write("\n".join(lines))
    sys.stdout.flush()


if __name__ == "__main__":
    main()
