"""MCP 通道离线验证（临时 SQLite + 临时 git 仓库，不联网）。

验证六件事：
1. 协议方法：initialize / server/discover / tools/list / 未认证与未知方法的错误码；
2. 工具清单与本地 TOOLS_SPEC 同源，且每个工具都被注入了 scope；
3. 作用域：open_scope 建 handle、越权被拒、别人的 handle 用不了、关闭后失效；
4. 工具真实可用：search_code 命中、read_file 路径穿越被拦；
5. 客户端：mcp_client 经 JSON-RPC 走完 open → call → close（不是进程内直调）；
6. 用量回传：语义检索未配置时降级提示，且 _meta 里的 embedding 用量能带回。

运行：cd backend && ./.venv/Scripts/python.exe scripts/test_mcp.py
"""
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

_DIR = Path(tempfile.mkdtemp(prefix="mcp_"))
os.environ["DATA_DIR"] = str(_DIR / "data")
os.environ["DATABASE_URL"] = f"sqlite:///{(str(_DIR / 'mcp.db')).replace(chr(92), '/')}"
os.environ["APP_ENV"] = "dev"
os.environ.setdefault("SECRET_KEY", "mcp-test-key-" + "x" * 40)
# 环境变量定为 mcp，用来验证「系统设置一旦写过就覆盖环境变量」
os.environ["TOOL_TRANSPORT"] = "mcp"
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.database import Base, SessionLocal, engine  # noqa: E402
from app.models import Product, Project, User, UserProduct  # noqa: E402
from app.routers import mcp as mcp_router  # noqa: E402
from app.security import create_internal_token  # noqa: E402
from app import mcp_server  # noqa: E402
from app.services import analyzer, git_service, mcp_client  # noqa: E402

PASS = FAIL = 0


def check(name: str, cond: bool) -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  [OK] {name}")
    else:
        FAIL += 1
        print(f"  [FAIL] {name}")


# ---------- 环境：临时仓库 + 临时库 ----------
src = _DIR / "src"
(src / "pkg").mkdir(parents=True)
(src / "pkg" / "auth.py").write_text(
    "def verify_token(token):\n"
    "    return token.upper()\n"
    "\n"
    "def check_role(role):\n"
    "    return role == 'admin'\n",
    encoding="utf-8",
)


def sh(cmd):
    r = subprocess.run(cmd, cwd=src, capture_output=True, text=True,
                       encoding="utf-8", errors="replace")
    if r.returncode:
        raise RuntimeError(r.stderr)


for c in (["git", "init", "-q", "-b", "main"],
          ["git", "config", "user.email", "t@t.com"],
          ["git", "config", "user.name", "t"],
          ["git", "add", "."],
          ["git", "commit", "-q", "-m", "init"]):
    sh(c)

Base.metadata.create_all(bind=engine)
db = SessionLocal()
prod = Product(name="P", description="")
db.add(prod)
db.commit()
prj = Project(product_id=prod.id, name="demo", git_url=str(src),
              default_branch="main", language_hint="")
db.add(prj)
db.commit()
ok, msg = git_service.sync_project(db, prj, auto_index=False)
check(f"镜像同步成功（{msg[:40]}）", ok)

admin = User(username="mcp_admin", role="admin", is_active=True)
other = User(username="mcp_other", role="user", is_active=True)
db.add_all([admin, other])
db.commit()
head = git_service.branch_head_commit(prj, "main") or ""
check("取到分支 head", len(head) >= 12)

app = FastAPI()
app.include_router(mcp_router.router)
tc = TestClient(app)


def rpc(method: str, params: dict | None = None, user: User | None = None,
        rid: str = "1"):
    headers = {}
    if user is not None:
        headers["Authorization"] = f"Bearer {create_internal_token(user.id)}"
    return tc.post("/mcp", json={"jsonrpc": "2.0", "id": rid,
                                 "method": method, "params": params or {}},
                   headers=headers)


def result_of(resp):
    return (resp.json() or {}).get("result") or {}


def error_of(resp):
    return (resp.json() or {}).get("error") or {}


def call(name: str, args: dict, user: User, rid: str = "1"):
    return rpc("tools/call", {"name": name, "arguments": args}, user, rid)


def text_of(resp) -> str:
    r = result_of(resp)
    return "".join(c.get("text", "") for c in r.get("content") or [])


print("== 1) 协议方法 ==")
r = rpc("initialize")
check("initialize 回协议版本", result_of(r).get("protocolVersion") == "2026-07-28")
check("initialize 回 tools 能力", "tools" in (result_of(r).get("capabilities") or {}))
r = rpc("server/discover")
check("server/discover 列出版本表", len(result_of(r).get("protocolVersions") or []) >= 2)
r = rpc("ping")
check("ping 返回空结果", r.status_code == 200 and result_of(r) == {})
r = tc.post("/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"})
check("通知回 202 无响应体", r.status_code == 202)
r = rpc("resources/list")
check("未实现方法回 -32601", error_of(r).get("code") == -32601)
r = tc.post("/mcp", content=b"{bad json", headers={"Content-Type": "application/json"})
check("非法 JSON 回 -32700", (r.json().get("error") or {}).get("code") == -32700)

