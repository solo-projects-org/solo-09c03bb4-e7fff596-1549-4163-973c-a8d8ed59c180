"""Reconciliation of daily-report pages against the posted batch ledger.

Core rules
----------
* Batch 0 is the implicit opening state: every store has a net refund of 0.
* A posted batch *k* appends per-store deltas.  The balance after batch *k*
  is what a report page exported at that moment would show.
* Every store on one page must match the same batch's balances.
* Page batch numbers must be non-decreasing from page to page.
* Only ``posted`` batches at or below the run's watermark are considered.
  Staged (补账中) and failed batches are invisible to audits.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Iterable, Sequence

Interval = tuple[int, int]


class LedgerIntegrityError(RuntimeError):
    """The posted ledger violated an internal invariant."""


class AnalysisLimitError(ValueError):
    """The ledger is too large for the configured audit scan limit."""


@dataclass(frozen=True)
class PageObservation:
    page_no: int
    rows: tuple[tuple[str, int], ...]

    @property
    def stores(self) -> tuple[str, ...]:
        return tuple(store for store, _ in self.rows)


@dataclass
class PageAnalysis:
    page_no: int
    row_count: int
    candidates: tuple[int, ...] = ()
    participating: tuple[int, ...] = ()
    note: str = ""

    @property
    def candidate_intervals(self) -> list[Interval]:
        return ints_to_intervals(self.candidates)

    @property
    def participating_intervals(self) -> list[Interval]:
        return ints_to_intervals(self.participating)


@dataclass
class AuditAnalysis:
    watermark: int
    pages: list[PageAnalysis] = field(default_factory=list)
    full_export: bool = False
    earliest_break_page: int | None = None
    break_reason: str | None = None
    same_batch_possible: bool = False
    same_batch: tuple[int, ...] = ()

    @property
    def same_batch_intervals(self) -> list[Interval]:
        return ints_to_intervals(self.same_batch)

    def to_dict(self) -> dict:
        return {
            "watermark": self.watermark,
            "full_export": self.full_export,
            "earliest_break_page": self.earliest_break_page,
            "break_reason": self.break_reason,
            "same_batch_possible": self.same_batch_possible,
            "same_batch_intervals": [list(iv) for iv in self.same_batch_intervals],
            "pages": [
                {
                    "page_no": p.page_no,
                    "row_count": p.row_count,
                    "candidate_intervals": [list(iv) for iv in p.candidate_intervals],
                    "participating_intervals": [
                        list(iv) for iv in p.participating_intervals
                    ],
                    "note": p.note,
                }
                for p in self.pages
            ],
        }


def ints_to_intervals(numbers: Iterable[int]) -> list[Interval]:
    """Collapse sorted/unsorted integers into the smallest set of ranges."""
    values = sorted(set(numbers))
    if not values:
        return []
    out: list[Interval] = []
    start = prev = values[0]
    for value in values[1:]:
        if value == prev + 1:
            prev = value
            continue
        out.append((start, prev))
        start = prev = value
    out.append((start, prev))
    return out


def format_intervals(intervals: Sequence[Interval]) -> str:
    if not intervals:
        return "无"
    return "、".join(f"{a}" if a == b else f"{a}–{b}" for a, b in intervals)


def _load_deltas(
    conn, watermark: int, stores: set[str], max_batches: int
) -> dict[int, dict[str, int]]:
    if watermark > max_batches:
        raise AnalysisLimitError(
            f"已入账批号达到 {watermark}，超过单次核查上限 {max_batches}；"
            "请调高 MAX_BATCHES_SCANNED 或分日核查。"
        )
    seq_rows = conn.execute(
        "SELECT seq FROM batches WHERE status = 'posted' AND seq IS NOT NULL AND seq <= ?",
        (watermark,),
    ).fetchall()
    seen_seqs = {int(row["seq"]) for row in seq_rows}

    rows = conn.execute(
        """
        SELECT b.seq, d.store_code, d.delta_cents
          FROM batches b
          JOIN batch_deltas d ON d.batch_id = b.id
         WHERE b.status = 'posted'
           AND b.seq IS NOT NULL
           AND b.seq <= ?
         ORDER BY b.seq
        """,
        (watermark,),
    ).fetchall()

    by_seq: dict[int, dict[str, int]] = {}
    for row in rows:
        store = row["store_code"]
        if store in stores:
            by_seq.setdefault(int(row["seq"]), {})[store] = int(row["delta_cents"])

    expected = set(range(1, watermark + 1))
    if seen_seqs != expected:
        missing = sorted(expected - seen_seqs)[:10]
        raise LedgerIntegrityError(
            "已入账批号不连续，缺少批号：" + "、".join(map(str, missing))
        )
    return by_seq


def analyze(
    conn,
    pages: Sequence[PageObservation],
    watermark: int,
    *,
    max_batches: int = 2000,
) -> AuditAnalysis:
    """Find which batch numbers can explain a complete multi-page export.

    A page matches batch ``k`` when every (store, amount) on the page equals
    the cumulative posted balance for that store after batches 1..k.  Batch 0
    is the all-zero opening state.
    """
    if not pages:
        raise ValueError("至少需要一页数据才能核查")
    if watermark < 0:
        raise ValueError("watermark 不能为负数")
    for page in pages:
        if not page.rows:
            raise ValueError(f"第 {page.page_no} 页没有任何门店数据")
        seen: set[str] = set()
        for store, _amount in page.rows:
            if store in seen:
                raise ValueError(f"第 {page.page_no} 页门店 {store!r} 重复")
            seen.add(store)

    stores = {store for page in pages for store, _ in page.rows}
    deltas_by_seq = _load_deltas(conn, watermark, stores, max_batches)

    # Inverted index: store -> [(page index, expected amount)].  A page matches
    # a batch exactly when every one of its stores currently equals the page
    # amount, so we can keep a per-page match count and only revisit pages
    # whose stores were touched by the current batch.
    store_pages: dict[str, list[tuple[int, int]]] = {}
    for index, page in enumerate(pages):
        for store, amount in page.rows:
            store_pages.setdefault(store, []).append((index, amount))

    balances: dict[str, int] = {store: 0 for store in stores}
    match_count = [0] * len(pages)
    for index, page in enumerate(pages):
        match_count[index] = sum(1 for _, amount in page.rows if amount == 0)
    matching = {
        index for index, page in enumerate(pages)
        if match_count[index] == len(page.rows)
    }

    candidates: list[list[int]] = [[] for _ in pages]
    for index in matching:
        candidates[index].append(0)  # batch 0: all-zero opening state

    for seq in range(1, watermark + 1):
        dirty: set[int] = set()
        for store, delta in deltas_by_seq.get(seq, {}).items():
            before = balances.get(store, 0)
            after = before + delta
            if after == before:
                continue
            balances[store] = after
            for index, expected in store_pages.get(store, ()):
                was = before == expected
                now = after == expected
                if was != now:
                    match_count[index] += 1 if now else -1
                dirty.add(index)
        for index in dirty:
            if match_count[index] == len(pages[index].rows):
                matching.add(index)
            else:
                matching.discard(index)
        # Batches that leave untouched pages untouched still make every
        # currently-matching page a valid candidate, so assign to all of them.
        for index in matching:
            candidates[index].append(seq)

    analyses = [
        PageAnalysis(
            page_no=page.page_no,
            row_count=len(page.rows),
            candidates=tuple(candidates[index]),
            note="账本中没有与该页金额完全一致的时点" if not candidates[index] else "",
        )
        for index, page in enumerate(pages)
    ]
    result = AuditAnalysis(watermark=watermark, pages=analyses)

    # Feasibility of a prefix: the smallest reachable batch for each page is
    # enough, because a smaller earlier batch never makes a later page harder.
    prefix_min: list[int] = []
    previous_min = 0  # page 0 has no predecessor; batch 0 is the floor
    break_index: int | None = None
    for index, page in enumerate(analyses):
        usable = [k for k in page.candidates if k >= previous_min]
        if not usable:
            break_index = index
            earlier = format_intervals(
                ints_to_intervals(analyses[index - 1].candidates)
            ) if index else "无前页"
            if not page.candidates:
                reason = (
                    f"第 {page.page_no} 页在所有已入账批号（0–{watermark}）下"
                    "都没有匹配的账面数据。"
                )
            else:
                reason = (
                    f"第 {page.page_no} 页可匹配批号 "
                    f"{format_intervals(page.candidate_intervals)}，"
                    f"但均小于前页所要求的最小可行批号 {previous_min}"
                    + (f"（前页候选：{earlier}）" if index else "")
                    + "，无法满足“后页批号不小于前页”。"
                )
            result.break_reason = reason
            break
        previous_min = min(usable)
        prefix_min.append(previous_min)

    if break_index is not None:
        result.earliest_break_page = analyses[break_index].page_no
        result.full_export = False
        # No page can belong to a complete export if no complete export exists.
        for page in analyses:
            page.participating = ()
        return result

    result.full_export = True

    # Backward reachable sets: B[i] holds batches for page i from which a
    # valid suffix can still be built.  Processing right-to-left, candidate k
    # is usable iff k <= max(B[i + 1]).
    backward: list[set[int]] = [set() for _ in analyses]
    next_max = watermark
    for index in range(len(analyses) - 1, -1, -1):
        usable = {k for k in analyses[index].candidates if k <= next_max}
        # A full prefix exists, therefore this set cannot be empty.
        if not usable:  # pragma: no cover - defensive invariant
            raise LedgerIntegrityError("内部错误：前缀可行但后缀不可行")
        backward[index] = usable
        next_max = max(usable)

    # F[i] holds batches for page i reachable from a valid prefix.  A batch k
    # is reachable iff k >= min(F[i - 1]).  A batch can participate in some
    # complete export iff it belongs to both F[i] and B[i].
    previous_min = 0
    for index, page in enumerate(analyses):
        forward = {k for k in page.candidates if k >= previous_min}
        page.participating = tuple(sorted(forward & backward[index]))
        previous_min = min(forward)

    candidates_sets = [set(page.candidates) for page in analyses]
    common = set.intersection(*candidates_sets) if candidates_sets else set()
    for page in analyses:
        if not page.note and len(page.participating) < len(page.candidates):
            page.note = "部分批号无法与相邻页拼成完整导出，已从可参与区间剔除"
    result.same_batch = tuple(sorted(common))
    result.same_batch_possible = bool(common)
    return result
