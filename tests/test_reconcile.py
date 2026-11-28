import random

import pytest

from refund_audit import ledger
from refund_audit.reconcile import (
    LedgerIntegrityError,
    PageObservation,
    analyze,
    ints_to_intervals,
)


def post(conn, rows):
    batch = ledger.create_batch(conn, rows)
    return ledger.commit_batch(conn, batch.id)


def page(no, **amounts):
    return PageObservation(no, tuple(sorted(amounts.items())))


def test_batch_zero_is_zero_opening_state(conn):
    result = analyze(conn, [page(1, A=0, B=0)], 0)
    assert result.full_export
    assert result.pages[0].candidates == (0,)
    assert result.same_batch == (0,)
    assert result.same_batch_possible


def test_exact_match_and_intervals(conn):
    post(conn, [("A", 100), ("B", 0)])          # batch 1
    post(conn, [("A", 50)])                     # batch 2
    post(conn, [("A", 100), ("B", -50)])        # batch 3

    result = analyze(
        conn,
        [page(1, A=100, B=0), page(2, A=150, B=0), page(3, A=250, B=-50)],
        3,
    )
    assert result.full_export
    assert [p.candidates for p in result.pages] == [(1,), (2,), (3,)]
    assert [p.participating for p in result.pages] == [(1,), (2,), (3,)]
    assert not result.same_batch_possible


def test_repeated_balance_allows_multiple_batches(conn):
    post(conn, [("A", 100)])  # 1
    post(conn, [("B", 500)])  # 2 does not touch A
    post(conn, [("A", 0)])    # 3

    result = analyze(conn, [page(1, A=100)], 3)
    assert result.pages[0].candidates == (1, 2, 3)
    assert result.pages[0].participating == (1, 2, 3)
    assert result.same_batch_intervals == [(1, 3)]


def test_same_batch_possible_intersection(conn):
    post(conn, [("A", 100), ("B", 0)])  # 1
    post(conn, [("A", 25)])             # 2

    result = analyze(conn, [page(1, A=100), page(2, A=100)], 2)
    assert result.full_export
    assert result.same_batch == (1,)
    assert result.same_batch_possible
    assert result.pages[0].participating == (1,)
    assert result.pages[1].candidates == (1,)


def test_break_when_amount_never_matches(conn):
    post(conn, [("A", 100)])
    result = analyze(conn, [page(1, A=100), page(2, A=999)], 1)
    assert not result.full_export
    assert result.earliest_break_page == 2
    assert "都没有匹配" in result.break_reason
    assert all(p.participating == () for p in result.pages)


def test_break_when_page_order_decreases(conn):
    post(conn, [("A", 100)])  # 1
    post(conn, [("A", 50)])   # 2
    result = analyze(conn, [page(1, A=150), page(2, A=100)], 2)
    assert not result.full_export
    assert result.earliest_break_page == 2
    assert "小于前页" in result.break_reason


def test_earliest_break_reports_first_bad_page(conn):
    post(conn, [("A", 10)])   # 1
    post(conn, [("A", 10)])   # 2
    post(conn, [("A", 10)])   # 3
    # page 1 -> 1, page 2 impossible, page 3 -> 1 (decreasing)
    result = analyze(conn, [page(1, A=10), page(2, A=777), page(3, A=10)], 3)
    assert not result.full_export
    assert result.earliest_break_page == 2


def test_non_participating_batch_due_to_later_page(conn):
    post(conn, [("A", 5)])    # 1: A = 5
    post(conn, [("A", -5)])   # 2: A = 0
    post(conn, [("A", 5)])    # 3: A = 5
    # Page 1 matches batches 1 and 3, page 2 only matches batch 2.  Page 1 can
    # only take batch 1 in a complete export: batch 3 would leave no later
    # batch >= 3 for page 2.
    result = analyze(conn, [page(1, A=5), page(2, A=0)], 3)
    assert result.full_export
    assert result.pages[0].candidates == (1, 3)
    assert result.pages[0].participating == (1,)
    assert result.pages[1].participating == (2,)
    assert not result.same_batch_possible


def test_participating_still_allows_equal_batch(conn):
    post(conn, [("A", 5)])                # 1: A=5, B=0
    post(conn, [("A", 0), ("B", 5)])      # 2: A=5, B=5
    result = analyze(conn, [page(1, A=5), page(2, A=5, B=5)], 2)
    # Page 1 matches batches 1 and 2; page 2 only batch 2.  Page 1 may use
    # batch 2 as well, since "later page >= earlier page" permits equality.
    assert result.pages[0].candidates == (1, 2)
    assert result.pages[0].participating == (1, 2)
    assert result.pages[1].participating == (2,)
    assert result.same_batch == (2,)


