"""时间工具：统一 UTC 存储 / 带时区输出。

约定：数据库里存的是 UTC（SQLite 不保留 tzinfo，读回是 naive 值，其数值即 UTC），
对外一律输出带 Z 的 ISO 8601 字符串，前端按设备时区渲染。
"""
from datetime import datetime, timezone


# 把库里的时间转成带 Z 的 ISO 字符串。SQLite 读回是 naive 值，其数值本身就是 UTC，
# 因此补上 tzinfo 而不要按本地时区解释（否则前端会整体偏移 8 小时）。
def to_iso_utc(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt.isoformat().replace("+00:00", "Z")


# 统一取当前 UTC 时间（带 tzinfo）。全项目禁止用 datetime.now() 裸取本地时间。
def utcnow() -> datetime:
    return datetime.now(timezone.utc)
