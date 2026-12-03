"""核心分析流水线（整个系统最重的一块）：LLM Agent + 代码工具，迭代定位逻辑并输出结构化结论。

一次分析的完整流程：
1) 意图预判 _classify_intent —— 纯会话性回应（谢谢/收到）直接短回，不启动检索；
2) 冻结代码坐标 git_service.branch_head_commit + prepare_worktree ——
   按分支 head 建只读工作副本，本轮所有读文件都发生在这个副本里（可复现）；
3) 组装提示词：SYSTEM_PROMPT（角色+工具+策略）+ MULTI_TURN_RULES（多轮）+
   SCREENSHOT_HINT（截图）+ _conversation_context（历史压缩）；
4) Agent 循环：模型返回 tool_calls → 并行执行 → 结果回灌，最多 max_agent_rounds 轮；
5) FINAL_PROMPT 要求输出严格 JSON，流式透出给前端；解析失败则一次自动修复重试；
6) verify_citations 回查 文件:行号 是否真实存在，打 verified 标记（幻觉治理）；
7) finally 清理工作副本。

三个贯穿设计的原则：
- 检索能力是「互补」而非「替代」：语义检索不知道关键词时用、关键词明确用 grep、
  知道符号名用 find_symbol，任一不可用都降级而不是报错中断；
- 过程全透明：每个动作 emit 成事件（round_start / tool_result / answer_delta / info），
  前端据此渲染时间线，用户能看到「它查了什么、查到多少」；
- 结论必须可核对：代码位置要能被回查，查不到的标 verified=false 而不是悄悄丢掉。
"""


import json
import re
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path


from ..models import LlmConfig
from .llm_service import chat_create, make_client, thinking_off
from .sanitize import sanitize_error
from .search_service import list_files, read_file, search_code

# 主提示词。三处刻意的设计：
# 1) 明确「服务对象是不熟悉代码的技术支持」，所以 summary 要求通俗、禁止罗列长清单；
# 2) 给出工具选择策略（文案→search_code、只知含义→semantic_search、知符号名→find_symbol），
#    否则模型容易只用其中一个，浪费另外两条检索通路；
# 3) conditions 对 question 类型强制留空——早期版本模型喜欢给纯咨询问题编造「触发条件」。
SYSTEM_PROMPT = """你是一个资深代码分析助手，服务于技术支持人员。他们不熟悉代码，需要你帮他们在代码仓库中定位某个产品行为（例如"某个按钮为什么置灰不可点击"）背后的代码逻辑。

你的任务：
1. 理解用户的问题，提取关键线索（UI 文案、组件名、状态字段、路由等）。
2. 使用工具在仓库中检索并阅读代码，追踪条件判断和调用链，找到决定该行为的代码。
3. 给出明确结论。

可用工具：
- search_code：正则搜索代码（如 UI 文案、函数名、状态字段名）
- semantic_search：按"含义"语义检索代码（不知道确切关键词、只能描述功能时用）；返回相关代码块及其位置
- find_symbol：按名称查找函数/类等符号的定义位置（知道符号名时用）
- read_file：按路径和行号范围读取文件片段
- list_files：列出目录内容，帮助你了解项目结构

策略建议：
- 先用 list_files 了解顶层结构；按文件扩展名判断技术栈（.vue/.tsx/.jsx/.ts/.java/.go 等）
- 有明确的 UI 文案、报错文案时优先 search_code；只知道功能含义时用 semantic_search；知道函数/类名时用 find_symbol
- 检索命中后读上下文，追踪控制该行为的变量/状态的来源
- 最多 {max_rounds} 轮工具调用，请高效检索，不要重复

最终回答必须：
- answer_type：issue（用户在排查某个异常/不可用/不符合预期的行为）或 question（用户只是想了解某个功能、逻辑或实现方式，并无异常）
- summary：面向非研发人员的通俗结论（他们看不懂代码，解释要直白）
- reasons：要点列表。issue 类型写"原因"，question 类型写"要点说明"（这个功能是怎么实现的、关键逻辑有哪些）
- code_locations：关键代码位置（file 使用相对路径，给出起止行号和不超过 30 行的 snippet）
- conditions：仅当该行为会随条件/状态变化时才填写（例如什么情况下按钮恢复可点击）；纯咨询类问题（question）必须留空字符串，不要编造"触发条件"
- uncertainties：不确定、需要与研发确认的点

{language_hint}"""

# 多轮会话追加规则（幻觉治理）：只在携带会话历史时注入
MULTI_TURN_RULES = """

多轮会话规则（务必遵守）：
- 上下文中给出了此前轮次的分析结果，仅供衔接理解，不代表已核实：凡写入最终回答的文件、行号，必须在本轮用工具重新检索/读取确认。
- 引用此前分析的结论时，明确表述为"此前分析显示…"；若本轮核实结果与此矛盾，以本轮核实为准，并向用户指出差异。
- 不得编造未检索过的文件、函数或行为；本轮无法确认的内容写入 uncertainties，并给出建议的核实方式。
- 追问往往聚焦上一个结论的细节，优先复用此前已定位的文件作为检索起点，避免重复大范围搜索。
- 你的最终结论 JSON 必须包含 confidence 字段（high/medium/low），无论追问是否涉及结论本身。"""

FINAL_PROMPT = """请基于你上面的分析，输出最终结论。只输出一个 JSON 对象（不要 markdown 代码块、不要其他文字），结构如下（务必按此字段顺序输出）：
{
  "answer_type": "issue 或 question：issue=用户在排查异常；question=用户只是询问/了解功能逻辑",
  "summary": "面向非研发的通俗结论，2~3 句话以内；列举类内容（特性/步骤/原因清单）一律写进 reasons，不要在 summary 里用 1）2）3）罗列长清单",
  "reasons": ["要点1（issue 为原因，question 为实现要点）", "要点2"],
  "code_locations": [{"file": "src/xxx.vue", "line_start": 10, "line_end": 25, "snippet": "关键代码", "explanation": "这段代码的作用"}],
  "conditions": "仅 issue 且行为随条件变化时填写；question 类型必须为空字符串",
  "uncertainties": ["需要与研发确认的点"],
  "confidence": "high / medium / low：high=结论有本轮代码直接佐证；medium=依据较充分但有推断成分；low=仅部分核实或依赖此前未经复现的分析"
}
再次强调：只输出这个 JSON 对象本身。summary 是给用户看的自然语言，其中绝不能出现 answer_type、summary、reasons 等字段名，也不要用 ** 加粗模仿 JSON 结构。
要求：凡是涉及具体函数/命令/配置项/常量的要点，必须带出代码中的原文标识符（如 migrate_if_needed、alembic upgrade、MAX_RETRY），不能只写中文转述——支持人员要拿这些名字去搜索和跳转；通俗解释照常写，标识符穿插其中即可。"""

JSON_RETRY_PROMPT = """你上一次的输出不是合法的 JSON。请重新输出：只输出一个 JSON 对象，不要 markdown 代码块、不要任何解释文字、不要用 ** 加粗字段名，字段结构与之前要求完全一致（answer_type/summary/reasons/code_locations/conditions/uncertainties/confidence）。"""

# 格式修复专用系统提示：修复任务的输入只有「模型上一次的输出」，
# 不再携带整段检索过程（省掉一次全量上下文重发，且不会引入新的推理偏差）。
REPAIR_SYSTEM = """你是 JSON 格式修复器。把用户给出的内容原样转成要求的 JSON 对象：
只调整格式与字段结构，不新增、不删减、不推断任何代码事实；缺的字段用空字符串 / 空数组补齐。"""


# 工具声明（OpenAI function calling 格式）。description 同时是给模型的使用说明，
# 写清「什么时候该用」比写清「参数是什么」更能提升命中率。
# 新增工具时同步改三处：这里、run_tool 的分发、_tool_brief/_result_summary 的展示映射。
TOOLS_SPEC = [
    {
        "type": "function",
        "function": {
            "name": "search_code",
            "description": "在仓库代码中做正则搜索（忽略大小写），返回匹配行。优先搜索 UI 文案、组件名、函数名、状态字段。",
            "parameters": {
                "type": "object",
                "properties": {
                    "pattern": {"type": "string", "description": "正则表达式，如 提交订单|submitOrder|disabled"},
                    "glob": {"type": "string", "description": "可选，文件过滤，如 *.vue、*.ts、*.java"},
                },
                "required": ["pattern"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "semantic_search",
            "description": "按含义语义检索代码（向量相似度），适合不知道确切关键词、只能描述功能的场景，如「负责订单超时自动取消的逻辑」。返回相关代码块与位置，命中后请用 read_file 确认。",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "自然语言描述要找的代码功能，如 提交订单前的库存校验"},
                    "top_k": {"type": "integer", "description": "返回条数，默认 5"},
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "find_symbol",
            "description": "按名称查找函数/类/方法等符号的定义位置（文件与行号范围）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "符号名，如 submitOrder、OrderController"},
                    "glob": {"type": "string", "description": "可选，文件过滤，如 *.java"},
                },
                "required": ["name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "读取文件片段（带行号）。start 为起始行号，end 为结束行号（0 表示读 start 起 80 行）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "相对仓库根的文件路径"},
                    "start": {"type": "integer", "description": "起始行号，默认 1"},
                    "end": {"type": "integer", "description": "结束行号，0 表示自动"},
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_files",
            "description": "列出目录内容（相对路径，空为仓库根目录）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "dir": {"type": "string", "description": "目录路径，默认根目录"},
                },
            },
        },
    },
]


