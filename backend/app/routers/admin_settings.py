# 系统设置（KV 表 system_settings 的读写门面）。
#
# 配置分组：
# 定时同步   auto_sync_enabled / auto_sync_interval_minutes + 最近运行结果
# 配额       daily_question_limit（0 = 不限）
# 语义检索   embedding_*（base_url / model / Key 密文 / 维度 / 批大小 / 并发）
# 索引策略   index_max_branches_per_project（每项目保留几份分支索引，LRU 淘汰）
#            index_build_concurrency（同时跑几个构建任务，默认 1 = 串行）
# 分析并发   analysis_max_concurrent（同时运行的提问分析数，超出排队等待）
#
# 读取一律经 _out() 统一组装（含脱敏与默认值），写入用 PUT 部分更新语义，
# 未传的字段保持原值——避免前端只改一个开关却把其它配置清空。

"""系统设置（管理端）：定时同步、提问配额、embedding / 语义索引。"""

import json
from datetime import datetime

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from ..crypto import encrypt_str, key_tail
from ..database import get_db
from ..deps import require_admin, require_super_admin
from ..models import User
from ..settings_util import as_bool, as_int
from ..services import embedding_service, indexer, scheduler, tool_transport
from ..timeutil import to_iso_utc
from . import questions  # 分析并发闸门的默认值单一来源（questions.DEFAULT_*）

router = APIRouter(prefix="/admin/settings", tags=["admin-settings"])


def _iso(v: str | None) -> str | None:
    if not v:
        return None
    try:
        return to_iso_utc(datetime.fromisoformat(v))
    except ValueError:
        return None


# 统一出参：所有配置项 + 默认值 + Key 掩码 + 各项的合法区间。
# 前端表单只认这个结构，新增配置项时改这一处即可。
def _out(db: Session) -> dict:
    enabled = as_bool(scheduler.get_setting(db, "auto_sync_enabled"))
    interval = as_int(
        scheduler.get_setting(db, "auto_sync_interval_minutes", "30"), 30, 1)
    last_result: dict = {}
    raw = scheduler.get_setting(db, "auto_sync_last_result", "")
    if raw:
        try:
            last_result = json.loads(raw)
        except json.JSONDecodeError:
            last_result = {}
    try:
        quota = max(0, int(scheduler.get_setting(db, "daily_question_limit", "0")))
    except ValueError:
        quota = 0
    return {
        "auto_sync_enabled": enabled,
        "auto_sync_interval_minutes": interval,
        "daily_question_limit": quota,
        "last_run_at": _iso(last_result.get("at")),
        "last_run_summary": {
            k: last_result.get(k) for k in ("total", "ok", "failed")
        } if last_result else None,
        "last_run_results": last_result.get("results", []),
        # ---- 语义索引 / embedding ----
        "auto_index_enabled": as_bool(
            scheduler.get_setting(db, "auto_index_enabled")),
        # 混合检索开关（dense + 词法 BM25 的 RRF 融合）
        "hybrid_search": as_bool(scheduler.get_setting(
            db, "hybrid_search", indexer.HYBRID_ENABLED_DEFAULT)),
        # MCP 工具通道（Agent 经 /mcp 调用同一批工具）。
        # 回显的是**实际生效值**：没设置过时跟随环境变量，所以这里不能只读
        # system_settings，否则界面会显示「关」但实际在走 MCP。
        "mcp_tool_enabled": tool_transport.mcp_enabled(db),
        "embedding_enabled": as_bool(
            scheduler.get_setting(db, "embedding_enabled")),
        "embedding_configured": embedding_service.embedding_configured(db),
        "embedding_base_url": scheduler.get_setting(db, "embedding_base_url", ""),
        "embedding_model": scheduler.get_setting(db, "embedding_model", ""),
        "embedding_key_tail": scheduler.get_setting(db, "embedding_api_key_tail", ""),
        "embedding_dim": _int_or(scheduler.get_setting(db, "embedding_dim", "0"), 0),
        "embedding_batch_size": max(1, min(
            embedding_service.MAX_BATCH_SIZE,
            _int_or(scheduler.get_setting(db, "embedding_batch_size", "10"),
                    embedding_service.DEFAULT_BATCH_SIZE),
        )),
        "embedding_concurrency": max(1, min(
            embedding_service.MAX_CONCURRENCY,
            _int_or(scheduler.get_setting(db, "embedding_concurrency", "1"),
                    embedding_service.DEFAULT_CONCURRENCY),
        )),
        # 每项目保留的分支索引上限（超出按最近使用淘汰）
        "index_max_branches_per_project": _int_or(
            scheduler.get_setting(db, "index_max_branches_per_project", "3"), 3),
        # 全局同时进行的索引构建任务数（1 = 串行排队）
        "index_build_concurrency": max(1, min(
            indexer.MAX_BUILD_CONCURRENCY,
            _int_or(scheduler.get_setting(db, "index_build_concurrency", "1"), 1),
        )),
        # 全局同时运行的提问分析数（超出排队，见 questions._wait_for_slot）
        "analysis_max_concurrent": max(1, min(
            16,
            _int_or(scheduler.get_setting(
                db, "analysis_max_concurrent",
                str(questions.DEFAULT_ANALYSIS_MAX_CONCURRENT)),
                questions.DEFAULT_ANALYSIS_MAX_CONCURRENT),
        )),
    }


