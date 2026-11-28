"""Append-only batch ledger operations.

A supplementary batch (补账) is staged with its per-store integer-cent deltas,
then either posted atomically or marked failed.  Batch numbers are only
assigned when a batch is posted, so the posted sequence is always contiguous
starting at 1.  Nothing here duplicates the whole ledger per batch.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass

from .util import (
    ConflictError,
    ValidationError,
    parse_amount,
    parse_biz_date,
    parse_store,
    utcnow,
)


@dataclass(frozen=True)
class Batch:
    id: int
    seq: int | None
    status: str
    kind: str
    note: str
    biz_date: str | None
    created_at: str
    committed_at: str | None
    failed_at: str | None
    deltas: tuple[tuple[str, int], ...]

    @property
    def delta_total(self) -> int:
        return sum(amount for _, amount in self.deltas)

    @property
    def is_migration(self) -> bool:
        return self.kind == "migration"


def _row_to_batch(row: sqlite3.Row, deltas=()) -> Batch:
    return Batch(
        id=int(row["id"]),
        seq=None if row["seq"] is None else int(row["seq"]),
        status=row["status"],
        kind=row["kind"],
        note=row["note"],
        biz_date=row["biz_date"],
        created_at=row["created_at"],
        committed_at=row["committed_at"],
        failed_at=row["failed_at"],
        deltas=tuple(deltas),
    )


def list_batches(conn, limit: int = 200) -> list[Batch]:
    rows = conn.execute(
        """
        SELECT * FROM batches
         ORDER BY CASE status
                    WHEN 'in_progress' THEN 0
                    WHEN 'posted' THEN 1
                    ELSE 2
                  END,
                  seq DESC, id DESC
         LIMIT ?
        """,
        (limit,),
    ).fetchall()
    if not rows:
        return []
    ids = [int(r["id"]) for r in rows]
    placeholders = ",".join("?" for _ in ids)
    delta_rows = conn.execute(
        f"""
        SELECT batch_id, store_code, delta_cents
          FROM batch_deltas
         WHERE batch_id IN ({placeholders})
         ORDER BY store_code
        """,
        ids,
    ).fetchall()
    grouped: dict[int, list[tuple[str, int]]] = {}
    for row in delta_rows:
        grouped.setdefault(int(row["batch_id"]), []).append(
            (row["store_code"], int(row["delta_cents"]))
        )
    return [_row_to_batch(row, grouped.get(int(row["id"]), ())) for row in rows]


def get_batch(conn, batch_id: int) -> Batch | None:
    row = conn.execute("SELECT * FROM batches WHERE id = ?", (batch_id,)).fetchone()
    if row is None:
        return None
    deltas = conn.execute(
        "SELECT store_code, delta_cents FROM batch_deltas "
        "WHERE batch_id = ? ORDER BY store_code",
        (batch_id,),
    ).fetchall()
    return _row_to_batch(row, [(r["store_code"], int(r["delta_cents"])) for r in deltas])


def posted_watermark(conn) -> int:
    row = conn.execute(
        "SELECT COALESCE(MAX(seq), 0) AS watermark FROM batches WHERE status = 'posted'"
    ).fetchone()
    return int(row["watermark"])


def next_seq(conn) -> int:
    return posted_watermark(conn) + 1


def active_batch(conn) -> Batch | None:
    row = conn.execute(
        "SELECT * FROM batches WHERE status = 'in_progress' ORDER BY id LIMIT 1"
    ).fetchone()
    return None if row is None else get_batch(conn, int(row["id"]))


def normalize_deltas(raw_rows) -> list[tuple[str, int]]:
    """Validate and de-duplicate user supplied store/delta rows."""
    if not raw_rows:
        raise ValidationError("至少需要一行门店变动")
    cleaned: dict[str, int] = {}
    for index, (raw_store, raw_amount) in enumerate(raw_rows, start=1):
        store = parse_store(raw_store, f"第 {index} 行门店")
        amount = parse_amount(raw_amount, f"第 {index} 行金额")
        if store in cleaned:
            raise ValidationError(f"门店 {store!r} 在本批中重复出现；请先合并为一行")
        cleaned[store] = amount
    return sorted(cleaned.items())


def create_batch(conn, raw_rows, note: str = "", biz_date: str = "") -> Batch:
    """Stage a batch. Only one in-progress batch is allowed at a time."""
    deltas = normalize_deltas(raw_rows)
    note = (note or "").strip()
    if len(note) > 200:
        raise ValidationError("备注不能超过 200 个字符")
    biz_date = parse_biz_date(biz_date)

    conn.execute("BEGIN IMMEDIATE")
    try:
        busy = conn.execute(
            "SELECT id FROM batches WHERE status = 'in_progress' LIMIT 1"
        ).fetchone()
        if busy is not None:
            raise ConflictError(
                f"已有补账批次 #{int(busy['id'])} 处于“补账中”，"
                "请先完成入账或标记失败后再提交新批次。"
            )
        cur = conn.execute(
            "INSERT INTO batches(status, note, biz_date, created_at) "
            "VALUES ('in_progress', ?, ?, ?)",
            (note, biz_date or None, utcnow()),
        )
        batch_id = int(cur.lastrowid)
        conn.executemany(
            "INSERT INTO batch_deltas(batch_id, store_code, delta_cents) VALUES (?, ?, ?)",
            [(batch_id, store, amount) for store, amount in deltas],
        )
    except BaseException:
        conn.rollback()
        raise
    else:
        conn.commit()
    batch = get_batch(conn, batch_id)
    assert batch is not None
    return batch


def commit_batch(conn, batch_id: int) -> Batch:
    """Post a staged batch atomically and assign the next consecutive number."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute(
            "SELECT id, status FROM batches WHERE id = ?", (batch_id,)
        ).fetchone()
        if row is None:
            raise ConflictError("批次不存在")
        if row["status"] != "in_progress":
            raise ConflictError(f"批次状态为 {row['status']}，只有“补账中”的批次可以入账")

        expected = next_seq(conn)
        clash = conn.execute(
            "SELECT id FROM batches WHERE seq = ?", (expected,)
        ).fetchone()
        if clash is not None:  # pragma: no cover - guarded by invariants
            raise ConflictError("批号已被占用，请刷新后重试")

        conn.execute(
            "UPDATE batches SET status = 'posted', seq = ?, committed_at = ? WHERE id = ?",
            (expected, utcnow(), batch_id),
        )
    except BaseException:
        conn.rollback()
        raise
    else:
        conn.commit()
    batch = get_batch(conn, batch_id)
    assert batch is not None
    return batch


def fail_batch(conn, batch_id: int, reason: str = "") -> Batch:
    """Mark a staged batch as failed; it never consumes a batch number."""
    note = (reason or "").strip()
    if len(note) > 200:
        raise ValidationError("失败原因不能超过 200 个字符")
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute(
            "SELECT id, status, note FROM batches WHERE id = ?", (batch_id,)
        ).fetchone()
        if row is None:
            raise ConflictError("批次不存在")
        if row["status"] != "in_progress":
            raise ConflictError(f"批次状态为 {row['status']}，只有“补账中”的批次可以标记失败")
        merged = row["note"] or ""
        if note:
            merged = (merged + " | " if merged else "") + f"失败：{note}"
        conn.execute(
            "UPDATE batches SET status = 'failed', failed_at = ?, note = ? WHERE id = ?",
            (utcnow(), merged, batch_id),
        )
    except BaseException:
        conn.rollback()
        raise
    else:
        conn.commit()
    batch = get_batch(conn, batch_id)
    assert batch is not None
    return batch
