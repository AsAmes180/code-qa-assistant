"""一键回归：串起所有自包含测试脚本，发版前一条命令跑完全量。

覆盖的脚本各自自带临时库/临时仓库/假向量，互不干扰、可重复执行，
不碰真实数据库，不打真实 embedding API：

    test_dense_schema.py    dense 口径标记保护（换口径必须全量重算）
    test_embed_batching.py  embedding 批量/并发/服务商上限识别
    test_folding.py         上下文折叠离线验证
    test_hybrid_search.py   混合检索离线验证（词法 + RRF 融合）
    test_mcp.py             MCP 通道（临时 SQLite）
    test_index_resume.py    断点续建 / 分批落库 / force 全复用

用法（backend 目录）：
    python scripts/run_all_tests.py            # 跑全部
    python scripts/run_all_tests.py test_mcp.py test_folding.py   # 指定脚本

退出码：全部通过 0，任一失败 1（CI 直接可用）。
注：test_hybrid_db.py 依赖预置数据库数据，未纳入一键回归。
"""
import subprocess
import sys
import time
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
SCRIPTS = BACKEND / "scripts"

SELF_CONTAINED = [
    "test_dense_schema.py",
    "test_embed_batching.py",
    "test_folding.py",
    "test_hybrid_search.py",
    "test_mcp.py",
    "test_index_resume.py",
]


def main(argv: list[str]) -> int:
    names = argv or SELF_CONTAINED
    unknown = [n for n in names if not (SCRIPTS / n).exists()]
    if unknown:
        print(f"找不到测试脚本：{unknown}（可用：{SELF_CONTAINED}）")
        return 2

    print(f"一键回归：{len(names)} 个脚本\n" + "=" * 60)
    results: list[tuple[str, int, float]] = []
    for name in names:
        print(f"\n▶▶ {name}\n" + "-" * 60)
        t0 = time.monotonic()
        r = subprocess.run([sys.executable, str(SCRIPTS / name)],
                           cwd=str(BACKEND))
        results.append((name, r.returncode, time.monotonic() - t0))

    print("\n" + "=" * 60 + "\n汇总：")
    failed = 0
    for name, code, dur in results:
        mark = "PASS" if code == 0 else f"FAIL(exit={code})"
        failed += code != 0
        print(f"  [{mark:>13}] {name}  ({dur:.1f}s)")
    print("=" * 60)
    if failed:
        print(f"结果：{failed} 个脚本失败")
        return 1
    print(f"结果：{len(results)} 个脚本全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
