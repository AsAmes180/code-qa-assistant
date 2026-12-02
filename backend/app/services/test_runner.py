"""测试集跑批执行器：复用完整提问分析链路 + 逐用例硬指标评分。

设计要点（见设计文档「测试集」章节）：
- 跑批的每条用例都会生成一条真实的 Question(source='test')，走检索 + Agent +
  引用校验全链路——保证测出来的就是线上真实行为，而不是评分函数的模拟；
- 执行体复用 questions._run_analysis（含并发闸门 / 取消 / 进度事件），
  本模块只负责「串行逐条跑 + 跑完评分落库」；
- 进程内单飞：同一时刻只允许一个 run 在执行（跑批是管理员评估行为，
  并行多个 run 会互相挤占分析槽位，也让通过率对比失去基准一致性）；
- 取消：run 级标记，在两条用例之间生效；当前正在分析的那条通过
  questions.request_cancel 在轮次边界停止，本条按 fail/error 计，后续条目跳过。
"""

import json
import threading
import time
from datetime import datetime, timezone

from ..database import SessionLocal
from ..models import Question, TestCase, TestRun, TestRunItem

# 单飞与取消登记（进程内；celery 多 worker 下退化为「每 worker 一个闸门」，
# 与分析并发闸门同一边界，见 tasks.py 的说明）
_single_flight = threading.Lock()
_running: set[int] = set()
_cancel_lock = threading.Lock()
_cancel_requested: set[int] = set()
# run_id -> 当前正在分析的 question_id（取消时顺带取消当前这条）
_current_question: dict[int, int] = {}

CONFIDENCE_RANK = {"low": 1, "medium": 2, "high": 3}

# 「应拒答」判定用：结论须承认「没找到」而不是编造。命中任一标记视为承认 absence。
# 判定同时要求结论没有引用任何代码位置——引用了具体 file:line 说明它实际「答了」。
# 这是评测集的必备切片（防迎合式幻觉）：语料里没有的东西，系统应该说没有。
REFUSAL_MARKERS = (
    "未找到", "没有找到", "没有相关", "未发现", "没有发现",
    "不存在", "未实现", "没有实现", "无法定位", "没有涉及",
    "代码库中没有", "没有找到相关", "未包含",
)


def is_running(run_id: int | None = None) -> bool:
    with _single_flight:
        if run_id is None:
            return bool(_running)
        return run_id in _running


def request_cancel(run_id: int) -> None:
    with _cancel_lock:
        _cancel_requested.add(run_id)
        qid = _current_question.get(run_id)
    if qid:
        # 懒加载避免模块级循环依赖（routers.questions 不 import 本模块，
        # 但反过来在函数内取更稳）
        from ..routers.questions import request_cancel as request_question_cancel

        request_question_cancel(qid)


def _cancelled(run_id: int) -> bool:
    with _cancel_lock:
        return run_id in _cancel_requested


