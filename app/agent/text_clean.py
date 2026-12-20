"""面向用户的文本清理：去掉内部证据编号（WEB1_1-2 / LOC1_1-1）。"""

from __future__ import annotations

import re
from typing import Any

_ID = r"(?:WEB|LOC)[0-9A-Za-z_\-]+"
_SEQUENCE = rf"{_ID}(?:\s*[、,，/]\s*{_ID})*"
_BRACKETED = re.compile(rf"[（(\[【]\s*{_SEQUENCE}\s*[）)\]】]")
# 允许“（WEB1_1-2、LOC1_1-1）LOC1_1-3）”这类不完整来源片段
_WITH_BRACKETS = re.compile(rf"[（(\[【]?\s*{_SEQUENCE}\s*[）)\]】]?")
_EMPTY_BRACKETS = re.compile(r"[（(\[【]\s*[、,，/]*\s*[）)\]】]")
_SPACE_BEFORE_PUNCT = re.compile(r"[ \t]+([，。！？；：,.!?;:])")
_MULTI_SPACE = re.compile(r"[ \t]{2,}")


def strip_citation_markers(text: Any) -> str:
    """移除回答中的 WEB/LOC 证据编号，避免内部参考资料 ID 泄漏给用户。"""
    value = str(text or "")
    if not value:
        return ""
    value = _BRACKETED.sub("", value)
    value = _WITH_BRACKETS.sub("", value)
    value = _EMPTY_BRACKETS.sub("", value)
    value = _SPACE_BEFORE_PUNCT.sub(r"\1", value)
    value = _MULTI_SPACE.sub(" ", value)
    return value


__all__ = ["strip_citation_markers"]
