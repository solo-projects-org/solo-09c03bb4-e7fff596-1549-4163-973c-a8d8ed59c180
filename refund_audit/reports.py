"""Daily report CSV parsing and audit-run persistence."""

from __future__ import annotations

import csv
import io
import json
from dataclasses import dataclass, field

from .reconcile import PageObservation
from .util import ValidationError, parse_amount, parse_store, utcnow

MAX_PAGES = 500
MAX_ROWS = 50_000
MAX_FILE_BYTES = 4 * 1024 * 1024

# Accepted header spellings, first match wins.  Keys are compared after
# lower-casing and stripping surrounding whitespace.
PAGE_ALIASES = ("page", "page_no", "页号", "页码")
STORE_ALIASES = ("store", "store_code", "门店", "门店编号")
AMOUNT_ALIASES = ("net_refund", "amount", "net_refund_cents", "净退款额", "净退款额(分)")


@dataclass
class ParsedReport:
    pages: list[PageObservation] = field(default_factory=list)
    row_count: int = 0

    @property
    def page_count(self) -> int:
        return len(self.pages)


def _pick(header: list[str], aliases: tuple[str, ...], label: str) -> int:
    normalized = [h.strip().lower() for h in header]
    hits = sorted({normalized.index(alias) for alias in aliases if alias in normalized})
    if not hits:
        raise ValidationError(
            f"CSV 缺少“{label}”列；可接受的列名：{'、'.join(aliases)}"
        )
    if len(hits) > 1:
        names = "、".join(header[i].strip() for i in hits)
        raise ValidationError(
            f"CSV 中有多列都可作为“{label}”列（{names}），请只保留一列"
        )
    return hits[0]


def parse_report_csv(data: bytes) -> ParsedReport:
    """Parse and validate an uploaded daily report.

    The file is UTF-8 (BOM tolerated).  Required columns are page number,
    store and net refund in integer cents.  Rows are grouped by page number;
    pages must be unique, ascending and contiguous starting at 1, and a store
    may appear at most once per page.
    """
    if not data:
        raise ValidationError("上传的文件为空")
    if len(data) > MAX_FILE_BYTES:
        raise ValidationError(
            f"文件超过 {MAX_FILE_BYTES // (1024 * 1024)} MiB 上限"
        )

    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValidationError("文件必须是 UTF-8 编码的 CSV") from exc

    try:
        reader = csv.reader(io.StringIO(text))
        rows = list(reader)
    except csv.Error as exc:
        raise ValidationError(f"CSV 解析失败：{exc}") from exc

    while rows and not any(cell.strip() for cell in rows[-1]):
        rows.pop()
    if not rows:
        raise ValidationError("CSV 中没有数据")

    header = rows[0]
    page_col = _pick(header, PAGE_ALIASES, "页号")
    store_col = _pick(header, STORE_ALIASES, "门店")
    amount_col = _pick(header, AMOUNT_ALIASES, "净退款额")
    width = max(page_col, store_col, amount_col) + 1

    grouped: dict[int, dict[str, int]] = {}
    row_count = 0
    for line_no, row in enumerate(rows[1:], start=2):
        if not row or not any(cell.strip() for cell in row):
            continue
        if len(row) < width:
            row = row + [""] * (width - len(row))

        raw_page = row[page_col].strip()
        if not raw_page.isdigit():
            raise ValidationError(f"第 {line_no} 行页号必须是非负整数，收到：{raw_page!r}")
        page_no = int(raw_page)
        if page_no < 1:
            raise ValidationError(f"第 {line_no} 行页号必须从 1 开始，收到：{page_no}")
        if page_no > MAX_PAGES:
            raise ValidationError(f"第 {line_no} 行页号超过上限 {MAX_PAGES}")

        store = parse_store(row[store_col], f"第 {line_no} 行门店")
        amount = parse_amount(row[amount_col], f"第 {line_no} 行净退款额")

        bucket = grouped.setdefault(page_no, {})
        if store in bucket:
            raise ValidationError(
                f"第 {line_no} 行：第 {page_no} 页中门店 {store!r} 重复出现"
            )
        bucket[store] = amount
        row_count += 1
        if row_count > MAX_ROWS:
            raise ValidationError(f"数据行数超过上限 {MAX_ROWS}")

    if not grouped:
        raise ValidationError("CSV 中没有任何数据行")

    expected_pages = list(range(1, max(grouped) + 1))
    actual_pages = sorted(grouped)
    if actual_pages != expected_pages:
        missing = sorted(set(expected_pages) - set(actual_pages))[:10]
        hint = "、".join(map(str, missing))
        if len(set(expected_pages) - set(actual_pages)) > 10:
            hint += " 等"
        raise ValidationError(
            f"页号必须从 1 开始连续，缺少页：{hint}"
        )

    pages = [
        PageObservation(
            page_no=page_no,
            rows=tuple(sorted(grouped[page_no].items(), key=lambda item: item[0])),
        )
        for page_no in actual_pages
    ]
    return ParsedReport(pages=pages, row_count=row_count)


