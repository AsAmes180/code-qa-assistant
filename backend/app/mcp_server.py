"""MCP server：把五个只读代码工具暴露成标准的 MCP 工具。

## 为什么自己实现，而不引官方 SDK

本项目只用到 `tools/*` 这一层，且报文的形状多年未变：
`initialize` / `tools/list` / `tools/call`。协议里演进最快的部分——会话、
订阅、MRTR、tasks 扩展——我们一个都不需要。引 SDK 的代价是实打实的：

1. 官方 SDK 是 async 的，而分析跑在后台线程里（`TASK_QUEUE=inline` 时就是
   FastAPI 的线程池），要额外搭一个常驻事件循环做同步桥接；
2. SDK 的 `streamable_http_app()` 自带路径与会话语义，挂到 FastAPI 子路径后
   还要绕开「挂载点 + 内部路径」重复的问题，并自己补鉴权中间件；
3. 协议本身仍在演进（无状态化之后还在调整能力协商与扩展机制），跟 SDK 的
   版本节奏走会拖住这个项目的升级节奏。

所以这里实现一个**明确的子集**，并在下面把边界写死。将来要对外提供完整
能力（resources / prompts / 订阅）时，再评估换 SDK。

## 实现范围的边界（重要）

支持：`initialize`（兼容旧客户端）/ `notifications/initialized` /
`server/discover` / `ping` / `tools/list` / `tools/call`。
不支持：resources、prompts、sampling、elicitation、订阅、分页、tasks 扩展，
一律返回 -32601。

## 作用域（scope）为什么是显式 handle

工具本身是无状态的，但「这五个工具读哪个项目的哪个 commit」是每次提问现场
决定的（`ToolContext`）。当前协议版本已移除会话机制，官方对跨调用状态的
建议正是「服务端签发不透明 handle，当普通参数传」。所以：

    open_scope(project_id, branch, commit) -> handle
    其余每个工具都多一个 scope 参数

好处不只是「协议对得上」：handle 把「授权校验、worktree 生命周期、TTL 回收」
三件事绑在一个对象上，模型既看不到也别想改——它只能拿到自己那一份。
"""

import json
import logging
import secrets
import threading
import time
from pathlib import Path

from sqlalchemy.orm import Session

from .config import settings
from .deps import user_has_product_access
from .models import Project, User
from .services import git_service

# SUPPORTED_VERSIONS 列出协议支持的各版本：无状态版之外也保留握手时代的版本，
# 让旧客户端能连上来（两种报文都接受）。
PROTOCOL_VERSION = "2026-07-28"
SUPPORTED_VERSIONS = [
    "2026-07-28",
    "2025-11-25",
    "2025-06-18",
    "2025-03-26",
    "2024-11-05",
]
SERVER_INFO = {"name": "codeqa-tools", "version": "0.1.0"}
CAPABILITIES = {"tools": {"listChanged": False}}


logger = logging.getLogger(__name__)


class McpError(Exception):
    """工具层的可预期错误（参数不合法 / 越权 / 作用域失效）。

    这类错误以 `isError: true` 的**正常结果**返回，而不是 JSON-RPC error：
    MCP 的约定是「工具执行失败」走 isError，「请求本身不合法」才走 error。
    对本项目更重要的一点是——isError 的文本会原样进模型上下文，
    模型能据此换策略（这正是 `run_tool` 一直坚持「异常转文本」的原因）。
    """


# handle -> {user_id, project_id, branch, commit, root, created_at}
_SCOPES: dict[str, dict] = {}
_SCOPES_LOCK = threading.Lock()


def _ttl() -> float:
    return float(settings.MCP_SCOPE_TTL_SECONDS or 1800)


# 过期作用域回收：顺手把 worktree 引用计数减回去。
# 不另起清理线程——open_scope 的调用频率足够低，顺带扫一遍即可，
# 少一个后台线程就少一处「进程被杀后状态不一致」的来源。
def purge_expired(db: Session) -> int:
    now = time.time()
    with _SCOPES_LOCK:
        dead = [h for h, s in _SCOPES.items() if now - s["created_at"] > _ttl()]
    for h in dead:
        _release(db, h)
    return len(dead)


def _release(db: Session, handle: str) -> bool:
    with _SCOPES_LOCK:
        scope = _SCOPES.pop(handle, None)
    if not scope:
        return False
    try:
        project = db.get(Project, scope["project_id"])
        if project is not None:
            git_service.cleanup_worktree(project, Path(scope["root"]))
    except Exception as e:  # noqa: BLE001
        # 回收失败不能影响调用方：worktree 残留下次 prune 还能收拾，
        # 但把异常抛给 open_scope 会让整次提问直接失败。
        logger.warning(f"[MCP] 释放作用域 {handle[:6]} 失败: {e}")
    return True


