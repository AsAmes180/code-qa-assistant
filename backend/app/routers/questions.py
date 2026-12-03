# 提问接口 + 分析进度推送（SSE）。
#
# 这里承担三件事：
# 1) 后台分析的执行体 _run_analysis：改状态、装配上下文、调 analyzer、落库结论；
# 2) 进度事件总线（进程内 dict）：分析线程往里 push，SSE 接口从里 poll；
# 3) 面向用户的 CRUD：列表 / 详情 / 删除 / 取消 / 重试。
#
# 事件类型约定（前端按 type 分支渲染）：
#   info    普通提示（模型选择、截图携带、格式重试…）
#   round   第 n 轮开始：模型思路 + 计划调用的工具 + 累计 token
#   tool    某个工具执行完：参数摘要 + 结果摘要 + 累计 token
#   delta   结论正文的流式片段（前端拼接渲染）
#   end     终态：done / failed（带 error 与 token 总数）
#
# 注意：事件总线是**进程内存**的，多 worker 部署时「跑分析的进程」必须与「推流的连接」
# 是同一个进程，否则前端收不到进度（这是换 Celery + Redis 前的能力边界）。

import asyncio
import base64
import json
import threading
import time
from datetime import datetime, timezone

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session

from ..config import settings
from ..database import SessionLocal, get_db
from ..deps import get_current_user
from ..models import Product, Project, Question, QuestionFeedback, User
from ..schemas import AnswerOut, BulkIdsIn, FeedbackIn, FeedbackOut
from ..tasks import enqueue_analysis
from ..services import usage_ledger
from ..services.quality_signals import detect_rephrase
from ..services.llm_service import THINKING_LABELS, normalize_thinking, resolve_runtime
from ..services.analyzer import AnalysisError, analyze_question
from ..services.sanitize import sanitize_error
from ..timeutil import to_iso_utc
from .attachments import delete_attachments, ids_from_json

router = APIRouter(prefix="/questions", tags=["questions"])

# 进度事件总线（内存）：question_id -> 事件列表。
# 事件量小（每轮几条 + 限流后的文本增量），进程内单例即可。
#
# 事件推送用「push 唤醒」而不是轮询：
# - 每个 SSE 连接在 _waiters 里登记 (事件循环, asyncio.Event)；
# - _push_event 追加事件后用 loop.call_soon_threadsafe 置位，连接立刻醒来读；
# - 唤醒只带信号不带数据，事件本身仍按下标从列表读 —— 天然去重、不怕乱序，
#   也不需要在事件里塞序号字段（那会污染返回给前端的 JSON）。
# 空闲时 N 条连接的 CPU 与 DB 查询都归零（轮询实现每条连接 10 次/秒）。
_progress_lock = threading.Lock()
_progress: dict[int, list[dict]] = {}
# 每轮分析的代号：重试复用同一个 question_id 时 +1，SSE 端靠它重置读取下标
_progress_gen: dict[int, int] = {}
# question_id -> {(event_loop, asyncio.Event)}；由 _progress_lock 一并保护
_waiters: dict[int, set[tuple]] = {}
_MAX_EVENTS = 1000

# 任务取消登记：登记后分析在下一个 Agent 轮次边界停止（排队中则启动时直接放弃）
_cancel_lock = threading.Lock()
_cancel_requested: set[int] = set()

# 提问分析并发闸门：inline 模式下 BackgroundTasks 来多少跑多少，高峰期多个用户
# 同时提问会并发打满 LLM API（限流/超时连环失败，还挤占索引构建的 CPU）。
# 用进程内计数器限制「同时运行的分析数」，超出的在 queued 状态排队等待——
# 前端本来就把 queued 显示为「排队中」，无需额外 UI。
# 注意：切到 celery 多 worker 后，这个计数器只对单 worker 进程有效；
# 届时应按 worker 并发数 × 每并发上限整体评估，或改为 Redis 信号量。
_analysis_lock = threading.Lock()
_analysis_running: set[int] = set()
DEFAULT_ANALYSIS_MAX_CONCURRENT = 2
_SLOT_POLL_SECONDS = 1.0
_SLOT_WAIT_SECONDS = 600  # 排队上限 10 分钟，超时按失败落库，避免无限积压


def _analysis_limit(db: Session) -> int:
    from ..services.scheduler import get_setting

    try:
        return max(1, int(str(
            get_setting(db, "analysis_max_concurrent",
                        str(DEFAULT_ANALYSIS_MAX_CONCURRENT)) or ""
        ).strip()))
    except (TypeError, ValueError):
        return DEFAULT_ANALYSIS_MAX_CONCURRENT


def _fail_as(db: Session, question_id: int, q: Question, error: str) -> None:
    """排队期间终态（取消/超时）：落库 + 推送 end 事件，与正常失败路径一致。"""
    q.status = "failed"
    q.error = error
    q.finished_at = datetime.now(timezone.utc)
    db.commit()
    _push_event(question_id, {"type": "end", "status": "failed", "error": error})


