"""LLM 客户端：OpenAI 兼容接口。密钥仅在服务端内存中解密使用，不落盘、不回传。

本文件解决的核心问题：**不同服务商/模型对参数的支持千差万别**，而业务代码
不该为每家用一套 if。做法是把差异全部收进 chat_create 一层「自愈包装」：

  参数                 问题                        处理方式
  ------------------  --------------------------  ------------------------------
  temperature         部分模型固定只允许 1        解析 400 报错里的允许值并缓存重试
  reasoning_effort    有的模型不支持该档位        _effort_candidates 逐级降级
  max_tokens          推理模型被思维链吃光预算    检测「空正文+finish_reason=length」
                                                  后翻倍重试（上限 32k）
  视觉能力            有的模型收下图片却静默忽略  小图探测（probe_vision）三态判定

对外只需记住四个入口：
  make_client(cfg)        建客户端（解密 Key）
  chat_create(client,cfg) 发请求（唯一调用点，所有兼容性逻辑都在这里）
  resolve_runtime(db,..)  解析本轮生效的模型与思考档位
  test_llm / probe_vision 连通性与视觉能力探测（配置页用）
"""
import dataclasses
import logging
import re
import threading
from dataclasses import dataclass

from openai import OpenAI
from sqlalchemy.orm import Session

from ..crypto import decrypt_str
from ..models import LlmConfig
from .sanitize import sanitize_error

# 关键：禁止 openai SDK 输出 DEBUG 日志（其 debug 日志可能包含请求头，进而泄露 Authorization / API Key）
logging.getLogger("openai").setLevel(logging.WARNING)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)


# 探测用极小图：8x8 纯红 PNG（74 字节），成本可忽略，只用来验证模型是否收图片输入
PROBE_PNG_B64 = (
    "iVBORw0KGgoAAAANSUhEUgAAAAgAAAAICAIAAABLbSncAAAAEUlEQVR42mO4IyeHFTEMLQkAid1GAQVcagkAAAAASUVORK5CYII="
)

# 判定"不支持视觉"的错误关键词（不同网关措辞不同，覆盖常见几种）
_NO_VISION_HINTS = (
    "image",
    "vision",
    "multimodal",
    "multi-modal",
    "modality",
    "image_url",
    "content type",
    "unsupported",
    "not support",
    "does not support",
    "invalid_type",
)


# 取默认配置：优先 is_default，否则退回第一条（保证单配置场景开箱可用）。
def get_default_config(db: Session) -> LlmConfig | None:
    cfg = db.query(LlmConfig).filter_by(is_default=True).first()
    if not cfg:
        cfg = db.query(LlmConfig).first()
    return cfg


# 建客户端。max_retries=2 是 SDK 层重试（仅针对连接类错误），
# 与 chat_create 的参数自愈是两回事，互不冲突。
def make_client(cfg) -> OpenAI:
    return OpenAI(
        base_url=cfg.base_url,
        api_key=decrypt_str(cfg.api_key_enc),
        timeout=float(cfg.timeout),
        max_retries=2,
    )


# ---------- 提问级模型选择与思考程度 ----------
# 档位按服务商「实际支持的推理档位」设计，不做无意义的等价档：
#   按官方文档核对服务商（火山方舟 DeepSeek-V4.1、DeepSeek 官方 deepseek-flash）：
#     - 两边都支持 low / high / max，默认 high；
#     - 火山额外支持 none（关闭思考）；
#     - 传 minimal 会被映射成 low、medium/xhigh 映射成 high，多档位只是别名。
#   对外统一为四档：off=none、low=low、high=high、max=max；模型不认某档位时
#   按 _effort_candidates 自动降级，不会直接失败。
#   不提供「自动」档：它等价于「不传参数、由厂商决定」，行为上就是 high，
#   既不可预期也不比 high 省，还会让用户误以为系统会自动升档。默认用 low
#   （快速）：日常定位逻辑够用，token 与耗时最省。
DEFAULT_THINKING = "low"
THINKING_LEVELS = ("off", "low", "high", "max")

# Agent 轮数上限。
# 单条提问的 token 随轮次近似平方增长——每轮都要把 system + 全部工具结果重发一遍。
# 默认仍是 12（多数提问在第 6~10 轮就收敛），但**允许配置到 50**：跨多个模块、
# 需要顺着调用链一路追的复杂提问确实要用满 20~30 轮，卡在 16 会逼人拆成多次追问。
# 上限的作用只是挡住误填（100/999）导致单条提问跑飞，不是替用户决定要跑多深。
# 真正兜底成本的是「连续 3 轮无新代码位置即收尾」（analyzer.UNPRODUCTIVE_LIMIT），
# 以及每 6 轮的上下文折叠，所以放宽上限不会让典型提问变贵。
MAX_AGENT_ROUNDS_CAP = 50
THINKING_LABELS = {
    "off": "关闭思考（最快）",
    "low": "快速（轻思考）",
    "high": "标准（均衡）",
    "max": "深度（最强思考）",
}
# 前端下拉里展示的短标签（长文案走 THINKING_LABELS 的 tooltip）
THINKING_WIRE = {"off": "none", "low": "low", "high": "high", "max": "max"}
# 存量数据兼容：库里的历史档位归一化到四档
#   auto（等价 high）统一按默认档 low 处理；minimal / medium / xhigh 是
#   服务商侧的别名，分别折算到 low / high / high。
THINKING_LEGACY = {"auto": DEFAULT_THINKING, "minimal": "low", "medium": "high"}