# 工具参数在执行前做一层浅校验（schema 只有一两个必填项 + 标量，不值得引 jsonschema）。
# 目的不是「拒绝非法调用」，而是给模型一句**能照着改**的人话提示——
# 裸异常或一个空结果只会让它换个关键词再试一次，白烧一轮 token。
_TOOL_PARAMS = {
    spec["function"]["name"]: spec["function"]["parameters"]
    for spec in TOOLS_SPEC
}


def validate_tool_args(name: str, args: dict) -> str | None:
    """返回人话错误提示；None 表示参数合法。"""
    schema = _TOOL_PARAMS.get(name)
    if not schema or not isinstance(args, dict):
        return None
    props = schema.get("properties", {})
    for key in schema.get("required", []):
        if key not in args or args[key] in (None, ""):
            hint = props.get(key, {}).get("description", "")
            return f"缺少必填参数 {key}。建议：{hint}" if hint else f"缺少必填参数 {key}"
    for key, value in args.items():
        if key not in props:
            return f"未知参数 {key}，允许的参数为 {list(props)}。请按工具说明重新调用"
        want = props[key].get("type")
        # type(v) is int 而非 isinstance：bool 是 int 的子类，不能当行号传
        ok = {
            "string": lambda v: isinstance(v, str),
            "integer": lambda v: type(v) is int,
            "number": lambda v: type(v) in (int, float),
            "boolean": lambda v: type(v) is bool,
            "array": lambda v: isinstance(v, list),
            "object": lambda v: isinstance(v, dict),
        }.get(want)
        if ok and not ok(value):
            return f"参数 {key} 应为 {want}，实际收到 {type(value).__name__}。请修正后重试"
    return None


def tool_outcome(text: str, *, ok: bool = True, error_type: str | None = None,
                 duration_ms: int = 0) -> dict:
    """工具执行结果信封：文本给模型，另外三个字段给进度事件与质量报表。"""
    return {"text": text, "ok": ok, "error_type": error_type,
            "duration_ms": int(duration_ms)}


def clip_tool_result(text: str) -> str:
    """回灌前硬截断，并**明确告诉模型被截了**。

    静默截断是幻觉的常见来源：模型以为内容就这么点，基于半截代码下结论。
    末尾的提示让它知道可以按需 read_file 重读具体行范围。
    """
    if len(text) <= TOOL_RESULT_MAX_CHARS:
        return text
    return (
        text[:TOOL_RESULT_MAX_CHARS]
        + f"\n…[已截断，原始长度 {len(text)} 字符；如需细节请用 read_file 按行范围重读]"
    )


class AnalysisError(Exception):
    pass


# ---------------- 上下文预算（全部为「纯计数」口径）----------------
# 为什么要有这一组常量：Agent 循环每一轮都会把完整 messages 重发一遍，所以
# **任何进入上下文的字节，都会被重复付一次费**。一条 30 轮的提问里，工具原文
# 通常要被重发 20 次以上——这是 token 消耗的真正大头，而不是单次回答的长度。
# 因此所有「喂给模型的内容」都必须有明确的体积上限，并且允许被折叠。

# 单轮工具结果回灌上限。一次 read_file 默认 80 行约 3k token，压到 6k 字符
# （约 2k token）以内，保证并发调两三个工具时不会一轮就吃掉上万 token。
TOOL_RESULT_MAX_CHARS = 6000
# search_code 结果的展示密度：真正有用的是「哪些文件命中、命中在第几行」，
# 细节交给 read_file 精读。原文全量回灌是噪声，而且会被重发十几遍。
SEARCH_CODE_MAX_LINES = 24
SEARCH_CODE_MAX_PER_FILE = 2
# 语义检索默认条数与单条正文长度（命中位置保留，正文只给够判断的片段）
SEMANTIC_TOP_K_DEFAULT = 5
SEMANTIC_TOP_K_MAX = 8
SEMANTIC_CONTENT_CHARS = 500
# 工具轮的最大输出预算：工具轮只需要产出 tool_calls（几十 token），
# 给 32k 预算会让推理模型把预算花在长思考上；8192 足够且仍留出余量。
TOOL_ROUND_MAX_TOKENS = 8192

# 上下文折叠：每 FOLD_EVERY 轮把「更早轮次」的工具原文压成结构化指针。
# KEEP_RAW_ROUNDS 之内的工具结果保持原文（模型最近的推理依赖它们）。
# 折叠是确定性的字符串处理，不额外调用模型——多一次调用就多一次全量输入，
# 与「省 token」的初衷相悖。
# 触发节奏固定为「每 6 轮」，不按体积预算：读文件密集的提问在第 3~4 轮就会
# 触及任何合理阈值，折叠频率随之变成约每轮一次；而每折一次要清一轮去重指纹，
# 等于把「禁止重复调用」的保护窗口从 6 轮压到 2 轮——模型满屏看到「原文已
# 折叠，请 read_file 重读」，于是重读同一批文件，未折叠体积再次超阈值，形成
# 「折叠 → 清指纹 → 重读 → 再折叠」的螺旋，读密集提问的 token 会翻数倍。
# 一句话：折叠省的是「重发」，清指纹引发的是「重读」，折叠频率就是重读的税率。
FOLD_EVERY = 6
KEEP_RAW_ROUNDS = 2
# 截图只在最初两轮随消息发送：之后替换为文本提示。
# 一张 1080p 截图约 1~1.5k token，若随每轮重发，30 轮就是 3~4 万 token，
# 而模型在首轮就已经把线索读完了（线索会写进它自己的 commentary 里）。
IMAGE_RAW_ROUNDS = 2
# 连续多少轮「没有任何新信息」就提前收尾：全是重复调用或空结果时，
# 再多跑几轮也查不出新东西，属于纯浪费（不是砍质量，是砍无效轮）。
UNPRODUCTIVE_LIMIT = 3


@dataclass
class TokenUsage:
    """一次分析的 token 用量。

    只做纯计数，不区分任何厂商的缓存口径——换模型后数字仍然可比。
    prompt 高 = 上下文在重复重发；completion 高 = 模型输出/思考开销大。
    total 恒等于 prompt + completion，与报表里的 tokens_used 口径一致。
    """

    prompt: int = 0
    completion: int = 0
    # 语义检索的查询向量化用量（embedding 模型），台账里单独成行，不混进对话
    # 模型的 prompt/completion——两边模型不同、价格结构不同，合并没有意义
    embedding: int = 0
    # 向量化发生次数（一次提问可能检索多轮）与 embedding 模型名（台账分模型展示）
    embedding_calls: int = 0
    embedding_model: str = ""
    # 同一轮的多个工具并行执行时，语义检索可能从不同线程回调 add_embedding；
    # += 是「读-改-写」非原子操作，加一把锁避免并发下漏计 token。
    # repr=False / compare=False：锁不参与打印与相等性判断。
    _lock: threading.Lock = field(default_factory=threading.Lock,
                                  repr=False, compare=False)

    @property
    def total(self) -> int:
        return self.prompt + self.completion

    def add(self, usage) -> None:
        """累加一次调用的 usage。兼容只返回 total_tokens 的兼容实现。"""
        if not usage:
            return
        p = int(getattr(usage, "prompt_tokens", 0) or 0)
        c = int(getattr(usage, "completion_tokens", 0) or 0)
        if not p and not c:
            # 少数网关只给 total_tokens：无法拆分，统一记进 prompt，
            # 总量仍然正确（报表的 prompt+completion 与实际消耗一致）
            p = int(getattr(usage, "total_tokens", 0) or 0)
        with self._lock:
            self.prompt += p
            self.completion += c

    def add_embedding(self, usage) -> None:
        """累加一次 embedding 调用的 usage（只有 prompt_tokens / total_tokens）。"""
        with self._lock:
            self.embedding_calls += 1
            if not usage:
                return
            p = int(getattr(usage, "prompt_tokens", 0) or 0)
            if not p:
                p = int(getattr(usage, "total_tokens", 0) or 0)
            self.embedding += p


class ToolContext:
    """工具执行上下文：冻结工作副本 + 语义索引所需信息。"""

    def __init__(self, root: Path, project_id: int, commit: str,
                 branch: str = "", es=None, live_head: str = "",
                 trigger_user_id: int | None = None):
        self.root = root
        self.project_id = project_id
        # 本轮**实际**使用的代码版本（会话冻结时为 base_commit，否则为分支 head）
        self.commit = commit
        # 分支当前 head：用来区分「索引落后于代码」（可沿用旧索引）与
        # 「本轮冻在较早提交」（绝不能拿新提交的索引去配冻结提交的文件）
        self.live_head = live_head or commit
        # 提问所选分支：语义索引按 (project, branch) 定位
        self.branch = branch or ""
        # embedding_service.EmbeddingSettings | None（未配置语义检索时为 None）
        self.es = es
        # 本轮语义检索的查询向量化用量（台账用）：每次 semantic_search 都要
        # 把 query 向量化一次，这部分消耗挂在提问名下
        self.emb_usage = TokenUsage()
        # 提问触发自动索引时，台账把构建记到提问人名下（系统触发为 None）
        self.trigger_user_id = trigger_user_id


