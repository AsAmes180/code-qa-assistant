"""多轮会话：同一产品/项目/分支上的连续追问。

设计要点（见设计文档 §2.4 / §2.6）：
- 会话冻结首轮提问时的 base_commit，会话内所有轮次与重读共用同一代码版本；
- 追问复用 questions 表（conversation_id + seq），分析进度 / SSE / 结论展示
  与单轮提问完全一致，前端无需第二套轮询逻辑；
- 追问必须串行：上一轮还在分析中时不允许发起下一轮（历史结论要作为上下文）。
"""
import json
from datetime import datetime, timezone

from sqlalchemy import func

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
from sqlalchemy.orm import Session

from ..database import get_db
from ..deps import get_current_user, user_has_product_access
from ..models import (
    Branch,
    Conversation,
    LlmConfig,
    Product,
    Project,
    Question,
    QuestionFeedback,
    User,
)
from ..services import git_service
from ..schemas import AttachmentOut, ConversationCreateIn, ConversationSettingsIn, FollowupIn
from ..services import scheduler
from ..services.llm_service import normalize_thinking, resolve_runtime
from ..tasks import enqueue_analysis
from .attachments import MAX_PER_QUESTION, _path_for, delete_attachments
from ..timeutil import to_iso_utc
from .questions import _drop_progress, _to_out

router = APIRouter(prefix="/conversations", tags=["conversations"])


def _model_fields(
    db: Session, llm_config_id: int | None, thinking: str,
) -> tuple[int | None, str, str]:
    """把提问级模型选择解析成落库字段：(配置 id, 模型名, 思考程度)。

    配置不存在/已被删除时回落默认配置，保证历史会话可重试；
    模型名冗余落库，管理员日后改配置也能回溯当时用的是哪个模型。
    """
    rt = resolve_runtime(db, llm_config_id, thinking)
    if rt is None:
        return None, "", normalize_thinking(thinking)
    return rt.config_id, rt.model, rt.thinking


def _check_attachments(items: list[AttachmentOut]) -> str | None:
    """校验本轮截图：数量上限 + 文件确实存在（防止前端随便填 id）。"""
    if len(items) > MAX_PER_QUESTION:
        raise HTTPException(
            status_code=400, detail=f"单次最多附 {MAX_PER_QUESTION} 张截图"
        )
    for a in items:
        if not _path_for(a.id):
            raise HTTPException(status_code=400, detail="截图已失效，请重新上传")
    if not items:
        return None
    return json.dumps([a.model_dump() for a in items], ensure_ascii=False)


def _conv_out(db: Session, c: Conversation) -> dict:
    qs = (
        db.query(Question)
        .filter(Question.conversation_id == c.id)
        .order_by(Question.seq)
        .all()
    )
    return {
        "id": c.id,
        "product_id": c.product_id,
        "project_id": c.project_id,
        "branch": c.branch,
        "base_commit": c.base_commit,
        "title": c.title,
        "question_count": len(qs),
        "tokens_used": sum(q.tokens_used or 0 for q in qs),
        "thinking": normalize_thinking(c.thinking),
        "llm_config_id": c.llm_config_id,
        "active": any(q.status in ("queued", "running") for q in qs),
        "created_at": to_iso_utc(c.created_at),
        "updated_at": to_iso_utc(c.updated_at),
        "product_name": (db.get(Product, c.product_id).name if c.product_id else ""),
        "project_name": (db.get(Project, c.project_id).name if c.project_id else ""),
    }


def _check_daily_quota(db: Session, user: User) -> None:
    """每日提问配额（system_settings.daily_question_limit，0 = 不限）。"""
    raw = scheduler.get_setting(db, "daily_question_limit", "0")
    try:
        limit = int(raw)
    except ValueError:
        limit = 0
    if limit <= 0:
        return
    start = datetime.now(timezone.utc).replace(
        hour=0, minute=0, second=0, microsecond=0
    ).replace(tzinfo=None)  # 库内时间为 naive UTC
    used = (
        db.query(func.count(Question.id))
        .filter(
            Question.user_id == user.id,
            Question.created_at >= start,
            # 测试集跑批生成的提问不算用户配额
            Question.source != "test",
        )
        .scalar()
        or 0
    )
    if used >= limit:
        raise HTTPException(
            status_code=429,
            detail=f"已达今日提问上限（{limit} 条 / 天），请明天再试或联系管理员调整",
        )