def _wait_for_slot(db: Session, question_id: int, q: Question) -> bool:
    """等到空闲分析槽位才返回 True；排队超时或用户取消时返回 False（已落库失败）。

    放在置 running 之前：排队期间 status 保持 queued，
    取消/删除等依赖 queued/running 状态的接口行为不变。
    """
    limit = _analysis_limit(db)
    deadline = time.monotonic() + _SLOT_WAIT_SECONDS
    notified = False
    while True:
        with _cancel_lock:
            cancelled = question_id in _cancel_requested
        if cancelled:
            _fail_as(db, question_id, q, "分析已被用户取消")
            return False
        with _analysis_lock:
            if len(_analysis_running) < limit:
                _analysis_running.add(question_id)
                return True
        if not notified:
            _push_event(question_id, {
                "type": "info",
                "text": f"已有 {limit} 个分析在运行，本提问进入排队（上限可在系统设置调整）",
            })
            notified = True
        if time.monotonic() >= deadline:
            _fail_as(db, question_id, q,
                     f"排队超过 {_SLOT_WAIT_SECONDS // 60} 分钟仍未获得执行机会，请稍后重试")
            return False
        time.sleep(_SLOT_POLL_SECONDS)


def request_cancel(question_id: int) -> None:
    with _cancel_lock:
        _cancel_requested.add(question_id)


def _cancel_check(question_id: int):
    return lambda: question_id in _cancel_requested


def _reset_progress(question_id: int) -> None:
    """新一轮分析开始：清空事件并把代号 +1（SSE 端看到代号变化会重置下标）。"""
    with _progress_lock:
        _progress[question_id] = []
        _progress_gen[question_id] = _progress_gen.get(question_id, 0) + 1


# 追加事件并唤醒正在等它的 SSE 连接。超过 _MAX_EVENTS 后静默丢弃新事件而不是报错——
# 极端情况下宁可少推几条过程，也不能因为事件太多把分析线程搞挂。
def _push_event(question_id: int, ev: dict) -> None:
    with _progress_lock:
        lst = _progress.setdefault(question_id, [])
        if len(lst) >= _MAX_EVENTS:
            return
        lst.append(ev)
        waiters = list(_waiters.get(question_id, ()))
    # call_soon_threadsafe 会把回调排进事件循环：必须在锁外调用，
    # 否则循环一旦卡住，持锁的分析线程会跟着一起卡死。
    for loop, wake in waiters:
        try:
            loop.call_soon_threadsafe(wake.set)
        except RuntimeError:
            pass  # 事件循环已关闭（连接刚断开），忽略即可


def _register_waiter(question_id: int, waiter: tuple) -> None:
    with _progress_lock:
        _waiters.setdefault(question_id, set()).add(waiter)


def _unregister_waiter(question_id: int, waiter: tuple) -> None:
    with _progress_lock:
        bucket = _waiters.get(question_id)
        if bucket:
            bucket.discard(waiter)
            if not bucket:
                _waiters.pop(question_id, None)


def _events_since(question_id: int, last: int) -> tuple[int, list[tuple[int, dict]]]:
    """取下标大于 last 的事件（连同当前轮代号）。下标就是事件在列表里的位置。"""
    with _progress_lock:
        lst = _progress.get(question_id, [])
        gen = _progress_gen.get(question_id, 0)
        start = max(last + 1, 0)
        return gen, list(enumerate(lst[start:], start))


def _snapshot_events(question_id: int) -> list[dict]:
    """取可回看的过程事件（排除流式碎片与终态标记）。"""
    with _progress_lock:
        return [
            ev for ev in _progress.get(question_id, [])
            if ev.get("type") not in ("delta", "end")
        ]


# 每轮分析的序号：用于「延迟清理」时判断这一轮是否已经过时。
# 重试会复用同一个 question_id，若不校验序号，上一轮排的定时清理
# 可能把新一轮刚写入的事件删掉。
_run_seq_lock = threading.Lock()
_run_seq: dict[int, int] = {}


def _bump_run(question_id: int) -> int:
    with _run_seq_lock:
        _run_seq[question_id] = _run_seq.get(question_id, 0) + 1
        return _run_seq[question_id]


def _drop_progress_later(question_id: int, run: int) -> None:
    with _run_seq_lock:
        if _run_seq.get(question_id) != run:
            return  # 期间已开始新一轮分析，别误删
        _run_seq.pop(question_id, None)
    _drop_progress(question_id)


def _parse_attachments(q: Question) -> list[dict]:
    """解析本轮的截图元数据（历史轮次只用于回看，不会重新传给模型）。"""
    if not q.attachments:
        return []
    try:
        data = json.loads(q.attachments)
    except Exception:  # noqa: BLE001
        return []
    return data if isinstance(data, list) else []


