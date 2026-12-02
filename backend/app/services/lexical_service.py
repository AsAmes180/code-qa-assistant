"""词法稀疏检索与 RRF 融合。

定位：给 dense 向量检索补一条「精确词法」通道。代码检索里标识符匹配是很强的
信号（用户问 `verifyToken`，BM25 一定比纯语义向量排得准），但通用 embedding
只输出 dense 时会把这个信号稀释掉。本模块补上这一路：

- `tokenize_code`：把代码/中文混合文本切成词法 token（标识符拆 camelCase /
  snake_case，中文按 2-gram），query 与 doc 用同一套规则，保证 token 空间同源；
- `build_lexical_vector`：构建索引时把块文本压成 {token: 词频} 的稀疏 JSON；
- `bm25_rank`：检索时对 scope 内全部块的稀疏向量算 BM25，返回 top-k；
- `sparse_dot`：服务端（如 BGE-M3 原生 sparse）给出 token→weight 时走点积；
- `rrf_fuse`：dense 与 sparse 两路独立召回后用 RRF 融合（k=60，业界默认值）。

为什么本地 BM25 兜底而不是只写服务端 sparse：Ollama 的 OpenAI 兼容
/embeddings 只回 dense 数组，拿不到 BGE-M3 的 sparse_embedding。若只认服务端
sparse，这条通道在当前部署里永远走不到，等于没做。本地词法与服务端 sparse
都归一成 token→权重字典，检索侧统一处理。

稀疏向量存 code_chunks.lexical（JSON），说明见 models.py 的 CodeChunk。
"""
from __future__ import annotations

import json
import math
import re
from collections import Counter
from typing import Iterable

# 标识符：camelCase / snake_case 都拆开，让 verifyToken 与 verify_token 同token
_ID_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{1,}")
_CJK_RE = re.compile(r"[\u4e00-\u9fff]+")
_CAMEL_RE = re.compile(r"([a-z0-9])([A-Z])")

# 停词：纯噪声，留着只会抬高 idf 分母、稀释有效词
_STOP = {
    "the", "and", "for", "with", "from", "that", "this", "into", "return",
    "import", "const", "let", "var", "self", "true", "false", "none", "null",
    "class", "def", "function", "public", "private", "static", "void",
}

MAX_TOKENS_PER_DOC = 256  # 单块最多保留多少种 token，控制 JSON 体积


def tokenize_code(text: str) -> list[str]:
    """代码/中文混合分词。query 与 doc 必须共用本函数，否则 token 空间不一致。"""
    if not text:
        return []
    out: list[str] = []
    for m in _ID_RE.finditer(text):
        raw = m.group(0)
        # verifyToken → verify token；HTTPServer → httpserver + 保留原词
        parts = [p.lower() for p in _CAMEL_RE.sub(r"\1 \2", raw).split()]
        if "_" in raw:
            parts += [p.lower() for p in raw.split("_") if p]
        out.append(raw.lower())
        out.extend(parts)
    for m in _CJK_RE.finditer(text):
        seg = m.group(0)
        # 长中文串按 2-gram 切，短串整词保留；兼顾「登录鉴权」这类中文提问
        if len(seg) <= 4:
            out.append(seg)
        for i in range(len(seg) - 1):
            out.append(seg[i:i + 2])
    return [t for t in out if len(t) >= 2 and t not in _STOP]


def build_lexical_vector(text: str) -> dict[str, int]:
    """块文本 → {token: 词频}。存 JSON 到 code_chunks.lexical。"""
    ctr = Counter(tokenize_code(text))
    return dict(ctr.most_common(MAX_TOKENS_PER_DOC))


def parse_lexical(raw: str | None) -> dict[str, float]:
    """读库里的稀疏 JSON；空/坏数据返回空 dict（老索引未重建时正常降级）。"""
    if not raw:
        return {}
    try:
        obj = json.loads(raw)
        if isinstance(obj, dict):
            return {str(k): float(v) for k, v in obj.items() if float(v) > 0}
    except (ValueError, TypeError):
        pass
    return {}


def sparse_dot(q: dict[str, float], d: dict[str, float]) -> float:
    """服务端 sparse（token→weight）的点积。两边同源词表时才用。"""
    if not q or not d:
        return 0.0
    if len(q) > len(d):
        q, d = d, q
    return sum(w * d.get(t, 0.0) for t, w in q.items())


def bm25_rank(query: str, docs: list[tuple[int, dict[str, float]]],
              top_k: int, k1: float = 1.5, b: float = 0.75) -> list[tuple[int, float]]:
    """对一组 (chunk_id, 稀疏向量) 算 BM25，返回 [(chunk_id, score)] 降序。

    idf 按传入的 docs 现场统计——scope 换了（项目/分支/commit） df 就不同，
    不能用全局缓存。2 万块量级解析 JSON 大约几十毫秒，比多一次 embedding
    请求便宜得多。
    """
    qtf = Counter(tokenize_code(query))
    if not qtf or not docs:
        return []
    n = len(docs)
    df: Counter[str] = Counter()
    avgdl = 0.0
    for _, vec in docs:
        df.update(vec.keys())
        avgdl += sum(vec.values())
    avgdl = avgdl / n if n else 1.0
    out: list[tuple[int, float]] = []
    for cid, vec in docs:
        dl = sum(vec.values())
        score = 0.0
        for token, _ in qtf.items():
            tf = vec.get(token, 0.0)
            if not tf:
                continue
            # BM25 的查询词频在短 query 里几乎恒为 1，不重复计权
            idf = math.log(1.0 + (n - df[token] + 0.5) / (df[token] + 0.5))
            denom = tf + k1 * (1 - b + b * dl / (avgdl or 1.0))
            score += idf * (tf * (k1 + 1) / denom)
        if score > 0:
            out.append((cid, score))
    out.sort(key=lambda x: -x[1])
    return out[:max(1, int(top_k))]


def rrf_fuse(rankings: Iterable[list[tuple[int, float]]], k: int = 60,
             top_k: int = 8) -> list[tuple[int, float]]:
    """RRF 融合：score = Σ 1/(k + rank)。只看名次不看原始分数，跨通道可比。

    返回 (chunk_id, rrf_score) 降序。k=60 是 RRF 论文与多数检索库的默认值，
    让第 1 名与第 2 名的权重差不会过陡（k 越小越偏袒头部）。
    """
    fused: dict[int, float] = {}
    for ranking in rankings:
        for rank, (cid, _score) in enumerate(ranking, start=1):
            fused[cid] = fused.get(cid, 0.0) + 1.0 / (k + rank)
    return sorted(fused.items(), key=lambda x: -x[1])[:max(1, int(top_k))]


def server_sparse_to_dict(data_item) -> dict[str, float]:
    """从 OpenAI SDK 的 embedding data 项里取 sparse 权重（若服务端提供）。

    Ollama 不返回该字段 → 空 dict → 调用方用本地 BM25 兜底。
    兼容常见字段名：sparse_embedding / sparse / sparse_weights；权重可能是
    dict{token: w} 或 [[token, w], ...] 两种形态。
    """
    for name in ("sparse_embedding", "sparse_weights", "sparse"):
        raw = getattr(data_item, name, None)
        if raw is None and isinstance(getattr(data_item, "model_extra", None), dict):
            raw = data_item.model_extra.get(name)
        if not raw:
            continue
        try:
            if isinstance(raw, dict):
                return {str(t): float(w) for t, w in raw.items() if float(w) > 0}
            return {str(t): float(w) for t, w in raw if float(w) > 0}
        except (ValueError, TypeError):
            return {}
    return {}