# ---------------------------------------------------------------------------
# 评分：期望值定义与检查实现。expect_json 结构：
# {
#   "keywords_all": ["a", "b"],        # 结论文本须全部包含
#   "keywords_any": ["x", "y"],        # 至少包含一个
#   "expected_files": ["a/b.py"],      # 引用代码位置中须出现这些文件
#   "require_citation_pass": true,     # 引用校验须全过（默认 true）
#   "min_confidence": "medium",        # 置信度下限（可选）
#   "should_refuse": true,             # 应拒答：结论须承认「没找到」（无引用或引用校验全过，
#                                      #  允许证据型引用；防迎合式幻觉）
# }                                   # （与其他期望互斥使用）
# verdict 判定：分析失败=error；全部检查过=pass；全不过=fail；部分过=partial。
# ---------------------------------------------------------------------------
def evaluate_answer(case: TestCase, question: Question) -> tuple[str, list[dict]]:
    checks: list[dict] = []

    def check(name: str, passed: bool, detail: str = "") -> None:
        checks.append({"name": name, "passed": bool(passed), "detail": detail})

    try:
        expect = json.loads(case.expect_json or "{}")
    except json.JSONDecodeError:
        expect = {}
    if not isinstance(expect, dict):
        expect = {}

    if question.status != "done":
        check("executed", False, question.error or "分析未完成")
        return "error", checks
    check("executed", True)

    try:
        answer = json.loads(question.answer_json or "{}")
    except json.JSONDecodeError:
        answer = {}
    if not isinstance(answer, dict):
        answer = {}

    # 结论文本 = 结论摘要 + 原因链 + 前提条件 + 待确认项（关键词匹配的语料）。
    # 只匹配摘要会漏掉「原因分析里才出现的关键词」（如代码级标识符），故整段结论入语料；
    # 代码位置只含 file:line，不参与文本匹配（期望文件另有 expected_files 检查项）。
    text_parts = [str(answer.get("summary") or "")]
    text_parts += [str(x) for x in answer.get("reasons") or []]
    if answer.get("conditions"):
        text_parts.append(str(answer.get("conditions")))
    text_parts += [str(x) for x in answer.get("uncertainties") or []]
    text = "\n".join(text_parts)

    kw_all = expect.get("keywords_all") or []
    missing = [str(k) for k in kw_all if str(k) not in text]
    if kw_all:
        check("keywords_all", not missing,
              "" if not missing else "缺失：" + "、".join(missing))

    kw_any = expect.get("keywords_any") or []
    if kw_any:
        hit = [str(k) for k in kw_any if str(k) in text]
        check("keywords_any", bool(hit),
              "" if hit else "任一关键词均未命中：" + "、".join(kw_any))

    expect_files = [str(f) for f in expect.get("expected_files") or []]
    if expect_files:
        cited = {str(loc.get("file") or "") for loc in answer.get("code_locations") or []}
        missing = [f for f in expect_files if f not in cited]
        check("expected_files", not missing,
              "" if not missing else "引用中未出现：" + "、".join(missing))

    # 应拒答（防迎合式幻觉）：语料里没有的问题，结论须承认「没找到」。
    # 判定 = 文本命中拒答标记 AND（无引用 或 引用校验全过）。
    # 「零引用」会误伤证据型拒答——模型引用 Login.tsx 证明「只有账号密码登录」
    # 是好行为不是编造；编造风险由引用校验兜底（引用的 file:line 必须真实存在），
    # 而「声称找到了」的编造会被拒答标记挡住。与 require_citation_pass 互斥：
    # 引用真实性已并入本项判定，不再单出 citation_pass 检查项。
    if expect.get("should_refuse"):
        cited_n = len(answer.get("code_locations") or [])
        marker = next((m for m in REFUSAL_MARKERS if m in text), "")
        cc = answer.get("citation_check") or {}
        cite_ok = cited_n == 0 or (
            isinstance(cc, dict)
            and int(cc.get("checked") or 0) > 0
            and int(cc.get("verified") or 0) >= int(cc.get("checked") or 0)
        )
        passed = bool(marker) and cite_ok
        if passed:
            detail = ""
        elif not marker:
            detail = "结论未出现任何「没找到」类表述"
        else:
            verified = int((cc or {}).get("verified") or 0) if isinstance(cc, dict) else 0
            checked = int((cc or {}).get("checked") or 0) if isinstance(cc, dict) else 0
            detail = (f"承认没找到但引用校验未全过（{verified}/{checked}），"
                      "拒答证据里存在失真引用")
        check("should_refuse", passed, detail)
    elif expect.get("require_citation_pass", True):
        # 引用校验须全过（默认开启）。chat 轮（无代码结论）没有引用可校验，
        # 直接不产出该检查项——记为「通过」会虚高通过率，记为「失败」又会误伤
        cc = answer.get("citation_check") or {}
        if str(answer.get("answer_type") or "") == "chat":
            pass  # 跳过：不产出检查项
        elif isinstance(cc, dict) and (cc.get("checked") or 0) > 0:
            checked = int(cc.get("checked") or 0)
            verified = int(cc.get("verified") or 0)
            check("citation_pass", verified >= checked,
                  f"引用校验 {verified}/{checked}")
        else:
            check("citation_pass", False, "答案无引用或未做引用校验")

    min_conf = str(expect.get("min_confidence") or "")
    if min_conf in CONFIDENCE_RANK:
        got = str(answer.get("confidence") or "")
        need = CONFIDENCE_RANK[min_conf]
        ok = got in CONFIDENCE_RANK and CONFIDENCE_RANK[got] >= need
        check("min_confidence", ok,
              "" if ok else f"要求 ≥ {min_conf}，实际 {got or '空'}")

    passed_n = sum(1 for c in checks[1:] if c["passed"])  # executed 不参与判定
    total_n = len(checks) - 1
    if total_n == 0:
        # 期望值为空：只验证「能出结论」，不判 pass（避免空用例虚高通过率）
        return "fail", checks
    if passed_n == total_n:
        return "pass", checks
    if passed_n == 0:
        return "fail", checks
    return "partial", checks