def _load_images(q: Question) -> tuple[list[str], list[str]]:
    """把本轮截图读成 data URI 供视觉模型使用。

    返回 (data_uris, 缺失的附件名)。图片不进多轮历史，只随当前这一轮传递。
    """
    from ..config import UPLOADS_DIR

    uris: list[str] = []
    missing: list[str] = []
    for item in _parse_attachments(q):
        aid = str(item.get("id") or "")
        path = next(iter(UPLOADS_DIR.glob(f"{aid}.*")), None) if aid else None
        if not path:
            missing.append(str(item.get("name") or aid))
            continue
        try:
            raw = path.read_bytes()
        except OSError:
            missing.append(str(item.get("name") or aid))
            continue
        mime = item.get("mime") or "image/png"
        uris.append(f"data:{mime};base64," + base64.b64encode(raw).decode())
    return uris, missing


def _to_out(
    db: Session, q: Question, include_answer: bool = True,
    include_progress: bool = False,
) -> dict:
    d = {
        "id": q.id,
        "product_id": q.product_id,
        "project_id": q.project_id,
        "branch": q.branch,
        "base_commit": q.base_commit,
        "conversation_id": q.conversation_id,
        "seq": q.seq or 1,
        "content": q.content,
        "attachments": _parse_attachments(q),
        "llm_config_id": q.llm_config_id,
        "model_name": q.model_name or "",
        "thinking": q.thinking or "",
        "status": q.status,
        "error": q.error,
        "tokens_used": q.tokens_used,
        # 输入/输出拆分 + 轮数上限：前端用来提示「被轮数截断，可继续深挖」
        "prompt_tokens": q.prompt_tokens or 0,
        "completion_tokens": q.completion_tokens or 0,
        "rounds_used": q.rounds_used,
        "round_limit": q.round_limit or 0,
        "source": q.source or "normal",
        "created_at": to_iso_utc(q.created_at),
        "finished_at": to_iso_utc(q.finished_at),
        "product_name": (db.get(Product, q.product_id).name if q.product_id else ""),
        "project_name": (db.get(Project, q.project_id).name if q.project_id else ""),
        "username": (db.get(User, q.user_id).username if q.user_id else ""),
        "answer": None,
        "progress": [],
    }
    if include_progress and q.progress_json:
        try:
            d["progress"] = json.loads(q.progress_json)
        except Exception:  # noqa: BLE001
            d["progress"] = []
    if include_answer and q.answer_json:
        try:
            d["answer"] = AnswerOut.model_validate(json.loads(q.answer_json)).model_dump(mode="json")
        except Exception:  # noqa: BLE001
            d["answer"] = None
    return d


def _conversation_history(db: Session, q: Question) -> list[dict]:
    """多轮会话：收集同会话内此前已完成轮次的结论，供上下文压缩。

    只有结论进入历史（摘要 + 代码位置引用），工具输出永不跨轮携带。
    """
    if not q.conversation_id:
        return []
    prior = (
        db.query(Question)
        .filter(
            Question.conversation_id == q.conversation_id,
            Question.seq < (q.seq or 1),
            Question.status == "done",
        )
        .order_by(Question.seq)
        .all()
    )
    history: list[dict] = []
    for p in prior:
        try:
            ans = json.loads(p.answer_json) if p.answer_json else None
        except Exception:  # noqa: BLE001
            ans = None
        history.append({"content": p.content, "answer": ans})
    return history


# 后台分析执行体（BackgroundTasks 或 Celery 调用）。注意几点：
# - 自己开 Session：后台线程不能复用请求的 db 会话；
# - 先判 status == queued：防止重复投递导致同一轮跑两次；
# - 用实际生效的模型/档位回写 questions 行，保证「记录里写的」就是「当时用的」；
# - 结论与过程快照一起落库，页面刷新后仍能回看。
def _last_event_tokens(question_id: int) -> int:
    """异常路径的用量兜底：进度事件里每轮都带累计 token，取最后一个非零值。

    analyze_question 异常退出时拿不到返回值，但已跑轮次的消耗是既成事实——
    从事件流里取最后的累计值记账（宁可少记，不漏记到零）。
    """
    tokens = 0
    for ev in _snapshot_events(question_id):
        t = ev.get("tokens") or 0
        if t > tokens:
            tokens = t
    return tokens