def normalize_thinking(level: str | None) -> str:
    """把任意来源的档位字符串收敛成当前合法档位（非法一律回默认档）。"""
    key = (level or "").strip().lower()
    key = THINKING_LEGACY.get(key, key)
    return key if key in THINKING_LEVELS else DEFAULT_THINKING


@dataclass
class RuntimeConfig:
    """一次分析实际使用的模型参数：来自某个 LlmConfig，但可被提问级选择覆盖。

    与 LlmConfig 同名字段保持鸭子类型兼容，analyzer 可直接把它当 cfg 用；
    但它是内存对象，修改不会回写数据库。
    """

    config_id: int | None
    name: str
    base_url: str
    api_key_enc: str
    model: str
    temperature: float = 0.0
    max_tokens: int = 4096
    max_agent_rounds: int = 12
    timeout: int = 120
    vision_support: str = "unknown"
    thinking: str = DEFAULT_THINKING


def resolve_runtime(db: Session, config_id: int | None,
                    thinking: str | None = None) -> RuntimeConfig | None:
    """解析本轮使用的模型：优先提问指定的配置，否则回落到默认配置。

    指定的配置被删除时静默回落默认，避免历史会话因管理员调整而无法重试。
    """
    cfg = db.get(LlmConfig, config_id) if config_id else None
    if cfg is None:
        cfg = get_default_config(db)
    if cfg is None:
        return None
    level = normalize_thinking(thinking)
    return RuntimeConfig(
        config_id=cfg.id,
        name=cfg.name,
        base_url=cfg.base_url,
        api_key_enc=cfg.api_key_enc,
        model=cfg.model,
        temperature=float(cfg.temperature or 0.0),
        max_tokens=int(cfg.max_tokens or 4096),
        # 运行时收敛到上限（见 MAX_AGENT_ROUNDS_CAP）：配置值只作为「期望值」，
        # 真实生效的轮数同时写入 questions.round_limit，出问题能回溯当时的上限。
        max_agent_rounds=max(1, min(int(cfg.max_agent_rounds or 12), MAX_AGENT_ROUNDS_CAP)),
        timeout=int(cfg.timeout or 120),
        vision_support=cfg.vision_support or "unknown",
        thinking=level,
    )


# 部分模型（如火山方舟 ark-code-latest）固定 temperature（只允许 1）：
# 400 报错时解析允许值，按它重试一次并按配置缓存，后续请求直接使用。
# 报错文案各家不同，且引号可能是单引号 / 双引号 / 反引号（火山用反引号）：
#   `temperature` only 1 is allowed for this model
#   'temperature' only 1 is allowed for this model
_TEMP_ALLOWED_RES = (
    re.compile(r"temperature[`'\"‘’]*\s*only\s+([0-9.]+)\s+is\s+allowed", re.I),
    re.compile(r"temperature[`'\"‘’]*\s*(?:must be|=|can only be)\s*([0-9.]+)", re.I),
)
_temp_lock = threading.Lock()
_allowed_temperature: dict = {}  # key(config_id 或对象 id) -> 允许的 temperature


# 从 400 文案里抠出「唯一允许的 temperature 值」。返回 None 表示这条报错与温度无关。
def _parse_allowed_temperature(msg: str) -> float | None:
    for pat in _TEMP_ALLOWED_RES:
        m = pat.search(msg)
        if m:
            try:
                return float(m.group(1))
            except ValueError:
                continue
    return None


def thinking_off(cfg):
    """返回「关闭思考」的配置副本，用于意图预判等不需要推理的廉价调用。

    这类调用通常只给几百 token，推理模型会把预算全花在思维链上导致输出为空。
    """
    try:
        if dataclasses.is_dataclass(cfg) and not isinstance(cfg, type):
            return dataclasses.replace(cfg, thinking="off")
    except Exception:  # noqa: BLE001
        pass
    return cfg


# 把内部档位名翻译成服务商字段（off→none 等）；返回空 dict 表示不带该参数。
def _thinking_kwargs(cfg) -> dict:
    level = normalize_thinking(getattr(cfg, "thinking", None))
    wire = THINKING_WIRE.get(level)
    return {"reasoning_effort": wire} if wire else {}


