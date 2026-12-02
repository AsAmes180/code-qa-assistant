"""小规模真实 embedding 并发对比（用当前系统设置里的真实配置）。

用途：给「单批条数 / 并发请求」调参提供依据，样本很小（默认 40 条），
成本可忽略。

    python scripts/bench_embed_concurrency.py [样本数]
"""
from __future__ import annotations

import os
import sys
import time
from pathlib import Path

os.environ.setdefault("NO_PROXY", "127.0.0.1,localhost")
os.environ.setdefault("no_proxy", "127.0.0.1,localhost")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from app.database import SessionLocal  # noqa: E402
from app.services import code_parser, embedding_service  # noqa: E402

N = int(sys.argv[1]) if len(sys.argv) > 1 else 40


def real_texts(n: int) -> list[str]:
    wt = Path(ROOT) / "data" / "worktrees"
    root = next((p for p in sorted(wt.glob("*")) if p.is_dir()), None)
    if root is None:
        raise SystemExit("没有可用 worktree，请先同步一个项目")
    _, chunks = code_parser.extract_all(root)
    texts = [c["content"][:1200] for c in chunks[:n]]
    print(f"样本：{len(texts)} 条真实代码块（来自 {root.name}）")
    return texts


def run(label: str, es, texts: list[str], batch: int, conc: int) -> None:
    t0 = time.time()
    seen = {"last": (0, len(texts))}

    def prog(done: int, total: int) -> None:
        seen["last"] = (done, total)

    try:
        vecs = embedding_service.embed_texts(
            es, texts, batch_size=batch, concurrency=conc, progress=prog,
        )
        cost = time.time() - t0
        rate = len(texts) / cost * 60
        print(f"  {label}: {cost:6.1f}s  完成 {len(vecs)} 条  ≈{rate:.0f} 块/分钟")
    except Exception as e:  # noqa: BLE001
        cost = time.time() - t0
        print(f"  {label}: {cost:6.1f}s  失败 {str(e)[:160]}")


def main() -> None:
    db = SessionLocal()
    es = embedding_service.get_embedding_settings(db)
    db.close()
    if es is None:
        raise SystemExit("语义检索未启用或配置不完整，请先在系统设置里配好")
    print(f"模型 {es.model}（当前配置 批{es.batch_size}/并发{es.concurrency}）")
    texts = real_texts(N)

    print("\n对比测试（同样样本、同样批大小，只改并发）：")
    run("批10 并发1", es, texts, 10, 1)
    run("批10 并发3", es, texts, 10, 3)

    print("\n若上面并发3 明显更快且没有报错，可把设置改为：单批条数 10、并发 3~4。")


if __name__ == "__main__":
    main()