# 检索结果按文件折叠。为什么不是「全量返回」：模型拿到 60 行命中后通常只读其中
# 两三个文件，剩下 50 多行照样会被后续每一轮重发。按文件折叠后它仍然知道「哪些文件
# 命中、各命中几行」，需要细节时用 read_file 精确读——信息没有丢，只是延迟展开。
def _format_search_hits(hits: list[dict]) -> str:
    total = len(hits)
    per_file: dict[str, int] = {}
    shown: list[str] = []
    for h in hits:
        f = h["file"]
        if per_file.get(f, 0) >= SEARCH_CODE_MAX_PER_FILE:
            continue
        per_file[f] = per_file.get(f, 0) + 1
        shown.append(f"{f}:{h['line']}: {h['text']}")
        if len(shown) >= SEARCH_CODE_MAX_LINES:
            break
    head = (
        f"命中 {total} 处，涉及 {len({h['file'] for h in hits})} 个文件；"
        f"每个文件最多显示 {SEARCH_CODE_MAX_PER_FILE} 行："
    )
    out = [head, *shown]
    hidden = total - len(shown)
    if hidden > 0:
        out.append(
            f"（另有 {hidden} 处命中未展开。需要细节请用 read_file 读指定行范围，"
            "或用 glob 缩小文件范围后重搜）"
        )
    return "\n".join(out)


# 工具分发器（传输无关）：TOOL_TRANSPORT=mcp 时把调用转给 /mcp 的 JSON-RPC，
# 否则直接走下面的本地实现。
#
# 为什么要分两层而不是把 client 调用塞进 run_tool_local：MCP server 自己也要
# 调 run_tool_local。合成一层就会「服务端调自己 → 又发一次 HTTP → 又进服务端」，
# 无限递归。所以本地实现是叶子，传输是外壳。
#
# 成本策略（结果截断、去重指纹、折叠）全部留在这个外壳之外的主循环里——
# 那是消费者的账，不该随着「工具怎么被提供」而改变。
def run_tool(ctx: ToolContext, name: str, args: dict) -> dict:
    """执行一次工具调用，返回「文本 + 状态 + 错误分类 + 耗时」信封。

    错误分类有两个用途：给模型一句可执行的 hint（如 permission 明确「不要重试」），
    以及给质量报表统计步骤级指标（工具成功率、参数错误率、平均耗时）。
    """
    t0 = time.monotonic()
    err = validate_tool_args(name, args)
    if err:
        return tool_outcome(f"[参数错误] {err}", ok=False,
                            error_type="invalid_arguments")
    try:
        if getattr(ctx, "mcp_handle", ""):
            from . import mcp_client
            text = mcp_client.call_tool(ctx, name, args)
        else:
            text = run_tool_local(ctx, name, args)
    except TimeoutError:
        return tool_outcome(
            "[工具错误/timeout] 调用超时，请缩小查询范围或换更精确的关键词。",
            ok=False, error_type="timeout",
            duration_ms=int((time.monotonic() - t0) * 1000))
    except PermissionError:
        # 必须明确写「不要重试」，否则模型会礼貌地重试三次，延迟直接乘三倍
        return tool_outcome(
            "[工具错误/permission] 无权限访问该资源，不要重试，请换其他工具或向用户说明。",
            ok=False, error_type="permission",
            duration_ms=int((time.monotonic() - t0) * 1000))
    except Exception as e:  # noqa: BLE001
        return tool_outcome(
            f"[工具错误/internal] {sanitize_error(str(e), 300)}。可换一种检索方式。",
            ok=False, error_type="internal",
            duration_ms=int((time.monotonic() - t0) * 1000))

    duration = int((time.monotonic() - t0) * 1000)
    # run_tool_local 内部把异常转成了带分类前缀的文本，这里据此还原状态。
    if text.startswith("[工具错误/"):
        etype = text[len("[工具错误/"):].split("]", 1)[0]
        return tool_outcome(text, ok=False, error_type=etype, duration_ms=duration)
    if text.startswith("工具执行出错:") or text.startswith("未知工具:"):
        return tool_outcome(text, ok=False, error_type="internal", duration_ms=duration)
    return tool_outcome(text, duration_ms=duration)


# 工具分发器（本地实现）：把模型给的 name + 参数翻译成一次本地操作，
# 统一返回「给模型看的文本」。MCP server 也直接复用这一个函数。
# 约定：任何异常都转成文本返回（不抛出），这样模型能看到错误并自行换策略；
# 若无匹配也要给一句明确提示，避免模型误以为工具坏了而反复重试。
def run_tool_local(ctx: ToolContext, name: str, args: dict) -> str:
    try:
        if name == "search_code":
            hits = search_code(ctx.root, args.get("pattern", ""), args.get("glob"))
            if not hits:
                return "（无匹配结果）"
            return _format_search_hits(hits)
        if name == "semantic_search":
            return _semantic_search_tool(ctx, args)
        if name == "find_symbol":
            return _find_symbol_tool(ctx, args)
        if name == "read_file":
            res = read_file(
                ctx.root,
                args.get("path", ""),
                int(args.get("start", 1) or 1),
                int(args.get("end", 0) or 0),
            )
            if "error" in res:
                return (f"[工具错误/invalid_arguments] {res['error']}。"
                        "建议用 list_files 确认路径后重试")
            return f"[{res['file']} 共{res['total_lines']}行，显示 {res['line_start']}-{res['line_end']}]\n{res['content']}"
        if name == "list_files":
            items = list_files(ctx.root, args.get("dir", ""))
            return "\n".join(items) if items else "（目录不存在或为空）"
        return f"[工具错误/unknown_tool] 未知工具 {name}，可用工具：search_code / semantic_search / find_symbol / read_file / list_files"
    except TimeoutError:
        return "[工具错误/timeout] 调用超时，请缩小查询范围或换更精确的关键词。"
    except PermissionError:
        return "[工具错误/permission] 无权限访问该资源，不要重试，请换其他工具或向用户说明。"
    except Exception as e:  # noqa: BLE001
        # 工具异常文本会进 progress 事件、落进 progress_json 并原样喂给模型，
        # 上游 SDK 的报错可能带内网地址/账号信息，必须按统一口径脱敏。
        return f"[工具错误/internal] {sanitize_error(str(e), 300)}。可换一种检索方式。"


# 语义检索工具：核心是三级降级，任何情况下都给模型一个可执行的下一步。
# ① 索引 commit 与当前 commit 一致 → 直接用；
# ② 索引落后（分支有新提交）→ 仍用旧索引，但在结果开头明确告知模型「可能不含最新改动」，
#    并按自动索引设置触发重建；
# ③ 该分支从未建索引 → 直接降级提示改用 search_code，并可按需触发后台构建。
# 任何情况下都不返回空字符串——模型会因此反复重试同一个工具。
def _semantic_search_tool(ctx: ToolContext, args: dict) -> str:
    if ctx.es is None:
        return "语义检索未启用（管理员未配置 embedding 模型），请改用 search_code。"
    from ..database import SessionLocal
    from ..models import IndexState
    from . import indexer

    query = str(args.get("query", "")).strip()
    if not query:
        return "缺少 query 参数"
    db = SessionLocal()
    try:
        # 分支级索引定位：按提问分支找它的索引状态
        state = (
            db.query(IndexState)
            .filter_by(project_id=ctx.project_id, branch=ctx.branch)
            .first()
            if ctx.branch else None
        )
        if state is None or not state.commit:
            # 该分支从未建过索引：降级关键词检索；自动索引开启时触发后台构建，
            # 下一位对同一分支提问的人就能用上语义检索
            triggered = ""
            try:
                if indexer.auto_index_enabled(db):
                    result = indexer.start_build(
                        ctx.project_id, ctx.branch, trigger="auto",
                        trigger_user_id=ctx.trigger_user_id)
                    if result.get("ok"):
                        triggered = "（已触发后台构建，稍后对同分支的提问可用语义检索）"
            except Exception:  # noqa: BLE001
                pass
            return (
                f"分支 {ctx.branch} 尚未建立语义索引，请改用 search_code。"
                + triggered
            )
        # 索引提交与本轮代码提交不一定一致，分三种情况（会话会冻结 base_commit）：
        # ① 一致 → 直接用；
        # ② 索引比代码旧，且本轮就是分支 head（索引落后）→ 沿用旧索引并告知模型，
        #    同时按自动索引设置触发重建；
        # ③ 本轮固定在会话冻结的提交 → **绝不能**拿新提交的索引配冻结提交的文件，
        #    否则模型会同时看到两个提交的代码，结论自相矛盾。此时只有该 commit 自己有
        #    索引块才可用，否则明确降级到 search_code。
        stale_note = ""
        search_commit = state.commit
        if state.commit != ctx.commit:
            if ctx.commit == ctx.live_head:
                stale_note = (
                    f"注意：语义索引落后于当前代码（索引 @{state.commit[:8]}，"
                    f"当前 @{ctx.commit[:8]}），结果可能不含最新改动。\n"
                )
                try:
                    if indexer.auto_index_enabled(db):
                        indexer.start_build(
                            ctx.project_id, ctx.branch, trigger="auto",
                            trigger_user_id=ctx.trigger_user_id)
                except Exception:  # noqa: BLE001
                    pass
            elif indexer.has_chunks(db, ctx.project_id, ctx.branch, ctx.commit):
                # 该版本自己建过索引（重建时旧块通常会被删，所以这是少数情况）
                search_commit = ctx.commit
                stale_note = (
                    f"语义索引对应本轮冻结的代码版本 @{ctx.commit[:8]}"
                    f"（分支当前 @{ctx.live_head[:8]}）。\n"
                )
            else:
                return (
                    f"本轮代码固定在会话首轮版本 @{ctx.commit[:8]}，"
                    f"而语义索引只覆盖 @{state.commit[:8]}；"
                    "该版本没有索引，请改用 search_code / read_file 定位。"
                )
        try:
            # 条数收敛：默认 5 条，模型显式要求时也最多 8 条。
            # 语义检索的代价是「每一条都要带正文进上下文」，条数直接乘进成本。
            top_k = int(args.get("top_k", SEMANTIC_TOP_K_DEFAULT) or SEMANTIC_TOP_K_DEFAULT)
            top_k = max(1, min(top_k, SEMANTIC_TOP_K_MAX))
            hits = indexer.semantic_search(
                db, ctx.project_id, search_commit, ctx.es, query,
                top_k=top_k,
                # 必须带 branch：同一 commit 可能被多个分支索引过，不限定分支会
                # 载入多份重复内容，top-k 名额被摊薄（见 indexer.semantic_search）
                branch=ctx.branch,
                # 查询向量化用量挂到本轮台账
                usage_cb=ctx.emb_usage.add_embedding,
            )
        except RuntimeError as e:
            return f"语义检索暂不可用：{e}"
        finally:
            indexer.touch_state(db, ctx.project_id, ctx.branch)
    finally:
        db.close()
    if not hits:
        return "（索引中没有匹配内容，可能是索引未建立或已过期，请改用 search_code）"
    parts = []
    if stale_note:
        parts.append(stale_note)
    parts.append(f"语义检索命中 {len(hits)} 处（按相关度排序，请用 read_file 确认）：")
    for h in hits:
        sym = f" 符号[{h['symbol']}]" if h.get("symbol") else ""
        parts.append(
            f"{h['file']}:{h['line_start']}-{h['line_end']}{sym} 相关度 {h['score']:.2f}"
        )
    for h in hits:
        parts.append(f"--- {h['file']}:{h['line_start']}-{h['line_end']}\n{h['content'][:SEMANTIC_CONTENT_CHARS]}")
    return "\n".join(parts)


