"""管理端：bad case 清单 + 测试集（用例 / 跑批）。

三块能力（全部限管理员）：
- GET  /admin/badcases        坏例清单：用户标注 ∪ 引用校验疑似 ∪ 分析失败，
                              每条带「是否已转为用例」标记，可一键转测试用例；
- CRUD /admin/test-cases      测试用例管理（手工创建 / 坏例转换）；
- POST /admin/test-runs       创建跑批（串行执行，复用完整提问分析链路）；
- GET  /admin/test-runs(/{id}) 跑批列表与详情（前端轮询进度）；
- POST /admin/test-runs/{id}/cancel 取消跑批（两条用例之间生效）。

统计口径注释写在各端点内，避免「报表数字对不上」时无处追溯。
"""

import json
from datetime import datetime, timedelta

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session, joinedload

from ..database import get_db
from ..deps import require_admin
from ..models import Branch, IndexState, Project, Question, QuestionFeedback, TestCase, TestRun, TestRunItem, User
from ..schemas import BadcaseTriageIn, TestCaseImportIn, TestCaseIn, TestRunCreateIn
from ..services import test_runner
from ..services.llm_service import normalize_thinking, resolve_runtime
from ..tasks import enqueue_testrun
from ..timeutil import to_iso_utc

router = APIRouter(prefix="/admin", tags=["admin-testset"])

FEEDBACK_BAD_VERDICTS = ("bad", "partial")


# ---------------------------------------------------------------------------
# 坏例清单
# ---------------------------------------------------------------------------
def _citation_suspect(q: Question) -> dict | None:
    """解析答案的引用校验结果；verified < checked 视为疑似引用幻觉。"""
    if not q.answer_json:
        return None
    try:
        answer = json.loads(q.answer_json)
    except json.JSONDecodeError:
        return None
    cc = answer.get("citation_check") or {}
    if not isinstance(cc, dict):
        return None
    checked = int(cc.get("checked") or 0)
    verified = int(cc.get("verified") or 0)
    if checked > 0 and verified < checked:
        return {"checked": checked, "verified": verified}
    return None


def _question_brief(db: Session, q: Question, feedback=None, citation=None) -> dict:
    """坏例清单条目的公共字段。"""
    fb = feedback
    if fb is None:
        fb = db.query(QuestionFeedback).filter_by(question_id=q.id).first()
    # 疑似换措辞重问：只透出布尔标记（阈值口径统一在 quality_signals），
    # 相似度原值不透出——避免管理员把 0.86 与 0.93 的差别当成确定性结论
    from ..services.quality_signals import REPHRASE_SIM_THRESHOLD

    rephrase = (
        q.rephrase_sim is not None
        and q.rephrase_sim >= REPHRASE_SIM_THRESHOLD
    )
    return {
        "question_id": q.id,
        "content": q.content,
        "project_id": q.project_id,
        "project_name": (q.project.name if q.project else ""),
        "product_id": q.product_id,
        "branch": q.branch,
        "status": q.status,
        "error": (q.error or "")[:200],
        "username": (db.get(User, q.user_id).username if q.user_id else ""),
        "created_at": to_iso_utc(q.created_at),
        "conversation_id": q.conversation_id,
        "feedback": (
            {
                "verdict": fb.verdict,
                "reason_tags": _load_tags(fb.reason_tags),
                "comment": fb.comment or "",
                "updated_at": to_iso_utc(fb.updated_at),
            }
            if fb else None
        ),
        "citation_suspect": citation,
        "rephrase_suspect": rephrase,
        "badcase_status": q.badcase_status or "open",
        "badcase_cause": q.badcase_cause or "",
        "badcase_note": q.badcase_note or "",
        "index_info": None,  # 批量回填，见 badcases()
        "converted_case_id": None,  # 批量回填，见 badcases()
    }


