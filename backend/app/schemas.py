# 接口契约层（Pydantic）：请求体 *In、响应体 *Out，与 models.py 的表结构解耦。
#
# 命名与约定：
# - *In   → 请求体，负责字段校验（长度、范围），默认值即业务默认行为；
# - *Out  → 响应体，model_config = from_attributes 时可直接由 ORM 对象 model_validate；
# - Patch 类字段全部 Optional，None 表示「本次不改」，区别于「改为空」；
# - 时间字段一律用 UtcDatetime（见下），保证前端能正确换算时区。
#
# 刻意不回显的字段：auth_token、api_key、ssh_private_key —— 只在 *In 里出现，*Out 永远没有。

from datetime import datetime
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, PlainSerializer

from .timeutil import to_iso_utc

# 所有对外暴露的时间字段都用它：统一输出带 Z 的 UTC ISO 8601，
# 前端 new Date(...) 便能按设备时区正确换算（否则 naive 串会被当本地时间）。
UtcDatetime = Annotated[
    datetime, PlainSerializer(to_iso_utc, return_type=str, when_used="json")
]


# ---------- Auth ----------
# 认证：登录、改密。改密强制 6~64 位（弱口令由前端提示 + 后端长度兜底）。
class LoginIn(BaseModel):
    username: str
    password: str


class ChangePasswordIn(BaseModel):
    old_password: str
    new_password: str = Field(min_length=6, max_length=64)


class UserOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    username: str
    role: str
    is_active: bool
    must_change_password: bool = False
    created_at: UtcDatetime | None = None


