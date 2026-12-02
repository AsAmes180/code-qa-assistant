# 数据模型（SQLAlchemy 2.0 Mapped 风格）：共 19 张表，按职责分五组。
#
# 身份与授权：users / refresh_tokens / products / projects / branches / user_products / permission_requests
# 会话与提问：conversations / questions（会话冻结 base_commit，提问按 seq 排列）/ question_feedbacks
# 配置与治理：llm_configs / system_settings / audit_logs
# 语义索引  ：index_states（分支级状态）/ code_chunks（分块+向量）/ code_symbols（符号）
# 测试集    ：test_cases / test_runs / test_run_items（bad case 回归）
#
# 三条贯穿全库的约定：
# 1) 所有时间列存 UTC（默认值统一用本文件的 utcnow，输出经 schemas.UtcDatetime 转带 Z 的 ISO）；
# 2) 敏感字段只存密文/摘要：api_key_enc、ssh_private_key_enc、auth_token_enc 为 Fernet 密文，
#    refresh_tokens.token_hash 为 SHA-256 摘要（明文只在签发那一刻存在）；
# 3) 唯一约束承担幂等职责：分支名、索引分块位置、符号位置都建了联合唯一键，
#    重复构建时靠 INSERT OR IGNORE / 先删后插保证不重复落库。

from datetime import datetime, timezone