def _record_question_usage(db: Session, q: Question, *, usage=None,
                           tokens: int = 0, rounds: int = 0,
                           status: str, round_limit: int = 0) -> None:
    """把本轮分析的消耗写进用量台账。

    usage 是 analyzer 返回的 TokenUsage（正常路径）；异常路径只有事件流里的
    累计 tokens（拆分不可得，记 0、总量取累计值）。embedding/query 单独一行
    ——查询向量化用的是 embedding 模型，与对话模型分账。

    任何异常都吞掉：台账是统计用途，绝不能影响分析主流程的收尾。
    """
    try:
        if (usage is None or usage.total <= 0) and tokens <= 0:
            return  # 没有真实消耗（如配置缺失直接失败），不记空账
        user = db.get(User, q.user_id) if q.user_id else None
        project_name = ""
        if q.project_id:
            p = db.get(Project, q.project_id)
            project_name = p.name if p else ""
        if usage is not None and usage.total > 0:
            usage_ledger.record_analysis(
                user_id=q.user_id, username=user.username if user else "",
                model_name=q.model_name or "", thinking=q.thinking or "",
                prompt=usage.prompt, completion=usage.completion,
                tokens=usage.total, rounds=rounds, status=status,
                source=q.source or "normal", question_id=q.id,
                conversation_id=q.conversation_id, project_id=q.project_id,
                project_name=project_name, content_excerpt=q.content or "",
            )
        elif tokens > 0:
            usage_ledger.record_analysis(
                user_id=q.user_id, username=user.username if user else "",
                model_name=q.model_name or "", thinking=q.thinking or "",
                prompt=0, completion=0, tokens=tokens, rounds=rounds,
                status=status, source=q.source or "normal", question_id=q.id,
                conversation_id=q.conversation_id, project_id=q.project_id,
                project_name=project_name, content_excerpt=q.content or "",
            )
        # 语义检索的查询向量化用量：同一轮提问可能检索多次，合并成一行
        if usage is not None and usage.embedding > 0:
            usage_ledger.record_embedding(
                detail="query", user_id=q.user_id,
                username=user.username if user else "",
                model_name=getattr(usage, "embedding_model", ""),
                prompt=usage.embedding, completion=0,
                status="ok", project_id=q.project_id,
                project_name=project_name,
                items=getattr(usage, "embedding_calls", 0) or 1,
            )
    except Exception:  # noqa: BLE001
        import logging

        logging.getLogger(__name__).warning(
            "question %s 用量落账失败（不影响分析结果）", q.id, exc_info=True)


def _ensure_repo_synced(question_id: int, db, project) -> None:
    """分支信息为空时先同步一次镜像仓库（分析依赖分支列表）。

    必须持 per-project 锁：scheduler / sync-now / ensure-sync 都持锁，这里不持锁
    就是裸调——定时同步正在 fetch 时并发 remote update 同一个 mirror，会造成
    index.lock 冲突甚至镜像损坏。拿不到锁就跳过，本次分析沿用旧镜像。
    """
    if project.branches:
        return
    from ..locks import project_lock
    from ..services import git_service

    _push_event(question_id, {"type": "info", "text": "仓库尚未同步，正在拉取分支信息…"})
    lock = project_lock(project.id)
    if lock.acquire(timeout=settings.AUTO_SYNC_TIMEOUT + 5):
        try:
            git_service.sync_project(db, project)
        finally:
            lock.release()


def _make_event_pusher(question_id: int):
    """构造进度事件转发器，返回 (on_event, flush_delta)。

    正文增量做细粒度聚合：逐块推送会让前端每几十毫秒重排一次，聚到 24 字符或
    80ms 再推，观感仍是「逐字」但事件量降到零头。
    """
    delta_buf: list[str] = []
    last_flush = [time.monotonic()]

    def flush_delta() -> None:
        """把累积的流式文本一次性推送，避免事件过碎。"""
        if not delta_buf:
            return
        text = "".join(delta_buf)
        delta_buf.clear()
        last_flush[0] = time.monotonic()
        _push_event(question_id, {"type": "delta", "text": text})

    def on_event(ev: dict) -> None:
        kind = ev.get("kind")
        if kind == "round_start":
            _push_event(question_id, {
                "type": "round",
                "round": ev["round"],
                "commentary": ev.get("commentary", ""),
                "tools": ev.get("tools", []),
                # 累计 token（本轮模型调用已返回），前端据此实时增长
                "tokens": ev.get("tokens", 0),
                # 本轮这一次调用自身的输入/输出：输入逐轮上涨说明上下文在膨胀，
                # 前端据此定位「第几轮开始失控」（纯计数，不涉及任何缓存口径）
                "input_tokens": ev.get("input_tokens", 0),
                "output_tokens": ev.get("output_tokens", 0),
            })
        elif kind == "tool_result":
            _push_event(question_id, {
                "type": "tool",
                "round": ev["round"],
                "name": ev.get("name", ""),
                "brief": ev.get("brief", ""),
                "summary": ev.get("summary", ""),
                # 步骤级指标：工具是否成功、耗时与错误分类，落进 progress_json 供质量报表聚合
                "ok": ev.get("ok", True),
                "duration_ms": ev.get("duration_ms", 0),
                "error_type": ev.get("error_type"),
                "tokens": ev.get("tokens", 0),
            })
        elif kind == "info":
            # 分析器内部的提示信息（如结论格式重试）直接透出
            _push_event(question_id, {
                "type": "info",
                "text": ev.get("text", ""),
                "tokens": ev.get("tokens", 0),
            })
        elif kind == "answer_delta":
            delta_buf.append(ev.get("text", ""))
            if sum(len(x) for x in delta_buf) >= 24 or (
                time.monotonic() - last_flush[0] > 0.08
            ):
                flush_delta()

    return on_event, flush_delta


