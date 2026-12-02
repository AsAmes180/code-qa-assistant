"""SSH 密钥生成与临时私钥文件管理。"""
import os
import stat
import tempfile
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from ..config import TMPKEYS_DIR


# 为什么用 ed25519 而不是 RSA：密钥短、生成快、Gitea 与 OpenSSH 新版本都支持；
# 私钥以 OpenSSH PEM 输出，可以直接被 `ssh -i` 使用。
def generate_keypair() -> tuple[str, str]:
    """生成 ed25519 SSH 密钥对，返回 (公钥 OpenSSH 格式, 私钥 OpenSSH PEM 格式)。"""
    key = Ed25519PrivateKey.generate()
    pub = (
        key.public_key()
        .public_bytes(
            serialization.Encoding.OpenSSH,
            serialization.PublicFormat.OpenSSH,
        )
        .decode()
    )
    # OpenSSH 格式私钥（Gitea Deploy Key 要求）
    priv = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.OpenSSH,
        serialization.NoEncryption(),
    ).decode()
    comment = " code-qa-assistant-deploy-key"
    if not pub.endswith("\n"):
        pub = pub.rstrip("\n")
    return pub + comment, priv


def write_temp_private_key(private_key_pem: str, token: str) -> Path:
    """把私钥写入临时文件（0600 权限），返回路径。用后请调用方删除。"""
    fd, path = tempfile.mkstemp(prefix="deploykey_", dir=str(TMPKEYS_DIR))
    p = Path(path)
    with os.fdopen(fd, "w") as f:
        f.write(private_key_pem)
    os.chmod(p, stat.S_IRUSR | stat.S_IWUSR)
    return p
