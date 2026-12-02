"""MCP 客户端：Agent 侧经 JSON-RPC 调用本进程的 `/mcp` 端点。

只实现需要的那一半：`tools/call`（外加 `tools/list` 供排障）。
同步 httpx + 每次现签内部令牌，不引 async——分析跑在后台线程里，
为一个 1ms 的 loopback 调用搭常驻事件循环，纯属给自己找麻烦。

失败一律抛 McpError：上层 `run_tool` 会把它转成「工具执行出错: …」的
文本喂给模型，与进程内直调路径的错误形态一致，模型不需要感知传输差异。
"""

import json
import logging
import uuid

import httpx

from ..config import settings
from ..security import create_internal_token


logger = logging.getLogger(__name__)


class McpError(RuntimeError):
    pass


# 单独抽出来便于测试注入（测试用 ASGI 客户端替换掉真实网络）。
def _post_json(url: str, payload: dict, headers: dict, timeout: float):
    return httpx.post(url, json=payload, headers=headers, timeout=timeout)


def _rpc(method: str, params: dict, user_id: int,
         timeout: float | None = None) -> dict:
    url = settings.MCP_INTERNAL_URL
    payload = {
        "jsonrpc": "2.0",
        "id": uuid.uuid4().hex,
        "method": method,
        "params": params,
    }
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        # 短效内部令牌：只够这一跳，且服务端会重新查库校验授权
        "Authorization": f"Bearer {create_internal_token(int(user_id))}",
    }
    try:
        resp = _post_json(url, payload, headers,
                          timeout or settings.MCP_CALL_TIMEOUT)
    except httpx.HTTPError as e:
        raise McpError(f"MCP 端点不可达（{url}）：{e}") from e
    if resp.status_code >= 400:
        raise McpError(f"MCP 端点返回 HTTP {resp.status_code}")
    try:
        data = resp.json()
    except Exception as e:  # noqa: BLE001
        raise McpError("MCP 响应不是合法 JSON") from e
    if data.get("error"):
        err = data["error"] or {}
        raise McpError(f"MCP 错误 {err.get('code')}: {err.get('message')}")
    return data.get("result") or {}


def _text_of(result: dict) -> str:
    parts = []
    for c in result.get("content") or []:
        if isinstance(c, dict) and c.get("type") == "text":
            parts.append(str(c.get("text") or ""))
    return "".join(parts)


def open_scope(ctx) -> None:
    """为一次提问建立作用域，把 handle 挂到 ctx 上。"""
    user_id = getattr(ctx, "trigger_user_id", None)
    if not user_id:
        raise McpError("缺少提问用户，无法建立 MCP 作用域")
    result = _rpc("tools/call", {
        "name": "open_scope",
        "arguments": {
            "project_id": ctx.project_id,
            "branch": ctx.branch or "",
            "commit": ctx.commit or "",
        },
    }, user_id)
    text = _text_of(result)
    try:
        data = json.loads(text)
    except Exception as e:  # noqa: BLE001
        raise McpError(f"open_scope 返回异常：{text[:200]}") from e
    if not data.get("handle"):
        raise McpError(f"open_scope 未返回 handle：{text[:200]}")
    ctx.mcp_user_id = int(user_id)
    ctx.mcp_handle = str(data["handle"])


def close_scope(ctx) -> None:
    """释放作用域。任何失败都吞掉——收尾路径不能让提问变成失败。"""
    handle = getattr(ctx, "mcp_handle", "")
    if not handle:
        return
    try:
        _rpc("tools/call", {"name": "close_scope",
                            "arguments": {"scope": handle}},
             int(getattr(ctx, "mcp_user_id", 0) or 0), timeout=10)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[MCP] 释放作用域失败（将由 TTL 兜底回收）: {e}")
    finally:
        ctx.mcp_handle = ""


def call_tool(ctx, name: str, args: dict) -> str:
    """调用一个工具，返回给模型看的文本。用量回填到 ctx.emb_usage。"""
    handle = getattr(ctx, "mcp_handle", "")
    if not handle:
        raise McpError("MCP 作用域未初始化")
    payload = dict(args or {})
    payload["scope"] = handle
    result = _rpc("tools/call", {"name": name, "arguments": payload},
                  int(getattr(ctx, "mcp_user_id", 0) or 0))

    meta = result.get("_meta") or {}
    if meta:
        # 查询向量化发生在服务端，费用必须带回 Agent 侧合并进台账，
        # 否则切到 MCP 后用量会凭空少掉 embedding 那一行。
        ctx.emb_usage.embedding += int(meta.get("emb_tokens") or 0)
        ctx.emb_usage.embedding_calls += int(meta.get("emb_calls") or 0)
        if meta.get("emb_model"):
            ctx.emb_usage.embedding_model = str(meta["emb_model"])

    text = _text_of(result)
    if result.get("isError"):
        # isError 是工具层错误（越权 / 作用域失效），文本本身已经可读，
        # 直接交给模型；不抛异常，避免整轮分析被打断。
        return text or "（工具执行失败）"
    return text


def list_tools(user_id: int) -> list[dict]:
    """仅排障与验证用：确认端点暴露的工具清单与本地 `TOOLS_SPEC` 一致。"""
    return _rpc("tools/list", {}, user_id).get("tools") or []