def _effort_candidates(level: str) -> list[str | None]:
    """按档位给出降级链；None 表示不带该参数（沿用模型默认）。

    模型不支持较强档位时逐级退让，而不是整轮失败：
      max → high → 不传；off → 不传；low/high → 不传。
    """
    level = normalize_thinking(level)
    wire = THINKING_WIRE.get(level)
    if not wire:
        return [None]
    if level == "max":
        return ["max", "high", None]
    return [wire, None]


def _looks_like_effort_problem(msg: str) -> bool:
    """判断报错是否由 reasoning_effort 引起（档位不被支持 / 取值非法）。"""
    low = (msg or "").lower()
    if "reasoning_effort" in low or "reasoning effort" in low:
        return True
    return "thinking" in low and any(
        k in low for k in ("invalid", "unsupported", "not support", "does not support", "unknown")
    )


def _thinking_cut_off(resp) -> bool:
    """响应是否「思考把预算吃光、正文与工具调用都没产出」。

    推理型模型的 max_tokens 同时约束思维链与正文，档位调高后容易只剩思考。
    """
    try:
        choice = resp.choices[0]
        msg = choice.message
        text = (getattr(msg, "content", None) or "").strip()
        calls = getattr(msg, "tool_calls", None) or []
        return not text and not calls and getattr(choice, "finish_reason", "") == "length"
    except Exception:  # noqa: BLE001
        return False


# 思考预算保护：截断时把 max_tokens 翻倍重试（最多两次），上限避免失控
_BUDGET_CAP = 32768
# 流式响应无法在返回前检查正文是否被思考吃掉，只能把上限抬到安全值
_STREAM_BUDGET_FLOOR = 8192


def chat_create(client: OpenAI, cfg, **kwargs):
    """统一的 chat.completions.create 包装：注入思考档位 + 兼容性自愈。

    - 档位映射按服务商真实支持的取值（none/low/high/max），旧档位自动归一；
    - 模型不认该档位（400）时按降级链退让，并记住该配置不支持思考参数；
    - 模型固定 temperature（如固定为 1 的推理模型）时（400），按报错里的
      允许值重试一次并按配置缓存；
    - 思考吃光 max_tokens 导致正文为空时，自动把预算翻倍重试一次。
    """
    key = getattr(cfg, "config_id", None) or id(cfg)
    cached = _allowed_temperature.get(key)
    if cached is not None and kwargs.get("temperature") is not None:
        kwargs["temperature"] = cached
    level = normalize_thinking(getattr(cfg, "thinking", None))
    candidates = [None] if getattr(cfg, "_thinking_unsupported", False) else _effort_candidates(level)
    idx = 0
    budget_retries = 0
    # 流式响应无法预检查，直接给足预算（max_tokens 只是上限，模型提前结束不额外花钱）
    if (kwargs.get("stream") and kwargs.get("max_tokens")
            and level != "off"
            and int(kwargs["max_tokens"]) < _STREAM_BUDGET_FLOOR):
        kwargs["max_tokens"] = _STREAM_BUDGET_FLOOR
    # 最多自愈 5 次：换 temperature / 降档位 / 提预算
    for _ in range(6):
        params = dict(kwargs)
        effort = candidates[idx]
        if effort:
            params["reasoning_effort"] = effort
        try:
            resp = client.chat.completions.create(**params)
        except Exception as e:  # noqa: BLE001
            msg = str(e)
            allowed = _parse_allowed_temperature(msg)
            if allowed is not None and params.get("temperature") is not None:
                with _temp_lock:
                    _allowed_temperature[key] = allowed
                kwargs["temperature"] = allowed
                logging.getLogger(__name__).info(
                    "模型只允许 temperature=%s，已自适应（config_id=%s）", allowed, key
                )
                continue
            if effort and idx < len(candidates) - 1 and _looks_like_effort_problem(msg):
                idx += 1
                if candidates[idx] is None:
                    try:
                        setattr(cfg, "_thinking_unsupported", True)
                    except Exception:  # noqa: BLE001
                        pass
                logging.getLogger(__name__).info(
                    "模型不接受 reasoning_effort=%s，已降级为 %s：%s",
                    effort, candidates[idx] or "模型默认", sanitize_error(msg)[:120],
                )
                continue
            raise
        # 预算保护：思考吃光 token 时翻倍重试（最多两次）
        if (budget_retries < 2 and not kwargs.get("stream")
                and kwargs.get("max_tokens") and _thinking_cut_off(resp)):
            bigger = min(int(kwargs["max_tokens"]) * 2, _BUDGET_CAP)
            if bigger > int(kwargs["max_tokens"]):
                logging.getLogger(__name__).info(
                    "思考占满 max_tokens=%s，已提升到 %s 重试（config_id=%s）",
                    kwargs["max_tokens"], bigger, key,
                )
                budget_retries += 1
                kwargs["max_tokens"] = bigger
                continue
        return resp
    # 理论不可达（循环内必然 return 或 raise）
    return client.chat.completions.create(**kwargs)