from sqlalchemy import (
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .database import Base


# 时间列默认值。用带时区的 UTC，避免服务器时区不同导致排序/比较错乱。
def utcnow():
    return datetime.now(timezone.utc)


# 账号：三角色（super_admin / admin / user），口令用 bcrypt 哈希。
# password_hash 允许为空——给 LDAP/SSO 账号预留（无本地口令）。
class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    password_hash: Mapped[str | None] = mapped_column(String(255), nullable=True)
    role: Mapped[str] = mapped_column(String(20), default="user")  # super_admin/admin/user
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    # 口令由他人设定（初始超管、管理员创建账号或重置密码）时为 True，
    # 登录后必须先自行改密，否则除「查看自己 / 改密」外的接口一律 403
    must_change_password: Mapped[bool] = mapped_column(Boolean, default=False)
    # 登录纪元（单会话 / 登录唯一性）：每次「新的登录」换一个新随机值，
    # 并写进访问令牌的 ep 声明。其它设备手里的旧令牌 ep 与之不符，
    # 校验时即判定「账号已在别处登录」，立即失效（不等 30 分钟自然过期）。
    # 空串 = 历史账号尚未在本版本登录过，此时不做比对，避免升级瞬间全员掉线。
    session_epoch: Mapped[str] = mapped_column(String(32), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


# 产品：权限的最小授予单位（授权到产品，产品下的项目/分支自动可见）。
class Product(Base):
    __tablename__ = "products"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(128), unique=True)
    description: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    projects: Mapped[list["Project"]] = relationship(back_populates="product")


class Project(Base):
    """一个项目 = 一个 Git 仓库（Gitea），隶属于某个产品。"""

    __tablename__ = "projects"

    id: Mapped[int] = mapped_column(primary_key=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id"), index=True)
    name: Mapped[str] = mapped_column(String(128))
    description: Mapped[str] = mapped_column(Text, default="")
    # 支持 SSH（git@host:org/repo.git / ssh://...）与 HTTP(S)（http://... / https://...）
    git_url: Mapped[str] = mapped_column(String(512))
    # HTTP(S) 方式的可选凭据：令牌加密存储，仅服务端解密使用，接口永不回显
    auth_user: Mapped[str] = mapped_column(String(128), default="")
    auth_token_enc: Mapped[str] = mapped_column(Text, default="")
    default_branch: Mapped[str] = mapped_column(String(128), default="main")
    language_hint: Mapped[str] = mapped_column(String(64), default="")
    ssh_public_key: Mapped[str] = mapped_column(Text, default="")
    ssh_private_key_enc: Mapped[str] = mapped_column(Text, default="")
    # ok / error / pending
    status: Mapped[str] = mapped_column(String(20), default="pending")
    last_error: Mapped[str] = mapped_column(Text, default="")
    last_synced_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    product: Mapped["Product"] = relationship(back_populates="projects")
    branches: Mapped[list["Branch"]] = relationship(
        back_populates="project", cascade="all, delete-orphan"
    )

    # ---- 语义索引状态（冗余在项目上，便于列表展示与轮询） ----
    # none（空串）= 从未建过索引 / running / ok / error
    index_status: Mapped[str] = mapped_column(String(20), default="")
    index_branch: Mapped[str] = mapped_column(String(255), default="")
    index_commit: Mapped[str] = mapped_column(String(64), default="")
    # JSON：{files, chunks, symbols, dim, model}
    index_stats: Mapped[str] = mapped_column(Text, default="")
    index_error: Mapped[str] = mapped_column(Text, default="")
    indexed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


# 分支快照：每次同步后刷新 head_commit，是「提问时冻结 commit」的来源。
class Branch(Base):
    __tablename__ = "branches"
    __table_args__ = (UniqueConstraint("project_id", "name", name="uq_branch"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id"), index=True)
    name: Mapped[str] = mapped_column(String(255))
    head_commit: Mapped[str] = mapped_column(String(64), default="")
    is_default: Mapped[bool] = mapped_column(Boolean, default=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )

    project: Mapped["Project"] = relationship(back_populates="branches")


class UserProduct(Base):
    """用户 ↔ 产品授权关系。"""

    __tablename__ = "user_products"

    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id"), primary_key=True
    )
    product_id: Mapped[int] = mapped_column(
        ForeignKey("products.id"), primary_key=True
    )
    granted_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    granted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Conversation(Base):
    """多轮会话：同一产品/项目/分支上的连续追问。

    会话冻结 base_commit（取首轮提问时的分支 head），保证会话内
    各轮分析与重读看到的代码一致（可复现性约定，见设计文档 §2.4）。
    """

    __tablename__ = "conversations"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id"), index=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id"), index=True)
    branch: Mapped[str] = mapped_column(String(255))
    base_commit: Mapped[str] = mapped_column(String(64), default="")
    # 取首轮提问内容截断，用于会话列表展示
    title: Mapped[str] = mapped_column(String(128), default="")
    # 会话级思考档位：用户最近一次在该会话选的档位，换设备打开会话时据此恢复。
    # 单条提问的实际档位仍以 questions.thinking 为准（会话内允许逐轮改）。
    thinking: Mapped[str] = mapped_column(String(16), default="low")
    # 会话级模型选择：同上，None = 未指定（用管理员配置的默认模型）。
    # 指向的配置被删除时自动回落默认，历史会话不受影响。
    llm_config_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


# 一轮提问：状态机 queued → running → done/failed。
# answer_json / progress_json 直接存 JSON 文本（结构随提示词演进，用 JSON 列比拆表灵活）。
# 注意：branch + base_commit 是这一轮分析的「代码坐标」，分析期间不再变化。
class Question(Base):
    __tablename__ = "questions"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id"), index=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id"), index=True)
    branch: Mapped[str] = mapped_column(String(255))
    base_commit: Mapped[str] = mapped_column(String(64), default="")
    # 所属多轮会话（None = 单轮提问）；会话内按 seq 递增
    conversation_id: Mapped[int | None] = mapped_column(
        ForeignKey("conversations.id"), nullable=True, index=True
    )
    seq: Mapped[int] = mapped_column(Integer, default=1)
    content: Mapped[str] = mapped_column(Text)
    # 本轮问题附带的截图（JSON 数组）：[{"id","name","size","mime"}, ...]
    # 文件落盘在 data/uploads/<id>，仅在当前轮随消息传给视觉模型，不进入多轮历史
    attachments: Mapped[str | None] = mapped_column(Text, nullable=True)
    # 本轮使用的模型配置与思考程度（None/空 = 默认配置、模型默认思考行为）
    # 留痕目的：同一会话不同轮次可能选不同模型，出问题时能回溯当时的模型参数
    llm_config_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    model_name: Mapped[str] = mapped_column(String(128), default="")
    thinking: Mapped[str] = mapped_column(String(16), default="")
    # normal=用户提问 / test=测试集跑批生成的提问（不占配额、不计入质量报表用户口径）
    source: Mapped[str] = mapped_column(String(16), default="normal", index=True)
    # queued / running / done / failed
    status: Mapped[str] = mapped_column(String(20), default="queued", index=True)
    answer_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    # 分析过程事件（JSON 数组）：每轮思路与工具结果，供任务结束后回看
    progress_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    error: Mapped[str] = mapped_column(Text, default="")
    tokens_used: Mapped[int] = mapped_column(Integer, default=0)
    # token 用量拆成「输入 / 输出」。
    # 口径是纯计数，不区分任何厂商的缓存命中——换模型后数字依然可比。
    # prompt_tokens 高 = 上下文在重复重发（历史轮次被反复带上）；
    # completion_tokens 高 = 模型输出/思考开销大。tokens_used 恒等于两者之和。
    prompt_tokens: Mapped[int] = mapped_column(Integer, default=0)
    completion_tokens: Mapped[int] = mapped_column(Integer, default=0)
    rounds_used: Mapped[int] = mapped_column(Integer, default=0)
    # 本轮实际允许的最大检索轮数（运行时按 MAX_AGENT_ROUNDS_CAP 收敛后的值）。
    # rounds_used >= round_limit 说明结论是被轮数截断的，前端据此提示「可继续深挖」
    round_limit: Mapped[int] = mapped_column(Integer, default=0)
    # 与同会话上一条提问的内容相似度（余弦，0~1；NULL=未计算：单轮提问/
    # 未配置 embedding/计算失败）。超过阈值（quality_signals.REPHRASE_SIM_THRESHOLD）
    # 视为「疑似换措辞重问」——最强的隐性不满信号，只作质量报表的辅助证据，
    # 不参与任何评分口径（业界纪律：隐式信号不做硬标签）。
    rephrase_sim: Mapped[float | None] = mapped_column(Float, nullable=True)
    # bad case 处置三件套（管理员在坏例清单上操作；对普通用户不可见）：
    # 状态机 ""(未处理，视同 open) → open(待处理) → triaged(已归因) →
    #   converted(已转用例，由 convert 接口自动写) / ignored(已忽略)
    badcase_status: Mapped[str] = mapped_column(String(20), default="")
    # 归因：index_stale(索引过期) / retrieval_miss(检索未命中) /
    #   generation_error(生成错误) / context_trim(上下文裁剪) / other(其他)
    badcase_cause: Mapped[str] = mapped_column(String(20), default="")
    badcase_note: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    product: Mapped["Product"] = relationship()
    project: Mapped["Project"] = relationship()