# ---------------------------------------------------------------------------
# 执行体：后台线程调用（inline=BackgroundTasks / celery=worker），自己开 Session。
# ---------------------------------------------------------------------------
def execute_run(run_id: int) -> None:
    with _single_flight:
        if _running:
            return  # 已有跑批在执行，理论上创建端点已拒绝，这里兜底
        _running.add(run_id)
    with _cancel_lock:
        _cancel_requested.discard(run_id)
    db = SessionLocal()
    cancelled = False
    try:
        run = db.get(TestRun, run_id)
        if not run or run.status != "running":
            return
        items = (
            db.query(TestRunItem)
            .filter(TestRunItem.run_id == run_id, TestRunItem.verdict == "")
            .order_by(TestRunItem.id)
            .all()
        )
        from . import git_service
        from ..models import Project

        project = db.get(Project, run.project_id)
        branch_row = next(
            (b for b in project.branches if b.name == run.branch), None
        ) if project else None
        run.base_commit = git_service.resolve_branch_commit(
            project, run.branch, branch_row.head_commit if branch_row else ""
        )
        db.commit()

        passed = partial = failed = 0
        for item in items:
            if _cancelled(run_id):
                cancelled = True
                break
            case = db.get(TestCase, item.case_id)
            if not case or not case.content.strip():
                item.verdict = "error"
                item.error = "用例已被删除或内容为空"
                failed += 1
                db.commit()
                continue
            q = Question(
                user_id=run.created_by,
                product_id=project.product_id,
                project_id=project.id,
                branch=run.branch,
                base_commit=run.base_commit,
                content=case.content.strip(),
                llm_config_id=run.llm_config_id,
                model_name=run.model_name,
                thinking=run.thinking,
                status="queued",
                source="test",
            )
            db.add(q)
            db.commit()
            with _cancel_lock:
                _current_question[run_id] = q.id

            from ..routers.questions import _run_analysis

            t0 = time.monotonic()
            _run_analysis(q.id)  # 同步执行：含并发闸门排队与取消检查
            duration = int(time.monotonic() - t0)

            # 分析在 _run_analysis 自己的会话里落库；本会话的身份映射里还留着
            # 创建时的旧快照（上面访问 q.id 已把实例刷新成「未过期」，db.get
            # 会直接命中缓存不再查库）→ 必须强制 refresh，否则评分永远看到
            # status=queued，误判成「分析未完成」。
            q = db.get(Question, q.id)
            db.refresh(q)
            verdict, checks = evaluate_answer(case, q)
            item.question_id = q.id
            item.verdict = verdict
            item.checks_json = json.dumps(checks, ensure_ascii=False)
            item.error = (q.error or "") if q.status != "done" else ""
            item.tokens_used = q.tokens_used or 0
            item.rounds_used = q.rounds_used or 0
            item.duration_seconds = duration
            if verdict == "pass":
                passed += 1
            elif verdict == "partial":
                partial += 1
            else:
                failed += 1
            run.passed = passed
            run.partial = partial
            run.failed = failed
            db.commit()

        run = db.get(TestRun, run_id)
        run.passed = passed
        run.partial = partial
        run.failed = failed
        run.tokens_used = sum(
            t for (t,) in db.query(TestRunItem.tokens_used)
            .filter(TestRunItem.run_id == run_id).all()
        )
        run.status = "done"
        run.finished_at = datetime.now(timezone.utc)
        if cancelled:
            run.error = "已手动取消：部分用例未执行"
        db.commit()
    except Exception as e:  # noqa: BLE001
        db.rollback()
        run = db.get(TestRun, run_id)
        if run:
            run.status = "failed"
            run.error = f"跑批执行异常：{e}"
            run.finished_at = datetime.now(timezone.utc)
            db.commit()
    finally:
        db.close()
        with _single_flight:
            _running.discard(run_id)
        with _cancel_lock:
            _cancel_requested.discard(run_id)
            _current_question.pop(run_id, None)