# 纯文本探活：只验证「能不能通、认不认这个模型名」，不涉及视觉能力。
# 正文为空时取 reasoning_content：推理模型常把 64 token 全用在思考上。
def _probe(base_url: str, api_key: str, model: str, timeout: int = 30) -> tuple[bool, str]:
    try:
        client = OpenAI(
            base_url=base_url, api_key=api_key, timeout=float(timeout), max_retries=0
        )
        resp = client.chat.completions.create(
            model=model,
            messages=[{"role": "user", "content": "回复 OK 两个字母即可"}],
            max_tokens=64,
        )
        msg = resp.choices[0].message
        content = (getattr(msg, "content", None) or "").strip()
        if not content:
            # 推理类模型可能把 token 花在思考过程上，正文为空时取思考内容兜底
            content = (getattr(msg, "reasoning_content", None) or "").strip()
        if content:
            return True, f"连通正常，模型回复：{content[:50]}"
        return True, "连通正常（模型未返回文本内容，可能仅产生思考过程，不影响使用）"
    except Exception as e:  # noqa: BLE001
        # 上游异常文本可能带出 key / Bearer Token / 带 key 的 URL，统一脱敏
        return False, "连接失败：" + sanitize_error(str(e), 300)


def probe_vision(base_url: str, api_key: str, model: str, timeout: int = 30) -> tuple[str, str]:
    """用一张纯红小图探测模型是否真的能读取图片。

    返回 (verdict, note)，verdict 三态：
    - "yes"：模型接受了图片内容块，并且回答里认出了红色（说明真的看到了图）；
    - "no"：接口明确拒绝（image / modality / unsupported 等），或模型自述看不到图片；
    - "unknown"：无法判定（超时、5xx、或模型给了别的回答——存在"静默忽略图片"的假阳性风险）。

    注意：max_tokens 要给够（推理型模型会先花 token 思考），否则正文为空会被误判。
    """
    try:
        client = OpenAI(
            base_url=base_url, api_key=api_key, timeout=float(timeout), max_retries=0
        )
        resp = client.chat.completions.create(
            model=model,
            messages=[
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "这张图片是什么颜色？只回答颜色。"},
                        {
                            "type": "image_url",
                            "image_url": {"url": "data:image/png;base64," + PROBE_PNG_B64},
                        },
                    ],
                }
            ],
            max_tokens=64,
        )
        msg = resp.choices[0].message
        content = (getattr(msg, "content", None) or "").strip()
        reasoning = (getattr(msg, "reasoning_content", None) or "").strip()
        said = (content or reasoning).lower()
        if any(k in said for k in ("无法查看", "看不到", "看不到图片", "cannot see", "can't see", "no image")):
            return "no", "模型表示看不到图片，视为不支持：" + (content or reasoning)[:80]
        if not said:
            return "unknown", "模型未返回内容，无法判定是否识别了图片"
        if "红" in said or "red" in said:
            return "yes", f"支持图片输入（探测回复：{(content or reasoning)[:20]}）"
        return "unknown", f"模型接受了图片但未能确认（回复：{(content or reasoning)[:60]}）"
    except Exception as e:  # noqa: BLE001
        detail = sanitize_error(str(e), 300)
        low = detail.lower()
        if any(h in low for h in _NO_VISION_HINTS):
            return "no", "不支持图片输入：" + detail
        return "unknown", "视觉能力无法判定：" + detail


def test_llm(base_url: str, api_key: str, model: str, timeout: int = 30
             ) -> tuple[bool, str, str, str]:
    """用传入的明文 Key 测试（仅用于新增配置时的表单校验）。

    返回 (ok, message, vision, vision_note)：连通性用纯文本探活，视觉能力用小图探测。
    """
    ok, msg = _probe(base_url, api_key, model, timeout)
    if not ok:
        # 连不通就没必要再发图片请求
        return ok, msg, "unknown", ""
    vision, note = probe_vision(base_url, api_key, model, timeout)
    return ok, msg, vision, note


def test_llm_with_config(cfg: LlmConfig, timeout: int | None = None
                         ) -> tuple[bool, str, str, str]:
    """用库中已存密钥测试，避免编辑时把密钥再传一遍到前端/服务端。"""
    try:
        key = decrypt_str(cfg.api_key_enc)
    except Exception as e:  # noqa: BLE001
        return False, "密钥解密失败：" + sanitize_error(str(e), 200), "unknown", ""
    return test_llm(cfg.base_url, key, cfg.model, timeout or cfg.timeout or 30)
