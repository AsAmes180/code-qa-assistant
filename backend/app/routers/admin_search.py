# 管理端跨用户检索与质量报表（只读，全部限管理员）。
#
# 三个端点：
# /questions      跨用户检索提问（按用户/产品/项目/状态/关键词/时间过滤，分页）
# /audit-logs     审计日志检索（按操作人/动作/状态码/时间）
# /quality/summary 质量报表：完成率、引用校验通过率、置信度分布、一轮解决率、Token 趋势
#
# 统计口径都写在端点注释里，避免「报表数字对不上」时无处追溯。

"""管理端全量问答检索与质量报表。

/admin/questions：跨用户 / 产品 / 项目查询所有提问轮次（配合全部问答页）；
/admin/audit-logs：审计日志查询；
/admin/quality/summary：质量评估报表（完成率、引用校验通过率、置信度分布、
追问解决率、Token/耗时、近 14 天趋势、项目分布）。
"""

import json
from collections import Counter, defaultdict
from typing import NamedTuple
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session, joinedload

from ..database import get_db
from ..deps import require_admin
from ..models import Conversation, Question, QuestionFeedback, User
from ..timeutil import to_iso_utc

router = APIRouter(prefix="/admin", tags=["admin"])

QUESTION_STATUSES = ("queued", "running", "done", "failed")


@router.get("/questions")
def search_questions(
    keyword: str = "",
    status: str | None = None,
    product_id: int | None = None,
    project_id: int | None = None,
    user_id: int | None = None,
    include_test: bool = False,
    page: int = 1,
    page_size: int = 20,
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
):
    """跨用户检索提问。默认不含测试集跑批生成的提问（include_test=true 才包含）。"""
    if status and status not in QUESTION_STATUSES:
        raise HTTPException(status_code=400, detail="状态参数不合法")
    page = max(1, page)
    page_size = min(max(1, page_size), 100)

    query = (
        db.query(Question)
        .options(joinedload(Question.product), joinedload(Question.project))
        .join(User, User.id == Question.user_id)
    )
    if not include_test:
        query = query.filter(Question.source != "test")
    kw = keyword.strip()
    if kw:
        like = f"%{kw}%"
        query = query.filter(Question.content.ilike(like))
    if status:
        query = query.filter(Question.status == status)
    if product_id:
        query = query.filter(Question.product_id == product_id)
    if project_id:
        query = query.filter(Question.project_id == project_id)
    if user_id:
        query = query.filter(Question.user_id == user_id)

    query = query.order_by(Question.id.desc())
    total = query.count()
    rows = query.offset((page - 1) * page_size).limit(page_size).all()

    # 批量取用户名
    user_ids = {q.user_id for q in rows}
    names = (
        {u.id: u.username for u in db.query(User).filter(User.id.in_(user_ids)).all()}
        if user_ids else {}
    )
    items = [
        {
            "id": q.id,
            "user_id": q.user_id,
            "username": names.get(q.user_id, ""),
            "product_id": q.product_id,
            "product_name": q.product.name if q.product else "",
            "project_id": q.project_id,
            "project_name": q.project.name if q.project else "",
            "branch": q.branch,
            "conversation_id": q.conversation_id,
            "seq": q.seq,
            "content": q.content,
            "has_attachments": bool(q.attachments),
            "status": q.status,
            "error": (q.error or "")[:200],
            "tokens_used": q.tokens_used,
            # 用量拆分：管理端据此判断「哪类提问在烧上下文」
            "prompt_tokens": q.prompt_tokens or 0,
            "completion_tokens": q.completion_tokens or 0,
            "rounds_used": q.rounds_used,
            "created_at": to_iso_utc(q.created_at),
            "finished_at": to_iso_utc(q.finished_at),
        }
        for q in rows
    ]
    return {"items": items, "total": total, "page": page, "page_size": page_size}


@router.get("/audit-logs")
def search_audit_logs(
    keyword: str = "",
    username: str = "",
    page: int = 1,
    page_size: int = 20,
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
):
    """审计日志查询（写操作与认证事件，最新在前）。"""
    from ..models import AuditLog

    page = max(1, page)
    page_size = min(max(1, page_size), 100)
    query = db.query(AuditLog)
    kw = keyword.strip()
    if kw:
        like = f"%{kw}%"
        query = query.filter(AuditLog.action.ilike(like) | AuditLog.target.ilike(like))
    name = username.strip()
    if name:
        query = query.filter(AuditLog.username.ilike(f"%{name}%"))
    query = query.order_by(AuditLog.id.desc())
    total = query.count()
    rows = query.offset((page - 1) * page_size).limit(page_size).all()
    return {
        "items": [
            {
                "id": r.id,
                "user_id": r.user_id,
                "username": r.username,
                "action": r.action,
                "method": r.method,
                "target": r.target,
                "detail": r.detail,
                "status_code": r.status_code,
                "ip": r.ip,
                "created_at": to_iso_utc(r.created_at),
            }
            for r in rows
        ],
        "total": total,
        "page": page,
        "page_size": page_size,
    }