def _get_conv_or_403(db: Session, conv_id: int, user: User) -> Conversation:
    c = db.get(Conversation, conv_id)
    if not c:
        raise HTTPException(status_code=404, detail="会话不存在")
    if user.role == "user" and c.user_id != user.id:
        raise HTTPException(status_code=403, detail="无权访问该会话")
    return c


# 新建会话 + 首轮提问：校验产品权限 → 校验项目归属 → 校验分支存在 → 配额 →
# 冻结 base_commit（首轮时的分支 head）→ 建会话与第 1 轮提问 → 入队分析。
@router.post("", status_code=201)
def create_conversation(
    body: ConversationCreateIn,
    background: BackgroundTasks,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """创建会话并发起首轮提问（聊天页「新建会话」入口）。"""
    if not user_has_product_access(db, user, body.product_id):
        raise HTTPException(status_code=403, detail="没有该产品的访问权限")
    project = db.get(Project, body.project_id)
    if not project or project.product_id != body.product_id:
        raise HTTPException(status_code=404, detail="项目不存在或不属于该产品")
    branch = (
        db.query(Branch).filter_by(project_id=project.id, name=body.branch).first()
    )
    if not branch:
        raise HTTPException(status_code=400, detail="分支不存在，请先同步仓库后刷新分支列表")

    content = body.content.strip()
    if not content and not body.attachments:
        raise HTTPException(status_code=400, detail="请描述问题或上传截图")
    _check_daily_quota(db, user)
    attachments_json = _check_attachments(body.attachments)
    cfg_id, model_name, thinking = _model_fields(db, body.llm_config_id, body.thinking)
    conv = Conversation(
        user_id=user.id,
        product_id=body.product_id,
        project_id=project.id,
        branch=body.branch,
        # 冻结「此刻」的分支 head，而不是分支表的 head_commit：
        # 后者是上次同步时的快照，可能比镜像里的真实 head 旧（前端不一定先调
        # ensure-sync）。取不到就退回快照值，宁可冻得旧一点也不要让创建失败。
        base_commit=git_service.resolve_branch_commit(
            project, body.branch, branch.head_commit
        ),
        title=content[:120] or f"截图提问：{body.attachments[0].name}",
        thinking=thinking,
        llm_config_id=cfg_id,
    )
    db.add(conv)
    db.flush()  # 会话先落库拿到 id，保证后续查询可见（autoflush=False）
    q = Question(
        user_id=user.id,
        product_id=conv.product_id,
        project_id=conv.project_id,
        branch=conv.branch,
        base_commit=conv.base_commit,
        conversation_id=conv.id,
        seq=1,
        content=content,
        attachments=attachments_json,
        llm_config_id=cfg_id,
        model_name=model_name,
        thinking=thinking,
        status="queued",
    )
    db.add(q)
    db.commit()
    enqueue_analysis(q.id, background)
    out = _conv_out(db, conv)
    out["first_question_id"] = q.id
    return out


# 会话列表：普通用户只看自己的；带 question_count / tokens_used / active 聚合值，
# active 用于在列表上显示「分析中」并让前端决定是否轮询。
@router.get("")
def list_conversations(
    page: int = 1,
    page_size: int = 20,
    keyword: str = "",
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """我的会话列表（管理员可见全部），最新的在前；支持按提问内容检索与分页。"""
    page = max(1, page)
    page_size = min(max(1, page_size), 50)
    query = db.query(Conversation)
    if user.role == "user":
        query = query.filter(Conversation.user_id == user.id)
    kw = keyword.strip()
    if kw:
        # 按会话内任意一轮的提问内容检索（标题只取首轮，覆盖面太窄）
        like = f"%{kw}%"
        query = (
            query.join(Question, Question.conversation_id == Conversation.id)
            .filter(Question.content.ilike(like))
            .distinct()
        )
    query = query.order_by(Conversation.id.desc())
    total = query.count()
    rows = query.offset((page - 1) * page_size).limit(page_size).all()
    return {
        "items": [_conv_out(db, c) for c in rows],
        "total": total,
        "page": page,
        "page_size": page_size,
    }


@router.get("/{conv_id}")
def get_conversation(
    conv_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """会话详情：会话信息 + 全部轮次（含结论摘要）。"""
    c = _get_conv_or_403(db, conv_id, user)
    qs = (
        db.query(Question)
        .filter(Question.conversation_id == conv_id)
        .order_by(Question.seq)
        .all()
    )
    out = _conv_out(db, c)
    # 聊天流渲染需要每轮的完整结论与过程快照（点状态行回看分析过程），一并返回
    out["questions"] = [
        _to_out(db, q, include_answer=True, include_progress=True) for q in qs
    ]
    return out


# 追问：核心约束是「上一轮必须已结束」（历史结论要作为上下文），否则 409/400；
# seq = 当前最大 seq + 1，与首轮共用同一套 SSE 与分析流程。
@router.post("/followup", status_code=201)
def followup(
    body: FollowupIn,
    background: BackgroundTasks,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """基于某条提问发起追问；若该提问尚无会话，自动创建会话并把它编为第 1 轮。"""
    q = db.get(Question, body.question_id)
    if not q:
        raise HTTPException(status_code=404, detail="提问不存在")
    if user.role == "user" and q.user_id != user.id:
        raise HTTPException(status_code=403, detail="无权在该提问下追问")
    if q.status != "done":
        raise HTTPException(status_code=400, detail="该提问尚未完成分析，暂不能追问")
    if not user_has_product_access(db, user, q.product_id):
        raise HTTPException(status_code=403, detail="没有该产品的访问权限")
    _check_daily_quota(db, user)

    if q.conversation_id:
        conv = db.get(Conversation, q.conversation_id)
        if not conv:
            raise HTTPException(status_code=404, detail="会话不存在")
    else:
        # 单轮提问升格为会话首轮
        conv = Conversation(
            user_id=q.user_id,
            product_id=q.product_id,
            project_id=q.project_id,
            branch=q.branch,
            base_commit=q.base_commit,
            title=q.content.strip()[:120] or "截图提问",
            thinking=normalize_thinking(q.thinking),
        )
        db.add(conv)
        db.flush()
        q.conversation_id = conv.id
        q.seq = 1
        # SessionLocal 配置为 autoflush=False：升格首轮的变更必须显式落库，
        # 否则下面的 running / max_seq 查询看不到，seq 会算错
        db.flush()

    running = (
        db.query(Question)
        .filter(
            Question.conversation_id == conv.id,
            Question.status.in_(("queued", "running")),
        )
        .count()
    )
    if running:
        raise HTTPException(
            status_code=400, detail="会话中还有分析未完成，请等待结束后再追问"
        )

    content = body.content.strip()
    if not content and not body.attachments:
        raise HTTPException(status_code=400, detail="请描述问题或上传截图")
    attachments_json = _check_attachments(body.attachments)
    cfg_id, model_name, thinking = _model_fields(db, body.llm_config_id, body.thinking)
    # 会话记住本轮档位与模型：下次（含换设备）打开该会话默认沿用
    conv.thinking = thinking
    conv.llm_config_id = cfg_id

    max_seq = (
        db.query(Question)
        .filter(Question.conversation_id == conv.id)
        .order_by(Question.seq.desc())
        .first()
    )
    nq = Question(
        user_id=q.user_id,
        product_id=conv.product_id,
        project_id=conv.project_id,
        branch=conv.branch,
        base_commit=conv.base_commit,  # 会话冻结首轮 commit，保证可复现
        conversation_id=conv.id,
        seq=(max_seq.seq if max_seq and max_seq.seq else 0) + 1,
        content=content,
        attachments=attachments_json,
        llm_config_id=cfg_id,
        model_name=model_name,
        thinking=thinking,
        status="queued",
    )
    db.add(nq)
    db.commit()
    enqueue_analysis(nq.id, background)
    return _to_out(db, nq)


def _get_own_conv(db: Session, conv_id: int, user: User) -> Conversation:
    """会话设置的写接口：只允许会话拥有者改（管理员看他人会话不代改）。"""
    c = _get_conv_or_403(db, conv_id, user)
    if c.user_id != user.id:
        raise HTTPException(status_code=403, detail="只能修改自己会话的设置")
    return c


# 会话级模型/档位的即时保存：用户只改了下拉、还没发消息也要记住，
# 换设备打开会话时据此恢复。字段级更新（省略 = 不改）。
@router.patch("/{conv_id}/settings")
def update_conversation_settings(
    conv_id: int,
    body: ConversationSettingsIn,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """会话级模型 / 思考档位的即时保存（用户改了下拉、还没发消息的场景）。

    一个接口管两个下拉：只更新请求里出现的字段（`model_fields_set` 判定），
    所以「只改了档位」的请求不会顺手把模型清掉，两个下拉各发各的也不会互相覆盖。

    只影响「下次进入该会话时下拉默认选中谁」以及后续轮次；已完成的轮次
    各自记录了当时的配置文件与档位（questions.llm_config_id / thinking）。
    """
    c = _get_own_conv(db, conv_id, user)
    fields = body.model_fields_set
    if not fields:
        raise HTTPException(status_code=400, detail="没有需要更新的设置项")

    if "thinking" in fields:
        c.thinking = normalize_thinking(body.thinking)
    if "llm_config_id" in fields:
        cfg_id = body.llm_config_id
        if cfg_id is not None and db.get(LlmConfig, cfg_id) is None:
            raise HTTPException(
                status_code=400, detail="模型配置不存在，可能已被管理员删除"
            )
        c.llm_config_id = cfg_id

    db.commit()
    return {
        "ok": True,
        "thinking": normalize_thinking(c.thinking),
        "llm_config_id": c.llm_config_id,
    }


# 删除会话：连同其下所有轮次与截图文件一起清理（截图不清理会一直占磁盘）。
@router.delete("/{conv_id}")
def delete_conversation(
    conv_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """删除会话及其全部轮次；有分析进行中时拒绝。"""
    c = _get_conv_or_403(db, conv_id, user)
    qs = db.query(Question).filter(Question.conversation_id == conv_id).all()
    if any(q.status in ("queued", "running") for q in qs):
        raise HTTPException(
            status_code=400, detail="会话中还有分析未完成，请等待结束后再删除"
        )
    attachment_ids: list[str] = []
    for q in qs:
        if q.attachments:
            try:
                attachment_ids += [a["id"] for a in json.loads(q.attachments)]
            except Exception:  # noqa: BLE001
                pass

    # 删除顺序必须显式写成「反馈 → 提问 → 会话」，不能只靠 db.delete()。
    # 原因：Question / Conversation / QuestionFeedback 之间没有配 relationship()
    #（外键只写在列上），SQLAlchemy 的工作单元因此不知道表间依赖，flush 时按
    # 表名字母序发 DELETE——conversations 排在 questions 前面，PostgreSQL 立即
    # 校验外键 → ForeignKeyViolation。SQLite 默认不开外键校验，所以本地演示库
    # 一直发现不了，只在生产（PG）暴露。
    # 用查询级批量 delete（立即执行）先把子表清干净，再删会话，顺序就确定了。
    question_ids = [q.id for q in qs]
    if question_ids:
        db.query(QuestionFeedback).filter(
            QuestionFeedback.question_id.in_(question_ids)
        ).delete(synchronize_session=False)
        db.query(Question).filter(Question.conversation_id == conv_id).delete(
            synchronize_session=False
        )
    db.delete(c)
    db.commit()
    # 用事先收集的 id：commit 后会话内的对象已过期，再访问 q.id 会触发
    # ObjectDeletedError（行已经不在了）
    for qid in question_ids:
        _drop_progress(qid)
    # 截图文件一并清理，避免孤儿文件长期占盘
    delete_attachments(attachment_ids)
    return {"ok": True, "deleted_questions": len(question_ids)}