# 符号定位工具：直接扫工作副本（不查 code_symbols 表），因此永远与当前 commit 一致——
# 索引可能落后，符号查找不会。命中后引导模型用 read_file 看实现。
def _find_symbol_tool(ctx: ToolContext, args: dict) -> str:
    from . import code_parser

    name = str(args.get("name", "")).strip()
    if not name:
        return "缺少 name 参数"
    matches = code_parser.find_symbol(
        ctx.root, name, glob=args.get("glob") or None, limit=20
    )
    if not matches:
        return "（未找到该符号的定义，可尝试 search_code 搜索引用）"
    lines = [
        f"{m['file']}:{m['line_start']}-{m['line_end']} [{m['kind']}] {m['name']}"
        for m in matches
    ]
    lines.append("提示：用 read_file 查看实现细节。")
    return "\n".join(lines)


def _make_tool_context(root: Path, project, commit: str,
                       branch: str = "", live_head: str = "",
                       trigger_user_id: int | None = None) -> ToolContext:
    """构造工具上下文；embedding 配置读不到时 es=None，semantic_search 自动降级。"""
    from ..database import SessionLocal
    from .embedding_service import get_embedding_settings

    db = SessionLocal()
    try:
        es = get_embedding_settings(db)
    finally:
        db.close()
    return ToolContext(root=root, project_id=project.id, commit=commit,
                       branch=branch, es=es, live_head=live_head,
                       trigger_user_id=trigger_user_id)


# 模型输出的 JSON 提取：容忍 ```json 围栏、前后夹带说明文字、嵌套花括号。
# 注意用 rfind 找最后一个 '}'，否则遇到 JSON 后还有解释文字时会被截断。
def _extract_json(text: str) -> dict | None:
    """从模型输出里提取 JSON 对象。

    先试 ```json 围栏，再退回全文找最外层花括号（兼容模型在 JSON 前后
    加说明文字、或围栏里包了非 JSON 代码块的情况）。
    """
    text = text.strip()
    candidates: list[str] = []
    m = re.search(r"```(?:json)?\s*(.*?)\s*```", text, re.DOTALL)
    if m:
        candidates.append(m.group(1))
    candidates.append(text)
    for cand in candidates:
        start = cand.find("{")
        end = cand.rfind("}")
        if start == -1 or end == -1 or end <= start:
            continue
        try:
            return json.loads(cand[start : end + 1])
        except json.JSONDecodeError:
            continue
    return None


# ---------- 意图预判：纯会话性表态直接回应，不启动代码检索 ----------
INTENT_SYSTEM = """你是代码问答系统的意图分类器。根据会话近况判断用户最新这句话的意图：
- analysis：希望系统检索/分析代码来回答问题（新问题、追问、报错排查、截图提问都算）；
- chat：只是对上一轮回答的会话性回应（肯定、否定、感谢、确认、客套），没有提出新的代码问题。
判断不准时按 analysis。只输出一个词：analysis 或 chat。"""

CHAT_REPLY_SYSTEM = """你是代码逻辑问答助手。用户这句话是对上一轮回答的会话性回应（肯定/感谢/确认等），不需要检索代码。
用一两句话自然回应：接住用户的表态，并简短引导下一步（例如问他接下来想确认什么，或提示可直接描述新问题）。
不要编造代码事实，不要重复长篇结论，不要用 markdown 格式。"""


def _history_digest(history: list[dict], keep: int = 2) -> str:
    """给意图分类/会话回应用的轻量历史摘要（最近几轮的问 + 结论首段）。"""
    if not history:
        return "（这是第一句，无历史）"
    parts = []
    for t in history[-keep:]:
        a = t.get("answer") or {}
        summary = str(a.get("summary") or "").strip()[:250]
        parts.append(f"问：{t.get('content', '')}\n答：{summary}")
    return "\n\n".join(parts)


def _classify_intent(client, cfg, content: str, history: list[dict]
                     ) -> tuple[str, TokenUsage]:
    """轻量意图预判。返回 ("analysis"|"chat", 用量)；任何异常都按 analysis 处理。"""
    usage = TokenUsage()
    try:
        # 意图预判只需一个词，强制关闭思考：否则推理模型会把几百 token 全花在思维链上
        resp = chat_create(client, thinking_off(cfg), 
            model=cfg.model,
            temperature=0.0,
            max_tokens=512,
            messages=[
                {"role": "system", "content": INTENT_SYSTEM},
                {"role": "user", "content": (
                    f"## 会话近况\n{_history_digest(history)}\n\n"
                    f"## 用户最新这句话\n{content}\n\n只输出 analysis 或 chat"
                )},
            ],
        )
        usage.add(resp.usage)
        text = (resp.choices[0].message.content or "").strip().lower()
        return ("chat" if "chat" in text else "analysis"), usage
    except Exception:  # noqa: BLE001
        return "analysis", usage


def _chat_reply(client, cfg, content: str, history: list[dict]
                ) -> tuple[str, TokenUsage]:
    """会话性回应的简短回复（无工具、无代码检索）。"""
    usage = TokenUsage()
    try:
        resp = chat_create(client, cfg, 
            model=cfg.model,
            temperature=cfg.temperature,
            max_tokens=min(cfg.max_tokens or 800, 800),
            messages=[
                {"role": "system", "content": CHAT_REPLY_SYSTEM},
                {"role": "user", "content": (
                    f"## 会话近况\n{_history_digest(history)}\n\n"
                    f"## 用户这句话\n{content}\n\n请直接输出回应内容。"
                )},
            ],
        )
        usage.add(resp.usage)
        return ((resp.choices[0].message.content or "").strip() or "收到。"), usage
    except Exception:  # noqa: BLE001
        return "收到。想继续深入哪个点，直接把问题描述出来即可。", usage


def _tool_brief(name: str, args: dict) -> str:
    """提取工具调用的关键参数，用于进度展示。"""
    if name == "search_code":
        return str(args.get("pattern", ""))[:60]
    if name == "semantic_search":
        return str(args.get("query", ""))[:60]
    if name == "find_symbol":
        return str(args.get("name", ""))[:60]
    if name == "read_file":
        path = str(args.get("path", ""))
        start = args.get("start")
        return f"{path}:{start}" if start else path
    if name == "list_files":
        return str(args.get("dir", "") or "/")
    return ""


def _result_summary(name: str, result: str) -> str:
    """提取工具执行结果的摘要，用于进度展示。"""
    if name == "search_code":
        if result.startswith("（无匹配结果"):
            return "无匹配结果"
        first = result.splitlines()[0] if result else ""
        if first.startswith("命中"):
            return first[:100]
        lines = [l for l in result.splitlines() if l.strip()]
        return f"命中 {len(lines)} 处"
    if name == "read_file":
        first = result.splitlines()[0] if result else ""
        if first.startswith("["):
            return first[:100]
        return f"读取 {len(result.splitlines())} 行"
    if name == "semantic_search":
        if result.startswith("语义检索未启用") or result.startswith("语义检索暂不可用"):
            return result[:80]
        if result.startswith("（索引中没有匹配内容"):
            return "无匹配结果"
        return (result.splitlines()[0] if result else "")[:80]
    if name == "find_symbol":
        if result.startswith("（未找到"):
            return "未找到定义"
        lines = [l for l in result.splitlines() if l.strip() and not l.startswith("提示")]
        return f"命中 {len(lines)} 处定义"
    if name == "list_files":
        if result.startswith("（目录"):
            return "目录为空或不存在"
        lines = [l for l in result.splitlines() if l.strip()]
        return f"{len(lines)} 个条目"
    return result.replace("\n", " ")[:80]