def _fill_index_info(db: Session, rows: list[dict]) -> None:
    """批量回填索引状态：该提问分支的索引 commit vs 分支最新 head。

    归因时最常见的误判：把「索引与代码不一致」当成「检索质量差」去调检索参数。
    这里把证据直接摆在清单上——索引落后（stale）或从未构建（missing）一眼可见。
    每页最多 20 行，按 (project_id, branch) 去重后查询，开销可忽略。
    """
    keys = {(r["project_id"], r["branch"]) for r in rows}
    for pid, branch in keys:
        branch_row = (
            db.query(Branch).filter_by(project_id=pid, name=branch).first()
        )
        state = (
            db.query(IndexState).filter_by(project_id=pid, branch=branch).first()
        )
        head = (branch_row.head_commit or "") if branch_row else ""
        indexed = (state.commit or "") if state else ""
        missing = not indexed
        stale = (not missing) and bool(head) and indexed != head
        for r in rows:
            if (r["project_id"], r["branch"]) == (pid, branch):
                r["index_info"] = {
                    "indexed_commit": indexed,
                    "head_commit": head,
                    "missing": missing,
                    "stale": stale,
                }


def _load_tags(raw: str) -> list[str]:
    try:
        tags = json.loads(raw or "[]")
    except json.JSONDecodeError:
        tags = []
    return [str(t) for t in tags if isinstance(t, str)]


@router.get("/badcases")
def list_badcases(
    # marked=用户标注（bad/partial）/ citation=引用校验疑似 / failed=分析失败
    signal: str = "marked",
    project_id: int | None = None,
    days: int = 30,
    page: int = 1,
    page_size: int = 20,
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
):
    """坏例清单（三类信号分开查，前端按页签切换）。"""
    if signal not in ("marked", "citation", "failed"):
        raise HTTPException(status_code=400, detail="signal 必须是 marked/citation/failed")
    days = max(7, min(days, 90))
    page = max(1, page)
    page_size = min(max(1, page_size), 100)
    # 库内时间为 naive UTC（与 conversations._check_daily_quota 同一约定）
    since = datetime.utcnow() - timedelta(days=days)

    base = db.query(Question).options(joinedload(Question.project))
    if project_id:
        base = base.filter(Question.project_id == project_id)

    rows: list[dict] = []
    if signal == "marked":
        # 口径：反馈 verdict 为 bad / partial 的提问，按反馈时间倒序
        fbs = (
            db.query(QuestionFeedback)
            .filter(QuestionFeedback.verdict.in_(FEEDBACK_BAD_VERDICTS))
            .filter(QuestionFeedback.updated_at >= since)
            .order_by(QuestionFeedback.updated_at.desc())
            .all()
        )
        qids = [fb.question_id for fb in fbs]
        qs = {
            q.id: q
            for q in base.filter(Question.id.in_(qids or [0])).all()
        }
        for fb in fbs:
            q = qs.get(fb.question_id)
            if not q:
                continue  # 提问可能已被删除
            rows.append(_question_brief(db, q, feedback=fb))
    elif signal == "citation":
        # 口径：done 且 answer_json 里 citation_check.verified < checked 的分析轮。
        # 纯库内扫描（窗口内总量有限），不做 SQL 端 JSON 解析以兼容 SQLite/PG。
        qs = (
            base.filter(Question.status == "done", Question.source != "test")
            .filter(Question.created_at >= since)
            .order_by(Question.id.desc())
            .all()
        )
        for q in qs:
            cc = _citation_suspect(q)
            if cc:
                rows.append(_question_brief(db, q, citation=cc))
    else:  # failed
        qs = (
            base.filter(Question.status == "failed", Question.source != "test")
            .filter(Question.created_at >= since)
            .order_by(Question.id.desc())
            .all()
        )
        rows = [_question_brief(db, q) for q in qs]

    total = len(rows)
    start = (page - 1) * page_size
    page_rows = rows[start:start + page_size]

    # 回填「已转为测试用例」标记：转换入口要据此置灰
    qids = [r["question_id"] for r in page_rows]
    converted: dict[int, int] = {}
    if qids:
        cases = (
            db.query(TestCase)
            .filter(TestCase.source == "bad_case",
                    TestCase.source_question_id.in_(qids))
            .all()
        )
        converted = {c.source_question_id: c.id for c in cases if c.source_question_id}
    for r in page_rows:
        r["converted_case_id"] = converted.get(r["question_id"])

    _fill_index_info(db, page_rows)

    return {"items": page_rows, "total": total, "page": page, "page_size": page_size}


