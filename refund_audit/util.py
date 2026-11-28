"""Small shared helpers."""

from __future__ import annotations

import re
from datetime import date
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Iterator

AMOUNT_RE = re.compile(r"^[+-]?[0-9]+$")
CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
STORE_MAX_LEN = 64
AMOUNT_ABS_LIMIT = 10**15


class ValidationError(Exception):
    """Input failed validation; safe to show to the user."""


class ConflictError(Exception):
    """The requested operation conflicts with current ledger state."""


def utcnow() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_amount(raw: str | int, where: str = "金额") -> int:
    if isinstance(raw, int) and not isinstance(raw, bool):
        text = str(raw)
    else:
        text = (str(raw) if raw is not None else "").strip()
    if not AMOUNT_RE.fullmatch(text):
        raise ValidationError(f"{where}必须是整数分（可带正负号），收到：{raw!r}")
    value = int(text)
    if abs(value) > AMOUNT_ABS_LIMIT:
        raise ValidationError(f"{where}超出允许范围（绝对值不得超过 {AMOUNT_ABS_LIMIT} 分）")
    return value


def parse_biz_date(raw: str, where: str = "业务日期") -> str:
    text = (str(raw) if raw is not None else "").strip()
    if not text:
        return ""
    try:
        parsed = date.fromisoformat(text)
    except ValueError as exc:
        raise ValidationError(f"{where}必须是 YYYY-MM-DD 格式，收到：{raw!r}") from exc
    return parsed.isoformat()


def parse_store(raw: str, where: str = "门店") -> str:
    text = (str(raw) if raw is not None else "").strip()
    if not text:
        raise ValidationError(f"{where}不能为空")
    if len(text) > STORE_MAX_LEN:
        raise ValidationError(f"{where}长度不能超过 {STORE_MAX_LEN} 个字符：{text[:20]!r}…")
    if CONTROL_RE.search(text):
        raise ValidationError(f"{where}含有控制字符：{text!r}")
    return text


@contextmanager
def transaction(conn) -> Iterator[None]:
    """BEGIN IMMEDIATE for operations that allocate a batch number."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        conn.rollback()
        raise
    else:
        conn.commit()
