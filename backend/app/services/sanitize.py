"""错误信息脱敏：避免上游 SDK / HTTP 异常把密钥、Bearer Token、URL 中的 key 带到前端或日志里。"""
import re

_PATTERNS = [
    # sk-xxx / sk-proj-xxx 等常见形态
    (re.compile(r"\bsk-[A-Za-z0-9_\-]{8,}", re.IGNORECASE), "sk-****"),
    # Authorization: Bearer xxx
    (re.compile(r"(Bearer\s+)[A-Za-z0-9._\-]{8,}", re.IGNORECASE), r"\1****"),
    # ?api_key=xxx / &key=xxx
    (re.compile(r"((?:api[_-]?key|access[_-]?token|token|key)=)[^&\s\"']+", re.IGNORECASE), r"\1****"),
    # 裸露的 32+ 位十六进制/长串（保守处理，避免误伤代码片段中的行号等短串）
    (re.compile(r"\b[A-Fa-f0-9]{40,}\b"), "****"),
]


# 所有要落库或回前端的错误文本都应先过这里（model / git / embedding 的原始异常）。
# 注意规则是「宁可多抹」：误伤一段代码片段远比泄露 API Key 代价小。
def sanitize_error(text: str | None, limit: int = 400) -> str:
    """清洗异常文本：移除疑似密钥，截断长度。"""
    if not text:
        return ""
    out = str(text)
    for rx, repl in _PATTERNS:
        out = rx.sub(repl, out)
    return out[:limit]
