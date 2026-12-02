"""混合检索离线验证：分块元信息 + 词法召回 + RRF 融合。

不联网、不调模型、不碰生产库。运行：
    cd backend && ./.venv/Scripts/python.exe scripts/test_hybrid_search.py
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.services import code_parser as cp  # noqa: E402
from app.services import lexical_service as lx  # noqa: E402

PASS = 0
FAIL = 0


def check(name: str, cond: bool) -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  [OK] {name}")
    else:
        FAIL += 1
        print(f"  [FAIL] {name}")


print("== 1) 分块元信息：embed_text 带结构、content 保持纯正文 ==")
sample = Path("app/services/analyzer.py")
syms, _ = cp.parse_file_symbols(sample, "app/services/analyzer.py")
chunks = cp.extract_file_chunks(sample.parent.parent, sample,
                                "app/services/analyzer.py", syms)
check("extract_file_chunks 产出块", len(chunks) > 0)
sym_chunk = next((c for c in chunks if c["symbol"]), None)
check("存在符号块", sym_chunk is not None)
if sym_chunk:
    check("embed_text 以 # file: 头开头",
          sym_chunk["embed_text"].startswith("# file: app/services/analyzer.py"))
    check("embed_text 含 symbol 名",
          f"symbol: {sym_chunk['symbol']}" in sym_chunk["embed_text"])
    check("content 不含结构头（给 Agent 看的纯正文）",
          not sym_chunk["content"].startswith("# file:"))
    check("embed_text 长度受 MAX_CHUNK_CHARS 约束",
          len(sym_chunk["embed_text"]) <= cp.MAX_CHUNK_CHARS)
# 无符号文件走 _windows 路径，验证窗口块也带元信息
plain = Path("scripts/_tmp_window_demo.txt")
plain.write_text("\n".join(f"line {i}" for i in range(80)), encoding="utf-8")
wins = cp._windows(plain.read_text(encoding="utf-8"), "scripts/_tmp_window_demo.txt",
                   1, "window", "")
check("窗口块也有 embed_text", wins and "# file:" in wins[0]["embed_text"])
check("窗口块带重叠（块数 > 1）", len(wins) > 1)
plain.unlink(missing_ok=True)

print("== 2) _enclosing_class：同名方法靠类名区分 ==")
py = Path("scripts/_tmp_cls_demo.py")
py.write_text(
    "class Alpha:\n    def getConfig(self):\n        return 1\n\n"
    "class Beta:\n    def getConfig(self):\n        return 2\n",
    encoding="utf-8",
)
cs, _ = cp.parse_file_symbols(py, "scripts/_tmp_cls_demo.py")
methods = [s for s in cs if s.name == "getConfig"]
check("解析出两个同名方法", len(methods) == 2)
cls_names = [cp._enclosing_class(s, cs) for s in methods]
check("两个 getConfig 的类名分别是 Alpha/Beta",
      sorted(cls_names) == ["Alpha", "Beta"])
ch = cp.extract_file_chunks(py.parent, py, "scripts/_tmp_cls_demo.py", cs)
check("符号块 embed_text 带 class 头",
      any("class: Alpha" in c["embed_text"] for c in ch)
      and any("class: Beta" in c["embed_text"] for c in ch))
py.unlink(missing_ok=True)

print("== 3) 分词与词法向量 ==")
toks = lx.tokenize_code("verifyToken 和 login_user 的鉴权逻辑")
check("camelCase 拆成 verify/token", "verify" in toks and "token" in toks)
check("snake_case 拆成 login/user", "login" in toks and "user" in toks)
check("中文 2-gram 切分", "鉴权" in toks)
vec = lx.build_lexical_vector("def verifyToken(): pass\nverifyToken()")
check("词频统计正确", vec.get("verifytoken") == 2)
check("单块 token 数有上限", len(vec) <= lx.MAX_TOKENS_PER_DOC)
check("parse_lexical 兼容空/坏数据",
      lx.parse_lexical("") == {} and lx.parse_lexical("{bad") == {})

print("== 4) BM25 召回：精确标识符块应压过纯语义块 ==")
docs = [
    (1, {"verifytoken": 3, "user": 2}),
    (2, {"login": 2, "auth": 1}),
    (3, {"logout": 1, "session": 1}),
]
rank = lx.bm25_rank("verifyToken", docs, 2)
check("含 verifyToken 的块排第一", rank and rank[0][0] == 1)
check("无关块不返回", all(cid != 3 for cid, _ in rank))
check("空 query 不报错", lx.bm25_rank("", docs, 2) == [])

print("== 5) RRF 融合：两路都命中的块排最前 ==")
dense = [(1, 0.91), (2, 0.85), (3, 0.70)]
sparse = [(3, 8.2), (1, 6.5), (4, 5.0)]
fused = lx.rrf_fuse([dense, sparse], top_k=4)
check("块1（两路都命中）排第一", fused[0][0] == 1)
check("仅在 sparse 命中的块4 进入结果", any(cid == 4 for cid, _ in fused))
check("RRF 分数递减", all(fused[i][1] >= fused[i + 1][1]
                          for i in range(len(fused) - 1)))
check("top_k 截断生效", len(lx.rrf_fuse([dense, sparse], top_k=2)) == 2)

print("== 6) 服务端 sparse 兼容（Ollama 无该字段时返回空） ==")

class FakeItem:
    sparse_embedding = {"verify": 0.8, "token": 0.5}

class FakeBare:
    pass

check("有 sparse_embedding 时解析为 dict",
      lx.server_sparse_to_dict(FakeItem()) == {"verify": 0.8, "token": 0.5})
check("无 sparse 字段返回空（走本地 BM25 兜底）",
      lx.server_sparse_to_dict(FakeBare()) == {})
check("sparse 点积正确", abs(lx.sparse_dot(
    {"verify": 0.5, "token": 0.2}, {"verify": 0.8}) - 0.4) < 1e-9)

print(f"\n结果：{PASS} 通过 / {FAIL} 失败")
sys.exit(0 if FAIL == 0 else 1)