def _run_analysis(question_id: int):
    """后台执行分析（独立 DB 会话），进度事件写入内存总线供 SSE 推送。"""
    db = SessionLocal()
    run = _bump_run(question_id)
    try:
        q = db.get(Question, question_id)
        if not q or q.status != "queued":
            return
        # 并发闸门（内含排队期间的取消检查）：拿到槽位才置 running
        if not _wait_for_slot(db, question_id, q):
            return
        q.status = "running"
        db.commit()
        _reset_progress(question_id)
        _push_event(question_id, {"type": "info", "text": "已开始分析，正在定位代码版本…"})
        history = _conversation_history(db, q)
        if history:
            _push_event(question_id, {
                "type": "info",
                "text": f"多轮会话：已携带 {len(history)} 轮历史结论作为上下文（仅结论，工具输出不跨轮携带）",
            })
        project = db.get(Project, q.project_id)
        cfg = resolve_runtime(db, q.llm_config_id, q.thinking)
        if not cfg:
            raise AnalysisError("管理员尚未配置大模型，请联系管理员")
        # 配置可能被管理员改过或删除：以实际生效值回写留痕，保证记录可追溯
        if (q.model_name or "") != cfg.model or normalize_thinking(q.thinking) != cfg.thinking:
            q.model_name = cfg.model
            q.thinking = cfg.thinking
            q.llm_config_id = cfg.config_id
            db.commit()
        _push_event(question_id, {
            "type": "info",
            "text": f"本轮模型：{cfg.model} · 思考程度："
                    f"{THINKING_LABELS.get(cfg.thinking, cfg.thinking)}",
        })
        _ensure_repo_synced(question_id, db, project)

        on_event, flush_delta = _make_event_pusher(question_id)

        images, missing = _load_images(q)
        if images:
            _push_event(question_id, {
                "type": "info",
                "text": f"已随本轮携带 {len(images)} 张截图（仅本轮生效，不进入多轮历史）",
            })
        if missing:
            _push_event(question_id, {
                "type": "info",
                "text": "部分截图文件缺失，已跳过：" + "、".join(missing[:3]),
            })

        answer, usage, rounds = analyze_question(
            project, q.branch, q.content, cfg, on_event=on_event,
            history=history, images=images or None,  # 复用上面已查好的历史，避免重复查询
            cancel_check=_cancel_check(question_id),
            # 会话冻结的代码版本：首轮提问时的分支 head。为空（早期单轮提问）
            # 时退回分支当前 head，与旧行为一致。
            base_commit=q.base_commit or None,
            # 提问触发自动索引时，用量台账把构建记到提问人名下
            trigger_user_id=q.user_id,
        )
        flush_delta()
        q.answer_json = json.dumps(answer, ensure_ascii=False)
        q.progress_json = json.dumps(_snapshot_events(question_id), ensure_ascii=False)
        q.status = "done"
        # 用量三项一起落库：total 保持旧口径（= 输入 + 输出），另外两项用于定位
        # 「是上下文重发贵还是模型输出贵」——这是调参的唯一依据。
        q.tokens_used = usage.total
        q.prompt_tokens = usage.prompt
        q.completion_tokens = usage.completion
        q.rounds_used = rounds
        q.round_limit = int(cfg.max_agent_rounds or 0)
        q.finished_at = datetime.now(timezone.utc)
        db.commit()
        # 用量落账（独立事务，失败不影响主流程）：消耗产生即固化，
        # 之后删除提问/会话/项目都不影响报表（用量台账只增不改）。
        _record_question_usage(db, q, usage=usage, rounds=rounds,
                               status="done", round_limit=q.round_limit)
        # 隐性质量信号：换措辞重问检测。任何异常只 rollback 静默跳过——
        # 这是锦上添花的运营信号，embedding 抖动不能波及分析主链路。
        try:
            sim = detect_rephrase(db, q)
            if sim is not None:
                q.rephrase_sim = sim
                db.commit()
        except Exception:  # noqa: BLE001
            db.rollback()
        _push_event(question_id, {"type": "end", "status": "done",
                                  "tokens": usage.total,
                                  "prompt_tokens": usage.prompt,
                                  "completion_tokens": usage.completion,
                                  "rounds": rounds,
                                  "round_limit": q.round_limit})
    except AnalysisError as e:
        # 先 rollback：异常可能正是 db.commit() 失败（连接闪断 / SQLite 写锁超时），
        # 此时 session 处于 pending-rollback，直接 db.get 会抛 PendingRollbackError，
        # 异常发生在 except 里会把线程打死、提问永久卡在 running（无法删除也无法重试）。
        db.rollback()
        q = db.get(Question, question_id)
        if q:
            q.status = "failed"
            # 面向普通用户的错误信息不回显上游原始文本，避免带出密钥/内网地址
            q.error = sanitize_error(str(e), 500)
            q.finished_at = datetime.now(timezone.utc)
            q.progress_json = json.dumps(_snapshot_events(question_id), ensure_ascii=False)
            db.commit()
            # 失败的真实消耗照记账：取消/失败前已跑的轮次 token 是既成事实。
            # 用量从进度事件里取最后累计值（异常路径拿不到 analyzer 的返回值）。
            _record_question_usage(db, q, tokens=_last_event_tokens(question_id),
                                   rounds=0, status="failed")
        _push_event(question_id, {"type": "end", "status": "failed",
                                  "error": (q.error if q else "分析失败")})
    except Exception as e:  # noqa: BLE001
        db.rollback()  # 同上：保证后续 db.get 不因 pending-rollback 直接炸掉
        q = db.get(Question, question_id)
        err = "分析失败：" + sanitize_error(str(e), 400)
        if q:
            q.status = "failed"
            q.error = err
            q.finished_at = datetime.now(timezone.utc)
            q.progress_json = json.dumps(_snapshot_events(question_id), ensure_ascii=False)
            db.commit()
            _record_question_usage(db, q, tokens=_last_event_tokens(question_id),
                                   rounds=0, status="failed")
        _push_event(question_id, {"type": "end", "status": "failed", "error": err})
    finally:
        # 释放分析槽位：无论成败，本轮结束即让位给排队中的提问
        with _analysis_lock:
            _analysis_running.discard(question_id)
        # 取消标记必须随本轮结束一起清掉：否则集合只增不减，长期运行会泄漏。
        with _cancel_lock:
            _cancel_requested.discard(question_id)
        # 终态事件留 10 分钟供页面回看/刷新重连，之后清掉。
        # 不做这一步的话，每条跑完的提问都会永久留一份事件列表（最多 1000 条）。
        # daemon=True：这类清理定时器只有 10 分钟存活期，不该阻塞进程退出
        # （容器停机时非 daemon 线程会被 Python 等待，拖慢优雅关闭）
        timer = threading.Timer(600, _drop_progress_later, args=(question_id, run))
        timer.daemon = True
        timer.start()
        db.close()


