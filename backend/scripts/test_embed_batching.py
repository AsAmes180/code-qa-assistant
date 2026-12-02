"""验证 embedding 批量策略：单批条数 / 并发 / 自动识别服务商上限。

不依赖外部服务、不烧 API：本脚本自行拉起两个 mock /embeddings 实例
（scripts/mock_embeddings.py）。

    python scripts/test_embed_batching.py

覆盖：
1. 服务商单次只接受 10 条，而配置为「批 64 / 并发 4」时能自动识别并拆分成功
2. 返回向量与文本一一对应（并发下不乱序）
3. 并发生效（同样请求数，conc=5 明显快于 conc=1）
"""
from __future__ import annotations

import os
import socket
import subprocess
import sys
import time

os.environ["NO_PROXY"] = "127.0.0.1,localhost"
os.environ["no_proxy"] = "127.0.0.1,localhost"

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from app.services import embedding_service as svc  # noqa: E402

PY = sys.executable
PROCS: list[subprocess.Popen] = []


def wait_port(port: int, timeout: float = 15.0) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                return True
        except OSError:
            time.sleep(0.1)
    return False


def start_mock(port: int, **env: str) -> None:
    e = dict(os.environ)
    e.update(env)
    p = subprocess.Popen(
        [PY, os.path.join(ROOT, "scripts", "mock_embeddings.py"), str(port)],
        cwd=ROOT, env=e,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    PROCS.append(p)
    if not wait_port(port):
        raise RuntimeError(f"mock 端口 {port} 未就绪")


def es_for(port: int, batch: int, conc: int, model: str) -> svc.EmbeddingSettings:
    return svc.EmbeddingSettings(
        base_url=f"http://127.0.0.1:{port}/v1", api_key="sk-mock",
        model=model, dim=0, batch_size=batch, concurrency=conc,
    )


def case_limit_autolearn() -> None:
    print("[1] 服务商上限 10，配置 批64/并发4 → 自动拆分")
    port = 8765
    start_mock(port, MOCK_MAX_INPUT="10")
    es = es_for(port, batch=64, conc=4, model="mock-auto")
    texts = [f"tenant controller method {i} alpha beta gamma" for i in range(37)]
    seen: list[tuple[int, int]] = []
    vecs = svc.embed_texts(es, texts, progress=lambda d, t: seen.append((d, t)))
    assert len(vecs) == len(texts), f"向量数量不符 {len(vecs)} != {len(texts)}"
    assert seen and seen[-1] == (len(texts), len(texts)), f"进度回调异常 {seen[-1:]}"
    learned = svc.learned_batch_limit(es)
    assert learned == 10, f"未学到服务商上限，learned={learned}"
    print(f"    ok：{len(vecs)} 条向量，学到的单批上限={learned}，"
          f"进度回调 {len(seen)} 次")

    # 顺序校验：逐条请求的结果必须与批量结果逐个相等
    one = es_for(port, batch=1, conc=1, model="mock-auto")
    for i in (0, 1, 15, 36):
        single = svc.embed_texts(one, [texts[i]])[0]
        assert single == vecs[i], f"第 {i} 条向量错位（并发/拆分后顺序被打乱）"
    print("    ok：抽查 4 条，向量与文本一一对应，无错序")


def case_concurrency() -> None:
    print("[2] 并发效果对比（每请求人为延迟 300ms，100 条 / 批 10）")
    port = 8766
    start_mock(port, MOCK_DELAY_MS="300")
    texts = [f"order service validation rule {i}" for i in range(100)]

    t0 = time.time()
    v1 = svc.embed_texts(es_for(port, batch=10, conc=1, model="mock-serial"), texts)
    serial = time.time() - t0

    t0 = time.time()
    v5 = svc.embed_texts(es_for(port, batch=10, conc=5, model="mock-parallel"), texts)
    parallel = time.time() - t0

    assert len(v1) == len(v5) == 100
    assert v1 == v5, "并发与串行结果不一致"
    assert parallel < serial * 0.6, f"并发未生效：串行 {serial:.2f}s / 并发 {parallel:.2f}s"
    print(f"    ok：串行 {serial:.2f}s → 并发5 {parallel:.2f}s"
          f"（{serial / max(parallel, 0.01):.1f}x），结果完全一致")


def main() -> int:
    try:
        case_limit_autolearn()
        case_concurrency()
        print("\n全部通过")
        return 0
    finally:
        for p in PROCS:
            p.terminate()
        for p in PROCS:
            try:
                p.wait(timeout=5)
            except subprocess.TimeoutExpired:
                p.kill()


if __name__ == "__main__":
    raise SystemExit(main())
