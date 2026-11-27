"""跨模块查询和校验辅助函数。

为每个业务模块提供跨模块的数据完整性验证、状态联动、
幂等性和冲突检测能力。
"""
from __future__ import annotations

import re
from typing import Any

from app.store import store


def find_by_module_and_id(module: str, entry_id: int) -> dict[str, Any] | None:
    """通用的跨模块实体查找。"""
    return store.find(module, entry_id)


def require_entity(module: str, entry_id: int, context: str) -> dict[str, Any]:
    """查找并验证实体存在，否则抛出带模块上下文的异常。"""
    entry = store.find(module, entry_id)
    if entry is None:
        raise ValueError(f"跨模块校验失败：{context}引用的{module} #{entry_id} 不存在")
    return entry


def find_by_field(
    module: str, field: str, value: str | None
) -> list[dict[str, Any]]:
    """按字段值在指定模块中搜索所有匹配记录。"""
    if value is None:
        return []
    rows = store.rows(module)
    return [
        row for row in rows
        if str(row.get(field, "")).casefold() == value.casefold()
    ]


def check_entity_status(
    module: str, entry_id: int, allowed_statuses: list[str], context: str
) -> dict[str, Any]:
    """验证实体状态在允许范围内。"""
    entry = require_entity(module, entry_id, context)
    current = entry.get("status", "")
    if current not in allowed_statuses:
        raise ValueError(
            f"跨模块校验失败：{context}要求{module} #{entry_id} 状态为{'/'.join(allowed_statuses)}，"
            f"当前状态为'{current}'"
        )
    return entry


def has_any_entry_in_status(module: str, statuses: list[str]) -> bool:
    """检查模块中是否有任何记录处于指定状态。"""
    return any(
        row.get("status") in statuses
        for row in store.rows(module)
    )


def count_by_field_value(module: str, field: str, value: str) -> int:
    """统计模块中指定字段匹配的记录数。"""
    return sum(
        1 for row in store.rows(module)
        if str(row.get(field, "")).casefold() == value.casefold()
    )


def module_snapshot(module: str) -> dict[str, Any]:
    """获取模块的数据快照。"""
    rows = store.rows(module)
    return {
        "module": module,
        "count": len(rows),
        "pending": sum(1 for r in rows if r.get("pending")),
        "abnormal": sum(1 for r in rows if r.get("abnormal")),
    }


# ---------------------------------------------------------------------------
# 来源溯源与精确匹配
#
# 旧实现直接用 ``f"lesson_prep:{pid}" in text`` 做幂等判断，会把
# ``lesson_prep:5`` 误匹配进 ``lesson_prep:50``，导致 5 号备课的评议邀请
# 被 50 号的记录“顶替”。这里统一改为抽取全部来源编号后按整数精确比较。
# ---------------------------------------------------------------------------

# 中文备注里常见的“源备课5 / 源备课 5 / 源备课：5 / 源备课#5 / 原备课5”写法。
_PREP_CN_PATTERNS = (
    re.compile(r"[源原]备课(?:记录)?\s*[#：:]?\s*(?:id|ID|编号)?\s*[#：:]?\s*(\d+)"),
    re.compile(r"备课(?:id|ID|编号)\s*[#：:=]?\s*(\d+)"),
    re.compile(r"备课记录\s*#\s*(\d+)"),
    re.compile(r"备课\s*#\s*(\d+)"),
)

_SOURCE_TYPE_KEYS = ("来源模块", "来源类型", "source_module", "source_type", "source")
_SOURCE_ID_KEYS = ("来源ID", "来源Id", "来源id", "来源编号", "源ID", "source_id", "sourceId")
_PREP_DIRECT_ID_KEYS = (
    "源备课", "源备课ID", "源备课Id", "备课ID", "备课编号",
    "prep_id", "lesson_prep_id", "source_prep_id",
)


def source_token(source_module: str, source_id: int | str) -> str:
    """生成统一来源标记，如 ``lesson_prep:5``。"""
    return f"{source_module}:{int(source_id)}"


def token_source_ids(text: Any, source_module: str) -> set[int]:
    """从文本中抽取某模块 token（``module:123``）的全部编号。

    用正则抽取数字而不是子串包含，``lesson_prep:5`` 不会命中
    ``lesson_prep:50``。
    """
    if text is None:
        return set()
    pattern = re.compile(rf"{re.escape(source_module)}\s*:\s*(\d+)")
    return {int(match) for match in pattern.findall(str(text))}


def chinese_prep_source_ids(text: Any) -> set[int]:
    """从中文表述中抽取源备课编号（“源备课 5”等）。"""
    if text is None:
        return set()
    value = str(text)
    ids: set[int] = set()
    for pattern in _PREP_CN_PATTERNS:
        ids.update(int(match) for match in pattern.findall(value))
    return ids


def strong_prep_source_ids(text: Any) -> set[int]:
    """只抽取强来源声明“源备课 N”，不把普通“备课 #N”提及算成来源。"""
    if text is None:
        return set()
    return {int(match) for match in _PREP_CN_PATTERNS[0].findall(str(text))}