@router.post("/badcases/{question_id}/convert", status_code=201)
def convert_badcase(
    question_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_admin),
):
    """坏例一键转测试用例：预填问题原文与分支，期望值留空由管理员补。"""
    q = db.get(Question, question_id)
    if not q:
        raise HTTPException(status_code=404, detail="提问不存在")
    exists = (
        db.query(TestCase)
        .filter(TestCase.source == "bad_case", TestCase.source_question_id == question_id)
        .first()
    )
    if exists:
        raise HTTPException(status_code=400, detail="该提问已转换过测试用例")
    case = TestCase(
        project_id=q.project_id,
        branch=q.branch,
        title=(q.content or "")[:120],
        content=q.content,
        expect_json="{}",
        source="bad_case",
        source_question_id=question_id,
        created_by=user.id,
    )
    db.add(case)
    # 状态机自动流转：转用例即「已转用例」，清单上不再出现在「待处理」里
    q.badcase_status = "converted"
    db.commit()
    return {"id": case.id, "message": "已转为测试用例，请补充评分期望"}


# 归因枚举：现象 → 环节。业界归因框架的本地化——重点是区分
# 「索引过期」（重建即可，调检索参数纯属白费劲）和「检索/生成真的不行」
BADCASE_CAUSES = (
    "index_stale",       # 索引过期/落后（代码升级后索引未重建）
    "retrieval_miss",    # 检索未命中（索引是最新的还是没找到）
    "generation_error",  # 检索到了但模型生成/总结错误
    "context_trim",      # 上下文裁剪/折叠丢了关键信息
    "other",
)
BADCASE_STATUSES = ("open", "triaged", "converted", "ignored")


@router.post("/badcases/{question_id}/triage")
def triage_badcase(
    question_id: int,
    body: BadcaseTriageIn,
    db: Session = Depends(get_db),
    user: User = Depends(require_admin),
):
    """坏例处置：状态机 + 归因 + 备注（管理员操作，普通用户不可见）。

    状态机：open(待处理) → triaged(已归因) → converted(由 convert 自动写)
    / ignored(已忽略)。允许改判——重新打开、重新归因都走本接口覆盖更新。
    """
    if body.status not in BADCASE_STATUSES:
        raise HTTPException(
            status_code=400,
            detail=f"status 必须是 {'/'.join(BADCASE_STATUSES)}",
        )
    if body.cause and body.cause not in BADCASE_CAUSES:
        raise HTTPException(
            status_code=400,
            detail=f"cause 必须是 {'/'.join(BADCASE_CAUSES)} 或留空",
        )
    q = db.get(Question, question_id)
    if not q:
        raise HTTPException(status_code=404, detail="提问不存在")
    q.badcase_status = body.status
    q.badcase_cause = body.cause or ""
    q.badcase_note = body.note.strip()
    db.commit()
    return {"message": "已更新处置状态", "status": q.badcase_status}


# ---------------------------------------------------------------------------
# 测试用例 CRUD
# ---------------------------------------------------------------------------
def _case_out(db: Session, c: TestCase) -> dict:
    try:
        expect = json.loads(c.expect_json or "{}")
    except json.JSONDecodeError:
        expect = {}
    if not isinstance(expect, dict):
        expect = {}
    creator = db.get(User, c.created_by)
    project = db.get(Project, c.project_id)
    return {
        "id": c.id,
        "project_id": c.project_id,
        "project_name": project.name if project else "",
        "branch": c.branch or "",
        "title": c.title or "",
        "content": c.content,
        "expect": expect,
        "source": c.source,
        "source_question_id": c.source_question_id,
        "enabled": c.enabled,
        "created_by": c.created_by,
        "created_by_name": creator.username if creator else "",
        "created_at": to_iso_utc(c.created_at),
        "updated_at": to_iso_utc(c.updated_at),
    }


@router.get("/test-cases")
def list_test_cases(
    project_id: int | None = None,
    keyword: str = "",
    page: int = 1,
    page_size: int = 50,
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
):
    """用例列表（含最近一次跑批结果，便于在列表上直接看回归状态）。"""
    page = max(1, page)
    page_size = min(max(1, page_size), 100)
    query = db.query(TestCase)
    if project_id:
        query = query.filter(TestCase.project_id == project_id)
    kw = keyword.strip()
    if kw:
        like = f"%{kw}%"
        query = query.filter(TestCase.title.ilike(like) | TestCase.content.ilike(like))
    query = query.order_by(TestCase.id.desc())
    total = query.count()
    rows = query.offset((page - 1) * page_size).limit(page_size).all()

    # 最近一次跑批结果：case_id -> 最新 item（跑批量小，全量扫一遍即可）
    last_item: dict[int, TestRunItem] = {}
    for it in (
        db.query(TestRunItem).filter(TestRunItem.verdict != "").order_by(TestRunItem.id)
        .all()
    ):
        last_item[it.case_id] = it  # 后写的覆盖先写的 = 最新

    items = []
    for c in rows:
        d = _case_out(db, c)
        it = last_item.get(c.id)
        d["last_verdict"] = it.verdict if it else ""
        d["last_run_id"] = it.run_id if it else None
        items.append(d)
    return {"items": items, "total": total, "page": page, "page_size": page_size}


