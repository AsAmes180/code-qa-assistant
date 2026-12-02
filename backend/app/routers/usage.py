"""用量统计：只读用量台账 token_usages，三个接口全部无副作用。

权限模型（用户确认稿）：
- user        → 只能看自己（user_id 参数被强制覆盖为当前用户）；
- admin       → 自己 + 所有 role='user' 的账号；可看全局 Embedding 用量；
- super_admin → 自己 + 所有 admin / user 的账号；可看全局 Embedding 用量；
- 核心规则一句话：**只能看角色严格低于自己的人**，同级与上级不可见。

口径（与用户逐条确认）：
- done 与 failed 都计入（失败前跑掉的十几轮是真金白银）；
- source='test'（测试集跑批）默认排除，管理员可勾选「含测试跑批」；
- kind='embedding'（向量调用）默认排除，仅 admin+ 可开启，且不受
  「查看某个用户」筛选影响——构建是全局行为，归属触发人/系统；
- 纯计数，不算钱、不采集任何厂商缓存字段（口径与供应商解耦的既定约束）。

时区：created_at 存 UTC。按天分桶用 tz_offset（分钟，本地 = UTC + offset），
否则 GMT+8 用户晚上 8 点后的消耗会被记到「次日」。
"""
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from ..database import get_db
from ..deps import get_current_user
from ..models import TokenLedger, User
from ..timeutil import to_iso_utc

router = APIRouter(prefix="/usage", tags=["usage"])

_ROLE_ORDER = {"user": 0, "admin": 1, "super_admin": 2}

# 明细列表的单页上限（防止一次拉爆）
_MAX_PAGE_SIZE = 100


def _resolve_scope_user(db: Session, viewer: User,
                        user_id: int | None) -> tuple[int | None, str]:
    """把 user_id 参数解析成台账过滤条件。返回 (过滤的 user_id, 显示名)。

    - 不传 / 传自己：看自己；
    - 传别人：目标必须存在且角色严格低于 viewer，否则 403/404。
    """
    if user_id is None or user_id == viewer.id:
        return viewer.id, viewer.username
    target = db.get(User, user_id)
    if not target:
        raise HTTPException(status_code=404, detail="目标账号不存在")
    if _ROLE_ORDER.get(target.role, 0) >= _ROLE_ORDER.get(viewer.role, 0):
        raise HTTPException(status_code=403, detail="只能查看角色低于自己的账号")
    return target.id, target.username


def _scope_ids(db: Session, viewer: User, user_id: int | None,
               all_users: bool) -> tuple[list[int] | None, str]:
    """计算「分析用量」的 user_id 过滤集合。

    - all_users=True（仅 admin+）：自己 + 全部角色低于自己的账号——管理员的
      团队总量视图；user 角色传了也按自己处理（前端不渲染该选项，后端兜底）；
    - 指定 user_id：校验后单选；
    - 都不传：自己。
    返回 (user_id 列表或 None=不过滤, 显示名)。
    """
    if all_users and viewer.role in ("admin", "super_admin"):
        ids = [viewer.id]
        viewer_level = _ROLE_ORDER.get(viewer.role, 0)
        for u in db.query(User).filter(User.is_active.is_(True)).all():
            if _ROLE_ORDER.get(u.role, 0) < viewer_level:
                ids.append(u.id)
        return ids, "全部可查看账号"
    uid, name = _resolve_scope_user(db, viewer, user_id)
    return [uid], name


def _can_view_user(viewer: User, target: User) -> bool:
    return (_ROLE_ORDER.get(target.role, 0)
            < _ROLE_ORDER.get(viewer.role, 0))


@router.get("/viewable-users")
def viewable_users(db: Session = Depends(get_db),
                   user: User = Depends(get_current_user)):
    """我可以查看哪些账号的用量（前端下拉；普通用户返回空列表）。"""
    rows = db.query(User).filter(User.is_active.is_(True)).all()
    items = [
        {"id": u.id, "username": u.username, "role": u.role}
        for u in rows if _can_view_user(user, u)
    ]
    items.sort(key=lambda x: x["username"])
    return {"items": items}


def _parse_range(start: str | None, end: str | None,
                 days: int | None) -> tuple[datetime, datetime]:
    """时间窗解析。start/end 为 ISO UTC（可省日期部分）；都缺省取 days 天。"""
    now = datetime.now(timezone.utc)
    if start:
        s = datetime.fromisoformat(start.replace("Z", "+00:00"))
        if s.tzinfo is None:
            s = s.replace(tzinfo=timezone.utc)
    else:
        s = now - timedelta(days=max(1, min(days or 30, 365)))
    if end:
        e = datetime.fromisoformat(end.replace("Z", "+00:00"))
        if e.tzinfo is None:
            e = e.replace(tzinfo=timezone.utc)
    else:
        e = now
    if s > e:
        s, e = e, s
    return s, e


