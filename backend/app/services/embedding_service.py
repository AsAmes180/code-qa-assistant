"""Embedding 服务：OpenAI 兼容 /embeddings 接口。

配置存 system_settings（Key 用 Fernet 加密），由管理端「系统设置」页维护；
调用方（索引构建、语义检索工具）拿不到配置时一律按"未启用"降级。

批量策略可在设置页调整：
- embedding_batch_size：单次请求最多送多少条文本（服务商上限差异很大，10~256）
- embedding_concurrency：同时发出多少个请求（1 = 串行）
"""
from __future__ import annotations

import random
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass

from openai import OpenAI
from sqlalchemy.orm import Session

from ..crypto import decrypt_str
from ..settings_util import as_bool
from .sanitize import sanitize_error
from .scheduler import get_setting

DEFAULT_BATCH_SIZE = 10
DEFAULT_CONCURRENCY = 1
MAX_BATCH_SIZE = 256
MAX_CONCURRENCY = 16

# 进程内学习到的「单次请求 input 上限」（key = base_url|model）。
# 某次 400 报错里解析出上限后记住，后续批次直接按它切分，不再重复撞墙。
_learned_limits: dict[str, int] = {}
_limits_lock = threading.Lock()


@dataclass
class EmbeddingSettings:
    base_url: str
    api_key: str
    model: str
    dim: int  # 0 = 未知（首次建索引时自动写入）
    batch_size: int = DEFAULT_BATCH_SIZE
    concurrency: int = DEFAULT_CONCURRENCY


# 配置值收敛：设置页是自由输入，这里统一夹到合法区间，避免 0 / 负数 / 超大值直接打上游。
def _clamp_int(raw: str, lo: int, hi: int, default: int) -> int:
    try:
        v = int(str(raw).strip())
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, v))


def _truthy(db: Session, key: str) -> bool:
    return as_bool(get_setting(db, key))


def get_embedding_settings(db: Session) -> EmbeddingSettings | None:
    """读配置；未启用或配置不完整时返回 None。"""
    if not _truthy(db, "embedding_enabled"):
        return None
    base_url = get_setting(db, "embedding_base_url", "").strip()
    model = get_setting(db, "embedding_model", "").strip()
    key_enc = get_setting(db, "embedding_api_key_enc", "")
    if not (base_url and model and key_enc):
        return None
    try:
        key = decrypt_str(key_enc)
    except Exception:  # noqa: BLE001
        return None
    try:
        dim = int(get_setting(db, "embedding_dim", "0") or 0)
    except ValueError:
        dim = 0
    return EmbeddingSettings(
        base_url=base_url,
        api_key=key,
        model=model,
        dim=dim,
        batch_size=_clamp_int(
            get_setting(db, "embedding_batch_size", str(DEFAULT_BATCH_SIZE)),
            1, MAX_BATCH_SIZE, DEFAULT_BATCH_SIZE,
        ),
        concurrency=_clamp_int(
            get_setting(db, "embedding_concurrency", str(DEFAULT_CONCURRENCY)),
            1, MAX_CONCURRENCY, DEFAULT_CONCURRENCY,
        ),
    )


def embedding_configured(db: Session) -> bool:
    """是否已配置（无论开关），用于设置页展示。"""
    return bool(
        get_setting(db, "embedding_base_url", "").strip()
        and get_setting(db, "embedding_model", "").strip()
        and get_setting(db, "embedding_api_key_enc", "").strip()
    )


def test_embedding(base_url: str, api_key: str, model: str,
                   timeout: int = 30) -> tuple[bool, str, int]:
    """连通测试。返回 (ok, message, dim)。"""
    try:
        client = OpenAI(base_url=base_url, api_key=api_key,
                        timeout=float(timeout), max_retries=0)
        resp = client.embeddings.create(model=model, input=["连通测试"])
        dim = len(resp.data[0].embedding)
        return True, f"连通正常，向量维度 {dim}", dim
    except Exception as e:  # noqa: BLE001
        return False, "连接失败：" + sanitize_error(str(e), 300), 0


def _parse_batch_limit(err_msg: str, current_batch: int) -> int | None:
    """从上游 400 报错里解析「单次最多几条 input」。

    典型报错：Embeddings API input limit exceeded: max 10, got 16
    只在解析出的上限小于当前批量时返回（防止把 token 上限误当条数上限）。
    """
    for pat in (
        r"input limit exceeded: max (\d+)",
        r"maximum (?:number of )?inputs?[^0-9]{0,20}(\d+)",
    ):
        m = re.search(pat, err_msg, re.IGNORECASE)
        if m:
            try:
                limit = int(m.group(1))
            except ValueError:
                continue
            if 1 <= limit < current_batch:
                return limit
    return None


def _parse_token_limit(err_msg: str) -> int | None:
    """从报错里解析单条输入的 token 上限（用于超长兜底截断）。"""
    m = re.search(
        r"(?:max(?:imum)?[^0-9]{0,30})?(\d{2,6})\s*(?:tokens|token)",
        err_msg, re.IGNORECASE,
    )
    if m:
        try:
            v = int(m.group(1))
            if 64 <= v <= 100000:
                return v
        except ValueError:
            pass
    return None


def _truncate_to_tokens(text: str, max_tokens: int) -> str:
    # 1 token ≈ 4 个 ASCII 字符 / ≈ 1.5 个中文字符，取保守值
    chars = max_tokens * 3
    if len(text) <= chars:
        return text
    return text[: int(chars * 0.7)] + "\n...（内容过长，已截断）"


# 是否限频类错误。命中就走指数退避重试，而不是降级失败——后台建索引可以慢，不该断。
def _is_rate_limit(msg: str) -> bool:
    low = msg.lower()
    return (
        "429" in msg
        or "too frequent" in low
        or "rate limit" in low
        or "ratelimit" in low
        or "tpm limit" in low
        or "rpm limit" in low
    )


