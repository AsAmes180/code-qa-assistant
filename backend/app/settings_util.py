"""系统设置取值的解析工具。

`system_settings` 是纯文本 KV 表，写入时不带类型，读出来必须自己解析。
这两件事散落在十几个地方时，最容易出现「有的地方认 "true"、有的地方只认 "1"」
这种同一个开关两种理解的问题，所以统一在这里做。
"""

# 视为「真」的字面量。写入口径统一用 "1" / "0"，其余取值只为兼容人工改库。
_TRUTHY = {"1", "true", "yes", "on"}


def as_bool(raw, default: bool = False) -> bool:
    """把设置值解析成布尔。空值/未设置时返回默认值。"""
    if raw is None:
        return default
    text = str(raw).strip().lower()
    if not text:
        return default
    return text in _TRUTHY


def as_int(raw, default: int, minimum: int | None = None,
           maximum: int | None = None) -> int:
    """把设置值解析成整数，并按上下界收敛。解析失败返回默认值。"""
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError, AttributeError):
        value = default
    if minimum is not None:
        value = max(minimum, value)
    if maximum is not None:
        value = min(maximum, value)
    return value