@router.get("/test-cases/export")
def export_test_cases(
    project_id: int | None = None,
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
):
    """导出用例为 JSON（可按项目过滤）。

    导出文件不含 project_id——导入时再选目标项目，因此同一份用例集可在
    不同环境/项目间复用（例如把 CodeQA 自身的回归集带给新部署的环境）。
    """
    query = db.query(TestCase)
    if project_id:
        query = query.filter(TestCase.project_id == project_id)
    rows = query.order_by(TestCase.id).all()

    cases = []
    for c in rows:
        try:
            expect = json.loads(c.expect_json or "{}")
        except json.JSONDecodeError:
            expect = {}
        cases.append({
            "title": c.title or "",
            "content": c.content,
            "branch": c.branch or "",
            "expect": expect,
            "enabled": c.enabled,
        })
    payload = {
        "format": "codeqa-test-cases",
        "version": 1,
        "exported_at": to_iso_utc(datetime.utcnow()),
        "count": len(cases),
        "cases": cases,
    }
    fname = f"test-cases-{project_id or 'all'}-{datetime.now().strftime('%Y%m%d')}.json"
    return JSONResponse(
        payload,
        headers={"Content-Disposition": f'attachment; filename="{fname}"'},
    )


@router.post("/test-cases/import")
def import_test_cases(
    body: TestCaseImportIn,
    db: Session = Depends(get_db),
    user: User = Depends(require_admin),
):
    """批量导入用例（单条失败不影响其余）。

    判重口径：同一项目内「问题原文完全相同」视为重复，默认跳过
    （skip_existing=false 时照旧导入，用于刻意补重复样本）。
    """
    project = db.get(Project, body.project_id)
    if not project:
        raise HTTPException(status_code=404, detail="项目不存在")

    existing = {
        (c.content or "").strip()
        for c in db.query(TestCase).filter(TestCase.project_id == project.id).all()
    }
    created = skipped = 0
    for item in body.cases:
        content = (item.content or "").strip()
        if not content:
            skipped += 1
            continue
        if body.skip_existing and content in existing:
            skipped += 1
            continue
        case = TestCase(
            project_id=project.id,
            branch=(item.branch or body.branch or "").strip(),
            title=(item.title or "").strip() or content[:120],
            content=content,
            expect_json=json.dumps(item.expect or {}, ensure_ascii=False),
            source="manual",
            created_by=user.id,
            enabled=item.enabled,
        )
        db.add(case)
        existing.add(content)
        created += 1

    db.commit()
    return {
        "created": created,
        "skipped": skipped,
        "total": len(body.cases),
        "project_id": project.id,
        "project_name": project.name,
    }


@router.post("/test-cases", status_code=201)
def create_test_case(
    body: TestCaseIn,
    db: Session = Depends(get_db),
    user: User = Depends(require_admin),
):
    project = db.get(Project, body.project_id)
    if not project:
        raise HTTPException(status_code=404, detail="项目不存在")
    case = TestCase(
        project_id=project.id,
        branch=body.branch.strip(),
        title=body.title.strip() or body.content.strip()[:120],
        content=body.content.strip(),
        expect_json=json.dumps(body.expect, ensure_ascii=False),
        source="manual",
        created_by=user.id,
        enabled=body.enabled,
    )
    db.add(case)
    db.commit()
    return _case_out(db, case)


def _get_case(db: Session, case_id: int) -> TestCase:
    c = db.get(TestCase, case_id)
    if not c:
        raise HTTPException(status_code=404, detail="测试用例不存在")
    return c


