"""Git 地址解析与归一化：同时支持 SSH 与 HTTP(S)。

设计要点：
- 用户输入的地址统一解析为 (clean_url, user, token, url_type)；
- 内嵌在 URL 里的凭据（http://user:token@host/...）会被剥离，
  移到独立的 user/token 字段，避免明文入库、落盘（.git/config）或进日志；
- HTTP(S) 凭据通过 git 的 http.extraheader 注入，仅存在于单次命令的内存中。
"""
import re
from urllib.parse import urlsplit

# scp 风格：git@host:org/repo.git（也可能 user@host:path）
_SCP_LIKE = re.compile(r"^(?P<user>[A-Za-z0-9._~-]+)@(?P<host>[^:/]+):(?P<path>.+)$")


def parse_git_url(raw: str) -> tuple[str, str, str, str]:
    """解析 Git 地址，返回 (clean_url, user, token, url_type)。

    url_type 为 "ssh" 或 "http"。解析失败抛 ValueError（中文提示可直接展示）。
    """
    url = (raw or "").strip()
    if not url:
        raise ValueError("Git 地址不能为空")

    user = token = ""
    # 剥离内嵌凭据：http(s)://user:token@host/...（ssh 的 user 是登录名，不属于凭据）
    m = re.match(r"^(?P<scheme>https?)://(?P<cred>[^/@]+)@(?P<rest>.+)$", url)
    if m:
        cred = m.group("cred")
        if ":" in cred:
            user, token = cred.split(":", 1)
        else:
            user = cred
        url = f"{m.group('scheme')}://{m.group('rest')}"

    if url.startswith(("http://", "https://")):
        p = urlsplit(url)
        if not p.hostname:
            raise ValueError(f"HTTP(S) 地址缺少主机名：{url}")
        return url, user, token, "http"

    if url.startswith("ssh://"):
        p = urlsplit(url)
        if not p.hostname:
            raise ValueError(f"SSH 地址缺少主机名：{url}")
        return url, "", "", "ssh"

    if _SCP_LIKE.match(url):
        return url, "", "", "ssh"

    raise ValueError(
        "无法识别的 Git 地址格式。支持：git@host:org/repo.git、"
        "ssh://host/org/repo.git、http(s)://host/org/repo.git"
    )


# 粗判协议类型（只看前缀）。用于决定「要不要 SSH 私钥 / 要不要 HTTP 认证头」，
# 真正严格的格式校验在 parse_git_url 里。
def url_type(url: str) -> str:
    u = (url or "").strip()
    return "http" if u.startswith(("http://", "https://")) else "ssh"