# 记住学到的上限，只往更小的方向修正：同一个 base_url|model 组合一旦被拒过，
# 后续所有批次都按这个上限切分，不用再撞一次 400。
def _learn_limit(key: str, limit: int) -> None:
    with _limits_lock:
        cur = _learned_limits.get(key)
        if cur is None or limit < cur:
            _learned_limits[key] = limit


def _known_limit(key: str) -> int | None:
    with _limits_lock:
        return _learned_limits.get(key)


def learned_batch_limit(es: EmbeddingSettings) -> int | None:
    """当前进程已学到的单次 input 上限（供管理页展示/排查）。"""
    return _known_limit(f"{es.base_url}|{es.model}")


def embed_texts(es: EmbeddingSettings, texts: list[str],
                batch_size: int | None = None,
                concurrency: int | None = None,
                progress=None, usage_cb=None) -> list[list[float]]:
    """批量向量化。上游出错时抛异常，由调用方决定降级方式。

    batch_size / concurrency 缺省取 EmbeddingSettings 中的配置值。

    progress(done, total)：每完成一批回调一次，用于后台任务展示进度。
    usage_cb(usage)：每批成功后回调一次 OpenAI 兼容的 usage 对象
    （embedding 只有 prompt_tokens）。用于用量台账：索引构建与查询向量化花费的
    token 必须计入，否则这部分消耗无账可查。

    兼容性处理：
    - 条数上限：服务商单次只接受 N 条 input 时，自动解析 400 报错里的上限，
      记住并即时拆分该批（后续批次直接用学到的上限），无需人工调小配置；
    - 单条超长：报错含 token 上限时按该上限截断重试；
    - 限频 429：指数退避 + 抖动重试（后台构建可以慢，不能断）。
    """
    if not texts:
        return []

    total = len(texts)
    model_key = f"{es.base_url}|{es.model}"

    bs = int(batch_size or es.batch_size or DEFAULT_BATCH_SIZE)
    bs = max(1, min(bs, MAX_BATCH_SIZE))
    learned = _known_limit(model_key)
    if learned:
        bs = min(bs, learned)

    conc = int(concurrency or es.concurrency or DEFAULT_CONCURRENCY)
    conc = max(1, min(conc, MAX_CONCURRENCY))

    client = OpenAI(base_url=es.base_url, api_key=es.api_key,
                    timeout=120.0, max_retries=1)

    done_count = 0
    done_lock = threading.Lock()

    def _report(n: int) -> None:
        nonlocal done_count
        with done_lock:
            done_count += n
            done = done_count
        if progress:
            try:
                progress(done, total)
            except Exception:  # noqa: BLE001
                pass

    def _embed_batch(batch: list[str]) -> list[list[float]]:
        """单批（含重试与拆分）。返回条数与 batch 一致。"""
        attempt = 0
        while True:
            try:
                resp = client.embeddings.create(model=es.model, input=batch)
                data = sorted(resp.data, key=lambda d: d.index)
                if usage_cb:
                    try:
                        usage_cb(getattr(resp, "usage", None))
                    except Exception:  # noqa: BLE001
                        pass  # 回调异常不影响向量化本身
                return [list(d.embedding) for d in data]
            except Exception as e:  # noqa: BLE001
                msg = str(e)
                if _is_rate_limit(msg):
                    attempt += 1
                    if attempt > 6:
                        raise
                    # 指数退避 + 随机抖动，避免并发线程同时重试造成二次冲击
                    wait = min(30.0, 2.0 ** attempt)
                    time.sleep(wait * (1 + random.random() * 0.5))
                    continue
                limit = _parse_batch_limit(msg, len(batch))
                if limit:
                    _learn_limit(model_key, limit)
                    merged: list[list[float]] = []
                    for k in range(0, len(batch), limit):
                        merged.extend(_embed_batch(batch[k:k + limit]))
                    return merged
                tok = _parse_token_limit(msg)
                if tok:
                    trimmed = [_truncate_to_tokens(t, tok) for t in batch]
                    if trimmed != batch:
                        return _embed_batch(trimmed)
                raise

    # 切片时带上起始下标 off：并发完成顺序是乱的，必须按 off 把结果放回原位，
    # 否则向量会与代码块错位（这类错位不会报错，只会让检索结果莫名其妙）。
    jobs = [(off, texts[off:off + bs]) for off in range(0, total, bs)]
    out: list[list[float] | None] = [None] * total

    if conc <= 1:
        for off, batch in jobs:
            vecs = _embed_batch(batch)
            out[off:off + len(vecs)] = vecs
            _report(len(vecs))
            if off + len(batch) < total:
                time.sleep(0.2)  # 串行时轻微限速，降低触发 429 的概率
    else:
        pool = ThreadPoolExecutor(max_workers=min(conc, len(jobs)))
        first_error: BaseException | None = None
        futures = {pool.submit(_embed_batch, batch): off for off, batch in jobs}
        try:
            for fut in as_completed(futures):
                off = futures[fut]
                try:
                    vecs = fut.result()
                except Exception as e:  # noqa: BLE001
                    if first_error is None:
                        first_error = e
                    continue
                if first_error is not None:
                    continue  # 已决定失败，丢弃剩余结果
                out[off:off + len(vecs)] = vecs
                _report(len(vecs))
        finally:
            pool.shutdown(wait=True, cancel_futures=first_error is not None)
        if first_error is not None:
            raise first_error

    missing = sum(1 for v in out if v is None)
    if missing:
        raise RuntimeError(f"向量化结果不完整：{missing} 条未返回向量")
    return out  # type: ignore[return-value]