# 提问反馈（bad case 用户标注）：一题一条，重复提交覆盖更新（user_id 记最后一次标注人）。
# verdict: good=有帮助 / partial=部分正确 / bad=有误；reason_tags 是 JSON 数组字符串。
class QuestionFeedback(Base):
    __tablename__ = "question_feedbacks"

    id: Mapped[int] = mapped_column(primary_key=True)
    question_id: Mapped[int] = mapped_column(
        ForeignKey("questions.id"), unique=True, index=True
    )
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    verdict: Mapped[str] = mapped_column(String(16), index=True)
    reason_tags: Mapped[str] = mapped_column(Text, default="[]")
    comment: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


# 大模型配置（OpenAI 兼容）：可配多套，is_default 标记默认。
# api_key 只存密文 + 末四位（api_key_tail），列表页展示掩码而无需解密。
class LlmConfig(Base):
    __tablename__ = "llm_configs"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(128), unique=True)
    base_url: Mapped[str] = mapped_column(String(512))
    api_key_enc: Mapped[str] = mapped_column(Text)
    api_key_tail: Mapped[str] = mapped_column(String(8), default="")
    model: Mapped[str] = mapped_column(String(128))
    temperature: Mapped[float] = mapped_column(default=0.0)
    max_tokens: Mapped[int] = mapped_column(Integer, default=4096)
    max_agent_rounds: Mapped[int] = mapped_column(Integer, default=12)
    timeout: Mapped[int] = mapped_column(Integer, default=120)
    is_default: Mapped[bool] = mapped_column(Boolean, default=False)
    # 视觉（多模态）能力：unknown=未探测 / yes=支持图片输入 / no=仅文本。
    # 由「测试连通」时的小图探测自动写入，管理员可在配置表单里手动覆盖。
    vision_support: Mapped[str] = mapped_column(String(10), default="unknown")
    vision_note: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class PermissionRequest(Base):
    """用户对某个产品的权限申请与审批结果。

    一个用户对一个产品同一时刻只允许有一条待审批记录（由接口层校验）；
    历史记录保留，便于审计「谁在什么时候批的、理由是什么」。
    """

    __tablename__ = "permission_requests"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id"), index=True)
    # 申请理由（用户填写，可选）
    reason: Mapped[str] = mapped_column(Text, default="")
    # pending / approved / rejected / cancelled
    status: Mapped[str] = mapped_column(String(20), default="pending", index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    reviewed_by: Mapped[int | None] = mapped_column(
        ForeignKey("users.id"), nullable=True
    )
    reviewed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # 审批备注（拒绝时必填，说明原因）
    review_note: Mapped[str] = mapped_column(Text, default="")


class RefreshToken(Base):
    """刷新令牌：库里只存 SHA-256 摘要，明文仅在下发时可见一次。

    访问令牌短效（默认 30 分钟），刷新令牌长效（默认 7 天）且可撤销；
    改密 / 禁用账号时全部吊销，防止旧会话继续可用。

    `family_id` 表示「一次登录 = 一个家族」：本次登录签发的令牌及其历次旋转
    都同属一个家族。用处有两个——
    1. 复用检测：已吊销的令牌又被使用，说明它被复制过，此时吊销**整个家族**
       （单吊销当前令牌不够，攻击者手里往往已经是旋转后的新令牌）；
    2. 设备管理：一个家族就等于「个人中心 - 登录设备」里的一行。
    """

    __tablename__ = "refresh_tokens"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    user_agent: Mapped[str] = mapped_column(String(255), default="")
    # 客户端指纹（浏览器家族 + 平台，忽略版本号），刷新时比对，不一致即拒绝
    ua_fingerprint: Mapped[str] = mapped_column(String(64), default="")
    # 登录家族：同一次登录的多次旋转共享同一个值
    family_id: Mapped[str] = mapped_column(String(32), index=True, default="")
    # 签发时的登录纪元：刷新时与 users.session_epoch 比对。
    # 被新登录顶掉的家族直接判 superseded（而非「令牌被复制」），
    # 避免正常的多处登录在审计里被误报成安全事件。
    session_epoch: Mapped[str] = mapped_column(String(32), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # 吊销原因：logout / rotated / reuse_detected / ua_mismatch / password_changed
    # / admin_reset / user_disabled / replaced；便于审计追查与设备列表展示
    revoked_reason: Mapped[str] = mapped_column(String(32), default="")


class AuditLog(Base):
    """审计日志：记录所有写操作与关键认证事件，只增不改。

    写操作由中间件统一落库（方法 / 路径 / 状态码 / 操作人 / IP），
    认证事件（登录成功、失败、锁定）在 auth 路由内显式记录，
    中间件对这两类路径去重。
    """

    __tablename__ = "audit_logs"

    id: Mapped[int] = mapped_column(primary_key=True)
    # 未登录的失败尝试为 None
    user_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id"), nullable=True, index=True
    )
    # 冗余存用户名：账号删除后记录仍可读
    username: Mapped[str] = mapped_column(String(64), default="", index=True)
    # auth.login / auth.login_failed / auth.locked / POST /api/products 等
    action: Mapped[str] = mapped_column(String(128), index=True)
    method: Mapped[str] = mapped_column(String(10), default="")
    # 请求路径或资源标识（如 products/3）
    target: Mapped[str] = mapped_column(String(512), default="")
    detail: Mapped[str] = mapped_column(Text, default="")
    status_code: Mapped[int] = mapped_column(Integer, default=0)
    ip: Mapped[str] = mapped_column(String(64), default="")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, index=True
    )