# ---------- 质量评估与报表 ----------

def _aware_dt(v):
    if v is None:
        return None
    return v.replace(tzinfo=timezone.utc) if v.tzinfo is None else v


class _QualityAgg(NamedTuple):
    """质量报表的一轮聚合结果。字段顺序与解包处一致，新增指标请一并改注释。"""
    status: Counter
    answer_types: Counter
    confidence: Counter
    citation_checked: int
    citation_verified: int
    citation_questions: int
    tokens_total: int
    rounds_total: int
    duration_seconds: float
    duration_samples: int
    analysis_done: int
    rephrase_total: int
    per_project: Counter
    per_day: dict


def _aggregate_questions(questions) -> _QualityAgg:
    """遍历窗口内的提问，累计报表所需计数（纯函数，便于单独验证口径）。

    口径约定：
    - 「分析轮」= done 且 answer_json 可解析、且不是 chat 类表态（chat 不检索、无引用）；
    - 引用校验只在真的做过校验（checked > 0）的分析轮上累加；
    - 时长只取 0~3600 秒的样本，过滤跨天未收尾的异常值。
    """
    from ..services.quality_signals import REPHRASE_SIM_THRESHOLD

    status_counter = Counter(q.status for q in questions)
    answer_types: Counter = Counter()
    confidence: Counter = Counter()
    citation_checked = 0
    citation_verified = 0
    citation_questions = 0
    tokens_total = 0
    rounds_total = 0
    duration_seconds = 0.0
    duration_samples = 0
    analysis_done = 0
    rephrase_total = 0
    per_project: Counter = Counter()
    per_day: dict[str, dict] = defaultdict(lambda: {"questions": 0, "tokens": 0})

    for q in questions:
        d = _aware_dt(q.created_at)
        day = d.strftime("%Y-%m-%d") if d else ""
        bucket = per_day[day] if day else None
        if bucket is not None:
            bucket["questions"] += 1
            bucket["tokens"] += q.tokens_used or 0
        if q.project_id:
            per_project[q.project.name if q.project else f"项目{q.project_id}"] += 1
        tokens_total += q.tokens_used or 0
        rounds_total += q.rounds_used or 0
        if q.status == "done" and q.finished_at and q.created_at:
            dur = (_aware_dt(q.finished_at) - _aware_dt(q.created_at)).total_seconds()
            if 0 <= dur < 3600:
                duration_seconds += dur
                duration_samples += 1
        if q.status != "done" or not q.answer_json:
            continue
        try:
            answer = json.loads(q.answer_json)
        except json.JSONDecodeError:
            continue
        atype = str(answer.get("answer_type") or "")
        if atype == "chat":
            answer_types["chat"] += 1
            continue
        if atype:
            answer_types[atype] += 1
        analysis_done += 1
        if q.rephrase_sim is not None and q.rephrase_sim >= REPHRASE_SIM_THRESHOLD:
            rephrase_total += 1
        conf = str(answer.get("confidence") or "")
        if conf:
            confidence[conf] += 1
        check = answer.get("citation_check") or {}
        if isinstance(check, dict) and check.get("checked"):
            citation_questions += 1
            citation_checked += int(check.get("checked") or 0)
            citation_verified += int(check.get("verified") or 0)

    return _QualityAgg(
        status_counter, answer_types, confidence, citation_checked,
        citation_verified, citation_questions, tokens_total, rounds_total,
        duration_seconds, duration_samples, analysis_done, rephrase_total,
        per_project, per_day,
    )