# ---------- 多轮会话：上下文压缩与引用校验 ----------

# 压缩方案（见设计文档 §2.6）：
# 1. 工具输出天然降级——历史轮次只携带结论，工具原文永不跨轮进入上下文；
# 2. 滑动窗口——最近 KEEP_RECENT_TURNS 轮给详情，更早轮次折叠为单行摘要；
# 3. 引用只保留 文件:行号 + explanation，不携带 snippet（省 Token，避免重复粘贴）。
KEEP_RECENT_TURNS = 2
_DIGEST_SUMMARY_CHARS = 200
_DIGEST_TOPIC_CHARS = 120
# 更早轮次的待确认项也要带上：多轮追问恰好可能落在「上轮没确认的点」上，
# 只留摘要会漏掉这条线索。
_DIGEST_UNC_CHARS = 120


def _loc_brief(loc: dict) -> str:
    f = str(loc.get("file") or "").strip()
    ls, le = loc.get("line_start") or 0, loc.get("line_end") or 0
    if not f:
        return ""
    return f"{f}:{ls}-{le}" if le and le != ls else f"{f}:{ls or '?'}"


def _conversation_context(history: list[dict]) -> str:
    """把历史轮次压缩为一段上下文文本。

    history: [{"content": 用户提问, "answer": 结论dict 或 None}, ...]（按 seq 升序）。
    """
    if not history:
        return ""
    recent_start = max(0, len(history) - KEEP_RECENT_TURNS)
    lines = ["## 会话上下文（此前轮次的分析结果，供衔接参考，未经本轮核实）"]

    older = history[:recent_start]
    if older:
        lines.append("### 更早轮次（摘要）")
        for i, t in enumerate(older, 1):
            a = t.get("answer") or {}
            summary = str(a.get("summary") or "").strip()
            if len(summary) > _DIGEST_SUMMARY_CHARS:
                summary = summary[:_DIGEST_SUMMARY_CHARS] + "…"
            locs = "、".join(
                b for b in (_loc_brief(l) for l in (a.get("code_locations") or [])
                            if isinstance(l, dict)) if b
            )
            topic = str(t.get("content") or "").strip()
            if len(topic) > _DIGEST_TOPIC_CHARS:
                topic = topic[:_DIGEST_TOPIC_CHARS] + "…"
            line = f"- 第 {i} 问「{topic}」"
            if summary:
                line += f"：{summary}"
            uncs = [str(u).strip() for u in (a.get("uncertainties") or [])
                    if str(u).strip()]
            if uncs:
                line += f"（待确认：{'；'.join(uncs)[:_DIGEST_UNC_CHARS]}）"
            if locs:
                line += f"（定位：{locs}）"
            lines.append(line)

    lines.append("### 最近轮次（详情）")
    for i, t in enumerate(history[recent_start:], recent_start + 1):
        a = t.get("answer") or {}
        lines.append(f"#### 第 {i} 问")
        lines.append(f"用户提问：{t.get('content', '')}")
        atype = a.get("answer_type")
        if atype:
            lines.append(f"结论类型：{atype}")
        conf = str(a.get("confidence") or "").strip().lower()
        if conf in ("high", "medium", "low"):
            lines.append(f"可信度：{conf}")
        summary = str(a.get("summary") or "").strip()
        if summary:
            lines.append(f"结论摘要：{summary}")
        reasons = [str(r) for r in (a.get("reasons") or []) if str(r).strip()]
        if reasons:
            lines.append("要点：")
            lines.extend(f"- {r}" for r in reasons)
        conds = str(a.get("conditions") or "").strip()
        if conds:
            lines.append(f"补充说明：{conds}")
        locs = [l for l in (a.get("code_locations") or []) if isinstance(l, dict)]
        if locs:
            lines.append("代码位置（行号待本轮核实）：")
            for l in locs:
                brief = _loc_brief(l)
                expl = str(l.get("explanation") or "").strip()
                lines.append(f"- {brief}" + (f"（{expl}）" if expl else ""))
        unc = [str(u) for u in (a.get("uncertainties") or []) if str(u).strip()]
        if unc:
            lines.append("上轮遗留待确认：" + "；".join(unc))
    return "\n".join(lines)


# 引用回查的实现细节：
# - 路径按相对仓库根处理，反斜杠统一成正斜杠（模型偶尔会给 Windows 风格路径）；
# - 起始行不超过总行数、结束行允许 5 行容差——模型常把 line_end 多写几行，
#   直接判失败会让大量正确引用被标成「未核实」，反而降低报表可信度；
# - 校验失败的条目保留原文，只在 verified 上标记，交给前端提示用户复核。
def verify_citations(root: Path, answer: dict) -> dict:
    """幻觉治理：回查结论中的 文件:行号 是否在冻结工作副本中真实存在。

    为每个 code_location 写入 verified 布尔标记，并在 answer 上附加
    citation_check 统计。校验失败的条目保留原文，由前端标注"未核实"。
    """
    checked = 0
    verified = 0
    for loc in answer.get("code_locations") or []:
        if not isinstance(loc, dict):
            continue
        checked += 1
        ok = False
        rel = str(loc.get("file") or "").strip().replace("\\", "/").lstrip("/")
        if rel:
            path = root / rel
            try:
                # 路径穿越校验：file 完全来自模型输出，用户可诱导模型写 "../../etc/passwd"。
                # 与 read_file 同口径——resolve 后必须仍在仓库根内，否则判定未核实。
                root_res = root.resolve()
                path_res = path.resolve()
                inside = path_res == root_res or root_res in path_res.parents
                if inside and path_res.is_file():
                    ls = int(loc.get("line_start") or 0)
                    with path_res.open("r", encoding="utf-8", errors="replace") as fh:
                        total = sum(1 for _ in fh)
                    # 起始行不超过文件总行数（留 1 行容差）；结束行明显越界视为无效
                    le = int(loc.get("line_end") or 0)
                    ok = (ls <= max(total, 1)) and (le <= total + 5)
            except (OSError, ValueError):
                # ValueError：模型可能给出 "12-15" 这种非数字行号，不能让它把整轮分析炸掉
                ok = False
        loc["verified"] = ok
        if ok:
            verified += 1
    answer["citation_check"] = {"checked": checked, "verified": verified}
    return answer


SCREENSHOT_HINT = """
本轮提问附带了 {n} 张截图（工程人员用红框/箭头/文字标注了出问题的位置）。
请先仔细看截图，提取可检索的线索（页面标题、菜单名、按钮文案、报错文案、状态文字、
字段名、接口路径等），再用这些线索到代码里搜索，把截图中的界面元素对应到具体实现。
如果截图内容与代码检索结果矛盾，以代码为准，并在 uncertainties 中说明截图未能对上的地方。
"""


# ---------------- 重复调用折叠 ----------------
# 死循环的典型形态是反复执行完全相同的检索（极端情形：一整条提问 30 轮都在 search_code）。
# 本地执行不贵，贵的是「结果又被放进上下文、并被后续每一轮重发」。
# 所以同一指纹第二次起只回一句占位：既省 token，也让模型意识到「这条路走过了」。
def _call_key(name: str, args: dict) -> str:
    """工具调用指纹：工具名 + 规范化参数（键序不同的同一调用视为相同）。"""
    try:
        norm = json.dumps(args, ensure_ascii=False, sort_keys=True)
    except (TypeError, ValueError):
        norm = str(args)
    return f"{name}|{norm}"


def _repeat_note(name: str, args: dict, first_round: int) -> str:
    brief = _tool_brief(name, args)
    return (
        f"（本分析中第 {first_round} 轮已执行过完全相同的调用：{brief}。"
        "结果未变化，重复内容不再输出。若那段原文已被折叠，请直接用 read_file "
        "读取需要的行范围，或换 pattern / 行区间继续检索。）"
    )


# 「本轮有没有带来新信息」的判定：全是重复占位、空结果或错误 → 没新信息。
_NEW_INFO_NEGATIVE = (
    "（无匹配结果", "工具执行出错", "（目录不存在或为空", "（未找到该符号",
    "（索引中没有匹配内容", "语义检索未启用", "语义检索暂不可用", "尚未建立语义索引",
    # 参数/工具错误统一分类后也要算「无新信息」，否则错误轮会被误判成有产出，
    # 连续无新信息的提前收尾就永远触发不了
    "[参数错误]", "[工具错误/", "未知工具:", "（工具未执行）",
)


def _is_new_info(result: str) -> bool:
    if not result or not result.strip():
        return False
    if result.startswith("（本分析中第"):
        return False
    return not any(result.startswith(p) for p in _NEW_INFO_NEGATIVE)