@router.get("")
# 我的提问列表：普通用户只看自己的，管理员看全部；固定 200 条（无分页，见设计文档 §10）。
# 测试集跑批生成的提问（source=test）不属于用户提问，不出现在这个列表里，
# 只能从管理端测试集页面查看。
def list_my_questions(
    db: Session = Depends(get_db), user: User = Depends(get_current_user)
):
    query = (
        db.query(Question)
        .filter(Question.source != "test")
        .order_by(Question.id.desc())
    )
    if user.role == "user":
        query = query.filter(Question.user_id == user.id)
    rows = query.limit(200).all()
    return [_to_out(db, q, include_answer=False) for q in rows]


def _assert_deletable(q: Question) -> None:
    """分析进行中的提问不允许删除，避免后台任务与删除操作互相干扰。"""
    if q.status in ("queued", "running"):
        raise HTTPException(
            status_code=400,
            detail="该提问正在分析中，请等待分析结束后再删除",
        )


def _drop_progress(question_id: int) -> None:
    with _progress_lock:
        _progress.pop(question_id, None)
        # 代号一起清掉：残留的旧连接看到代号回到 0 会重置下标，不会读到错位的事件
        _progress_gen.pop(question_id, None)


# 批量删除：越权的 id 直接看不到（查询自带 user_id 过滤），分析中的跳过并回传，
# 前端据此提示「N 条已跳过」。
@router.post("/bulk-delete")
def bulk_delete_questions(
    body: BulkIdsIn,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """批量删除提问。普通用户只能删自己的；分析中的会被跳过。"""
    query = db.query(Question).filter(Question.id.in_(body.ids))
    if user.role == "user":
        query = query.filter(Question.user_id == user.id)
    rows = query.all()
    skipped = [q.id for q in rows if q.status in ("queued", "running")]
    targets = [q for q in rows if q.status not in ("queued", "running")]
    att_ids = [aid for q in targets for aid in ids_from_json(q.attachments)]
    target_ids = [q.id for q in targets]
    # 反馈先删：question_feedbacks 外键引用 questions，PG 立即校验，SQLite 默认不校验
    if target_ids:
        db.query(QuestionFeedback).filter(
            QuestionFeedback.question_id.in_(target_ids)
        ).delete(synchronize_session=False)
    for q in targets:
        db.delete(q)
    db.commit()
    for q in targets:
        _drop_progress(q.id)
    delete_attachments(att_ids)
    return {"deleted": len(targets), "skipped": skipped}


# 删除单条：先校验归属，再校验不是分析中，最后删库并清掉内存事件。
@router.delete("/{question_id}")
def delete_question(
    question_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    q = db.get(Question, question_id)
    if not q:
        raise HTTPException(status_code=404, detail="提问不存在")
    if user.role == "user" and q.user_id != user.id:
        raise HTTPException(status_code=403, detail="无权删除该提问")
    _assert_deletable(q)
    att_ids = ids_from_json(q.attachments)
    # 反馈先删：question_feedbacks 外键引用 questions（PG 立即校验；SQLite 默认不校验）
    db.query(QuestionFeedback).filter(
        QuestionFeedback.question_id == question_id
    ).delete(synchronize_session=False)
    db.delete(q)
    db.commit()
    _drop_progress(question_id)
    delete_attachments(att_ids)
    return {"ok": True}


# SSE 生成器的实现细节：
# - 事件由 _push_event 主动唤醒，不再 0.1s 轮询；没有事件时连接完全休眠；
# - 每 15s 兜底查一次库（进程重启 / 事件被丢弃时也能拿到终态），同时兼作 `: ping`
#   心跳，避免 nginx/浏览器把空闲连接判死；
# - 生成器必须是 async 的：同步生成器会被 Starlette 丢进线程池，
#   一条连接就占住一个线程最长 15 分钟（默认池只有 40 个令牌），
#   40 个人同时打开分析页就能把登录/列表/上传这些同步接口全部饿死。
#   轮询实现还会每 0.1s 查一次库、并把 Session 挂满 15 分钟（Postgres 连接池
#   只有 5+10，15 条 SSE 就耗尽）；push 唤醒配短命 Session 没有这个问题。
# - 总时长上限 15 分钟，兜底返回超时提示。
def _read_status(question_id: int) -> tuple[str, int, str] | None:
    """用短命 Session 读一次提问状态（SSE 兜底专用，不长期占用连接）。"""
    db = SessionLocal()
    try:
        q = db.get(Question, question_id)
        if q is None:
            return None
        return q.status, q.tokens_used or 0, q.error or ""
    finally:
        db.close()


def _sse(ev: dict) -> str:
    return f"data: {json.dumps(ev, ensure_ascii=False)}\n\n"


async def _event_stream(question_id: int):
    """SSE 事件生成器：被唤醒就读增量事件，空闲时只等信号。"""
    wake = asyncio.Event()
    waiter = (asyncio.get_running_loop(), wake)
    # 先登记再读列表：登记之前产生的事件都在列表里，登记之后的靠唤醒，
    # 两者之间没有缝隙，也不会重复（读取按列表下标推进）。
    _register_waiter(question_id, waiter)
    gen = -1
    last = -1
    deadline = time.monotonic() + 900  # 最长挂 15 分钟
    last_check = float("-inf")         # 首次空闲立刻查库，覆盖「订阅前就结束」
    try:
        while True:
            # 先清信号再读事件：事件若在「清」与「读」之间到达，本轮就能读到；
            # 若在读完才到，信号已置位，下面的 wait 立即返回，不会丢唤醒。
            wake.clear()
            cur_gen, events = _events_since(question_id, last)
            if cur_gen != gen:
                # 新一轮分析（重试）把列表清空并换了代号：下标从头再来
                gen, last = cur_gen, -1
                cur_gen, events = _events_since(question_id, last)
            for i, ev in events:
                last = i
                yield _sse(ev)
                if ev.get("type") == "end":
                    return
            if events:
                continue  # 一口气推完积压，别每条事件都过一遍 await
            now = time.monotonic()
            if now >= deadline:
                yield _sse({"type": "end", "status": "failed",
                            "error": "连接超时，请刷新页面查看结果"})
                return
            if now - last_check >= 15:
                last_check = now
                st = await run_in_threadpool(_read_status, question_id)
                if st is None:
                    yield _sse({"type": "end", "status": "failed",
                                "error": "提问不存在"})
                    return
                if st[0] in ("done", "failed"):
                    # 后台可能在连接建立前就结束了（或事件已过期）：补一个终态帧
                    ev = {"type": "end", "status": st[0], "tokens": st[1]}
                    if st[0] == "failed":
                        ev["error"] = st[2]
                    yield _sse(ev)
                    return
                yield ": ping\n\n"  # 兼作心跳，约 15 秒一次
            try:
                await asyncio.wait_for(
                    wake.wait(), timeout=max(0.1, min(15.0, deadline - now))
                )
            except asyncio.TimeoutError:
                pass
    finally:
        _unregister_waiter(question_id, waiter)


@router.get("/{question_id}/events")
def stream_question_events(
    question_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """SSE 实时推送分析进度。事件：info / round / tool / delta / end。"""
    q = db.get(Question, question_id)
    if not q:
        raise HTTPException(status_code=404, detail="提问不存在")
    if user.role == "user" and q.user_id != user.id:
        raise HTTPException(status_code=403, detail="无权查看该提问")
    # 校验完毕立刻归还连接：FastAPI 要等**响应结束**才执行 get_db 的收尾，
    # 而这条响应会挂最长 15 分钟。连接池默认 5+10=15，不提前 close 的话
    # 第 16 条 SSE 连接会卡在「取连接」上，连响应头都拿不到。
    # close 是幂等的，get_db 的 finally 再关一次没有副作用。
    db.close()

    return StreamingResponse(
        _event_stream(question_id),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# ---------------------------------------------------------------------------
# 提问反馈（bad case 用户标注）：一题一条，重复提交覆盖更新。
# 这是对「答案好不好」唯一的主动留痕通道；bad case 清单 = 用户标注 ∪
# 引用校验疑似失败 ∪ 分析失败（后两类由管理端实时查询，不落表）。
# ---------------------------------------------------------------------------
FEEDBACK_VERDICTS = ("good", "partial", "bad")


def _feedback_out(fb: QuestionFeedback) -> dict:
    try:
        tags = json.loads(fb.reason_tags or "[]")
    except json.JSONDecodeError:
        tags = []
    return FeedbackOut(
        verdict=fb.verdict,
        reason_tags=[str(t) for t in tags if isinstance(t, str)],
        comment=fb.comment or "",
        updated_at=fb.updated_at,
    ).model_dump(mode="json")


@router.get("/{question_id}/feedback")
def get_question_feedback(
    question_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """查一条提问的当前反馈（无反馈返回 null，前端据此决定按钮初始态）。"""
    if not db.get(Question, question_id):
        raise HTTPException(status_code=404, detail="提问不存在")
    fb = db.query(QuestionFeedback).filter_by(question_id=question_id).first()
    return _feedback_out(fb) if fb else None


@router.post("/{question_id}/feedback")
def set_question_feedback(
    question_id: int,
    body: FeedbackIn,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """对已完成分析的提问提交反馈。提问者本人和管理员可以操作，重复提交覆盖。"""
    if body.verdict not in FEEDBACK_VERDICTS:
        raise HTTPException(status_code=400, detail="verdict 必须是 good/partial/bad")
    q = db.get(Question, question_id)
    if not q:
        raise HTTPException(status_code=404, detail="提问不存在")
    if user.role == "user" and q.user_id != user.id:
        raise HTTPException(status_code=403, detail="无权反馈该提问")
    if q.status != "done":
        raise HTTPException(status_code=400, detail="仅已完成分析的提问可以反馈")
    fb = db.query(QuestionFeedback).filter_by(question_id=question_id).first()
    if not fb:
        fb = QuestionFeedback(question_id=question_id, user_id=user.id, verdict=body.verdict)
        db.add(fb)
    fb.user_id = user.id
    fb.verdict = body.verdict
    fb.reason_tags = json.dumps(
        [t.strip() for t in body.reason_tags if t.strip()][:10], ensure_ascii=False
    )
    fb.comment = body.comment.strip()
    db.commit()
    return _feedback_out(fb)


@router.get("/{question_id}")
def get_question(
    question_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    q = db.get(Question, question_id)
    if not q:
        raise HTTPException(status_code=404, detail="提问不存在")
    if user.role == "user" and q.user_id != user.id:
        raise HTTPException(status_code=403, detail="无权查看该提问")
    return _to_out(db, q, include_progress=True)


# 取消：只登记标记，真正的停止发生在分析器的「轮次边界」，
# 因此响应用户是「将在当前步骤结束后停止」——不做强杀，避免半截状态落库。
@router.post("/{question_id}/cancel")
def cancel_question(
    question_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """取消分析中的提问：排队中直接置为已取消；运行中在下一轮边界停止。"""
    q = db.get(Question, question_id)
    if not q:
        raise HTTPException(status_code=404, detail="提问不存在")
    if user.role == "user" and q.user_id != user.id:
        raise HTTPException(status_code=403, detail="无权操作该提问")
    if q.status not in ("queued", "running"):
        raise HTTPException(status_code=400, detail="该提问不在分析中，无需取消")
    request_cancel(question_id)
    return {"message": "已请求取消，分析将在当前检索步骤结束后停止"}


# 重试：把这一轮彻底重置（清结论/清进度/清 token/清取消标记）后重新入队。
# 保留 id 与 seq，所以它在会话里的位置不变，历史上下文也不受影响。
@router.post("/{question_id}/retry", status_code=201)
def retry_question(
    question_id: int,
    background: BackgroundTasks,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """重试失败的提问：清空上一轮结果后重新入队。"""
    q = db.get(Question, question_id)
    if not q:
        raise HTTPException(status_code=404, detail="提问不存在")
    if user.role == "user" and q.user_id != user.id:
        raise HTTPException(status_code=403, detail="无权操作该提问")
    if q.status != "failed":
        raise HTTPException(status_code=400, detail="仅失败的提问可以重试")
    q.status = "queued"
    q.error = ""
    q.answer_json = None
    q.progress_json = None
    q.tokens_used = 0
    q.rounds_used = 0
    q.finished_at = None
    db.commit()
    _drop_progress(question_id)
    with _cancel_lock:
        _cancel_requested.discard(question_id)
    enqueue_analysis(q.id, background)
    return {"message": "已重新开始分析", "question_id": q.id}