@router.put("/test-cases/{case_id}")
def update_test_case(
    case_id: int,
    body: TestCaseIn,
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
):
    """编辑用例（branch/content/expect/enabled/title）。"""
    c = _get_case(db, case_id)
    project = db.get(Project, body.project_id)
    if not project:
        raise HTTPException(status_code=404, detail="项目不存在")
    c.project_id = project.id
    c.branch = body.branch.strip()
    c.title = body.title.strip() or body.content.strip()[:120]
    c.content = body.content.strip()
    c.expect_json = json.dumps(body.expect, ensure_ascii=False)
    c.enabled = body.enabled
    db.commit()
    return _case_out(db, c)


@router.delete("/test-cases/{case_id}")
def delete_test_case(
    case_id: int,
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
):
    """删除用例。已被跑批引用的不允许删（外键约束会炸），建议改为停用。"""
    c = _get_case(db, case_id)
    used = db.query(TestRunItem).filter(TestRunItem.case_id == case_id).count()
    if used:
        raise HTTPException(
            status_code=400,
            detail=f"该用例已被 {used} 次跑批引用，不能删除；如不再使用请改为停用",
        )
    db.delete(c)
    db.commit()
    return {"ok": True}


# ---------------------------------------------------------------------------
# 跑批
# ---------------------------------------------------------------------------
def _run_out(db: Session, r: TestRun, with_items: bool = False) -> dict:
    project = db.get(Project, r.project_id)
    creator = db.get(User, r.created_by)
    d = {
        "id": r.id,
        "project_id": r.project_id,
        "project_name": project.name if project else "",
        "branch": r.branch,
        "base_commit": r.base_commit or "",
        "llm_config_id": r.llm_config_id,
        "model_name": r.model_name or "",
        "thinking": r.thinking or "",
        "status": r.status,
        "total": r.total,
        "passed": r.passed,
        "partial": r.partial,
        "failed": r.failed,
        "finished": r.passed + r.partial + r.failed,
        "tokens_used": r.tokens_used,
        "error": r.error or "",
        "created_by": r.created_by,
        "created_by_name": creator.username if creator else "",
        "created_at": to_iso_utc(r.created_at),
        "finished_at": to_iso_utc(r.finished_at),
    }
    # 索引对照：跑批冻结的 commit vs 当前索引 commit。
    # 不一致 ≠ 结果作废（跑批后重建索引属正常），但配合时间线能回答
    # 「这条结果当时跑在什么索引上」。
    idx_state = (
        db.query(IndexState)
        .filter_by(project_id=r.project_id, branch=r.branch)
        .first()
    )
    idx_commit = (idx_state.commit or "") if idx_state else ""
    d["index_commit"] = idx_commit[:12]
    d["index_match"] = (
        not (r.base_commit or "") or not idx_commit or idx_commit == r.base_commit
    )
    if with_items:
        items = (
            db.query(TestRunItem)
            .filter(TestRunItem.run_id == r.id)
            .order_by(TestRunItem.id)
            .all()
        )
        d["items"] = [_item_out(db, it) for it in items]
    return d


def _item_out(db: Session, it: TestRunItem) -> dict:
    try:
        checks = json.loads(it.checks_json or "[]")
    except json.JSONDecodeError:
        checks = []
    case = db.get(TestCase, it.case_id)
    q = db.get(Question, it.question_id) if it.question_id else None
    answer_summary = ""
    cited_files: list[str] = []
    q_status = ""
    if q is not None:
        q_status = q.status
        if q.answer_json:
            try:
                answer = json.loads(q.answer_json)
                answer_summary = str(answer.get("summary") or "")
                cited_files = [
                    str(loc.get("file") or "")
                    for loc in answer.get("code_locations") or []
                ][:10]
            except json.JSONDecodeError:
                pass
    return {
        "id": it.id,
        "case_id": it.case_id,
        "case_title": (case.title or "") if case else "",
        "case_content": (case.content or "") if case else "",
        "question_id": it.question_id,
        "verdict": it.verdict,
        "checks": checks,
        "error": it.error or "",
        "tokens_used": it.tokens_used,
        "rounds_used": it.rounds_used,
        "duration_seconds": it.duration_seconds,
        "question_status": q_status,
        "answer_summary": answer_summary,
        "cited_files": cited_files,
    }