# 结果里「指向了哪些代码位置」的标准化引用（read_file 的行区间、检索命中的 文件:行号）。
# 用途：判断一轮到底有没有带来新信息。刻意不看「是否重复调用」，因为折叠会把
# 老结果从上下文里拿走、去重指纹也会随之清空，同一段代码会被合法地重读一次——
# 但「重读」不等于「新发现」，轮次收益要按位置算，不能按调用算。
def _result_refs(name: str, result: str) -> list[str]:
    if not result:
        return []
    if name == "read_file":
        head = result.splitlines()[0]
        return [head] if head.startswith("[") else []
    if name == "search_code":
        refs = []
        for ln in result.splitlines():
            if ln.startswith("（") or ": " not in ln:
                continue
            refs.append(ln.split(": ", 1)[0])
        return refs[:50]
    if name == "semantic_search":
        return [ln for ln in result.splitlines() if ln.startswith("--- ")]
    return []


# ---------------- 上下文折叠 ----------------
# 把早期轮次的工具原文换成「结构化指针」：保留 文件:行号 与命中概览，丢掉代码正文。
# 为什么丢正文不掉质量：最终结论只需要 文件 + 行号 + 解释，正文随时能用 read_file
# 按行号重读（折叠时会同步清掉去重指纹，保证重读能拿到全文）。
def _compact_tool_content(name: str, content: str) -> str:
    if name == "read_file":
        head = content.splitlines()[0] if content else ""
        return f"{head}\n（原文已折叠：只保留读取范围，需要细节请用 read_file 重读该行范围）"
    if name == "search_code":
        lines = [ln for ln in content.splitlines() if ln.strip()]
        keep = lines[:1] + lines[1:6]
        rest = len(lines) - len(keep)
        out = "\n".join(keep)
        if rest > 0:
            out += f"\n（另有 {rest} 行命中已折叠，可用 read_file 读对应文件）"
        return out
    if name == "semantic_search":
        head: list[str] = []
        for ln in content.splitlines():
            if ln.startswith("--- "):
                break
            head.append(ln)
        return "\n".join(head) + "\n（命中代码正文已折叠，需要时用 read_file 读对应行范围）"
    if name == "list_files":
        lines = [ln for ln in content.splitlines() if ln.strip()]
        keep = lines[:12]
        rest = len(lines) - len(keep)
        out = "\n".join(keep)
        if rest > 0:
            out += f"\n（另有 {rest} 个条目已折叠，可用 list_files 指定子目录查看）"
        return out
    if len(content) <= 400:
        return content
    return content[:400] + "\n（内容已折叠）"


def _fold_tool_messages(messages: list[dict], tool_msgs: list[dict],
                        cutoff_round: int) -> tuple[int, int]:
    """把第 cutoff_round 轮及更早的工具原文折叠成指针。

    返回 (折叠条数, 省下的字符数)：省下的字符 = 被折叠原文长度 − 替换后的
    指针长度，即「后续每轮不再重发」的体积（原文已按 TOOL_RESULT_MAX_CHARS
    截断，与主循环记账口径一致）。"""
    folded = 0
    saved_chars = 0
    for item in tool_msgs:
        if item.get("folded") or item["round"] > cutoff_round:
            continue
        idx = item["idx"]
        original = messages[idx].get("content") or ""
        compacted = _compact_tool_content(item["name"], original)
        messages[idx]["content"] = compacted
        item["folded"] = True
        folded += 1
        saved_chars += max(0, len(original) - len(compacted))
    return folded, saved_chars


# 截图降级：首轮模型已经看过图，后续轮次把图片块替换成文字提示。
# 注意不是「假装没给过」——提示里说明已查看过，避免模型以为丢了输入。
def _drop_images(user_text: str, n: int) -> str:
    return (
        f"{user_text}\n\n（本轮共 {n} 张截图已在最初两轮查看过，后续轮次不再重复发送图片；"
        "截图线索沿用前面已提取的项，必要时用 search_code 复核。）"
    )


# 分析主入口。调用方（questions 路由的 _run_analysis）只负责状态流转与事件落库，
# 所有「怎么问模型、怎么用工具」的逻辑都在本函数内。
# 三个可选入参决定行为分支：history（多轮上下文）、images（截图）、cancel_check（取消）。
# ---- MCP 工具通道 ----
# 只在「系统设置里开启 MCP」且能确定提问人时启用。为什么必须有 trigger_user_id：
# 作用域的授权校验是按「用户 → 产品」做的，没有用户就没有「能看哪些代码」的
# 依据。此时静默退回本地直调是安全的，反过来放行则可能越权。
#
# 开关读的是 system_settings（管理员可随时改，无需重启），没有设置过才回落到
# 环境变量 TOOL_TRANSPORT——这样首次部署仍能用 .env 定初始值。
def _mcp_enabled() -> bool:
    from ..database import SessionLocal
    from . import tool_transport

    db = SessionLocal()
    try:
        return tool_transport.mcp_enabled(db)
    except Exception:  # noqa: BLE001
        # 读设置失败（库抖动）时按关闭处理：宁可少一层通道，也不要让提问失败
        return False
    finally:
        db.close()


def _open_mcp_scope(ctx: ToolContext, emit) -> None:
    if not _mcp_enabled():
        return
    if not ctx.trigger_user_id:
        emit({"kind": "info",
              "text": "未确定提问用户，工具通道退回进程内直调（MCP 作用域需要用户身份做授权校验）"})
        return
    from . import mcp_client
    try:
        mcp_client.open_scope(ctx)
        emit({"kind": "info",
              "text": f"工具通道：MCP（作用域 @{ctx.commit[:8]}，调用经 /mcp）"})
    except Exception as e:  # noqa: BLE001
        # 失败要**看得见**地降级，而不是静默换路：这个项目吃过静默降级的亏
        # （索引 commit 对不上时 semantic_search 直接返回空，Agent 得出「功能不存在」）。
        emit({"kind": "info",
              "text": f"MCP 通道不可用，已切回进程内直调：{sanitize_error(str(e), 160)}"})


def _close_mcp_scope(ctx: ToolContext) -> None:
    if not getattr(ctx, "mcp_handle", ""):
        return
    from . import mcp_client
    mcp_client.close_scope(ctx)


# ---- 分析前的两段准备：确定读哪份代码、拼出首轮消息 ----------------------
# 这两段原本内联在 analyze_question 里，与该函数的主循环（工具调用 / 折叠）混在
# 一起，读的时候要在 300 行里来回跳。抽出来后主函数只负责「循环 + 收尾」。
def _resolve_code_version(project, branch: str, base_commit: str | None, emit):
    """决定本轮读哪份代码：会话冻结的 commit 优先，否则用分支 head。

    返回 (head, live_head, root)。live_head 必须单独保留——它决定语义索引能不能
    沿用（「索引落后于最新代码」是常态，而「冻在较早提交」是另一回事）。
    """
    from . import git_service

    live_head = git_service.branch_head_commit(project, branch)
    if not live_head:
        raise AnalysisError(f"分支 {branch} 不存在或仓库尚未同步，请先同步仓库")

    head = live_head
    frozen = (base_commit or "").strip()
    if frozen and frozen != live_head:
        if git_service.commit_exists(project, frozen):
            head = frozen
            emit({"kind": "info", "text":
                  f"本轮固定在会话首轮版本 @{frozen[:8]}（分支当前 @{live_head[:8]}），"
                  "与历史轮次读同一份代码"})
        else:
            emit({"kind": "info", "text":
                  f"会话冻结的版本 @{frozen[:8]} 已不在镜像仓库中（可能被清理），"
                  f"改用分支最新提交 @{live_head[:8]}"})
    return head, live_head, git_service.prepare_worktree(project, head)


def _build_messages(project, cfg, branch: str, head: str, content: str,
                    history: list[dict] | None, images: list[str] | None):
    """拼出首轮 messages，返回 (messages, user_text)。

    三条 system 各管一件事，顺序不能乱：主提示词（规则与输出格式）→ 多轮规则 →
    历史上下文；截图提示追加在主提示词之后。用户消息保持独立一条。
    """
    language_hint = (
        f"项目标注语言：{project.language_hint}。" if project.language_hint else ""
    )
    system = SYSTEM_PROMPT.format(max_rounds=cfg.max_agent_rounds,
                                  language_hint=language_hint)
    if history:
        system += MULTI_TURN_RULES
    if images:
        # 只有真的支持视觉的模型才允许传图；否则直接给出明确错误，避免静默忽略图片
        if (cfg.vision_support or "unknown") == "no":
            raise AnalysisError(
                "当前大模型配置被标记为不支持图片输入，无法分析截图。"
                "请在「大模型配置」里换用视觉模型（如 gpt-4o / qwen-vl / glm-4v），"
                "或重新测试连通以更新其视觉能力。"
            )
        system += SCREENSHOT_HINT.format(n=len(images))

    messages = [{"role": "system", "content": system}]
    # 会话上下文压缩为独立一条 system 提示（工具输出永不跨轮携带）
    conv_ctx = _conversation_context(history or [])
    if conv_ctx:
        messages.append({"role": "system", "content": conv_ctx})

    user_text = f"仓库：{project.name}（分支 {branch}，commit {head[:12]}）\n\n问题：{content}"
    if images:
        # OpenAI 兼容的多模态内容块：文本 + 若干图片（data URI 直传，图片不出内网）
        user_content: list[dict] | str = [{"type": "text", "text": user_text}]
        user_content += [
            {"type": "image_url", "image_url": {"url": uri}} for uri in images
        ]
    else:
        user_content = user_text
    messages.append({"role": "user", "content": user_content})
    return messages, user_text