print("== 2) tools/list 与 TOOLS_SPEC 同源 ==")
tools = result_of(rpc("tools/list")).get("tools") or []
names = [t["name"] for t in tools]
expect = [s["function"]["name"] for s in analyzer.TOOLS_SPEC]
check("五个工具齐全", all(n in names for n in expect))
check("额外提供 open/close_scope", "open_scope" in names and "close_scope" in names)
check("顺序确定（可缓存）", names[:len(expect)] == expect)
five = [t for t in tools if t["name"] in expect]
check("每个工具都要求 scope", all("scope" in t["inputSchema"]["required"] for t in five))
check("description 与本地一致",
      all(t["description"] == s["function"]["description"]
          for t in five for s in analyzer.TOOLS_SPEC
          if s["function"]["name"] == t["name"]))

print("== 3) 鉴权与作用域 ==")
r = rpc("tools/call", {"name": "search_code",
                       "arguments": {"pattern": "verify_token"}})
check("无令牌调用被拒（-32001）", error_of(r).get("code") == -32001)


def open_handle(user) -> tuple[str, dict]:
    r = call("open_scope", {"project_id": prj.id, "commit": head}, user)
    try:
        return json.loads(text_of(r)), (result_of(r) or {})
    except Exception:  # noqa: BLE001
        return {}, (result_of(r) or {})


scope, _ = open_handle(admin)
handle = scope.get("handle") or ""
check("open_scope 返回 handle", bool(handle))
check("handle 绑定到指定 commit", scope.get("commit") == head)
r = call("open_scope", {"project_id": prj.id}, other)
check("无产品授权的用户建作用域被拒",
      result_of(r).get("isError") is True and "权限" in text_of(r))
r = call("search_code", {"scope": handle, "pattern": "verify_token"}, other)
check("别人的 handle 不可用",
      result_of(r).get("isError") is True and "不属于当前用户" in text_of(r))
r = call("search_code", {"scope": "bogus-handle", "pattern": "x"}, admin)
check("伪造 handle 被拒", result_of(r).get("isError") is True)

print("== 4) 工具经 MCP 真实可用 ==")
r = call("search_code", {"scope": handle, "pattern": "verify_token"}, admin)
check("search_code 命中 pkg/auth.py", "pkg/auth.py" in text_of(r) and not result_of(r).get("isError"))
r = call("read_file", {"scope": handle, "path": "../../etc/passwd"}, admin)
check("路径穿越被拦（不泄露存在性）", "文件不存在" in text_of(r))
r = call("find_symbol", {"scope": handle, "name": "check_role"}, admin)
check("find_symbol 返回定义位置", "check_role" in text_of(r) and "pkg/auth.py" in text_of(r))
r = call("list_files", {"scope": handle, "dir": ""}, admin)
check("list_files 列出目录", "pkg" in text_of(r))
r = call("semantic_search", {"scope": handle, "query": "鉴权"}, admin)
check("未配置 embedding 时给出降级提示",
      "语义检索未启用" in text_of(r) or "索引" in text_of(r))
check("_meta 回传 embedding 用量", "_meta" in (result_of(r) or {}))

print("== 5) 客户端走 JSON-RPC（不是进程内直调）==")
db.add(UserProduct(user_id=admin.id, product_id=prod.id))
db.commit()


def fake_post(url, payload, headers, timeout):
    return tc.post("/mcp", json=payload, headers=headers)


mcp_client._post_json = fake_post
before = mcp_server.scope_count()
ctx = analyzer.ToolContext(Path("unused"), prj.id, head, branch="main",
                           trigger_user_id=admin.id)
mcp_client.open_scope(ctx)
client_handle = getattr(ctx, "mcp_handle", "")
check("客户端拿到 handle", bool(client_handle))
check("客户端作用域已注册", mcp_server.scope_count() == before + 1)
text = mcp_client.call_tool(ctx, "search_code", {"pattern": "verify_token"})
check("客户端调用命中同一份实现", "pkg/auth.py" in text)
mcp_client.close_scope(ctx)
check("关闭后 handle 清空", getattr(ctx, "mcp_handle", "") == "")
check("服务端作用域已回收", mcp_server.scope_count() == before)
r = call("search_code", {"scope": client_handle, "pattern": "verify_token"}, admin)
check("已释放的 handle 不可再用", result_of(r).get("isError") is True)

print("== 6) close_scope 幂等 ==")
r = call("close_scope", {"scope": handle}, admin)
check("重复关闭返回非错误文本", "已释放" in text_of(r) or "不存在" in text_of(r))

print("== 7) 系统设置开关（覆盖环境变量）==")
from app.routers import admin_settings as settings_router  # noqa: E402
from app.services import tool_transport  # noqa: E402

# 没写过设置时跟随环境变量（本测试环境是 mcp）
check("未设置时跟随环境变量", tool_transport.mcp_enabled(db) is True)
out = settings_router.update_settings(
    settings_router.SettingsIn(mcp_tool_enabled=False), db, admin)
check("界面关闭后回显为关", out.get("mcp_tool_enabled") is False)
check("界面值覆盖环境变量", tool_transport.mcp_enabled(db) is False)
check("落库为显式 local", tool_transport.current_value(db) == "local")
out = settings_router.update_settings(
    settings_router.SettingsIn(mcp_tool_enabled=True), db, admin)
check("界面开启后回显为开", out.get("mcp_tool_enabled") is True)
check("落库为显式 mcp", tool_transport.current_value(db) == "mcp")
check("分析入口读到的是开（自己开会话读设置）", analyzer._mcp_enabled() is True)
settings_router.update_settings(
    settings_router.SettingsIn(mcp_tool_enabled=False), db, admin)
check("关掉后分析入口读到关", analyzer._mcp_enabled() is False)

print(f"\n结果：{PASS} 通过 / {FAIL} 失败")
sys.exit(1 if FAIL else 0)