@router.post("/test-runs", status_code=201)
def create_test_run(
    body: TestRunCreateIn,
    background: BackgroundTasks,
    db: Session = Depends(get_db),
    user: User = Depends(require_admin),
):
    """创建跑批：前置校验 → 冻结分支/模型 → 逐用例建 pending 条目 → 后台串行执行。"""
    if test_runner.is_running():
        raise HTTPException(status_code=409, detail="已有跑批在执行，请等待完成后再发起")
    project = db.get(Project, body.project_id)
    if not project:
        raise HTTPException(status_code=404, detail="项目不存在")
    branch = (
        db.query(Branch).filter_by(project_id=project.id, name=body.branch).first()
    )
    if not branch:
        raise HTTPException(status_code=400, detail="分支不存在，请先同步仓库后刷新分支列表")
    idx = (
        db.query(IndexState)
        .filter_by(project_id=project.id, branch=body.branch)
        .first()
    )
    if not idx or idx.status != "ok":
        raise HTTPException(
            status_code=400, detail="该分支尚未构建语义索引，请先在索引管理页构建"
        )
    # 索引新鲜度硬校验：索引 commit ≠ 分支 head 说明代码更新过但没重建索引——
    # 跑批会跑在过期索引上，检索静默降级甚至查无结果（典型表现：新文件已入库、
    # 索引未重建，回归用例得出「此功能不存在」的错误结论）。
    # 宁可拦下来让管理员先重建，也不要产出不可信的回归结果。
    head = (branch.head_commit or "").strip()
    if head and (idx.commit or "").strip() != head:
        raise HTTPException(
            status_code=409,
            detail=(
                f"语义索引(@{(idx.commit or '')[:8]})与分支 head(@{head[:8]})不一致，"
                "跑批会执行在过期索引上；请先在索引管理页重建该分支索引"
            ),
        )

    cases_q = db.query(TestCase).filter(
        TestCase.project_id == project.id, TestCase.enabled == True  # noqa: E712
    )
    if body.case_ids:
        cases_q = cases_q.filter(TestCase.id.in_(body.case_ids))
    cases = cases_q.order_by(TestCase.id).all()
    if not cases:
        raise HTTPException(status_code=400, detail="没有可执行的用例（不存在或已停用）")

    cfg = resolve_runtime(db, body.llm_config_id, body.thinking)
    run = TestRun(
        project_id=project.id,
        branch=body.branch,
        llm_config_id=cfg.config_id if cfg else None,
        model_name=cfg.model if cfg else "",
        thinking=normalize_thinking(body.thinking),
        status="running",
        total=len(cases),
        created_by=user.id,
    )
    db.add(run)
    db.flush()  # 拿 run.id，autoflush=False 必须显式
    for c in cases:
        db.add(TestRunItem(run_id=run.id, case_id=c.id))
    db.commit()
    enqueue_testrun(run.id, background)
    return _run_out(db, run)


@router.get("/test-runs")
def list_test_runs(
    project_id: int | None = None,
    page: int = 1,
    page_size: int = 20,
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
):
    page = max(1, page)
    page_size = min(max(1, page_size), 100)
    query = db.query(TestRun)
    if project_id:
        query = query.filter(TestRun.project_id == project_id)
    query = query.order_by(TestRun.id.desc())
    total = query.count()
    rows = query.offset((page - 1) * page_size).limit(page_size).all()
    return {
        "items": [_run_out(db, r) for r in rows],
        "total": total,
        "page": page,
        "page_size": page_size,
        # 前端轮询依据：有 running 的 run 时保持轮询
        "active": any(r.status == "running" for r in rows),
    }


@router.get("/test-runs/{run_id}")
def get_test_run(
    run_id: int,
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
):
    """跑批详情：run 汇总 + 逐用例结果（含答案摘要与引用文件，供对比）。"""
    r = db.get(TestRun, run_id)
    if not r:
        raise HTTPException(status_code=404, detail="跑批不存在")
    return _run_out(db, r, with_items=True)


@router.post("/test-runs/{run_id}/cancel")
def cancel_test_run(
    run_id: int,
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
):
    """取消跑批：当前这条分析在轮次边界停止，之后未执行的用例全部跳过。"""
    r = db.get(TestRun, run_id)
    if not r:
        raise HTTPException(status_code=404, detail="跑批不存在")
    if r.status != "running":
        raise HTTPException(status_code=400, detail="该跑批已结束，无需取消")
    test_runner.request_cancel(run_id)
    return {"message": "已请求取消，将在当前用例分析结束后停止"}