def analyze_question(project, branch: str, content: str, cfg: LlmConfig,
                     on_event=None, history: list[dict] | None = None,
                     images: list[str] | None = None,
                     cancel_check=None,
                     base_commit: str | None = None,
                     trigger_user_id: int | None = None,
                     ) -> tuple[dict, TokenUsage, int]:
    """执行分析。返回 (答案dict, 用量TokenUsage, rounds_used)。

    history：多轮会话的历史轮次 [{"content": 提问, "answer": 结论dict|None}, ...]，
    按 seq 升序；为 None/空 时退化为单轮分析。
    images：本轮截图的 data URI 列表（仅最初两轮传给模型，之后降级为文字提示）。

    on_event(ev) 在中间过程实时触发，事件结构：
    - {"kind": "round_start", "round": n, "commentary": 模型本轮思路,
       "tools": [{"name": 工具名, "brief": 参数摘要}, ...]}
    - {"kind": "tool_result", "round": n, "name": 工具名,
       "brief": 参数摘要, "summary": 结果摘要,
       "ok": 是否成功, "duration_ms": 耗时, "error_type": 错误分类或 None}
    以上过程事件都会额外带 "tokens"：当前累计消耗（含本轮已返回的调用），
    便于前端在分析过程中展示实时 token 增长，而不是只在结束时一次性出现。
    （answer_delta 是流式正文的高频事件，此时累计值不变，故不重复携带。）

    cancel_check：可选回调，每个 Agent 轮次边界调用一次，
    返回 True 时抛 AnalysisError("分析已被用户取消")，用于任务取消。

    base_commit：会话冻结的代码版本。给定时本轮所有文件读取都固定在这个 commit
    上（与历史轮次看到同一份代码），而不是分支当前 head；若该 commit 已不在镜像
    仓库里（强推 + gc），自动退回 head 并推一条提示事件，不中断分析。
    """
    from . import git_service

    client = make_client(cfg)
    usage = TokenUsage()
    rounds = 0
    final_text = ""

    def emit(ev: dict) -> None:
        if on_event:
            try:
                # 过程事件都带上当前累计 token，前端可实时展示增长
                if usage.total and ev.get("kind") != "answer_delta":
                    ev.setdefault("tokens", usage.total)
                on_event(ev)
            except Exception:  # noqa: BLE001
                pass

    # 意图预判：纯会话性表态（肯定/感谢/确认）不值得跑完整检索链路，直接简短回应。
    # 带截图的提问必然是分析请求，跳过预判；预判失败按 analysis 处理（宁多分析不漏答）。
    if not images:
        intent, itokens = _classify_intent(client, cfg, content, history or [])
        usage.prompt += itokens.prompt
        usage.completion += itokens.completion
        if intent == "chat":
            emit({"kind": "info", "text": "识别为会话交流，直接回应（未启动代码检索）"})
            reply, rtokens = _chat_reply(client, cfg, content, history or [])
            usage.prompt += rtokens.prompt
            usage.completion += rtokens.completion
            answer = {
                "answer_type": "chat",
                "summary": reply,
                "reasons": [],
                "code_locations": [],
                "conditions": "",
                "uncertainties": [],
                "confidence": "high",
            }
            return answer, usage, 0

    head, live_head, root = _resolve_code_version(project, branch, base_commit, emit)

    ctx = _make_tool_context(root, project, head, branch=branch,
                             live_head=live_head,
                             trigger_user_id=trigger_user_id)
    # embedding 模型名随用量一起上抛：台账按模型细分时，查询向量化的行
    # 要显示 embedding 模型而不是对话模型（两者不同）
    ctx.emb_usage.embedding_model = (ctx.es.model if ctx.es else "")

    messages, user_text = _build_messages(project, cfg, branch, head, content,
                                          history, images)
    # 含图的那条 user 消息位置：后续轮次要把它降级成纯文本（见 _drop_images）
    image_msg_idx = len(messages) - 1
    images_dropped = not bool(images)
    # 折叠与去重的账本：
    # tool_msgs 记录每条 role=tool 消息的位置与所属轮次（折叠时按轮次切分）；
    # seen_calls 记录调用指纹 → 首次执行的轮次（重复调用只回占位）。
    tool_msgs: list[dict] = []
    seen_calls: dict[str, int] = {}
    visited_refs: set[str] = set()
    unproductive = 0
    # 折叠度量：省下的字符 = 后续每轮不再重发的体积；
    # 重读吃回的字符 = 折叠后因「清指纹再读同一范围」重新进入上下文的体积。
    # 两者的差是折叠的真实净收益——只报「折了多少条」看不出策略是否划算。
    fold_saved_chars = 0
    fold_reread_chars = 0
    folded_keys: set[str] = set()  # 已被折叠的调用指纹（重读计入 reread）

    try:
        # 工具通道注册放在 try 内第一行：handle 的释放由同一个 finally 保证，
        # 主循环里任何异常（含用户取消）都不会漏掉 worktree 引用计数。
        _open_mcp_scope(ctx, emit)
        # Agent 主循环。每轮：取模型回复 → 记录 assistant 消息（含 tool_calls）→
        # 无工具调用即视为模型已给出正文，跳出；有则执行工具、把结果作为 role=tool 回灌。
        # for-else 的 else 分支在「轮数用尽仍未收敛」时触发，强制模型立即总结。
        for i in range(cfg.max_agent_rounds):
            if cancel_check and cancel_check():
                raise AnalysisError("分析已被用户取消")
            rounds = i + 1

            # 截图降级：只在最初 IMAGE_RAW_ROUNDS 轮带图，之后换成文字提示。
            # 图片是上下文里最贵的单块内容（约 1~1.5k token/张），而它只在首轮有用——
            # 留在后面每轮重发，等于为「已经看过的信息」反复付费。
            if not images_dropped and i >= IMAGE_RAW_ROUNDS:
                messages[image_msg_idx]["content"] = _drop_images(user_text, len(images))
                images_dropped = True
                emit({"kind": "info", "text":
                      f"截图已在前 {IMAGE_RAW_ROUNDS} 轮查看完毕，后续轮次不再重复发送图片"})

            before = (usage.prompt, usage.completion)
            resp = chat_create(client, cfg, 
                model=cfg.model,
                messages=messages,
                tools=TOOLS_SPEC,
                temperature=cfg.temperature,
                # 工具轮只需产出 tool_calls，不需要 32k 输出预算
                max_tokens=min(int(cfg.max_tokens or 4096), TOOL_ROUND_MAX_TOKENS),
            )
            usage.add(resp.usage)
            msg = resp.choices[0].message
            messages.append(
                {
                    "role": "assistant",
                    "content": msg.content or "",
                    "tool_calls": [
                        {
                            "id": tc.id,
                            "type": "function",
                            "function": {
                                "name": tc.function.name,
                                "arguments": tc.function.arguments,
                            },
                        }
                        for tc in (msg.tool_calls or [])
                    ]
                    or None,
                }
            )
            if not msg.tool_calls:
                final_text = msg.content or ""
                break
            # 先解析全部工具参数（供进度回调与执行共用）
            # JSON 解析失败不能悄悄当空参数执行——那只会得到「无匹配结果」让模型瞎猜
            calls = []
            parse_bad: set[str] = set()
            for tc in msg.tool_calls:
                try:
                    args = json.loads(tc.function.arguments or "{}")
                except json.JSONDecodeError:
                    args = {}
                    parse_bad.add(tc.id)
                calls.append((tc, args))
            # 透出本轮信息：模型思路 + 计划调用的工具 + 本轮这次调用的输入/输出
            # （input_tokens 逐轮上涨说明上下文在膨胀，前端可据此定位「第几轮开始失控」）
            emit({
                "kind": "round_start",
                "round": i + 1,
                "commentary": (msg.content or "").strip()[:300],
                "tools": [
                    {"name": tc.function.name, "brief": _tool_brief(tc.function.name, args)}
                    for tc, args in calls
                ],
                "input_tokens": usage.prompt - before[0],
                "output_tokens": usage.completion - before[1],
            })
            # 去重：同一工具 + 同一参数的重复调用只回占位，不再回灌内容。
            # 本地执行本身很便宜，贵的是「结果又进上下文并被后续每轮重发」。
            results: dict[str, dict] = {}
            pending: list[tuple] = []
            for tc, args in calls:
                if tc.id in parse_bad:
                    results[tc.id] = tool_outcome(
                        "[参数错误] arguments 不是合法 JSON，请按工具 schema 重新调用。",
                        ok=False, error_type="invalid_json")
                    continue
                key = _call_key(tc.function.name, args)
                prev = seen_calls.get(key)
                if prev is not None:
                    # 重复调用不是「工具失败」，不拉低成功率，但标出来便于观察兜圈
                    results[tc.id] = tool_outcome(
                        _repeat_note(tc.function.name, args, prev),
                        ok=True, error_type="repeated")
                else:
                    seen_calls[key] = i + 1
                    pending.append((tc, args))
            # 同一轮的多个工具调用并行执行（互不依赖，均为本地文件/检索操作）
            if len(pending) > 1:
                from concurrent.futures import ThreadPoolExecutor

                with ThreadPoolExecutor(max_workers=min(4, len(pending))) as pool:
                    done = list(pool.map(
                        lambda item: run_tool(ctx, item[0].function.name, item[1]),
                        pending,
                    ))
                results.update({tc.id: r for (tc, _a), r in zip(pending, done)})
            elif pending:
                tc0, args0 = pending[0]
                results[tc0.id] = run_tool(ctx, tc0.function.name, args0)

            new_info = False
            for tc, args in calls:
                outcome = results.get(
                    tc.id, tool_outcome("（工具未执行）", ok=False,
                                        error_type="not_executed"))
                result = outcome["text"]
                # 折叠后重读同一范围：这笔体积又回到了上下文里，计入重读账
                if _call_key(tc.function.name, args) in folded_keys:
                    fold_reread_chars += len(result)
                # 「新信息」＝ 结果指向了此前没碰过的代码位置。
                # 重读同一行区间（折叠后是合法行为）不算新发现，否则兜圈的轮次
                # 会被误判成有产出，提前收尾永远触发不了。
                refs = _result_refs(tc.function.name, result)
                fresh = [r for r in refs if r not in visited_refs]
                visited_refs.update(refs)
                if _is_new_info(result) and (fresh or not refs):
                    new_info = True
                emit({
                    "kind": "tool_result",
                    "round": i + 1,
                    "name": tc.function.name,
                    "brief": _tool_brief(tc.function.name, args),
                    "summary": _result_summary(tc.function.name, result),
                    # 步骤级可观测：状态、耗时、错误分类（质量报表直接聚合）
                    "ok": outcome["ok"],
                    "duration_ms": outcome["duration_ms"],
                    "error_type": outcome["error_type"],
                })
                content = clip_tool_result(result)
                messages.append(
                    {"role": "tool", "tool_call_id": tc.id, "content": content}
                )
                tool_msgs.append(
                    {"idx": len(messages) - 1, "round": i + 1,
                     "name": tc.function.name}
                )

            # 无效轮：本轮没有带来任何新信息（全是重复调用或空结果）。
            # 连续多轮如此说明再查也查不出新东西，提前收尾——砍的是空转，不是深度。
            unproductive = 0 if new_info else unproductive + 1
            if unproductive >= UNPRODUCTIVE_LIMIT:
                emit({"kind": "info", "text":
                      f"连续 {unproductive} 轮没有检索到新信息，提前收尾（不空耗轮数）"})
                break

            # 上下文折叠：每 FOLD_EVERY 轮把「更早的原始工具结果」压成 文件:行号 指针。
            # 保留最近 KEEP_RAW_ROUNDS 轮原文——模型当前的推理正依赖它们。
            # （为什么按轮数而不是按体积触发，见上方常量块注释）
            if FOLD_EVERY and rounds % FOLD_EVERY == 0:
                cutoff = rounds - KEEP_RAW_ROUNDS
                folded, saved = _fold_tool_messages(messages, tool_msgs, cutoff)
                if folded:
                    # 原文已不在上下文里，同步清掉这些轮次的去重指纹，
                    # 保证模型重读同一范围时拿到全文而不是「已执行过」。
                    for key, rno in list(seen_calls.items()):
                        if rno <= cutoff:
                            del seen_calls[key]
                            folded_keys.add(key)
                    fold_saved_chars += saved
                    emit({"kind": "info", "text":
                          f"已折叠 {folded} 条早期工具原文（保留 文件:行号 指针，"
                          f"最近 {KEEP_RAW_ROUNDS} 轮保持原文），"
                          f"省下约 {saved} 字符上下文（≈{saved // 3} token），"
                          f"后续每轮不再重发"})
        else:
            # 用尽轮数，强制要求总结
            messages.append({"role": "user", "content": "工具调用轮数已用完，请立即根据已获得的信息给出最终结论。"})

        # 生成结构化 JSON 结论（流式：边生成边透出，前端可先看到结论正文）
        messages.append({"role": "user", "content": FINAL_PROMPT})
        final_json_text = _final_answer(client, cfg, messages, emit, usage)
        answer = _extract_json(final_json_text)
        if answer is None and final_json_text.strip():
            # 结构化输出失败的一次自动修复：让模型把刚才的输出重写成严格 JSON。
            # 关键点：**只发上一次的输出**，不重发整段代码检索过程——
            # 这一步的任务只是「改写格式」，带上几万 token 的工具原文是纯浪费。
            emit({"kind": "info", "text": "结论格式校验未通过，正在要求模型重新输出结构化结果…"})
            try:
                repair = chat_create(client, cfg, 
                    model=cfg.model,
                    messages=[
                        {"role": "system", "content": REPAIR_SYSTEM},
                        {"role": "user", "content":
                         f"以下是需要转成严格 JSON 的内容：\n{final_json_text[:4000]}\n\n"
                         + JSON_RETRY_PROMPT},
                    ],
                    temperature=0.0,
                    max_tokens=cfg.max_tokens,
                )
                usage.add(repair.usage)
                answer = _extract_json(repair.choices[0].message.content or "")
            except Exception:  # noqa: BLE001
                answer = None
        if answer is None and final_text:
            answer = {
                "answer_type": "issue",
                "summary": final_text[:2000],
                "reasons": [],
                "code_locations": [],
                "conditions": "",
                "uncertainties": ["模型未返回结构化结果，请参考摘要内容"],
            }
        if answer is None:
            raise AnalysisError("模型未能生成结构化结论，请重试或调整问题")
        answer.setdefault("answer_type", "issue")
        # confidence 只接受三个合法值。多轮压缩后模型经常漏掉这个字段，
        # 空值/乱值先清空，等引用校验完再按校验结果兜底——不能落到前端变成静默消失。
        conf = str(answer.get("confidence") or "").strip().lower()
        answer["confidence"] = conf if conf in ("high", "medium", "low") else ""
        # 幻觉治理：对结论中的 文件:行号 做回查校验，标记 verified
        answer = verify_citations(root, answer)
        if not answer.get("confidence"):
            # 模型没自评时的兜底：本轮引用至少有一条被回查属实 → medium，
            # 连可核实引用都没有 → low。宁可保守，不虚报可信度。
            check = answer.get("citation_check") or {}
            answer["confidence"] = (
                "medium" if (check.get("verified") or 0) > 0 else "low"
            )
        # 合并语义检索的查询向量化用量：embedding 模型与对话模型不同，台账单独成行
        usage.embedding = ctx.emb_usage.embedding
        usage.embedding_calls = ctx.emb_usage.embedding_calls
        usage.embedding_model = ctx.emb_usage.embedding_model
        # 折叠净收益收尾报一次：省的是「不再重发」，吃回的是「重读换回来的」，
        # 差值才是真实净收益（重读过多说明 KEEP_RAW_ROUNDS 偏小或指针太粗）
        if fold_saved_chars:
            emit({"kind": "info", "text":
                  f"上下文折叠净省约 {max(0, fold_saved_chars - fold_reread_chars)} 字符"
                  f"（折叠省 {fold_saved_chars}，重读吃回 {fold_reread_chars}）"})
        return answer, usage, rounds
    finally:
        # 先释放 MCP 作用域再清理 worktree：两个动作各自持一次引用计数，
        # 顺序反了会让 worktree 先被删、MCP 侧回收时找不到目录（无害但会刷日志）。
        _close_mcp_scope(ctx)
        git_service.cleanup_worktree(project, root)


