"""统一生成与规范化 UTC 时间，并为数据库中的无时区时间补齐输出时区。"""

from datetime import datetime, timezone


# 返回用于数据库存储与比较的无时区 UTC 当前时间。
def utc_now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


# 将外部传入的 datetime 规范为无时区 UTC；无时区输入默认按 UTC 处理。
def to_utc_naive(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value
    return value.astimezone(timezone.utc).replace(tzinfo=None)


# 为数据库中读取的无时区 UTC 时间补齐 timezone.utc，便于 Python 侧带时区计算。
def ensure_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


# 将数据库时间转换为带明确 UTC 偏移的标准 ISO 8601 时间字符串。
def utc_iso(value: datetime) -> str:
    return ensure_utc(value).isoformat()
