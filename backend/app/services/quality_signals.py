"""隐性质量信号：换措辞重问（rephrase）检测。

业界对标（2026-11 调研）：显式反馈的覆盖率通常只有 8~20%，而「用户在同一
会话里换个说法再问一次」是密度最高的隐性不满信号（约为显式反馈的 10~20 倍）。
本模块在每轮分析完成后，把本轮提问与同会话上一条提问做嵌入余弦相似度，
超过阈值记为「疑似换措辞重问」。

三条纪律（与设计文档 §2.7 一致）：
- 只落原始相似度（rephrase_sim），不落「是/否」标签——阈值是运营参数，
  想调就调，不用迁移；
- 只做聚合统计与辅助证据，不参与任何评分口径——隐式信号误报率不低
  （用户可能只是正常追问），拿它当硬标签会把好轮次冤进坏例；
- 失败一律静默跳过：这是锦上添花的信号，不能因为 embedding 服务抖动
  影响分析主链路，也不产生任何用户可见的报错。
"""

import math

from sqlalchemy.orm import Session

from ..models import Question, User

# 余弦相似度阈值：>= 视为疑似换措辞重问。
# 中文文本嵌入的经验值：无关话题 <0.5，同话题不同问法 0.6~0.8，
# 换措辞重问（同义改写）通常 >0.85。取 0.85 保守起步，宁漏勿冤。
REPHRASE_SIM_THRESHOLD = 0.85

# 参与相似度计算的文本上限：提问原文再长也只取开头（问题意图在前几句）
_MAX_CHARS = 400


def _cosine(a: list[float], b: list[float]) -> float | None:
    if not a or not b or len(a) != len(b):
        return None
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0 or nb == 0:
        return None
    return dot / (na * nb)


def detect_rephrase(db: Session, q: Question) -> float | None:
    """计算本轮提问与同会话上一条提问的相似度，写入 q.rephrase_sim。

    返回相似度（未计算返回 None）。调用方负责 try/except——本函数只保证
    「不抛出业务异常」，网络/配置异常由调用方兜底。
    """
    # 测试跑批与单轮提问没有「上一条」，不算
    if q.source != "normal" or not q.conversation_id:
        return None
    prev = (
        db.query(Question)
        .filter(
            Question.conversation_id == q.conversation_id,
            Question.seq < q.seq,
        )
        .order_by(Question.seq.desc())
        .first()
    )
    if prev is None or not (prev.content or "").strip() or not (q.content or "").strip():
        return None
    from .embedding_service import embed_texts, get_embedding_settings
    from . import usage_ledger

    es = get_embedding_settings(db)
    if es is None:
        return None  # 未配置 embedding：整个隐式信号通道静默关闭

    # 消耗即落账：这两次向量化也花 token，记 detail='rephrase'，
    # 用量页 Embedding 区块单独一行（系统触发的辅助信号，与检索 query 分开算）
    usage = {"prompt": 0, "completion": 0}

    def _acc(u) -> None:
        if not u:
            return
        usage["prompt"] += int(getattr(u, "prompt_tokens", 0) or 0)
        usage["completion"] += int(getattr(u, "completion_tokens", 0) or 0)

    vecs = embed_texts(es, [
        prev.content.strip()[:_MAX_CHARS],
        q.content.strip()[:_MAX_CHARS],
    ], usage_cb=_acc)
    if usage["prompt"] or usage["completion"]:
        user = db.get(User, q.user_id) if q.user_id else None
        usage_ledger.record_embedding(
            detail="rephrase", user_id=q.user_id,
            username=(user.username if user else ""),
            model_name=es.model,
            prompt=usage["prompt"], completion=usage["completion"],
            project_id=q.project_id,
            project_name=(q.project.name if q.project else ""),
            items=2,
        )
    return _cosine(vecs[0], vecs[1])