def _base_query(db: Session, viewer: User, scope_ids: list[int] | None,
                start: datetime, end: datetime,
                model: str, include_test: bool, include_embedding: bool):
    """按筛选条件构造台账查询。analysis 行受用户筛选；embedding 行是全局的。"""
    q = db.query(TokenLedger).filter(
        TokenLedger.created_at >= start,
        TokenLedger.created_at < end,
    )
    # analysis 行：scope_ids 为 None 表示不过滤（防御值，正常都传列表）
    analysis_q = q.filter(TokenLedger.kind == "analysis")
    if scope_ids:
        analysis_q = analysis_q.filter(TokenLedger.user_id.in_(scope_ids))
    if not include_test:
        # 测试跑批默认排除：普通用户根本没有 test 行，管理员显式开启才计入
        analysis_q = analysis_q.filter(TokenLedger.source != "test")
    if model:
        analysis_q = analysis_q.filter(TokenLedger.model_name == model)
    emb_q = None
    if include_embedding:
        emb_q = q.filter(TokenLedger.kind == "embedding")
        if model:
            emb_q = emb_q.filter(TokenLedger.model_name == model)
    return analysis_q, emb_q


def _sum_rows(rows) -> dict:
    prompt = sum(r.prompt_tokens or 0 for r in rows)
    completion = sum(r.completion_tokens or 0 for r in rows)
    total = sum(r.tokens_used or 0 for r in rows)
    # 拆分字段缺失（回填的老数据）时兜底：总量优先，拆分相加为 0 则全部记进输入侧展示为 0
    if total and not prompt and not completion:
        prompt, completion = 0, 0
    return {"prompt": prompt, "completion": completion, "total": total}