def open_scope(db: Session, user: User, project_id, commit: str = "",
               branch: str = "") -> dict:
    """校验授权 → 解析 commit → 备好只读工作副本 → 签发 handle。"""
    try:
        pid = int(project_id)
    except (TypeError, ValueError):
        raise McpError("project_id 不合法")
    purge_expired(db)
    project = db.get(Project, pid)
    if project is None:
        raise McpError("项目不存在")
    # 授权与 REST 接口同口径：管理员视为拥有全部产品；普通用户查 user_products。
    # 这一层绝不能省——MCP 一旦对外开放，它就是绕过产品授权读取任意仓库的后门。
    if project.product_id is not None and not user_has_product_access(
        db, user, project.product_id
    ):
        raise McpError("没有该项目的访问权限")

    br = (branch or project.default_branch or "main").strip()
    cm = (commit or "").strip()
    if cm:
        if not git_service.commit_exists(project, cm):
            raise McpError(f"commit {cm[:12]} 不在镜像仓库中，请先同步仓库")
    else:
        cm = git_service.branch_head_commit(project, br) or ""
        if not cm:
            raise McpError(f"分支 {br} 不存在或仓库尚未同步")

    root = git_service.prepare_worktree(project, cm)
    handle = secrets.token_urlsafe(18)
    with _SCOPES_LOCK:
        _SCOPES[handle] = {
            "user_id": user.id,
            "project_id": pid,
            "branch": br,
            "commit": cm,
            "root": str(root),
            "created_at": time.time(),
        }
    return {"handle": handle, "commit": cm, "branch": br,
            "ttl_seconds": int(_ttl())}


def close_scope(db: Session, user: User, handle: str) -> bool:
    with _SCOPES_LOCK:
        scope = _SCOPES.get(handle)
    if not scope:
        return False
    if scope["user_id"] != user.id:
        raise McpError("作用域不属于当前用户")
    return _release(db, handle)


def list_tools() -> list[dict]:
    """工具清单直接由 `TOOLS_SPEC` 派生，杜绝「两处描述漂移」。

    只做一件事：给每个工具的 parameters 注入 scope 必填项。
    description 原样复用——它是给模型的使用说明，MCP 与进程内两条路径
    必须看到完全一样的措辞，否则 A/B 对比就没有意义。
    """
    from .services.analyzer import TOOLS_SPEC

    tools: list[dict] = []
    for spec in TOOLS_SPEC:
        fn = spec.get("function") or {}
        params = dict(fn.get("parameters") or {})
        props = dict(params.get("properties") or {})
        props = {
            "scope": {
                "type": "string",
                "description": "open_scope 返回的作用域句柄（绑定项目 + commit）",
            },
            **props,
        }
        tools.append({
            "name": fn.get("name", ""),
            "description": fn.get("description", ""),
            "inputSchema": {
                **params,
                "type": "object",
                "properties": props,
                "required": ["scope", *(params.get("required") or [])],
            },
        })
    tools.append({
        "name": "open_scope",
        "description": "建立代码检索作用域：校验项目权限、准备该 commit 的只读工作副本，返回 handle。其余工具必须先拿到 handle 才能调用。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_id": {"type": "integer", "description": "项目 id"},
                "branch": {"type": "string", "description": "分支名，默认项目默认分支"},
                "commit": {"type": "string", "description": "可选，指定 commit；为空则取分支最新提交"},
            },
            "required": ["project_id"],
        },
    })
    tools.append({
        "name": "close_scope",
        "description": "释放作用域（回收工作副本）。一次任务结束时应主动调用。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "scope": {"type": "string", "description": "open_scope 返回的句柄"},
            },
            "required": ["scope"],
        },
    })
    return tools


def _get_scope(handle: str, user: User) -> dict:
    with _SCOPES_LOCK:
        scope = dict(_SCOPES.get(handle) or {})
    if not scope:
        raise McpError("作用域不存在或已过期，请重新调用 open_scope")
    if scope["user_id"] != user.id:
        # 不区分「不存在」与「不属于你」的措辞差异没有意义，
        # 但这里必须拒绝：handle 是随机串，泄露也不该变成越权通道。
        raise McpError("作用域不属于当前用户")
    return scope


def call_tool(db: Session, user: User, name: str, args: dict | None) -> dict:
    """执行一次工具调用，返回 {text, is_error, meta}。

    真正干活的是 `analyzer.run_tool_local`——不是复制一份实现。
    工具行为（截断、格式化、路径防护、语义检索降级）只有一处代码，
    MCP 只是换了「怎么把参数送进去」，不换「工具做什么」。
    """
    args = dict(args or {})
    if name == "open_scope":
        scope = open_scope(db, user, args.get("project_id"),
                           args.get("commit", ""), args.get("branch", ""))
        return {"text": json.dumps(scope, ensure_ascii=False),
                "is_error": False, "meta": {}}
    if name == "close_scope":
        ok = close_scope(db, user, str(args.get("scope") or ""))
        return {"text": "已释放作用域" if ok else "作用域不存在或已过期",
                "is_error": not ok, "meta": {}}

    from .services.analyzer import ToolContext, run_tool_local
    from .services.embedding_service import get_embedding_settings

    handle = str(args.pop("scope", "") or "")
    scope = _get_scope(handle, user)
    try:
        es = get_embedding_settings(db)
    except Exception:  # noqa: BLE001
        es = None  # 未配置语义检索：semantic_search 会自己降级为提示改用 search_code

    ctx = ToolContext(
        Path(scope["root"]), scope["project_id"], scope["commit"],
        branch=scope["branch"], es=es, live_head=scope["commit"],
        trigger_user_id=user.id,
    )
    text = run_tool_local(ctx, name, args)
    # 查询向量化的用量必须回传给 Agent 侧合并进台账——它是真实费用，
    # 走 MCP 后发生在服务端，不带回来就凭空少记一笔。
    meta = {
        "emb_tokens": ctx.emb_usage.embedding,
        "emb_calls": ctx.emb_usage.embedding_calls,
        "emb_model": ctx.emb_usage.embedding_model,
    }
    return {"text": text, "is_error": False, "meta": meta}


def scope_count() -> int:
    """当前存活的作用域数量（排障 / 测试用）。"""
    with _SCOPES_LOCK:
        return len(_SCOPES)
