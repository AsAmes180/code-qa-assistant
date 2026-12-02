"""代码检索工具：给 Agent 用的三个只读能力。

    search_code  正则全文检索（有 ripgrep 用 rg，没有则纯 Python 遍历兜底）
    read_file    按行范围读文件，带行号前缀，返回内容截断 3 万字符
    list_files   列目录（帮助模型先了解项目结构）

共同的防护（都在这里实现，工具层不必重复）：
- 路径穿越：所有相对路径 resolve 后必须仍在仓库根内，否则直接报错；
- 目录/文件过滤：node_modules、.git、dist、target 等一律跳过（否则检索噪音淹没结果）；
- 体积防护：二进制扩展名跳过、单文件上限 2MB、结果条数上限（默认 60）。
"""


import os
import re
import shutil
import subprocess
from pathlib import Path

SKIP_DIRS = {
    ".git", "node_modules", "dist", "build", "target", "vendor",
    "__pycache__", ".idea", ".vscode", "coverage", ".next", ".nuxt",
}
BINARY_EXT = {
    ".png", ".jpg", ".jpeg", ".gif", ".ico", ".webp", ".woff", ".woff2",
    ".ttf", ".eot", ".otf", ".mp4", ".mp3", ".zip", ".gz", ".tar", ".jar",
    ".class", ".exe", ".dll", ".so", ".dylib", ".pdf", ".svgz", ".map",
}
MAX_FILE_SIZE = 2 * 1024 * 1024  # 2MB

# read_file 不指定 end 时的默认行数。见 read_file 注释：这是「每轮都会被重发」的成本单元，
# 调大会线性抬高整条链路开销，调小会增加模型二次读取的次数，80 是两者的平衡点。
DEFAULT_READ_LINES = 80

# 依赖锁文件：几千到几万行机器生成的哈希/版本表，对「理解代码逻辑」零价值，
# 却能吃掉大量索引块并稀释语义检索 top-k（一个 package-lock.json 就能独占数万块）。
# 按文件名匹配（跨目录出现都排除），与 SKIP_DIRS 一样对分块、检索、列目录三方生效。
SKIP_FILENAMES = {
    "package-lock.json", "pnpm-lock.yaml", "yarn.lock", "bun.lockb", "bun.lock",
    "deno.lock", "poetry.lock", "pipfile.lock", "uv.lock", "pdm.lock",
    "composer.lock", "gemfile.lock", "cargo.lock", "go.sum",
}
# 压缩产物：按「名字后缀」匹配（.min.js/.min.css），也是纯噪声。
_MIN_SUFFIXES = (".min.js", ".min.mjs", ".min.cjs", ".min.css")


def should_skip_file(filename: str) -> bool:
    """True = 该文件是机器生成噪声，分块与检索都不再处理。"""
    fn = filename.lower()
    return fn in SKIP_FILENAMES or fn.endswith(_MIN_SUFFIXES)

# rg 单行输出：<文件路径>:<行号>:<内容>。非贪婪匹配到「:数字:」为止，
# 这样 Windows 盘符（D:）与路径里偶尔出现的冒号都不会被误切。
_RG_LINE_RE = re.compile(r"^(.*?):(\d+):(.*)$")


def search_code(root: Path, pattern: str, glob: str | None = None,
                max_results: int = 60, timeout: int = 30) -> list[dict]:
    """返回 [{file, line, text}]。pattern 为正则。"""
    try:
        re.compile(pattern)
    except re.error:
        pattern = re.escape(pattern)

    # 优先 rg：大仓库上快一个数量级；内网镜像不一定装了 rg，所以必须保留纯 Python 兜底。
    # 正则非法时按字面量转义，而不是报错——模型经常把用户原话直接当正则传进来。
    if shutil.which("rg"):
        return _search_rg(root, pattern, glob, max_results, timeout)
    return _search_py(root, pattern, glob, max_results, timeout)


def _search_rg(root: Path, pattern: str, glob: str | None,
               max_results: int, timeout: int) -> list[dict]:
    cmd = [
        "rg", "-n", "--no-heading", "--max-columns", "300",
        "-S", "-e", pattern, "-m", "20",
        "--glob", "!node_modules/**", "--glob", "!.git/**",
    ]
    # 与纯 Python 兜底（should_skip_file）保持同一套噪声过滤：
    # rg 大小写敏感，统一用 --iglob，lock 文件名大小写差异也能排除。
    for g in _MIN_SUFFIXES:
        cmd += ["--iglob", f"!**/*{g}"]
    for name in sorted(SKIP_FILENAMES):
        cmd += ["--iglob", f"!**/{name}"]
    if glob:
        cmd += ["--glob", glob]
    cmd.append(str(root))
    try:
        # rg 输出恒为 UTF-8；不显式指定 encoding 时中文 Windows 会按 GBK 解码，
        # 中文文件名/代码内容变成乱码喂给模型（errors="replace" 只防崩、不防乱码）。
        proc = subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout,
            encoding="utf-8", errors="replace",
        )
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return _search_py(root, pattern, glob, max_results, timeout)
    results = []
    for line in (proc.stdout or "").splitlines():
        # 不能直接按 ":" 切两刀：Windows 下传给 rg 的是绝对路径，输出形如
        # "D:/work/a.py:12:code"，第一刀会切在盘符上（line 变 0、text 带行号）。
        # rg 的输出格式固定是 <file>:<line>:<text>，用行号锚定切分即可跨平台。
        m = _RG_LINE_RE.match(line)
        if not m:
            continue
        fpath, lno, text = m.group(1), m.group(2), m.group(3)
        results.append({
            "file": os.path.relpath(fpath, root).replace("\\", "/"),
            "line": int(lno),
            "text": text.strip(),
        })
        if len(results) >= max_results:
            break
    return results


