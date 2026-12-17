"""Stable, non-path source roles for watch jobs and archive receipts.

The role is captured when a job is created.  Historical jobs without a role
stay unknown; current directory names must never rewrite their history.
"""
from __future__ import annotations

import re
from pathlib import Path


def source_category(path: str | None, label: str | None = None, prefix: str | None = None) -> str:
    """Classify a watch source without substring tricks such as /failover."""
    parts = [part.lower() for part in Path(str(path or "").replace("\\", "/")).parts if part]
    if "fail" in parts:
        return "fail"
    if "finish" in parts:
        return "finish"
    label_lower = str(label or "").strip().lower()
    if label_lower in {"fail", "failed", "失败", "scraper fail"} or re.search(
        r"(?:^|[\s_-])fail(?:$|[\s_-])", label_lower
    ):
        return "fail"
    if label_lower in {"finish", "finished", "完成", "完成目录"} or re.search(
        r"(?:^|[\s_-])finish(?:$|[\s_-])", label_lower
    ):
        return "finish"
    prefix_parts = [part.strip().lower() for part in str(prefix or "").replace("\\", "/").split("/") if part.strip()]
    if prefix_parts:
        if prefix_parts[0] == "fail":
            return "fail"
        if prefix_parts[0] == "finish":
            return "finish"
    return "other"


def safe_source_label(label: str | None, source_id: int) -> str:
    """Return a short display label without path-like or control content."""
    raw = str(label or "")
    cleaned = "".join(
        " " if ch in "\r\n\t" else ch for ch in raw if ch.isprintable() or ch in "\r\n\t"
    )
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if not cleaned:
        return f"自动源 #{source_id}"
    if (
        "/" in cleaned
        or "\\" in cleaned
        or "~" in cleaned
        or ".." in cleaned
        or "://" in cleaned
        or re.match(r"^[A-Za-z]:", cleaned)
        or "magnet:" in cleaned.lower()
    ):
        return f"自动源 #{source_id}"
    if len(cleaned) > 64:
        cleaned = cleaned[:61] + "…"
    return cleaned