@router.get("/overview")
def overview(
    start: str | None = None,
    end: str | None = None,
    days: int | None = 30,
    user_id: int | None = None,
    all_users: bool = False,
    model: str = "",
    include_test: bool = False,
    include_embedding: bool = False,
    tz_offset: int = 0,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """用量汇总 + 细分（按模型 / 按天 / Embedding 三行拆分）。

    include_embedding 仅 admin 及以上可传：普通用户带了直接 403，
    前端根本不渲染这个开关，后端再校验一次（前端限制从来不是安全边界）。
    all_users（仅 admin+）：自己 + 全部角色低于自己的账号的合计。
    """
    if include_embedding and user.role not in ("admin", "super_admin"):
        raise HTTPException(status_code=403, detail="Embedding 用量仅管理员可查看")
    scope_ids, scope_name = _scope_ids(db, user, user_id, all_users)
    s, e = _parse_range(start, end, days)

    analysis_q, emb_q = _base_query(
        db, user, scope_ids, s, e, model,
        include_test, include_embedding)
    a_rows = analysis_q.all()
    totals = _sum_rows(a_rows)
    n_done = sum(1 for r in a_rows if r.status == "done")
    n_failed = sum(1 for r in a_rows if r.status == "failed")
    rounds_total = sum(r.rounds_used or 0 for r in a_rows)
    peak = max(a_rows, key=lambda r: r.tokens_used or 0, default=None)

    # 按模型细分（analysis 行）
    by_model: dict[str, dict] = {}
    for r in a_rows:
        m = r.model_name or "（未记录）"
        b = by_model.setdefault(
            m, {"model": m, "questions": 0, "prompt": 0,
                "completion": 0, "total": 0})
        b["questions"] += 1
        b["prompt"] += r.prompt_tokens or 0
        b["completion"] += r.completion_tokens or 0
        b["total"] += r.tokens_used or 0
    model_items = sorted(by_model.values(), key=lambda x: -x["total"])
    for it in model_items:
        it["share"] = round(it["total"] * 100 / totals["total"], 1) \
            if totals["total"] else 0

    # 按天分桶（本地日：local = UTC + tz_offset 分钟）
    off = timedelta(minutes=max(-840, min(840, tz_offset or 0)))
    per_day: dict[str, dict] = {}
    for r in a_rows:
        d = r.created_at
        if d is None:
            continue
        if d.tzinfo is None:
            d = d.replace(tzinfo=timezone.utc)
        day = (d + off).strftime("%Y-%m-%d")
        b = per_day.setdefault(day, {"day": day, "prompt": 0,
                                     "completion": 0, "total": 0,
                                     "questions": 0})
        b["prompt"] += r.prompt_tokens or 0
        b["completion"] += r.completion_tokens or 0
        b["total"] += r.tokens_used or 0
        b["questions"] += 1
    day_items = [per_day[k] for k in sorted(per_day)]

    # Embedding 用量（全局，admin+）：拆「构建 / 检索 query / 总共」三行
    embedding_block = None
    if include_embedding and emb_q is not None:
        e_rows = emb_q.all()
        e_totals = _sum_rows(e_rows)
        groups: dict[str, dict] = {}
        for r in e_rows:
            det = r.detail or "other"
            g = groups.setdefault(
                det, {"detail": det, "calls": 0, "prompt": 0, "total": 0})
            g["calls"] += r.items or 1
            g["prompt"] += r.prompt_tokens or 0
            g["total"] += r.tokens_used or 0
        detail_names = {"build": "索引构建", "query": "检索 query",
                        "rephrase": "重问检测"}
        embedding_block = {
            "totals": e_totals,
            "by_detail": [
                {"detail": d,
                 "name": detail_names.get(d, d),
                 "calls": groups[d]["calls"],
                 "prompt": groups[d]["prompt"],
                 "total": groups[d]["total"]}
                for d in ("build", "query", "rephrase") if d in groups
            ],
            "by_model": sorted(
                ({"model": m, "prompt": v["prompt"], "total": v["total"]}
                 for m, v in _group_embedding_by_model(e_rows).items()),
                key=lambda x: -x["total"]),
        }

    return {
        "scope": {"user_id": scope_ids[0] if scope_ids and len(scope_ids) == 1
                  else None, "username": scope_name},
        "range": {"start": to_iso_utc(s), "end": to_iso_utc(e)},
        "totals": {
            **totals,
            "questions": len(a_rows),
            "done": n_done,
            "failed": n_failed,
            "rounds": rounds_total,
            "avg_per_question": round(totals["total"] / len(a_rows))
            if a_rows else 0,
            "peak": {"tokens": peak.tokens_used or 0,
                     "day": to_iso_utc(peak.created_at)} if peak else None,
        },
        "by_model": model_items,
        "by_day": day_items,
        "embedding": embedding_block,
        "ledger_note": "用量来自消耗即落账的台账；"
                       "删除提问/会话/项目不影响已记录的用量。"
                       + ("Embedding 用量自台账上线起记录，此前无历史数据。"
                          if include_embedding else ""),
    }


def _group_embedding_by_model(rows) -> dict:
    out: dict[str, dict] = {}
    for r in rows:
        m = r.model_name or "（未记录）"
        b = out.setdefault(m, {"model": m, "prompt": 0, "total": 0})
        b["prompt"] += r.prompt_tokens or 0
        b["total"] += r.tokens_used or 0
    return out


@router.get("/projects")
def project_options(db: Session = Depends(get_db),
                    user: User = Depends(get_current_user)):
    """明细列表的项目筛选下拉（从台账快照取，项目删除后仍在）。"""
    scope_ids, _ = _scope_ids(db, user, None, False)
    rows = (
        db.query(TokenLedger.project_id, TokenLedger.project_name)
        .filter(TokenLedger.kind == "analysis",
                TokenLedger.user_id.in_(scope_ids),
                TokenLedger.project_id.isnot(None))
        .distinct().all()
    )
    return {"items": [{"id": pid, "name": name or f"项目{pid}"}
                      for pid, name in rows]}


@router.get("/questions")
def usage_questions(
    start: str | None = None,
    end: str | None = None,
    days: int | None = 30,
    user_id: int | None = None,
    all_users: bool = False,
    model: str = "",
    project_id: int | None = None,
    include_test: bool = False,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=_MAX_PAGE_SIZE),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """明细列表（分页）：台账里的 analysis 行，含已删除提问的快照。"""
    scope_ids, scope_name = _scope_ids(db, user, user_id, all_users)
    s, e = _parse_range(start, end, days)
    q = db.query(TokenLedger).filter(
        TokenLedger.kind == "analysis",
        TokenLedger.created_at >= s,
        TokenLedger.created_at < e,
    )
    if scope_ids:
        q = q.filter(TokenLedger.user_id.in_(scope_ids))
    if not include_test:
        q = q.filter(TokenLedger.source != "test")
    if model:
        q = q.filter(TokenLedger.model_name == model)
    if project_id:
        q = q.filter(TokenLedger.project_id == project_id)
    total = q.count()
    rows = (q.order_by(TokenLedger.created_at.desc())
            .offset((page - 1) * page_size).limit(page_size).all())
    return {
        "items": [
            {
                "id": r.id,
                "question_id": r.question_id,
                "conversation_id": r.conversation_id,
                # 提问可能已删除：content_excerpt 是落账时的快照，仍然可读
                "excerpt": r.content_excerpt,
                "project_name": r.project_name,
                "model_name": r.model_name,
                "thinking": r.thinking,
                "status": r.status,
                "source": r.source,
                "rounds": r.rounds_used,
                "prompt_tokens": r.prompt_tokens,
                "completion_tokens": r.completion_tokens,
                "tokens_used": r.tokens_used,
                "created_at": to_iso_utc(r.created_at),
            }
            for r in rows
        ],
        "total": total,
        "page": page,
        "page_size": page_size,
        "scope": {"user_id": scope_ids[0] if scope_ids and len(scope_ids) == 1
                  else None, "username": scope_name},
    }
