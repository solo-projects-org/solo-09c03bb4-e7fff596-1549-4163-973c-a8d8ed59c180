"""Wrong-store refund transfers (门店迁账).

A transfer takes the movements that were recorded against the *wrong* store
inside a contiguous range of already-posted supplementary batches and moves
them to the *right* store:

* **Preview** is read-only against the ledger.  It records the matching
  original movements and their signed total, and never allocates a batch
  number.
* **Confirm** allocates the next consecutive batch number in one
  ``BEGIN IMMEDIATE`` transaction and posts a migration batch that reverses
  the total on the wrong store and books the same amount on the right store.
  The original batch entries are kept untouched.
* Each original movement is a ``(source batch, store)`` delta.  A movement may
  be claimed by at most one transfer, enforced by
  ``transfer_claims(batch_id, store_code)``.  If any movement in a preview has
  already been claimed, the whole confirmation is rejected and the conflicting
  source batch numbers are reported.
* A migration batch is itself a posted batch, so later audits see it, but it
  is excluded from transfer previews (only ``supplementary`` batches are
  scanned), which is what "迁账分录不进预览" means.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass

from .ledger import Batch, get_batch
from .util import ConflictError, ValidationError, parse_store, utcnow

STATUS_PREVIEW = "preview"
STATUS_COMMITTED = "committed"

NOTE_MAX_LEN = 200


@dataclass(frozen=True)
class TransferItem:
    batch_id: int
    batch_seq: int
    delta_cents: int
    claimed: bool = False


@dataclass(frozen=True)
class TransferRun:
    id: int
    created_at: str
    from_store: str
    to_store: str
    start_seq: int
    end_seq: int
    total_cents: int
    status: str
    batch_id: int | None
    committed_at: str | None
    items: tuple[TransferItem, ...] = ()

    @property
    def item_count(self) -> int:
        return len(self.items)

    @property
    def is_committed(self) -> bool:
        return self.status == STATUS_COMMITTED


def _parse_seq(raw, where: str) -> int:
    text = (str(raw) if raw is not None else "").strip()
    if not text.isdigit():
        raise ValidationError(f"{where}必须是正整数批号，收到：{raw!r}")
    value = int(text)
    if value < 1:
        raise ValidationError(f"{where}必须从 1 起，收到：{value}")
    return value


def _load_items(conn, run_id: int, from_store: str) -> tuple[TransferItem, ...]:
    rows = conn.execute(
        """
        SELECT i.batch_id, i.batch_seq, i.delta_cents,
               CASE WHEN c.batch_id IS NULL THEN 0 ELSE 1 END AS claimed
          FROM transfer_items i
          LEFT JOIN transfer_claims c
                 ON c.batch_id = i.batch_id AND c.store_code = ?
         WHERE i.run_id = ?
         ORDER BY i.batch_seq, i.batch_id
        """,
        (from_store, run_id),
    ).fetchall()
    return tuple(
        TransferItem(
            batch_id=int(row["batch_id"]),
            batch_seq=int(row["batch_seq"]),
            delta_cents=int(row["delta_cents"]),
            claimed=bool(row["claimed"]),
        )
        for row in rows
    )


def _row_to_run(conn, row: sqlite3.Row) -> TransferRun:
    return TransferRun(
        id=int(row["id"]),
        created_at=row["created_at"],
        from_store=row["from_store"],
        to_store=row["to_store"],
        start_seq=int(row["start_seq"]),
        end_seq=int(row["end_seq"]),
        total_cents=int(row["total_cents"]),
        status=row["status"],
        batch_id=None if row["batch_id"] is None else int(row["batch_id"]),
        committed_at=row["committed_at"],
        items=_load_items(conn, int(row["id"]), row["from_store"]),
    )


def get_run(conn, run_id: int) -> TransferRun | None:
    row = conn.execute("SELECT * FROM transfer_runs WHERE id = ?", (run_id,)).fetchone()
    return None if row is None else _row_to_run(conn, row)


def list_runs(conn, limit: int = 20) -> list[TransferRun]:
    rows = conn.execute(
        "SELECT * FROM transfer_runs ORDER BY id DESC LIMIT ?", (limit,)
    ).fetchall()
    return [_row_to_run(conn, row) for row in rows]


def _posted_watermark_or_zero(conn) -> int:
    row = conn.execute(
        "SELECT COALESCE(MAX(seq), 0) AS watermark FROM batches WHERE status = 'posted'"
    ).fetchone()
    return int(row["watermark"])


def preview(
    conn, from_store: str, to_store: str, start_seq, end_seq
) -> TransferRun:
    """Snapshot the wrong-store movements in a posted batch range.

    Only ``supplementary`` (ordinary 补账) batches are scanned, so migration
    entries can never be transferred again.  Already-claimed movements are
    still listed (and marked) so a stale preview is visible; confirmation is
    what rejects them.
    """
    from_store = parse_store(from_store, "错记门店")
    to_store = parse_store(to_store, "正确门店")
    if from_store == to_store:
        raise ValidationError("错记门店与正确门店不能相同")
    start = _parse_seq(start_seq, "起始批号")
    end = _parse_seq(end_seq, "结束批号")
    if end < start:
        raise ValidationError(
            f"结束批号 {end} 不能小于起始批号 {start}"
        )
    watermark = _posted_watermark_or_zero(conn)
    if start > watermark:
        raise ValidationError(
            f"起始批号 {start} 超过当前已入账水位 0–{watermark}"
        )
    if end > watermark:
        raise ValidationError(f"结束批号 {end} 超过当前已入账水位 0–{watermark}")

    conn.execute("BEGIN IMMEDIATE")
    try:
        rows = conn.execute(
            """
            SELECT b.id AS batch_id, b.seq AS batch_seq, d.delta_cents
              FROM batches b
              JOIN batch_deltas d ON d.batch_id = b.id
             WHERE b.status = 'posted'
               AND b.kind = 'supplementary'
               AND b.seq BETWEEN ? AND ?
               AND d.store_code = ?
             ORDER BY b.seq, b.id
            """,
            (start, end, from_store),
        ).fetchall()
        total = sum(int(row["delta_cents"]) for row in rows)
        cur = conn.execute(
            """
            INSERT INTO transfer_runs(
                created_at, from_store, to_store, start_seq, end_seq,
                total_cents, status
            ) VALUES (?, ?, ?, ?, ?, ?, 'preview')
            """,
            (utcnow(), from_store, to_store, start, end, total),
        )
        run_id = int(cur.lastrowid)
        conn.executemany(
            """
            INSERT INTO transfer_items(run_id, batch_id, batch_seq, delta_cents)
            VALUES (?, ?, ?, ?)
            """,
            [
                (
                    run_id,
                    int(row["batch_id"]),
                    int(row["batch_seq"]),
                    int(row["delta_cents"]),
                )
                for row in rows
            ],
        )
    except BaseException:
        conn.rollback()
        raise
    else:
        conn.commit()
    run = get_run(conn, run_id)
    assert run is not None
    return run


def confirm(conn, run_id: int) -> tuple[TransferRun, Batch, bool]:
    """Post the migration batch for a preview.

    Returns ``(run, batch, already_committed)``.  Confirming the same preview
    again after success returns the existing migration batch and allocates
    nothing new.  Any failure rolls the whole transaction back: no batch
    number is consumed and no claim is left behind.
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute(
            "SELECT * FROM transfer_runs WHERE id = ?", (run_id,)
        ).fetchone()
        if row is None:
            raise ConflictError("迁账预览不存在")
        run = _row_to_run(conn, row)

        if run.status == STATUS_COMMITTED:
            if run.batch_id is None:  # pragma: no cover - defensive invariant
                raise ConflictError("迁账记录状态异常：已确认但没有迁账批次")
            batch = get_batch(conn, run.batch_id)
            if batch is None:  # pragma: no cover - defensive invariant
                raise ConflictError("迁账记录状态异常：迁账批次不存在")
            conn.commit()  # release the write lock; nothing changed
            return run, batch, True

        # Re-validate every captured movement against the immutable source
        # batches, then check for double-transfer claims.
        conflicts: list[int] = []
        for item in run.items:
            source = conn.execute(
                """
                SELECT b.seq, b.status, b.kind, d.delta_cents
                  FROM batches b
                  JOIN batch_deltas d ON d.batch_id = b.id
                 WHERE b.id = ? AND d.store_code = ?
                """,
                (item.batch_id, run.from_store),
            ).fetchone()
            if (
                source is None
                or source["status"] != "posted"
                or source["kind"] != "supplementary"
                or int(source["seq"]) != item.batch_seq
                or int(source["delta_cents"]) != item.delta_cents
            ):  # pragma: no cover - deltas are immutable
                raise ConflictError(
                    "迁账预览已失效：原始分录发生变化，请重新预览"
                )
            claimed = conn.execute(
                "SELECT 1 FROM transfer_claims WHERE batch_id = ? AND store_code = ?",
                (item.batch_id, run.from_store),
            ).fetchone()
            if claimed is not None:
                conflicts.append(item.batch_seq)

        if conflicts:
            listed = "、".join(map(str, sorted(set(conflicts))))
            raise ConflictError(
                "以下原始批次的变动已被其他迁账单迁走，整单退回："
                f"原批号 {listed}。请重新预览后再确认。"
            )

        total = sum(item.delta_cents for item in run.items)
        if total != run.total_cents:  # pragma: no cover - defensive invariant
            raise ConflictError("迁账预览合计与明细不一致，请重新预览")

        note = (
            f"门店迁账：{run.from_store} → {run.to_store}"
            f"（源批 {run.start_seq}–{run.end_seq}，合计 {total:+d} 分）"
        )
        if len(note) > NOTE_MAX_LEN:
            note = note[: NOTE_MAX_LEN - 1] + "…"

        expected = _posted_watermark_or_zero(conn) + 1
        clash = conn.execute("SELECT id FROM batches WHERE seq = ?", (expected,)).fetchone()
        if clash is not None:  # pragma: no cover - guarded by invariants
            raise ConflictError("批号已被占用，请刷新后重试")

        now = utcnow()
        cur = conn.execute(
            """
            INSERT INTO batches(seq, status, kind, note, created_at, committed_at)
            VALUES (?, 'posted', 'migration', ?, ?, ?)
            """,
            (expected, note, now, now),
        )
        migration_id = int(cur.lastrowid)
        conn.executemany(
            "INSERT INTO batch_deltas(batch_id, store_code, delta_cents) VALUES (?, ?, ?)",
            [
                (migration_id, run.from_store, -total),
                (migration_id, run.to_store, total),
            ],
        )
        conn.executemany(
            "INSERT INTO transfer_claims(batch_id, store_code, run_id) VALUES (?, ?, ?)",
            [(item.batch_id, run.from_store, run.id) for item in run.items],
        )
        conn.execute(
            """
            UPDATE transfer_runs
               SET status = 'committed', batch_id = ?, committed_at = ?
             WHERE id = ?
            """,
            (migration_id, now, run.id),
        )
    except BaseException:
        conn.rollback()
        raise
    else:
        conn.commit()

    batch = get_batch(conn, migration_id)
    assert batch is not None
    refreshed = get_run(conn, run.id)
    assert refreshed is not None
    return refreshed, batch, False
