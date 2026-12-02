"""工具通道开关：系统设置优先，环境变量兜底。

为什么不再只看环境变量：管理员需要在**不重启容器**的前提下开关 MCP——
重启一次 NAS 上的 backend 要几十秒，还会打断正在跑的分析。环境变量继续
保留，作为「首次部署时的初始值」；一旦管理员在界面上点过开关，就以
system_settings 里的值说了算（写的是显式值 local / mcp，不写"跟随环境变量"，
避免「界面上改了却没生效」这种最难查的状态）。

键名用语义值而不是 0/1：以后若要加第三种通道（比如内嵌 SDK），
直接多一个字符串值即可，不用再造一个布尔开关。
"""

from ..config import settings
from .scheduler import get_setting

KEY = "tool_transport"
_VALID = ("local", "mcp")


def mcp_enabled(db) -> bool:
    """当前是否走 MCP 传输。未设置过则回落到环境变量 TOOL_TRANSPORT。"""
    raw = (get_setting(db, KEY, "") or "").strip().lower()
    if raw in _VALID:
        return raw == "mcp"
    return (settings.TOOL_TRANSPORT or "local").strip().lower() == "mcp"


def current_value(db) -> str:
    """给管理端回显用：返回实际生效的通道名。"""
    return "mcp" if mcp_enabled(db) else "local"
