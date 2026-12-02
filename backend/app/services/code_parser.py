"""代码解析与分块：

- tree-sitter（tree-sitter-language-pack）可用时按 AST 提取函数/类等符号，
  不可用或语言不支持时退回正则提取；
- 分块策略：叶子符号（不再包含其他符号的定义）为一块；超长符号体按行窗口
  细分；无符号的文件整体按行窗口切分。每块内容截断到 MAX_CHUNK_CHARS。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from .search_service import BINARY_EXT, MAX_FILE_SIZE, SKIP_DIRS, should_skip_file

try:  # 可选依赖：缺失时全部走正则兜底
    import tree_sitter

    _TS_OK = True
except Exception:  # noqa: BLE001
    _TS_OK = False

# 扩展名 → 语言名（语法包静态打包在 wheel 内，离线可用，无在线下载）
LANG_BY_EXT = {
    ".py": "python",
    ".java": "java",
    ".js": "javascript", ".mjs": "javascript", ".cjs": "javascript", ".jsx": "javascript",
    ".ts": "typescript", ".mts": "typescript", ".cts": "typescript",
    ".tsx": "tsx",
    ".go": "go",
    ".cs": "csharp",
    ".c": "c", ".h": "c",
    ".cpp": "cpp", ".cc": "cpp", ".cxx": "cpp", ".hpp": "cpp", ".hxx": "cpp",
    ".php": "php",
    ".rb": "ruby",
    ".kt": "kotlin", ".kts": "kotlin",
    ".rs": "rust",
}

# 语言 → {AST 节点类型: 符号种类}（符号名一律取 name 字段）
SYMBOL_NODES: dict[str, dict[str, str]] = {
    "python": {"function_definition": "function", "class_definition": "class"},
    "java": {
        "method_declaration": "method",
        "constructor_declaration": "constructor",
        "class_declaration": "class",
        "interface_declaration": "interface",
        "enum_declaration": "enum",
        "record_declaration": "record",
    },
    "javascript": {
        "function_declaration": "function",
        "class_declaration": "class",
        "method_definition": "method",
        "generator_function_declaration": "function",
    },
    "typescript": {
        "function_declaration": "function",
        "class_declaration": "class",
        "method_definition": "method",
        "interface_declaration": "interface",
        "abstract_class_declaration": "class",
    },
    # tsx 与 typescript 共用同一套节点类型（tree_sitter_typescript 的 tsx 语法）
    "tsx": {
        "function_declaration": "function",
        "class_declaration": "class",
        "method_definition": "method",
        "interface_declaration": "interface",
        "abstract_class_declaration": "class",
    },
    "go": {
        "function_declaration": "function",
        "method_declaration": "method",
        "type_declaration": "type",
    },
    "csharp": {
        "method_declaration": "method",
        "constructor_declaration": "constructor",
        "class_declaration": "class",
        "interface_declaration": "interface",
        "struct_declaration": "struct",
        "enum_declaration": "enum",
    },
    "c": {"function_definition": "function", "struct_specifier": "struct"},
    "cpp": {
        "function_definition": "function",
        "class_specifier": "class",
        "struct_specifier": "struct",
    },
    "php": {
        "method_declaration": "method",
        "class_declaration": "class",
        "interface_declaration": "interface",
        "function_definition": "function",
    },
    "ruby": {"method": "method", "singleton_method": "method", "class": "class", "module": "module"},
    "kotlin": {
        "function_declaration": "function",
        "class_declaration": "class",
        "object_declaration": "object",
    },
    "rust": {
        "function_item": "function",
        "struct_item": "struct",
        "enum_item": "enum",
        "impl_item": "impl",
        "trait_item": "trait",
    },
}

# 正则兜底（tree-sitter 不可用 / 语言不支持时）
FALLBACK_PATTERNS: dict[str, tuple[str, str]] = {
    # (带名字捕获组的正则, kind)
    "python": (r"^\s*(?:async\s+)?def\s+([A-Za-z_]\w*)", "function"),
    "java": (r"^\s*(?:public|private|protected|static|final|abstract|\s)*[\w<>\[\],\s]+\s+([A-Za-z_]\w*)\s*\(", "method"),
    "javascript": (r"^\s*(?:export\s+)?(?:async\s+)?function\s*\*?\s*([A-Za-z_$][\w$]*)", "function"),
    "typescript": (r"^\s*(?:export\s+)?(?:async\s+)?function\s*\*?\s*([A-Za-z_$][\w$]*)", "function"),
    "tsx": (r"^\s*(?:export\s+)?(?:async\s+)?function\s*\*?\s*([A-Za-z_$][\w$]*)", "function"),
    "go": (r"^func\s+(?:\([^)]*\)\s*)?([A-Za-z_]\w*)\s*\(", "function"),
    "csharp": (r"^\s*(?:public|private|protected|internal|static|\s)*[\w<>\[\],\s]+\s+([A-Za-z_]\w*)\s*\(", "method"),
}

MAX_CHUNK_LINES = 60
MAX_CHUNK_CHARS = 1500
MAX_TOTAL_CHUNKS = 20000  # 单项目上限，防止超大仓库失控

# 结构元信息头：只喂给词法通道（BM25），不进 content，也不进 dense。
# 动机：把「文件路径 + 类名 + 符号名」做成 token 让 BM25 精确匹配，同名函数
# （多个文件里的 getConfig）靠路径区分，中文提问也能对上 auth.py 这类英文名。
# 不喂 dense 的原因：结构头与纯中文提问的文体不一致，会稀释语义相似度，且挤占
# 正文预算——语义通道只做语义相似，标识符的精确匹配交给词法通道更合适。
# 注意：content 保持纯正文——它是给 Agent 看的代码原文，掺元信息会误导引用。
EMBED_HEADER_MAX_CHARS = 160


def _embedding_text(rel: str, kind: str, symbol: str, body: str,
                    class_name: str = "") -> str:
    """拼出喂给【词法通道】的文本：结构头 + 代码正文。

    结构头 = 文件路径 + 类名 + 符号名/种类；符号签名不另拼——它就是正文的
    第一行（def/function 声明），重复一遍只会挤掉有效代码。
    正文预算扣掉头部长度，保证总长不超过 MAX_CHUNK_CHARS。
    """
    head = f"file: {rel}"
    if class_name:
        head += f" | class: {class_name}"
    if symbol:
        head += f" | {kind}: {symbol}"
    head = "# " + head[:EMBED_HEADER_MAX_CHARS] + "\n"
    budget = max(200, MAX_CHUNK_CHARS - len(head))
    return head + body[:budget]


def _enclosing_class(s: Symbol, symbols: list[Symbol]) -> str:
    """找严格包含 s 的最近类定义（同名方法靠它区分）。

    只认 class/struct/interface/object/impl 等「类型」符号；函数套函数不算。
    """
    TYPE_KINDS = {"class", "struct", "interface", "object", "impl", "trait",
                  "record", "enum"}
    candidates = [
        o for o in symbols
        if o.kind in TYPE_KINDS and o is not s
        and o.line_start <= s.line_start and o.line_end >= s.line_end
    ]
    if not candidates:
        return ""
    # 范围最小的那个就是最近的类
    nearest = min(candidates, key=lambda o: o.line_end - o.line_start)
    return nearest.name

# 语言名 → (模块名, language 函数名)。各语法包把语言指针静态编译进 wheel，
# 全部本地加载，无任何在线下载，满足内网私有化部署要求。
_TS_LANGUAGE_LOADER = {
    "python": ("tree_sitter_python", "language"),
    "javascript": ("tree_sitter_javascript", "language"),
    "typescript": ("tree_sitter_typescript", "language_typescript"),
    "tsx": ("tree_sitter_typescript", "language_tsx"),
    "go": ("tree_sitter_go", "language"),
    "java": ("tree_sitter_java", "language"),
    "csharp": ("tree_sitter_c_sharp", "language"),
    "c": ("tree_sitter_c", "language"),
    "cpp": ("tree_sitter_cpp", "language"),
    "php": ("tree_sitter_php", "language_php"),
    "ruby": ("tree_sitter_ruby", "language"),
    "kotlin": ("tree_sitter_kotlin", "language"),
    "rust": ("tree_sitter_rust", "language"),
}

_parser_cache: dict[str, object] = {}


# 解析器按语言缓存：Parser 对象可复用，反复构造既慢又容易泄漏原生内存。
# 构造失败（语法包缺失）也会缓存 None，避免每个文件都重试一次导入。
def _get_parser(lang: str):
    if not _TS_OK or lang not in _TS_LANGUAGE_LOADER:
        return None
    if lang not in _parser_cache:
        parser = None
        try:
            import importlib

            mod_name, fn_name = _TS_LANGUAGE_LOADER[lang]
            ptr = getattr(importlib.import_module(mod_name), fn_name)()
            parser = tree_sitter.Parser(tree_sitter.Language(ptr))
        except Exception:  # noqa: BLE001
            parser = None
        _parser_cache[lang] = parser
    return _parser_cache[lang]


@dataclass
class Symbol:
    file: str
    name: str
    kind: str
    line_start: int  # 1 起，含端点
    line_end: int


def iter_code_files(root: Path):
    """遍历仓库内可分析的文本文件，yield (绝对路径, 相对路径)。"""
    for dirpath, dirnames, filenames in Path(root).walk():
        dirnames[:] = [
            d for d in dirnames if d not in SKIP_DIRS and not d.startswith(".")
        ]
        for fn in filenames:
            if should_skip_file(fn):
                continue
            ext = Path(fn).suffix.lower()
            if ext in BINARY_EXT:
                continue
            fp = dirpath / fn
            try:
                if fp.stat().st_size > MAX_FILE_SIZE or fp.stat().st_size == 0:
                    continue
            except OSError:
                continue
            yield fp, fp.relative_to(root).as_posix()


# JS/TS/TSX：赋值形式的可命名函数值（const foo = () => {} / = function(){}）
# 与类字段箭头方法（foo = () => {}），值节点必须是函数本身才计为符号，
# 排除 const x = 1、const x = getData() 这类普通赋值/调用
FUNCTION_VALUE_NODES = {
    "arrow_function", "function", "function_expression", "generator_function",
}
ASSIGN_SYMBOL_LANGS = {"javascript", "typescript", "tsx"}


def _walk_symbols(node, lang: str, rel: str, out: list[Symbol], inside: bool) -> None:
    """递归收集符号节点。inside=True 表示已在某个符号子树内（仍继续找嵌套符号）。"""
    conf = SYMBOL_NODES.get(lang) or {}
    kind = conf.get(node.type)
    if kind:
        name_node = node.child_by_field_name("name")
        if name_node is not None:
            name = (name_node.text or b"").decode("utf-8", "replace").strip()
            if name:
                out.append(Symbol(
                    file=rel, name=name, kind=kind,
                    line_start=node.start_point[0] + 1,
                    line_end=node.end_point[0] + 1,
                ))
    elif (
        lang in ASSIGN_SYMBOL_LANGS
        and node.type in (
            "variable_declarator",        # const/let foo = 函数值
            "field_definition",           # JS 类字段
            "public_field_definition",    # TS/TSX 类字段
        )
    ):
        # const/let foo = 箭头函数或函数表达式；类字段 foo = () => {} 记为 method
        value = node.child_by_field_name("value")
        if value is not None and value.type in FUNCTION_VALUE_NODES:
            name_node = node.child_by_field_name("name")
            if name_node is not None:
                name = (name_node.text or b"").decode("utf-8", "replace").strip()
                if name:
                    out.append(Symbol(
                        file=rel, name=name,
                        kind="method" if node.type != "variable_declarator" else "function",
                        line_start=node.start_point[0] + 1,
                        line_end=node.end_point[0] + 1,
                    ))
    here = inside or kind is not None or (
        lang in ASSIGN_SYMBOL_LANGS
        and node.type in ("variable_declarator", "field_definition", "public_field_definition")
    )
    for child in node.children:
        _walk_symbols(child, lang, rel, out, here)


def parse_file_symbols(path: Path, rel: str) -> tuple[list[Symbol], str]:
    """返回 (符号列表, 语言名)；语言不支持/解析失败时符号为空。"""
    ext = path.suffix.lower()
    lang = LANG_BY_EXT.get(ext, "")
    if not lang:
        return [], ""
    parser = _get_parser(lang)
    if parser is None:
        return _fallback_symbols(path, rel, lang), lang
    try:
        tree = parser.parse(path.read_bytes())
    except Exception:  # noqa: BLE001
        return _fallback_symbols(path, rel, lang), lang
    out: list[Symbol] = []
    try:
        _walk_symbols(tree.root_node, lang, rel, out, False)
    except Exception:  # noqa: BLE001
        return _fallback_symbols(path, rel, lang), lang
    return out, lang


# 正则兜底：只在 tree-sitter 不可用时使用，精度明显更低（只认行首声明、行号只到单行），
# 因此分块时会退化为「每个符号一块」，但不影响语义检索可用性。
def _fallback_symbols(path: Path, rel: str, lang: str) -> list[Symbol]:
    pat = FALLBACK_PATTERNS.get(lang)
    if not pat:
        return []
    rx, kind = pat
    out: list[Symbol] = []
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    for i, line in enumerate(text.splitlines(), 1):
        m = re.match(rx, line)
        if m:
            out.append(Symbol(file=rel, name=m.group(1), kind=kind,
                              line_start=i, line_end=i))
    return out


def _windows(text: str, rel: str, start_line: int, kind: str, symbol: str,
             class_name: str = "") -> list[dict]:
    """把一段文本按 MAX_CHUNK_LINES 切成窗口块（5 行重叠）。"""
    lines = text.splitlines()
    chunks = []
    step = MAX_CHUNK_LINES
    i = 0
    while i < len(lines):
        seg = lines[i:i + step]
        if not seg:
            break
        body = "\n".join(seg)[:MAX_CHUNK_CHARS]
        chunks.append({
            "file": rel,
            "line_start": start_line + i,
            "line_end": start_line + i + len(seg) - 1,
            "symbol": symbol,
            "kind": kind,
            "content": body,
            "embed_text": _embedding_text(rel, kind, symbol, body, class_name),
        })
        if i + step >= len(lines):
            break
        i += step - 5  # 重叠 5 行，避免切断跨窗口的关联逻辑
    return chunks


def extract_file_chunks(root: Path, fp: Path, rel: str,
                        symbols: list[Symbol]) -> list[dict]:
    """单文件分块：叶子符号块 + 无符号文件的行窗口。"""
    try:
        text = fp.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    # Postgres 的 text 字段不允许 \x00（NUL）字节，INSERT 会直接报
    # "SQL fields cannot contain NUL (0x00) bytes"；SQLite（开发环境）无此限制，
    # 个别源码文件（历史编码 / 二进制混入）会带 NUL，读取时统一剥掉。
    text = text.replace("\x00", "")
    lines = text.splitlines()
    if not lines:
        return []

    if not symbols:
        return _windows(text, rel, 1, "window", "")

    # 叶子符号：不包含任何其他符号（类与其中方法的场景用方法块，类本身不重复成块）
    leaf = [
        s for s in symbols
        if not any(o is not s and o.line_start >= s.line_start
                   and o.line_end <= s.line_end for o in symbols)
    ]
    if not leaf:
        return _windows(text, rel, 1, "window", "")

    chunks: list[dict] = []
    for s in sorted(leaf, key=lambda x: x.line_start):
        lo = max(0, s.line_start - 1)
        hi = min(len(lines), s.line_end)
        body = "\n".join(lines[lo:hi])
        cls = _enclosing_class(s, symbols)
        if hi - lo <= MAX_CHUNK_LINES:
            chunks.append({
                "file": rel, "line_start": s.line_start, "line_end": s.line_end,
                "symbol": s.name, "kind": "symbol",
                "content": body[:MAX_CHUNK_CHARS],
                "embed_text": _embedding_text(rel, "symbol", s.name, body, cls),
            })
        else:
            # 超长符号体切窗口时把类名带下去，否则拆出来的窗口丢上下文
            chunks.extend(_windows(body, rel, s.line_start, "symbol", s.name, cls))
    return chunks


# 全量提取入口。两处截断检查都在「追加前后」各做一次，
# 是为了防止单个超大文件一次把块数顶爆 MAX_TOTAL_CHUNKS。
def extract_all(root: Path) -> tuple[list[Symbol], list[dict]]:
    """全仓库提取。返回 (符号列表, 块列表)；块数超上限时截断。"""
    all_symbols: list[Symbol] = []
    all_chunks: list[dict] = []
    for fp, rel in iter_code_files(root):
        symbols, lang = parse_file_symbols(fp, rel)
        all_symbols.extend(symbols)
        if len(all_chunks) >= MAX_TOTAL_CHUNKS:
            all_chunks = all_chunks[:MAX_TOTAL_CHUNKS]
            break
        all_chunks.extend(extract_file_chunks(root, fp, rel, symbols))
        if len(all_chunks) >= MAX_TOTAL_CHUNKS:
            all_chunks = all_chunks[:MAX_TOTAL_CHUNKS]
            break
    return all_symbols, all_chunks


def find_symbol(root: Path, name: str, glob: str | None = None,
                limit: int = 20) -> list[dict]:
    """在冻结工作副本中按名称查符号定义：先用 rg 圈定候选文件，再按 AST 取定义范围。"""
    from .search_service import search_code

    target = name.strip()
    if not target:
        return []
    # 圈定包含该名字的文件（词边界精确匹配），最多扫 30 个文件
    hits = search_code(root, rf"\b{re.escape(target)}\b", glob,
                       max_results=300, timeout=20)
    files: list[str] = []
    for h in hits:
        if h["file"] not in files:
            files.append(h["file"])
        if len(files) >= 30:
            break
    exact: list[dict] = []
    loose: list[dict] = []
    for rel in files:
        fp = (Path(root) / rel).resolve()
        if not fp.is_relative_to(Path(root).resolve()) or not fp.is_file():
            continue
        symbols, _lang = parse_file_symbols(fp, rel)
        for s in symbols:
            item = {
                "file": rel, "name": s.name, "kind": s.kind,
                "line_start": s.line_start, "line_end": s.line_end,
            }
            if s.name == target:
                exact.append(item)
            elif target.lower() in s.name.lower():
                loose.append(item)
    out = exact + loose
    return out[:limit]