# ---------- Product ----------
# 产品：入参与出参（出参带创建时间，列表页展示用）。
class ProductIn(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    description: str = ""


class ProductOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    name: str
    description: str
    created_at: UtcDatetime | None = None


# ---------- Project ----------
# 项目：新建时给全量字段；SSH 与 HTTP(S) 二选一（按 git_url 的形态判断方式）。
class ProjectIn(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    description: str = Field(default="", max_length=2000)
    # SSH（git@host:org/repo.git / ssh://...）或 HTTP(S)（http://... / https://...）
    git_url: str = Field(min_length=1, max_length=512)
    default_branch: str = "main"
    language_hint: str = ""
    # HTTP(S) 私有仓库的可选凭据；SSH 方式忽略
    auth_user: str = Field(default="", max_length=128)
    auth_token: str = Field(default="", max_length=512)


# 项目局部更新：只改传入的字段；clear_auth=True 表示清空 HTTP 凭据（转匿名访问）。
class ProjectPatchIn(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=128)
    description: str | None = Field(default=None, max_length=2000)
    git_url: str | None = Field(default=None, min_length=1, max_length=512)
    default_branch: str | None = Field(default=None, max_length=128)
    language_hint: str | None = Field(default=None, max_length=64)
    auth_user: str | None = Field(default=None, max_length=128)
    auth_token: str | None = Field(default=None, max_length=512)
    # True=清空凭据（转为匿名访问公开仓库）
    clear_auth: bool = False


# 项目出参：不包含任何密钥；has_auth 只告诉你「配没配凭据」，不告诉你是什么。
class ProjectOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    product_id: int
    name: str
    description: str = ""
    git_url: str
    default_branch: str
    language_hint: str
    ssh_public_key: str
    status: str
    last_error: str
    last_synced_at: UtcDatetime | None = None
    # 认证用户名（非敏感，供编辑弹窗回填；令牌/密码永不回显）
    auth_user: str = ""
    # 以下两个不是 ORM 字段，由路由层填充（给默认值以便 model_validate 通过）
    url_type: str = "ssh"
    has_auth: bool = False


class EnsureSyncOut(BaseModel):
    """「去提问」前的自动同步结果（时间比对全部在服务端完成）。"""

    # 本次是否真的执行了同步（缓存还新鲜时为 False）
    synced: bool
    # fresh=还新鲜无需同步 / synced=已同步 / busy=已有同步在进行 / failed=同步失败
    reason: str
    ok: bool = True
    # 可直接展示给用户的中文说明
    message: str = ""
    server_time: UtcDatetime
    last_synced_at: UtcDatetime | None = None
    # 点击时刻（服务端）距上次同步的秒数；从未同步过为 None
    age_seconds: int | None = None
    # 当前生效的新鲜度阈值（秒），前端提示文案据此展示，避免前后端各写一个 5 分钟
    max_age_seconds: int


class BranchOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    name: str
    head_commit: str
    is_default: bool


class SshKeyOut(BaseModel):
    public_key: str


class TestResult(BaseModel):
    ok: bool
    message: str
    # 视觉能力探测结论（unknown/yes/no）与说明，供配置页展示
    vision: str = "unknown"
    vision_note: str = ""


# ---------- Question ----------
# 单轮提问创建接口（POST /questions）已随单轮模式下线；
# 提问统一通过 POST /conversations（首轮）与 /conversations/followup（追问）创建。


class BulkIdsIn(BaseModel):
    ids: list[int] = Field(min_length=1, max_length=200)


class CodeLocation(BaseModel):
    file: str
    line_start: int = 0
    line_end: int = 0
    snippet: str = ""
    explanation: str = ""
    # 幻觉治理：该 文件:行号 是否已在冻结工作副本中回查存在
    verified: bool | None = None


class AttachmentOut(BaseModel):
    """提问截图元数据（文件本身存服务端 data/uploads/，按 id 鉴权读取）。"""
    id: str
    name: str = ""
    size: int = 0
    mime: str = "image/png"


# 答案结构（LLM 必须按此 JSON 输出，analyzer 再做校验与引用回查）：
# summary 结论 / reasons 原因链 / code_locations 代码位置 / conditions 前提条件 /
# uncertainties 待确认项；confidence 与 citation_check 是幻觉治理产物。
class AnswerOut(BaseModel):
    answer_type: str = "issue"  # issue=异常排查 / question=咨询了解
    summary: str = ""
    reasons: list[str] = []
    code_locations: list[CodeLocation] = []
    conditions: str = ""
    uncertainties: list[str] = []
    # 置信度（幻觉治理）：high / medium / low，旧数据可能为空
    confidence: str = ""
    # 引用校验统计：{"checked": n, "verified": m}
    citation_check: dict | None = None


# 提问出参：含冗余的 product_name / project_name / username，省掉前端再查一次。
class QuestionOut(BaseModel):
    id: int
    product_id: int
    project_id: int
    branch: str
    base_commit: str
    conversation_id: int | None = None
    seq: int = 1
    content: str
    # 本轮截图（多模态提问）；历史轮次只保留元数据用于回看
    attachments: list[AttachmentOut] = []
    # 本轮实际使用的模型配置 / 模型名 / 思考程度（留痕）
    llm_config_id: int | None = None
    model_name: str = ""
    thinking: str = ""
    status: str
    answer: AnswerOut | None = None
    error: str
    tokens_used: int
    rounds_used: int
    created_at: UtcDatetime
    finished_at: UtcDatetime | None = None
    product_name: str = ""
    project_name: str = ""
    username: str = ""


# ---------- Conversation（多轮会话） ----------
# 会话出参：question_count / tokens_used 是聚合值，active 表示会话内还有分析在跑。
class ConversationOut(BaseModel):
    id: int
    product_id: int
    project_id: int
    branch: str
    base_commit: str
    title: str
    question_count: int = 0
    tokens_used: int = 0
    # 会话级思考档位 / 模型选择（用户最近一次在该会话的选择，用于换设备后恢复）
    thinking: str = "low"
    llm_config_id: int | None = None
    # 会话内是否还有进行中的分析
    active: bool = False
    created_at: UtcDatetime
    updated_at: UtcDatetime | None = None
    product_name: str = ""
    project_name: str = ""


class FollowupIn(BaseModel):
    # 基于哪条提问追问（若该提问尚无会话，则自动创建会话并把它作为第 1 轮）
    question_id: int
    # 允许空串：只发截图不写字是合法提问（路由层校验「文字或截图至少其一」）。
    # 之前写死 min_length=1，导致「纯截图提问」在校验层就 422，前端却能提交空文本。
    content: str = Field(min_length=0, max_length=4000)
    # 本轮截图：需先调 POST /attachments 上传，这里只传元数据
    attachments: list[AttachmentOut] = []
    # 本轮模型选择：为空则用管理员配置的默认模型
    llm_config_id: int | None = None
    # 思考程度：off/low/high/max（默认 low = 快速）；非法值后端会收敛到默认档
    thinking: str = Field(default="low", max_length=16)


class ConversationCreateIn(BaseModel):
    product_id: int
    project_id: int
    branch: str
    # 同上：纯截图提问允许空文本
    content: str = Field(min_length=0, max_length=4000)
    attachments: list[AttachmentOut] = []
    llm_config_id: int | None = None
    thinking: str = Field(default="low", max_length=16)


class ConversationSettingsIn(BaseModel):
    """会话级模型 / 思考档位的即时保存（改下拉但还没发消息也要记住）。

    只更新请求里出现的字段：省略 = 不动，null = 清除（仅 llm_config_id 有意义）。
    """

    thinking: str | None = Field(default=None, max_length=16)
    llm_config_id: int | None = None


# ---------- LLM Config ----------
# LLM 配置：新增时 api_key 必填、编辑时留空表示「沿用原 Key」（前端只回显掩码）。
class LlmConfigIn(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    base_url: str
    api_key: str = ""
    model: str
    temperature: float = 0.0
    # 单次输出上限（非上下文窗口）：表单与后端同界限 512~1,000,000，
    # 实际须 ≤ 模型自身 max output，超了由上游 400 报错。与 _BUDGET_CAP 无关。
    max_tokens: int = Field(default=4096, ge=512, le=1_000_000)
    # 上限不在这里拒绝（老库里可能存着 30），由路由按 MAX_AGENT_ROUNDS_CAP 收敛后落库，
    # 避免「打开旧配置直接保存就 422」这种升级即报错的体验
    max_agent_rounds: int = Field(default=12, ge=1)
    timeout: int = 120
    is_default: bool = False
    # unknown/yes/no；新增时留空则按 unknown，编辑时传值即为人工覆盖
    vision_support: str | None = None


class LlmConfigOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    name: str
    base_url: str
    model: str
    temperature: float
    max_tokens: int
    max_agent_rounds: int
    timeout: int
    is_default: bool
    # 视觉能力：unknown=未探测 / yes=支持图片 / no=仅文本
    vision_support: str = "unknown"
    vision_note: str = ""


# ---------- Common ----------
class Msg(BaseModel):
    message: str


class Ok(BaseModel):
    ok: bool
    data: Any = None


# ---------- Feedback（bad case 用户标注） ----------
class FeedbackIn(BaseModel):
    # good=有帮助 / partial=部分正确 / bad=有误
    verdict: str = Field(min_length=1, max_length=16)
    # 原因多选：结论错误 / 代码位置不对 / 引用了不存在的代码 / 没找到相关逻辑 / 答非所问 / 其他
    reason_tags: list[str] = []
    comment: str = Field(default="", max_length=2000)


class FeedbackOut(BaseModel):
    verdict: str
    reason_tags: list[str] = []
    comment: str = ""
    updated_at: UtcDatetime


# ---------- 坏例处置（状态机 + 归因，管理员专用） ----------
class BadcaseTriageIn(BaseModel):
    # open=待处理 / triaged=已归因 / converted=已转用例 / ignored=已忽略
    status: str = Field(min_length=1, max_length=20)
    # index_stale/retrieval_miss/generation_error/context_trim/other，可空
    cause: str = Field(default="", max_length=20)
    note: str = Field(default="", max_length=2000)


# ---------- TestSet（测试集：用例 / 跑批） ----------
class TestCaseIn(BaseModel):
    project_id: int
    branch: str = Field(default="", max_length=255)
    title: str = Field(default="", max_length=255)
    content: str = Field(min_length=1, max_length=4000)
    # 评分期望（结构见 services/test_runner.evaluate_answer 注释）
    expect: dict = {}
    enabled: bool = True


class TestCaseOut(BaseModel):
    id: int
    project_id: int
    project_name: str = ""
    branch: str = ""
    title: str = ""
    content: str
    expect: dict = {}
    source: str = "manual"
    source_question_id: int | None = None
    enabled: bool = True
    created_by: int
    created_by_name: str = ""
    created_at: UtcDatetime
    updated_at: UtcDatetime | None = None


class TestCaseImportItem(BaseModel):
    """单条导入用例。字段与手工建用例一致，但 project_id 由外层统一指定
    （导出的文件本身可跨项目复用，导入时再选落到哪个项目/分支）。"""

    title: str = Field(default="", max_length=255)
    content: str = Field(min_length=1, max_length=4000)
    branch: str = Field(default="", max_length=255)
    expect: dict = {}
    enabled: bool = True


class TestCaseImportIn(BaseModel):
    project_id: int
    # 用例自身没写 branch 时的默认分支；仍为空 = 不限分支
    branch: str = Field(default="", max_length=255)
    cases: list[TestCaseImportItem] = Field(min_length=1, max_length=500)
    # 同一项目内按「问题原文完全相同」判重，默认跳过已存在的
    skip_existing: bool = True


class TestRunCreateIn(BaseModel):
    project_id: int
    branch: str = Field(min_length=1, max_length=255)
    llm_config_id: int | None = None
    thinking: str = Field(default="low", max_length=16)
    # 不传 = 该项目全部启用的用例（branch 为空或不匹配的也会跑：用例 branch 是
    # 「建议分支」，跑批分支以 run 为准）
    case_ids: list[int] = []
