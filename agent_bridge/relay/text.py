from __future__ import annotations


def split_text(text: str, limit: int = 1800) -> list[str]:
    """Bound each UTF-8 payload and never split a Unicode character."""
    parts, current, size = [], [], 0
    for char in text:
        n = len(char.encode("utf-8"))
        if n > limit:
            raise ValueError("Byte limit too small")
        if size + n > limit:
            parts.append("".join(current)); current, size = [], 0
        current.append(char); size += n
    if current:
        parts.append("".join(current))
    return parts or ["（无文字结果）"]