class SystemSetting(Base):
    """系统设置（KV）：定时同步开关、间隔等运行期可调参数。"""

    __tablename__ = "system_settings"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(Text, default="")
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )
    updated_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)


class IndexState(Base):
    """分支级语义索引状态：同一项目的每个分支各自维护一份索引。

    不同工程人员会对同一 Git 项目的不同发行分支并行提问，单份索引会让分支间
    互相覆盖，因此状态按分支维度存放：
    - 构建状态 / 进度 / 统计落在本表，管理页按项目展开逐分支展示；
    - 构建完成时间与最近一次被检索命中时间（last_used_at）共同支撑
      「每项目最多保留 N 份分支索引」的 LRU 淘汰策略；
    - projects 表上的 index_* 字段已不再维护，索引状态一律以本表为准。
    """

    __tablename__ = "index_states"
    __table_args__ = (
        UniqueConstraint("project_id", "branch", name="uq_index_branch"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id"), index=True)
    branch: Mapped[str] = mapped_column(String(255))
    # 本分支当前索引指向的 commit
    commit: Mapped[str] = mapped_column(String(64), default="", index=True)
    # 空串（从未构建）/ running / ok / error
    status: Mapped[str] = mapped_column(String(20), default="")
    # JSON：{stage?, files, chunks, symbols, dim, model, reused, batch, concurrency}
    stats: Mapped[str] = mapped_column(Text, default="")
    error: Mapped[str] = mapped_column(Text, default="")
    indexed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # 最近一次语义检索命中本分支索引的时间（LRU 淘汰依据）
    last_used_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


class CodeChunk(Base):
    """语义索引的代码块：一个符号（函数/类）或一个行窗口。

    向量以 float32 紧凑二进制存放在 embedding 列（本地 SQLite 全量载入 +
    numpy 余弦检索；PostgreSQL 生产部署时可切换 pgvector 列，检索接口不变）。
    索引按 (project_id, branch, commit) 组织——与会话冻结 base_commit 的可复现性
    约定一致。

    唯一键必须含 branch：索引是分支级共存的一份数据，
    「同一个 commit 被两个分支各索引一份」是完全正常的状态（刚拉分支还没提交、
    或两个分支被合到同一提交）。唯一键若漏掉 branch，第二个分支构建时会撞
    uq_chunk_loc 报 UNIQUE constraint failed，该分支永远建不出索引。
    """

    __tablename__ = "code_chunks"
    __table_args__ = (
        UniqueConstraint("project_id", "branch", "commit", "file",
                         "line_start", "line_end", name="uq_chunk_loc"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id"), index=True)
    branch: Mapped[str] = mapped_column(String(255), default="")
    commit: Mapped[str] = mapped_column(String(64), index=True)
    file: Mapped[str] = mapped_column(String(512))
    line_start: Mapped[int] = mapped_column(Integer, default=1)
    line_end: Mapped[int] = mapped_column(Integer, default=1)
    # 来源符号名（行窗口块为空）
    symbol: Mapped[str] = mapped_column(String(255), default="")
    # symbol / window
    kind: Mapped[str] = mapped_column(String(20), default="window")
    # 给 Agent 看的纯代码正文（不含结构元信息）
    content: Mapped[str] = mapped_column(Text)
    # float32 小端二进制
    embedding: Mapped[bytes] = mapped_column(LargeBinary)
    # 词法稀疏向量：{token: 词频} 的 JSON。dense 之外的第二条召回通道，
    # 用 BM25 补精确标识符匹配。老库/老索引为空时自动降级为纯 dense 检索。
    lexical: Mapped[str] = mapped_column(Text, default="")
    dim: Mapped[int] = mapped_column(Integer, default=0)
    model: Mapped[str] = mapped_column(String(128), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class CodeSymbol(Base):
    """符号索引：tree-sitter（可用时）或正则提取的函数/类等定义。

    唯一键同样含 branch，原因见 CodeChunk 的类注释（分支级共存）。
    """

    __tablename__ = "code_symbols"
    __table_args__ = (
        UniqueConstraint("project_id", "branch", "commit", "file", "name",
                         "line_start", name="uq_symbol_loc"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id"), index=True)
    branch: Mapped[str] = mapped_column(String(255), default="")
    commit: Mapped[str] = mapped_column(String(64), index=True)
    file: Mapped[str] = mapped_column(String(512))
    name: Mapped[str] = mapped_column(String(255), index=True)
    # function / method / class / interface / ...
    kind: Mapped[str] = mapped_column(String(32), default="")
    line_start: Mapped[int] = mapped_column(Integer, default=1)
    line_end: Mapped[int] = mapped_column(Integer, default=1)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


# ---------------------------------------------------------------------------
# 测试集（bad case 回归）：用例 → 跑批 → 逐用例结果，三张表。
# 用途：换模型配置 / 换 embedding / 大改检索逻辑后，跑一遍看通过率是否下降。
# ---------------------------------------------------------------------------

# 测试用例：一条真实提问 + 对答案的硬指标期望。branch 为空 = 不限分支
# （跑批时由 run 指定分支）。expect_json 结构见 services/test_runner.evaluate_answer。
class TestCase(Base):
    __tablename__ = "test_cases"

    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id"), index=True)
    branch: Mapped[str] = mapped_column(String(255), default="")
    title: Mapped[str] = mapped_column(String(255), default="")
    # 问题原文（跑批时原样作为提问内容发给分析链路）
    content: Mapped[str] = mapped_column(Text)
    expect_json: Mapped[str] = mapped_column(Text, default="{}")
    # manual=手工创建 / bad_case=坏例一键转换
    source: Mapped[str] = mapped_column(String(16), default="manual", index=True)
    source_question_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    created_by: Mapped[int] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


# 一次跑批：冻结分支/commit/模型配置，跑完累计各档计数。
class TestRun(Base):
    __tablename__ = "test_runs"

    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id"), index=True)
    branch: Mapped[str] = mapped_column(String(255))
    # 冻结创建时刻的分支 head，与提问 base_commit 的可复现性约定一致
    base_commit: Mapped[str] = mapped_column(String(64), default="")
    llm_config_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    model_name: Mapped[str] = mapped_column(String(128), default="")
    thinking: Mapped[str] = mapped_column(String(16), default="")
    # running / done / failed
    status: Mapped[str] = mapped_column(String(20), default="running", index=True)
    total: Mapped[int] = mapped_column(Integer, default=0)
    passed: Mapped[int] = mapped_column(Integer, default=0)
    partial: Mapped[int] = mapped_column(Integer, default=0)
    failed: Mapped[int] = mapped_column(Integer, default=0)
    tokens_used: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str] = mapped_column(Text, default="")
    created_by: Mapped[int] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


# 跑批内单条用例的执行结果。question_id 不设外键约束：
# 测试提问理论上可被管理员删除，历史 run 的结果记录不应因此级联丢失。
class TestRunItem(Base):
    __tablename__ = "test_run_items"

    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[int] = mapped_column(
        ForeignKey("test_runs.id", ondelete="CASCADE"), index=True
    )
    case_id: Mapped[int] = mapped_column(ForeignKey("test_cases.id"))
    question_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # pass / partial / fail / error（error=分析链路本身失败）
    verdict: Mapped[str] = mapped_column(String(16), default="", index=True)
    # JSON 数组：[{name, passed, detail}] 每项检查的明细
    checks_json: Mapped[str] = mapped_column(Text, default="[]")
    error: Mapped[str] = mapped_column(Text, default="")
    tokens_used: Mapped[int] = mapped_column(Integer, default=0)
    rounds_used: Mapped[int] = mapped_column(Integer, default=0)
    duration_seconds: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


# 用量台账：token 消耗「产生即落账」的 append-only 流水。
#
# 为什么不直接从 questions 现算：删除提问/会话/产品后 questions 行会消失，
# 已消耗的 token 是既成事实，不该跟着消失。台账只增不改不删，
# 统计页面只读这里。因此：
# - 所有引用（question/conversation/project）都不设外键、不做级联，
#   上游删什么都影响不到账；
# - username / project_name 存快照，账号或项目删除后报表仍能显示名字；
# - content_excerpt 存提问正文前 200 字，明细列表不依赖 questions 存活。
#
# kind: analysis=分析（对话模型）/ embedding=向量调用
# detail: embedding 行细分 build=索引构建 / query=语义检索的查询向量化
# source: 沿用 questions 口径 normal/test（测试跑批默认不进用户用量口径）
class TokenLedger(Base):
    __tablename__ = "token_usages"

    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(16), default="analysis", index=True)
    detail: Mapped[str] = mapped_column(String(32), default="")
    source: Mapped[str] = mapped_column(String(16), default="normal")
    # 系统触发的构建（定时同步后的自动索引）没有归属人：NULL
    user_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    username: Mapped[str] = mapped_column(String(64), default="")
    model_name: Mapped[str] = mapped_column(String(128), default="")
    thinking: Mapped[str] = mapped_column(String(16), default="")
    prompt_tokens: Mapped[int] = mapped_column(Integer, default=0)
    completion_tokens: Mapped[int] = mapped_column(Integer, default=0)
    tokens_used: Mapped[int] = mapped_column(Integer, default=0)
    rounds_used: Mapped[int] = mapped_column(Integer, default=0)
    # analysis 行：done / failed（失败的真实消耗照记）；embedding 行：ok / failed
    status: Mapped[str] = mapped_column(String(20), default="done")
    question_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    conversation_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    project_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    project_name: Mapped[str] = mapped_column(String(128), default="")
    # embedding 行附加量：build 记向量化块数，query 记检索次数；analysis 行恒 0
    items: Mapped[int] = mapped_column(Integer, default=0)
    content_excerpt: Mapped[str] = mapped_column(String(200), default="")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, index=True
    )