def _coerce_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    text = str(value).strip()
    if not text:
        return None
    match = re.fullmatch(r"#?\s*(\d+)", text)
    return int(match.group(1)) if match else None


def structured_source_id(row: dict[str, Any], source_module: str) -> int | None:
    """读取结构化来源字段中的编号；来源类型不匹配时不采信通用字段。"""
    type_values = [str(row.get(key, "")) for key in _SOURCE_TYPE_KEYS if row.get(key) is not None]
    typed = any(
        value == source_module
        or (source_module == "lesson_prep" and value in ("集体备课", "备课"))
        or source_module in value
        for value in type_values
        if value
    )
    if typed:
        for key in _SOURCE_ID_KEYS:
            source_id = _coerce_int(row.get(key))
            if source_id is not None:
                return source_id
    if source_module == "lesson_prep":
        for key in _PREP_DIRECT_ID_KEYS:
            source_id = _coerce_int(row.get(key))
            if source_id is not None:
                return source_id
        # “来源备课”: "lesson_prep:5" 这类 token 值
        for key in ("来源备课", "关联备课", "备课来源"):
            ids = token_source_ids(row.get(key), source_module)
            if ids:
                return next(iter(ids))
    return None


def row_source_ids(row: dict[str, Any], source_module: str) -> set[int]:
    """汇总一行数据中所有指向指定模块的来源编号（精确整数集合）。"""
    ids: set[int] = set()
    for value in row.values():
        if isinstance(value, (str, int)) and not isinstance(value, bool):
            ids |= token_source_ids(value, source_module)
            if source_module == "lesson_prep" and isinstance(value, str):
                ids |= chinese_prep_source_ids(value)
    structured = structured_source_id(row, source_module)
    if structured is not None:
        ids.add(structured)
    return ids


def row_references(row: dict[str, Any], source_module: str, source_id: int) -> bool:
    """判断一行是否精确引用了 ``source_module:source_id``。"""
    return int(source_id) in row_source_ids(row, source_module)


def has_exact_source(
    rows: list[dict[str, Any]], source_module: str, source_id: int
) -> bool:
    """行集合中是否存在精确引用该来源的记录（避免 5/50 前缀串号）。"""
    return any(row_references(row, source_module, source_id) for row in rows)


def find_rows_by_source(
    module: str, source_module: str, source_id: int
) -> list[dict[str, Any]]:
    """在指定模块中查找精确引用某来源的全部记录。"""
    return [
        row for row in store.rows(module)
        if row_references(row, source_module, source_id)
    ]


def normalize_text(value: Any) -> str:
    """归一化文本：去空白与常见标点，便于教师/章节比对。"""
    text = str(value or "").casefold()
    return re.sub(r"[\s　，,。．\.、:：;；\-—_《》【】\[\]（）()#＃]+", "", text)


def teacher_matches(row_teacher: Any, prep_teacher: Any) -> bool | None:
    """教师是否一致；双方都没有可比信息时返回 None（未知，不据此否决）。"""
    left = normalize_text(row_teacher)
    right = normalize_text(prep_teacher)
    if not left or not right:
        return None
    return left == right or left in right or right in left


def chapter_matches(row: dict[str, Any], chapter: Any) -> bool | None:
    """章节是否一致。

    返回 True/False；评议单中找不到任何章节线索时返回 None，
    调用方不应把“未知”当成“不一致”。
    """
    target = normalize_text(chapter)
    if not target:
        return None

    explicit_keys = ("备课章节", "章节", "来源章节")
    explicit = ""
    for key in explicit_keys:
        if row.get(key):
            explicit = normalize_text(row.get(key))
            break
    if explicit:
        if explicit == target or explicit in target or target in explicit:
            return True
        # 章节号一致（第5章 / 第五章 / chapter 5）也视为一致。
        if _chapter_number(explicit) is not None and _chapter_number(explicit) == _chapter_number(target):
            return True
        return False

    haystack = normalize_text(" ".join(
        str(value) for key, value in row.items()
        if isinstance(value, str) and key not in ("id",)
    ))
    if target in haystack:
        return True
    target_no_prefix = re.sub(r"^第[0-9一二三四五六七八九十百]+章", "", target)
    if len(target_no_prefix) >= 2 and target_no_prefix in haystack:
        return True
    target_num = _chapter_number(target)
    if target_num is not None:
        row_num = _chapter_number(haystack)
        if row_num is not None:
            return target_num == row_num
    # 评议单里完全没有“章/chapter”等章节线索：未知，不阻断接续。
    if not re.search(r"章|chapter|节", haystack):
        return None
    return False


_CN_DIGITS = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6,
              "七": 7, "八": 8, "九": 9, "十": 10, "十一": 11, "十二": 12}


def _chapter_number(text: str) -> int | None:
    match = re.search(r"第\s*(\d{1,3})\s*章", text)
    if match:
        return int(match.group(1))
    match = re.search(r"第\s*([一二三四五六七八九十]{1,3})\s*章", text)
    if match:
        return _CN_DIGITS.get(match.group(1))
    match = re.search(r"chapter\s*(\d{1,3})", text)
    if match:
        return int(match.group(1))
    return None