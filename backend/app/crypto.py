"""加密与口令工具：Fernet 对称加密（SSH 私钥 / LLM API Key）、bcrypt 口令哈希。"""
import base64
import os

import bcrypt
from cryptography.fernet import Fernet, InvalidToken

from .config import fernet_key

# 进程内复用同一个 Fernet 实例（构造开销可忽略，但避免每次加解密重复解析密钥）。
_fernet = Fernet(fernet_key())


# 对称加密明文，返回可见 ASCII 的密文串（可直接存 TEXT 列）。
def encrypt_str(plain: str) -> str:
    return _fernet.encrypt(plain.encode()).decode()


# 解密。密钥变更后旧密文必然解不开，这里翻译成可操作的提示而不是抛底层异常。
def decrypt_str(cipher: str) -> str:
    try:
        return _fernet.decrypt(cipher.encode()).decode()
    except InvalidToken:
        raise ValueError("解密失败：加密密钥与数据不匹配（ENCRYPTION_KEY/SECRET_KEY 是否变更过？）")


# 口令哈希：bcrypt 自带随机 salt，同一口令每次结果都不同（因此只能校验、不能比对）。
def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode(), bcrypt.gensalt()).decode()


# 校验口令；空哈希（如 LDAP 账号尚未设本地密码）直接判失败。
def verify_password(password: str, password_hash: str | None) -> bool:
    if not password_hash:
        return False
    try:
        return bcrypt.checkpw(password.encode(), password_hash.encode())
    except ValueError:
        return False


def key_tail(secret: str, n: int = 4) -> str:
    """取密钥末 n 位，随配置一起存库，用于列表展示时无需解密。"""
    if not secret:
        return ""
    return secret[-n:] if len(secret) > n else ""


def new_fernet_key() -> str:
    """生成一个可放入 ENCRYPTION_KEY 环境变量的密钥（32 字节随机数，urlsafe base64）。"""
    return base64.urlsafe_b64encode(os.urandom(32)).decode()