def test_staged_and_failed_batches_are_invisible(conn):
    from refund_audit.util import ConflictError

    post(conn, [("A", 10)])  # 1
    staged = ledger.create_batch(conn, [("A", 90)])
    with pytest.raises(ConflictError):
        ledger.create_batch(conn, [("A", 1000)])

    result = analyze(conn, [page(1, A=10)], 1)
    assert result.full_export
    assert result.pages[0].candidates == (1,)
    assert ledger.posted_watermark(conn) == 1

    ledger.fail_batch(conn, staged.id, "bank file rejected")
    failed = ledger.create_batch(conn, [("A", 1000)])
    ledger.fail_batch(conn, failed.id, "duplicate file")
    assert ledger.posted_watermark(conn) == 1
    assert ledger.next_seq(conn) == 2

    # A fresh staged batch still audits against the old posted ledger.
    staged2 = ledger.create_batch(conn, [("A", 90)])
    result = analyze(conn, [page(1, A=10)], 1)
    assert result.pages[0].candidates == (1,)
    assert ledger.posted_watermark(conn) == 1

    # After it posts it becomes batch 2 and is visible.
    ledger.commit_batch(conn, staged2.id)
    result = analyze(conn, [page(1, A=100)], 2)
    assert result.pages[0].candidates == (2,)


def test_snapshot_watermark_ignores_later_batches(conn):
    post(conn, [("A", 10)])
    result_before = analyze(conn, [page(1, A=10)], 1)
    post(conn, [("A", 5)])
    result_after = analyze(conn, [page(1, A=10)], 1)  # same watermark
    assert result_after.pages[0].candidates == (1,)
    assert result_before.pages[0].candidates == result_after.pages[0].candidates


def test_watermark_gap_detected(conn):
    post(conn, [("A", 10)])
    conn.execute("UPDATE batches SET seq = 2 WHERE seq = 1")
    with pytest.raises(LedgerIntegrityError):
        analyze(conn, [page(1, A=10)], 2)


def test_scan_limit(conn):
    post(conn, [("A", 10)])
    from refund_audit.reconcile import AnalysisLimitError

    with pytest.raises(AnalysisLimitError):
        analyze(conn, [page(1, A=10)], 1, max_batches=0)


def test_interval_formatting():
    assert ints_to_intervals([3, 1, 2, 7, 8, 10]) == [(1, 3), (7, 8), (10, 10)]
    assert ints_to_intervals([]) == []


def test_brute_force_random_cross_check(conn):
    """Cross-check candidate/participating/same-batch against enumeration."""
    rng = random.Random(20261128)

    def brute(candidates):
        n = len(candidates)

        def walk(i, low, chosen):
            if i == n:
                yield tuple(chosen)
                return
            for k in candidates[i]:
                if k >= low:
                    yield from walk(i + 1, k, chosen + [k])

        seqs = list(walk(0, 0, []))
        if not seqs:
            return None
        participating = [set() for _ in range(n)]
        for seq in seqs:
            for i, k in enumerate(seq):
                participating[i].add(k)
        common = set.intersection(*(set(c) for c in candidates))
        return participating, sorted(common)

    for _ in range(120):
        conn.execute("DELETE FROM batch_deltas")
        conn.execute("DELETE FROM batches")
        conn.execute("DELETE FROM sqlite_sequence")
        watermark = rng.randint(0, 5)
        for _ in range(watermark):
            rows = [
                (store, rng.choice([-2, -1, 0, 1, 2, 3]))
                for store in ("A", "B")
                if rng.random() < 0.7
            ]
            post(conn, rows or [("A", 0)])

        history = [{"A": 0, "B": 0}]
        balances = {"A": 0, "B": 0}
        for seq in range(1, watermark + 1):
            for row in conn.execute(
                "SELECT d.store_code, d.delta_cents FROM batch_deltas d "
                "JOIN batches b ON b.id = d.batch_id WHERE b.seq = ?",
                (seq,),
            ).fetchall():
                balances[row[0]] = balances.get(row[0], 0) + row[1]
            history.append(dict(balances))

        pages = [
            PageObservation(i + 1, tuple(sorted(rng.choice(history).items())))
            for i in range(rng.randint(1, 3))
        ]
        result = analyze(conn, pages, watermark)
        expected = brute([list(p.candidates) for p in result.pages])
        if expected is None:
            assert not result.full_export
        else:
            participating, common = expected
            assert result.full_export
            assert [set(p.participating) for p in result.pages] == participating
            assert set(result.same_batch) == set(common)


def test_empty_page_rejected(conn):
    with pytest.raises(ValueError, match="没有任何门店"):
        analyze(conn, [PageObservation(1, ())], 0)


def test_duplicate_store_on_page_rejected(conn):
    with pytest.raises(ValueError, match="重复"):
        analyze(conn, [PageObservation(1, (("A", 0), ("A", 1)))], 0)