# 注意：装饰器必须贴在下面的端点函数上。此前误贴到了 _QualityAgg 类上，
# FastAPI 把类的 14 个字段解析成必填 query 参数，接口永远 422「Field required」，
# 质量报表页全空、界面顶部弹红条。
@router.get("/quality/summary")
def quality_summary(
    days: int = 30,
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
):
    """质量报表聚合（纯库内统计，不调外部服务）。days 控制趋势窗口。"""
    days = max(7, min(days, 90))
    since = datetime.now(timezone.utc) - timedelta(days=days)

    questions = (
        db.query(Question)
        .options(joinedload(Question.project))
        .filter(
            Question.created_at >= since,
            # 测试集跑批的提问不进质量报表口径（其成绩在 test_runs 里看）
            Question.source != "test",
        )
        .all()
    )

    (status_counter, answer_types, confidence, citation_checked,
     citation_verified, citation_questions, tokens_total, rounds_total,
     duration_seconds, duration_samples, analysis_done, rephrase_total,
     per_project, per_day) = _aggregate_questions(questions)

    # 追问解决率：分析轮完成后用户没有继续追问的会话占比
    conv_total = db.query(Conversation).filter(Conversation.created_at >= since).count()
    conv_ids = [
        cid for (cid,) in db.query(Conversation.id)
        .filter(Conversation.created_at >= since).all()
    ]
    conv_rounds: Counter = Counter()
    if conv_ids:
        for cid, in db.query(Question.conversation_id).filter(
            Question.conversation_id.in_(conv_ids),
            Question.status == "done",
        ).all():
            if cid:
                conv_rounds[cid] += 1
    single_round = sum(1 for n in conv_rounds.values() if n == 1)
    multi_round = sum(1 for n in conv_rounds.values() if n > 1)

    # 步骤级指标：从 progress_json 里的 tool 事件直接聚合（免费，trace 已经有了）。
    # 这两个指标常能先于结果指标暴露劣化：参数错误率上升 = 新提示词让模型对
    # 工具 schema 的理解变模糊；工具成功率下降 = 检索链路或上游出问题。
    tool_calls = tool_ok = tool_invalid = 0
    tool_durations: list[int] = []
    for q in questions:
        if not q.progress_json:
            continue
        try:
            events = json.loads(q.progress_json)
        except (TypeError, ValueError):
            continue
        for ev in events if isinstance(events, list) else []:
            if not isinstance(ev, dict) or ev.get("type") != "tool":
                continue
            tool_calls += 1
            if ev.get("ok", True):
                tool_ok += 1
            if ev.get("error_type") in ("invalid_arguments", "invalid_json"):
                tool_invalid += 1
            dur = ev.get("duration_ms")
            if isinstance(dur, (int, float)):
                tool_durations.append(int(dur))

    # 用户反馈分布（bad case 标注）：窗口按反馈时间（feedback.updated_at）算
    fb_rows = (
        db.query(QuestionFeedback)
        .filter(QuestionFeedback.updated_at >= since)
        .all()
    )
    feedback_counter = Counter(f.verdict for f in fb_rows)

    total = len(questions)
    done = status_counter.get("done", 0)
    failed = status_counter.get("failed", 0)
    trend = []
    for i in range(days - 1, -1, -1):
        day = (datetime.now(timezone.utc) - timedelta(days=i)).strftime("%Y-%m-%d")
        b = per_day.get(day, {"questions": 0, "tokens": 0})
        trend.append({"day": day, **b})

    return {
        "window_days": days,
        "total": total,
        "done": done,
        "failed": failed,
        "in_flight": status_counter.get("queued", 0) + status_counter.get("running", 0),
        "done_rate": round(done / total, 4) if total else None,
        "answer_types": dict(answer_types),
        "analysis_done": analysis_done,
        "confidence": dict(confidence),
        "citation": {
            "questions": citation_questions,
            "checked": citation_checked,
            "verified": citation_verified,
            "pass_rate": round(citation_verified / citation_checked, 4)
            if citation_checked else None,
        },
        "avg_tokens": round(tokens_total / total, 1) if total else None,
        "avg_rounds": round(rounds_total / total, 2) if total else None,
        "avg_duration_seconds": round(duration_seconds / duration_samples, 1)
        if duration_samples else None,
        # 步骤级工具指标（从过程快照聚合，无需额外埋点）
        "tools": {
            "calls": tool_calls,
            "success_rate": round(tool_ok / tool_calls, 4) if tool_calls else None,
            "invalid_argument_rate": round(tool_invalid / tool_calls, 4)
            if tool_calls else None,
            "avg_duration_ms": round(sum(tool_durations) / len(tool_durations), 1)
            if tool_durations else None,
        },
        "conversations": {
            "total": conv_total,
            "single_round": single_round,
            "multi_round": multi_round,
            # 一轮即止视为"一次解决"；多轮追问说明首轮未完全解决或需要深挖
            "first_try_resolved_rate": round(single_round / conv_total, 4)
            if conv_total else None,
        },
        # 用户反馈（bad case 标注）分布：good/partial/bad + 反馈率
        "feedback": {
            "good": feedback_counter.get("good", 0),
            "partial": feedback_counter.get("partial", 0),
            "bad": feedback_counter.get("bad", 0),
            "total": len(fb_rows),
            # 有反馈的提问 / 完成的分析轮（反馈是主动行为，反馈率低属正常）
            "feedback_rate": round(len(fb_rows) / analysis_done, 4)
            if analysis_done else None,
        },
        # 隐式信号：疑似换措辞重问（同会话相邻提问相似度超阈值）。
        # 只作辅助证据与趋势观察，不参与评分口径（业界纪律：隐式信号不落硬标签）
        "rephrase": {
            "count": rephrase_total,
            "rate": round(rephrase_total / analysis_done, 4)
            if analysis_done else None,
        },
        "trend": trend,
        "top_projects": [
            {"name": name, "count": count}
            for name, count in per_project.most_common(8)
        ],
    }
