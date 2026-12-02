"""MCP 端点：POST /mcp（JSON-RPC 2.0 over Streamable HTTP 的无状态子集）。

挂在 `/mcp` 而不是 `/api/mcp`：MCP 客户端约定的端点是 `/mcp`，按 `/api` 前缀
反而要额外配置。审计中间件只记录 `/api` 下的写请求，因此工具调用不会把
audit_logs 刷满——真正该留痕的是「谁提了什么问题」，而不是内部工具调用。

鉴权用 **内部服务令牌**（typ=internal），由 Agent 侧每次调用现签现用：
分析跑在后台线程里，不该长期持有用户的登录凭证；服务端每次都按令牌里的
sub 重新查库，校验账号状态与产品授权——令牌只证明「以谁的身份调用」，
不携带任何权限。
"""


from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from .. import mcp_server
from ..database import SessionLocal
from ..models import User
from ..security import decode_token
from ..mcp_server import CAPABILITIES, PROTOCOL_VERSION, SERVER_INFO, SUPPORTED_VERSIONS, McpError

router = APIRouter()


def _rpc_error(rid, code: int, message: str) -> JSONResponse:
    return JSONResponse({"jsonrpc": "2.0", "id": rid,
                         "error": {"code": code, "message": message}})


def _user_from(db: Session, request: Request) -> User | None:
    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        return None
    payload = decode_token(auth[7:])
    # 只接受内部令牌：用户访问令牌不能直接调 MCP，避免「浏览器里的 token
    # 被拿去批量读仓库」这种额外的暴露面。
    if not payload or payload.get("typ") != "internal":
        return None
    try:
        user = db.get(User, int(payload.get("sub") or 0))
    except (TypeError, ValueError):
        return None
    if not user or not user.is_active:
        return None
    return user


def _dispatch(db: Session, request: Request, method: str, params: dict):
    """返回 (result, error)。error 为 None 表示成功。"""
    if method == "initialize":
        # 兼容旧客户端：无状态版已不再要求握手，但收到就正常应答，
        # 让还在会话制时代的工具也能连（我们不需要对方后续带会话头）。
        return {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": CAPABILITIES,
            "serverInfo": SERVER_INFO,
        }, None
    if method == "server/discover":
        # 无状态版的首个方法：客户端用它选版本、探能力。
        return {
            "protocolVersions": SUPPORTED_VERSIONS,
            "capabilities": CAPABILITIES,
            "serverInfo": SERVER_INFO,
            "ttlMs": 60000,
        }, None
    if method == "ping":
        return {}, None
    if method == "tools/list":
        # 顺序固定（五个工具 + open/close_scope）：协议建议确定性顺序，
        # 客户端与 prompt 缓存都能因此受益。
        return {"tools": mcp_server.list_tools(), "ttlMs": 300000}, None
    if method == "tools/call":
        user = _user_from(db, request)
        if user is None:
            return None, {"code": -32001, "message": "未认证：需要有效的内部令牌"}
        name = str(params.get("name") or "")
        try:
            out = mcp_server.call_tool(db, user, name, params.get("arguments") or {})
        except McpError as e:
            # 可预期错误（越权 / 作用域失效 / 参数不合法）走 isError，
            # 让模型看到一句人能读懂的话，从而换策略而不是重试同一次调用。
            return {"content": [{"type": "text", "text": str(e)}],
                    "isError": True}, None
        except Exception as e:  # noqa: BLE001
            # 非预期异常同样不能变成 500：服务端崩了，Agent 侧只会得到
            # 一个没有信息量的「HTTP 500」，连是哪个工具坏了都不知道。
            from ..services.sanitize import sanitize_error
            return {"content": [{"type": "text",
                                 "text": f"工具执行出错: {sanitize_error(str(e), 300)}"}],
                    "isError": True}, None
        result = {
            "content": [{"type": "text", "text": out.get("text", "")}],
            "isError": bool(out.get("is_error")),
        }
        if out.get("meta"):
            result["_meta"] = out["meta"]
        return result, None
    return None, {"code": -32601, "message": f"不支持的方法: {method}"}


@router.post("/mcp")
async def mcp_endpoint(request: Request):
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return _rpc_error(None, -32700, "JSON 解析失败")
    if not isinstance(body, dict):
        # 批量请求本子集不支持：明确拒绝，别让客户端以为发成功了。
        return _rpc_error(None, -32600, "仅支持单条 JSON-RPC 请求")

    method = str(body.get("method") or "")
    rid = body.get("id")
    params = body.get("params") or {}

    # 通知（无 id）不需要响应体，按 JSON-RPC 回 202。
    if rid is None and method.startswith("notifications/"):
        return Response(status_code=202)

    db = SessionLocal()
    try:
        # 工具执行里有同步的数据库查询、git 命令与文件遍历，
        # 直接在事件循环里跑会阻塞所有并发请求（含 SSE 进度流），
        # 所以丢到线程池：MCP 端点的并发与主循环的阻塞互不干扰。
        result, error = await run_in_threadpool(
            _dispatch, db, request, method, params
        )
    finally:
        db.close()

    if error:
        return _rpc_error(rid, error["code"], error["message"])
    return JSONResponse({"jsonrpc": "2.0", "id": rid, "result": result})


@router.get("/mcp")
async def mcp_no_stream():
    """本实现不提供服务端主动推送（订阅 / 通知），按规范回 405。"""
    return JSONResponse({"error": "本端点不提供 SSE 流"}, status_code=405)


@router.get("/mcp/health")
async def mcp_health():
    """排障用：不查库、不鉴权，只看端点活着 + 当前存活作用域数。"""
    return {"status": "ok", "protocol": PROTOCOL_VERSION,
            "scopes": mcp_server.scope_count()}
