"""用量台账写入：消耗产生的那一刻落账，只增不改不删。

设计要点：
- **独立事务**：每次写入用独立的短会话提交。台账是统计用途，绝不能反过来
  影响分析主流程——落账失败只打日志，调用方无感。
- **纯值入参**：不接 ORM 对象。调用方往往刚 commit 完主流程（甚至刚 rollback），
  传主键与快照字符串，避免会话/过期对象纠缠——ORM 对象在跨会话复用时
  可能已过期，读属性会触发意外的查询甚至误判。
- **快照字段**：username / project_name / content_excerpt 在落账时固化，
  账号、项目、提问之后被删除，报表仍然可读。

落账点（全部消耗方）：
1. `_run_analysis` 收尾（questions.py）：analysis 行 + 语义检索 query 行；
2. `build_index` 收尾（indexer.py）：embedding/build 行（成功与失败都记——
   失败前已经向量化过的块，token 也花掉了）；
3. 测试集跑批的提问走同一条 `_run_analysis` 链路，天然覆盖（source=test）。
"""
import logging

from sqlalchemy.orm import Session

from ..database import SessionLocal
from ..models import TokenLedger
from ..timeutil import utcnow

log = logging.getLogger(__name__)


def record_analysis(
    *,
    user_id: int | None,
    username: str,
    model_name: str,
    thinking: str = "",
    prompt: int = 0,
    completion: int = 0,
    tokens: int = 0,
    rounds: int = 0,
    status: str = "done",
    source: str = "normal",
    question_id: int | None = None,
    conversation_id: int | None = None,
    project_id: int | None = None,
    project_name: str = "",
    content_excerpt: str = "",
    created_at=None,
) -> None:
    """分析轮落账。tokens 恒等于 prompt + completion（口径与 questions 一致）。"""
    _insert(kind="analysis", source=source, user_id=user_id,
            username=username, model_name=model_name, thinking=thinking,
            prompt_tokens=prompt, completion_tokens=completion,
            tokens_used=tokens if tokens else prompt + completion,
            rounds_used=rounds, status=status,
            question_id=question_id, conversation_id=conversation_id,
            project_id=project_id, project_name=project_name,
            content_excerpt=(content_excerpt or "")[:200],
            created_at=created_at)


def record_embedding(
    *,
    detail: str,
    user_id: int | None,
    username: str = "",
    model_name: str,
    prompt: int = 0,
    completion: int = 0,
    tokens: int = 0,
    status: str = "ok",
    project_id: int | None = None,
    project_name: str = "",
    items: int = 0,
) -> None:
    """向量调用落账。detail: 'build'=索引构建 / 'query'=检索查询向量化。"""
    _insert(kind="embedding", detail=detail, source="normal", user_id=user_id,
            username=username, model_name=model_name,
            prompt_tokens=prompt, completion_tokens=completion,
            tokens_used=tokens if tokens else prompt + completion,
            status=status, project_id=project_id, project_name=project_name,
            items=items)


def _insert(**fields) -> None:
    """独立短会话写入。任何失败只打日志——账可以晚一秒，主流程不能卡一毫秒。"""
    try:
        db = SessionLocal()
        try:
            fields.setdefault("created_at", utcnow())
            db.add(TokenLedger(**fields))
            db.commit()
        finally:
            db.close()
    except Exception as e:  # noqa: BLE001
        # 台账写失败不影响业务；打日志便于事后补账排查
        log.warning("用量台账写入失败（不影响主流程）: %s", e)


def count_ledger(db: Session) -> int:
    return db.query(TokenLedger).count()
