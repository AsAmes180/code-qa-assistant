"""扫描仓库里残留的「迭代痕迹」：版本号、日期、历史叙述词。

用途：文档与注释重写后做最后一道检查，避免「某处还写着 v0.x」这种漏网。
功能性字符串走白名单（协议版本号、依赖版本约束、迁移 revision 等）。

运行：cd backend && python scripts/check_no_history_leak.py [-v]
退出码：0 = 无残留；1 = 有命中（逐条打印位置）
"""

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

EXTS = {".py", ".ts", ".tsx", ".md", ".yml", ".yaml", ".conf", ".example"}
SKIP_DIRS = {".git", "node_modules", ".venv", "dist", "__pycache__", "assets", ".workbuddy"}

PATTERNS = {
    "版本号": re.compile(r"\bv0\.\d"),
    "日期": re.compile(r"20\d\d-\d\d-\d\d"),
    "历史措辞": re.compile(r"当天|当晚|那晚|上一版|已废弃|初版|曾经|回退为|历史教训|重做后|最早给了|一期|二期"),
    # 里程碑编号（M1~M4）也是迭代痕迹；BGE-M3 是模型名，排除
    "里程碑": re.compile(r"(?<!BGE-)\bM[1-4]\+*\b"),
    # 部署环境不该绑定某个品牌；文档统一说 Docker Compose
    "品牌绑定": re.compile(r"群晖|DSM|Synology|Container Manager|/volume1"),
}

# 功能性字符串：改了会破坏运行或协议兼容，不算痕迹
WHITELIST = (
    "2026-07-28", "2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05",
    "Python 3", "Python3",
)
# 这些目录里出现版本号属正常（依赖声明、迁移 revision）
WHITELIST_FILES = ("requirements.txt", "package.json", "package-lock.json",
                   "alembic.ini", "check_no_history_leak.py")
WHITELIST_DIRS = ("backend/migrations/versions",)


def _skipped(path: Path) -> bool:
    if any(part in SKIP_DIRS for part in path.parts):
        return True
    if path.name in WHITELIST_FILES:
        return True
    rel = path.relative_to(ROOT).as_posix()
    return any(rel.startswith(d) for d in WHITELIST_DIRS)


def main() -> int:
    verbose = "-v" in sys.argv
    hits = 0
    for path in sorted(ROOT.rglob("*")):
        if not path.is_file() or path.suffix not in EXTS or _skipped(path):
            continue
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for no, line in enumerate(lines, 1):
            if any(w in line for w in WHITELIST):
                continue
            for label, rx in PATTERNS.items():
                m = rx.search(line)
                if not m:
                    continue
                hits += 1
                rel = path.relative_to(ROOT).as_posix()
                print(f"{rel}:{no}  [{label}] {m.group(0)}")
                if verbose:
                    print("    " + line.strip()[:160])
                break
    print(f"\n共 {hits} 处残留" if hits else "\n无残留")
    return 0 if hits == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