def _search_py(root: Path, pattern: str, glob: str | None,
               max_results: int, timeout: int) -> list[dict]:
    import time

    start = time.time()
    rx = re.compile(pattern, re.IGNORECASE)
    glob_rx = None
    if glob:
        g = glob.replace(".", r"\.").replace("**/", "(?:.*/)?").replace("*", "[^/]*")
        glob_rx = re.compile(g + "$")
    results: list[dict] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS and not d.startswith(".")]
        if time.time() - start > timeout:
            break
        for fn in filenames:
            if should_skip_file(fn):
                continue
            ext = os.path.splitext(fn)[1].lower()
            if ext in BINARY_EXT:
                continue
            fp = Path(dirpath) / fn
            if fp.stat().st_size > MAX_FILE_SIZE:
                continue
            rel = fp.relative_to(root).as_posix()
            if glob_rx and not glob_rx.match(rel) and not fnmatch_simple(glob, fn):
                continue
            try:
                with open(fp, "r", encoding="utf-8", errors="replace") as f:
                    for i, line in enumerate(f, 1):
                        if rx.search(line):
                            results.append({
                                "file": rel, "line": i, "text": line.strip()[:300],
                            })
                            if len(results) >= max_results:
                                return results
            except OSError:
                continue
    return results


def fnmatch_simple(glob: str, filename: str) -> bool:
    # "*.vue" / "*.ts" 这类简单模式按后缀匹配兜底
    if glob.startswith("*."):
        return filename.endswith(glob[1:])
    return False


# 列目录：目录名后加 "/" 便于模型区分；超过 max_items 追加「...(截断)」提示，
# 避免模型误以为目录就这么多内容。
def list_files(root: Path, subdir: str = "", max_items: int = 300) -> list[str]:
    base = (root / subdir).resolve()
    # 用 is_relative_to 做路径归属判断：startswith 会把 /repo_evil 误判为在 /repo 内
    if not base.is_relative_to(root.resolve()) or not base.exists():
        return []
    items: list[str] = []
    try:
        for entry in sorted(base.iterdir(), key=lambda e: (e.is_file(), e.name)):
            if len(items) >= max_items:
                items.append("...(截断)")
                break
            name = entry.name
            if name.startswith(".") or name in SKIP_DIRS:
                continue
            rel = str(Path(subdir) / name).replace("\\", "/") if subdir else name
            items.append(rel + ("/" if entry.is_dir() else ""))
    except OSError:
        pass
    return items


# 读文件片段。end=0 表示「自动」——默认读 start 起 80 行。
# 为什么默认是 80 行：工具结果会在后续每一轮被重发，读 200 行 × 两三个并发
# 就是上万 token；模型真正需要的通常是命中行附近几屏，范围不够它会自己指定
# start/end 再读一次（按需付费，比每轮无条件重发便宜得多）。
# 返回内容带 5 位宽行号前缀（"  123| code"），模型引用行号时不易错位。
def read_file(root: Path, rel_path: str, start: int = 1, end: int = 0) -> dict:
    fp = (root / rel_path).resolve()
    # 同 list_files：按路径段归属判断，避免兄弟目录前缀绕过
    if not fp.is_relative_to(root.resolve()) or not fp.is_file():
        return {"error": f"文件不存在: {rel_path}"}
    if fp.suffix.lower() in BINARY_EXT or fp.stat().st_size > MAX_FILE_SIZE:
        return {"error": "二进制或超大文件，无法读取"}
    try:
        lines = fp.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError as e:
        return {"error": f"读取失败: {e}"}
    # Postgres 的 text 不允许 \x00（NUL）字节；这些片段会随分析结果落库，
    # 读出时先剥掉（SQLite 无此限制，只在 Postgres 上爆，见 code_parser 同款处理）。
    lines = [ln.replace("\x00", "") for ln in lines]
    start = max(1, start)
    end = end if end and end >= start else min(len(lines), start + DEFAULT_READ_LINES - 1)
    end = min(end, len(lines))
    content = "\n".join(f"{i:5d}| {lines[i-1]}" for i in range(start, end + 1))
    return {
        "file": rel_path,
        "total_lines": len(lines),
        "line_start": start,
        "line_end": end,
        "content": content[:30000],
    }