def _int_or(v: str, default: int) -> int:
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


class SettingsIn(BaseModel):
    auto_sync_enabled: bool | None = None
    auto_sync_interval_minutes: int | None = Field(default=None, ge=1, le=1440)
    # 每人每日提问上限（含追问），0 = 不限
    daily_question_limit: int | None = Field(default=None, ge=0, le=10000)
    # 语义索引
    auto_index_enabled: bool | None = None
    hybrid_search: bool | None = None  # dense + 词法混合检索开关
    # MCP 工具通道：True 时 Agent 经 /mcp 调用工具，False 走进程内直调
    mcp_tool_enabled: bool | None = None
    embedding_enabled: bool | None = None
    embedding_base_url: str | None = Field(default=None, max_length=512)
    embedding_model: str | None = Field(default=None, max_length=128)
    # 传入明文则更新；空串清除；None 不动
    embedding_api_key: str | None = Field(default=None, max_length=512)
    # 批量策略：单次请求文本条数 / 并发请求数
    embedding_batch_size: int | None = Field(default=None, ge=1, le=256)
    embedding_concurrency: int | None = Field(default=None, ge=1, le=16)
    # 每项目保留的分支索引上限（超出按最近使用淘汰）
    index_max_branches_per_project: int | None = Field(default=None, ge=1, le=10)
    # 全局同时进行的索引构建任务数（1 = 所有构建任务串行排队）
    index_build_concurrency: int | None = Field(default=None, ge=1, le=8)
    # 全局同时运行的提问分析数（超出排队等待）
    analysis_max_concurrent: int | None = Field(default=None, ge=1, le=16)


@router.get("")
def get_settings(db: Session = Depends(get_db), _: User = Depends(require_admin)):
    return _out(db)


