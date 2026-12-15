"""命名转换与日期范围工具，供代码生成与列表查询使用"""

import re
from datetime import datetime


def kebab_case(value: str) -> str:
    """snake_case / PascalCase → kebab-case，如 MenuDemo → menu-demo"""
    words = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "-", value.replace("_", "-")).split("-")
    return "-".join(w.lower() for w in words if w)


def pluralize_kebab(value: str) -> str:
    """kebab-case 转英文复数，如 dict-item → dict-items、category → categories"""
    word = kebab_case(value)
    if re.search(r"(s|x|z|ch|sh)$", word):
        return f"{word}es"
    if re.search(r"[^aeiou]y$", word):
        return f"{word[:-1]}ies"
    return f"{word}s"


def parse_date_range(values: list[str] | None) -> tuple[datetime | None, datetime | None]:
    """把 [开始, 结束] 日期字符串转成 datetime，纯日期值补全当天起止边界"""
    if not values:
        return None, None
    start = values[0] if len(values) > 0 and values[0] else None
    end = values[1] if len(values) > 1 and values[1] else None
    if start and len(start) == 10:
        start = f"{start} 00:00:00"
    if end and len(end) == 10:
        end = f"{end} 23:59:59"
    return (
        datetime.fromisoformat(start) if start else None,
        datetime.fromisoformat(end) if end else None,
    )