def save_run(conn, *, watermark: int, filename: str, parsed: ParsedReport, result) -> int:
    """Persist the audit result and its observations for later review."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        cur = conn.execute(
            """
            INSERT INTO audit_runs(
                created_at, watermark, source_filename, page_count, row_count,
                full_export, earliest_break_page, earliest_break_reason,
                same_batch_possible, same_batch_intervals, pages_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                utcnow(),
                watermark,
                filename,
                parsed.page_count,
                parsed.row_count,
                1 if result.full_export else 0,
                result.earliest_break_page,
                result.break_reason,
                1 if result.same_batch_possible else 0,
                json.dumps([list(iv) for iv in result.same_batch_intervals]),
                json.dumps(result.to_dict(), ensure_ascii=False),
            ),
        )
        run_id = int(cur.lastrowid)
        conn.executemany(
            """
            INSERT INTO audit_observations(run_id, page_no, store_code, amount_cents)
            VALUES (?, ?, ?, ?)
            """,
            [
                (run_id, page.page_no, store, amount)
                for page in parsed.pages
                for store, amount in page.rows
            ],
        )
    except BaseException:
        conn.rollback()
        raise
    else:
        conn.commit()
    return run_id


def load_run(conn, run_id: int) -> dict | None:
    row = conn.execute("SELECT * FROM audit_runs WHERE id = ?", (run_id,)).fetchone()
    if row is None:
        return None
    return {
        "id": int(row["id"]),
        "created_at": row["created_at"],
        "watermark": int(row["watermark"]),
        "source_filename": row["source_filename"],
        "page_count": int(row["page_count"]),
        "row_count": int(row["row_count"]),
        "full_export": bool(row["full_export"]),
        "earliest_break_page": row["earliest_break_page"],
        "earliest_break_reason": row["earliest_break_reason"],
        "same_batch_possible": bool(row["same_batch_possible"]),
        "same_batch_intervals": json.loads(row["same_batch_intervals"]),
        "pages": json.loads(row["pages_json"])["pages"],
    }


def list_runs(conn, limit: int = 50) -> list[dict]:
    rows = conn.execute(
        """
        SELECT id, created_at, watermark, source_filename, page_count, row_count,
               full_export, earliest_break_page
          FROM audit_runs
         ORDER BY id DESC
         LIMIT ?
        """,
        (limit,),
    ).fetchall()
    return [
        {
            "id": int(r["id"]),
            "created_at": r["created_at"],
            "watermark": int(r["watermark"]),
            "source_filename": r["source_filename"],
            "page_count": int(r["page_count"]),
            "row_count": int(r["row_count"]),
            "full_export": bool(r["full_export"]),
            "earliest_break_page": r["earliest_break_page"],
        }
        for r in rows
    ]