@router.put("")
def update_settings(
    body: SettingsIn,
    db: Session = Depends(get_db),
    user: User = Depends(require_super_admin),
):
    # 写设置限超管：这里能改 embedding_base_url，而建索引会把**整仓代码分块原文**
    # POST 到该地址——与 LLM 配置（可改 base_url 即等于可外发代码）同一条风险线，
    # 权限必须一致。读接口仍对 admin 开放，便于日常查看。
    if body.auto_sync_enabled is not None:
        scheduler.set_setting(
            db, "auto_sync_enabled", "1" if body.auto_sync_enabled else "0",
            updated_by=user.id,
        )
    if body.auto_sync_interval_minutes is not None:
        scheduler.set_setting(
            db, "auto_sync_interval_minutes", str(body.auto_sync_interval_minutes),
            updated_by=user.id,
        )
    if body.daily_question_limit is not None:
        scheduler.set_setting(
            db, "daily_question_limit", str(body.daily_question_limit),
            updated_by=user.id,
        )
    # ---- 语义索引 / embedding ----
    if body.auto_index_enabled is not None:
        scheduler.set_setting(
            db, "auto_index_enabled", "1" if body.auto_index_enabled else "0",
            updated_by=user.id,
        )
    if body.hybrid_search is not None:
        scheduler.set_setting(
            db, "hybrid_search", "1" if body.hybrid_search else "0",
            updated_by=user.id,
        )
    if body.mcp_tool_enabled is not None:
        # 写显式的 local / mcp，而不是「清空回到环境变量」——界面点过之后
        # 就以界面为准，避免出现「改了却好像没改」的第三种状态。
        scheduler.set_setting(
            db, tool_transport.KEY,
            "mcp" if body.mcp_tool_enabled else "local",
            updated_by=user.id,
        )
    if body.embedding_enabled is not None:
        scheduler.set_setting(
            db, "embedding_enabled", "1" if body.embedding_enabled else "0",
            updated_by=user.id,
        )
    if body.embedding_base_url is not None:
        scheduler.set_setting(db, "embedding_base_url", body.embedding_base_url.strip(),
                              updated_by=user.id)
    if body.embedding_model is not None:
        scheduler.set_setting(db, "embedding_model", body.embedding_model.strip(),
                              updated_by=user.id)
    if body.embedding_batch_size is not None:
        scheduler.set_setting(db, "embedding_batch_size",
                              str(body.embedding_batch_size), updated_by=user.id)
    if body.embedding_concurrency is not None:
        scheduler.set_setting(db, "embedding_concurrency",
                              str(body.embedding_concurrency), updated_by=user.id)
    if body.index_max_branches_per_project is not None:
        scheduler.set_setting(db, "index_max_branches_per_project",
                              str(body.index_max_branches_per_project),
                              updated_by=user.id)
    if body.index_build_concurrency is not None:
        scheduler.set_setting(db, "index_build_concurrency",
                              str(body.index_build_concurrency),
                              updated_by=user.id)
    if body.analysis_max_concurrent is not None:
        scheduler.set_setting(db, "analysis_max_concurrent",
                              str(body.analysis_max_concurrent),
                              updated_by=user.id)
    if body.embedding_api_key is not None:
        key = body.embedding_api_key.strip()
        if key:
            scheduler.set_setting(db, "embedding_api_key_enc", encrypt_str(key),
                                  updated_by=user.id)
            scheduler.set_setting(db, "embedding_api_key_tail", key_tail(key),
                                  updated_by=user.id)
        else:
            scheduler.set_setting(db, "embedding_api_key_enc", "", updated_by=user.id)
            scheduler.set_setting(db, "embedding_api_key_tail", "", updated_by=user.id)
    return _out(db)


class EmbeddingTestIn(BaseModel):
    base_url: str | None = Field(default=None, max_length=512)
    api_key: str | None = Field(default=None, max_length=512)  # 空则用已存密钥
    model: str | None = Field(default=None, max_length=128)


# embedding 连通测试：用传入的明文 Key 或库里已存的 Key，返回是否通与向量维度。
# 限超管：这个接口会把**已存的 Key** 发往调用方指定的 base_url，
# 对 admin 开放等于允许把密钥外带到任意地址。
@router.post("/embedding-test")
def embedding_test(
    body: EmbeddingTestIn,
    db: Session = Depends(get_db),
    user: User = Depends(require_super_admin),
):
    """embedding 连通测试：表单值优先，缺省回退已存配置。"""
    base_url = (body.base_url or scheduler.get_setting(db, "embedding_base_url", "")).strip()
    model = (body.model or scheduler.get_setting(db, "embedding_model", "")).strip()
    if not base_url or not model:
        return {"ok": False, "message": "请先填写 Base URL 与模型名", "dim": 0}
    if body.api_key and body.api_key.strip():
        api_key = body.api_key.strip()
    else:
        enc = scheduler.get_setting(db, "embedding_api_key_enc", "")
        if not enc:
            return {"ok": False, "message": "尚未保存 API Key，请先填写", "dim": 0}
        from ..crypto import decrypt_str

        try:
            api_key = decrypt_str(enc)
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "message": f"已存密钥解密失败：{e}", "dim": 0}
    ok, msg, dim = embedding_service.test_embedding(base_url, api_key, model)
    if ok:
        # 记录维度，供索引构建与检索一致性校验
        scheduler.set_setting(db, "embedding_dim", str(dim), updated_by=user.id)
    return {"ok": ok, "message": msg, "dim": dim}


@router.post("/sync-now")
def sync_now(db: Session = Depends(get_db), _: User = Depends(require_admin)):
    """立即执行一轮全量同步（同步等待结果）。"""
    result = scheduler.trigger_once(db)
    return {
        "message": (
            f"同步完成：共 {result['total']} 个项目，"
            f"成功 {result['ok']}，失败 {result['failed']}"
        ),
        "last_run": result,
    }