# 最终结论的流式生成。为什么要流式：结论 JSON 通常几百字，边生成边展示，
# 用户感知的等待时间从「十几秒空白」变成「文字在跳」。
# 兜底策略：部分兼容实现不支持 stream（迭代即报错），此时用已流出的片段拼完整，
# 若一段都没流出则改用非流式重发一次。
def _final_answer(client, cfg, messages, emit, usage: TokenUsage) -> str:
    """流式生成最终 JSON 结论，逐块透出 delta 事件，用量累加进 usage。

    用量取「流里最后一次带 usage 的块」：部分网关每块都回累计值，逐块相加会重复计。
    """
    chunks: list[str] = []
    streamed_any = False
    last_usage = None

    def flush_usage() -> None:
        # 取完即清空：流式失败后还会走一次非流式兜底，不清空会把同一次调用计两遍
        nonlocal last_usage
        if last_usage is not None:
            usage.add(last_usage)
            last_usage = None

    try:
        stream = chat_create(client, cfg, 
            model=cfg.model,
            messages=messages,
            temperature=0.0,
            max_tokens=cfg.max_tokens,
            stream=True,
        )
        for chunk in stream:  # 部分兼容实现会直接返回完整对象，迭代时报错后走兜底
            u = getattr(chunk, "usage", None)
            if u is not None and (getattr(u, "total_tokens", 0)
                                  or getattr(u, "prompt_tokens", 0)):
                last_usage = u
            choices = getattr(chunk, "choices", None) or []
            if not choices:
                continue
            piece = getattr(choices[0].delta, "content", None) or ""
            if piece:
                streamed_any = True
                chunks.append(piece)
                emit({"kind": "answer_delta", "text": piece})
        flush_usage()
        if streamed_any:
            return "".join(chunks)
    except Exception:  # noqa: BLE001
        flush_usage()
        if chunks:
            # 已流出部分内容：用已有文本兜底，避免整段丢失
            return "".join(chunks)

    # 兜底：非流式一次性调用
    resp = chat_create(client, cfg, 
        model=cfg.model,
        messages=messages,
        temperature=0.0,
        max_tokens=cfg.max_tokens,
    )
    usage.add(resp.usage)
    text = resp.choices[0].message.content or ""
    if text:
        emit({"kind": "answer_delta", "text": text})
    return text
