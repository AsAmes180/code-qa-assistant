"""本地 mock /embeddings 服务（开发与联调用）。

用法：
    python scripts/mock_embeddings.py [port]   # 默认 8764

实现 OpenAI 兼容的 POST /v1/embeddings，返回基于词袋哈希的确定性向量——
同词近义匹配（命中相同 token 就相关），足够验证「索引构建 → 存储 → 语义检索」
全链路，不依赖任何外部服务、零成本。生产请配置真实 embedding 模型。
"""
import json
import math
import os
import re
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

DIM = 256
# MOCK_MAX_INPUT>0 时模拟「单次 input 最多 N 条」的 400 报错
MAX_INPUT = int(os.environ.get("MOCK_MAX_INPUT") or 0)
# MOCK_DELAY_MS>0 时每请求人为延迟，便于观察并发效果
DELAY_MS = int(os.environ.get("MOCK_DELAY_MS") or 0)


def embed(text: str) -> list[float]:
    """词袋哈希向量：token 哈希落桶，L2 归一化。"""
    vec = [0.0] * DIM
    tokens = re.findall(r"[A-Za-z_]\w{1,30}|[\u4e00-\u9fff]", text.lower())
    for t in tokens:
        h = 0
        for ch in t:
            h = (h * 131 + ord(ch)) % DIM
        vec[h] += 1.0
        # 中文单字额外按 bigram 落桶，提升区分度
    norm = math.sqrt(sum(v * v for v in vec)) or 1.0
    return [v / norm for v in vec]


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):  # noqa: N802
        if not self.path.endswith("/embeddings"):
            self.send_response(404)
            self.end_headers()
            return
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length) or b"{}")
        texts = body.get("input") or []
        if isinstance(texts, str):
            texts = [texts]
        # 模拟服务商的「单次 input 条数上限」，用于验证自动学习/拆分逻辑
        if MAX_INPUT and len(texts) > MAX_INPUT:
            payload = json.dumps({
                "error": {
                    "message": (
                        "The parameter `input` specified in the request are not "
                        f"valid: Embeddings API input limit exceeded: max "
                        f"{MAX_INPUT}, got {len(texts)}."
                    ),
                    "type": "invalid_request_error",
                }
            }).encode()
            self.send_response(400)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return
        if DELAY_MS:
            time.sleep(DELAY_MS / 1000.0)
        data = [
            {"object": "embedding", "index": i, "embedding": embed(t)}
            for i, t in enumerate(texts)
        ]
        resp = {
            "object": "list",
            "data": data,
            "model": body.get("model", "mock"),
            "usage": {"prompt_tokens": 0, "total_tokens": 0},
        }
        payload = json.dumps(resp).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, fmt, *args):  # noqa: N802
        pass  # 安静模式


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8764
    print(
        f"mock embeddings on http://127.0.0.1:{port}/v1/embeddings "
        f"(dim={DIM}, max_input={MAX_INPUT or '∞'}, delay={DELAY_MS}ms)"
    )
    ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()
