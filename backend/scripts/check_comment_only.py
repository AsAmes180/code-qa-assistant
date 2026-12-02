"""注释改动校验：确认「只改了注释」。

用法（在 backend 目录）：
    python scripts/check_comment_only.py app/config.py app/database.py
    python scripts/check_comment_only.py --batch infra     # 见 BATCHES

原理：注释不进入 AST，所以把「当前文件」与「HEAD 里的同一文件」都解析成 AST，
先抹掉模块/函数/类开头的字符串常量（docstring 本来就允许改），再比较 dump。
两者完全一致 ⇒ 代码结构零变化，改的只可能是注释与文档字符串。
"""

import argparse
import ast
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
# git show 要的是「相对仓库根」的路径，而脚本通常从 backend/ 下运行
REPO = Path(subprocess.run(["git", "rev-parse", "--show-toplevel"],
                           cwd=ROOT, capture_output=True, text=True,
                           encoding="utf-8").stdout.strip() or ROOT)

BATCHES = {
    "infra": ["app/config.py", "app/database.py", "app/models.py",
              "app/security.py", "app/deps.py", "app/timeutil.py",
              "app/audit.py", "app/seed.py"],
}

DOC_NODES = (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)


def _normalized_dump(src: str) -> str:
    tree = ast.parse(src)
    for node in ast.walk(tree):
        if not isinstance(node, DOC_NODES):
            continue
        body = getattr(node, "body", None) or []
        if not body:
            continue
        first = body[0]
        if (
            isinstance(first, ast.Expr)
            and isinstance(first.value, ast.Constant)
            and isinstance(first.value.value, str)
        ):
            first.value.value = ""
    return ast.dump(tree)


def _head_source(rel: str) -> str | None:
    path = (ROOT / rel).resolve()
    try:
        rel_repo = path.relative_to(REPO).as_posix()
    except ValueError:
        rel_repo = rel
    try:
        return subprocess.run(
            ["git", "show", f"HEAD:{rel_repo}"],
            cwd=ROOT, capture_output=True, text=True, encoding="utf-8",
            check=True,
        ).stdout
    except subprocess.CalledProcessError:
        return None  # 新文件没有 HEAD 版本，跳过比较


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("files", nargs="*")
    ap.add_argument("--batch", choices=sorted(BATCHES))
    args = ap.parse_args()

    targets = list(args.files)
    if args.batch:
        targets += BATCHES[args.batch]
    if not targets:
        print("未指定文件")
        return 2

    bad = 0
    for rel in targets:
        path = ROOT / rel
        if not path.exists():
            print(f"  [MISS] {rel}")
            bad += 1
            continue
        head = _head_source(rel)
        if head is None:
            print(f"  [NEW ] {rel}（新增文件，跳过 AST 比对）")
            continue
        try:
            same = _normalized_dump(head) == _normalized_dump(
                path.read_text(encoding="utf-8"))
        except SyntaxError as e:
            print(f"  [SYNTAX] {rel}: {e}")
            bad += 1
            continue
        print(f"  [{'OK' if same else 'DIFF'}] {rel}")
        bad += 0 if same else 1
    print("\n结论：代码结构一致" if not bad else f"\n结论：{bad} 个文件结构有变，需人工确认")
    return 0 if not bad else 1


if __name__ == "__main__":
    sys.exit(main())
