import pytest

from refund_audit import ledger
from refund_audit.util import ConflictError, ValidationError


def test_batch_numbers_are_assigned_only_on_commit(conn):
    first = ledger.create_batch(conn, [("A", 100)], "one")
    assert first.seq is None
    assert ledger.posted_watermark(conn) == 0
    committed = ledger.commit_batch(conn, first.id)
    assert committed.seq == 1

    second = ledger.create_batch(conn, [("B", 50)], "two")
    assert second.seq is None
    assert ledger.next_seq(conn) == 2
    assert ledger.posted_watermark(conn) == 1
    committed = ledger.commit_batch(conn, second.id)
    assert committed.seq == 2


def test_only_one_staged_batch_at_a_time(conn):
    ledger.create_batch(conn, [("A", 100)])
    with pytest.raises(ConflictError):
        ledger.create_batch(conn, [("B", 200)])


def test_failed_batch_does_not_consume_a_number(conn):
    batch = ledger.create_batch(conn, [("A", 100)])
    ledger.fail_batch(conn, batch.id, "mismatch")
    assert ledger.posted_watermark(conn) == 0
    assert ledger.next_seq(conn) == 1
    again = ledger.create_batch(conn, [("B", 10)])
    assert ledger.commit_batch(conn, again.id).seq == 1


def test_failed_batch_cannot_be_committed(conn):
    batch = ledger.create_batch(conn, [("A", 100)])
    ledger.fail_batch(conn, batch.id)
    with pytest.raises(ConflictError):
        ledger.commit_batch(conn, batch.id)


def test_committed_batch_cannot_be_failed(conn):
    batch = ledger.create_batch(conn, [("A", 100)])
    ledger.commit_batch(conn, batch.id)
    with pytest.raises(ConflictError):
        ledger.fail_batch(conn, batch.id)


def test_deltas_are_not_duplicated_per_batch(conn):
    for seq in range(1, 6):
        batch = ledger.create_batch(conn, [("A", seq)])
        ledger.commit_batch(conn, batch.id)
    count = conn.execute("SELECT COUNT(*) FROM batch_deltas").fetchone()[0]
    assert count == 5  # one delta row per batch, not a full ledger copy


def test_duplicate_store_in_batch_rejected(conn):
    with pytest.raises(ValidationError, match="重复"):
        ledger.create_batch(conn, [("A", 1), ("A", 2)])


def test_empty_batch_rejected(conn):
    with pytest.raises(ValidationError):
        ledger.create_batch(conn, [])


def test_amount_must_be_integer_cents(conn):
    with pytest.raises(ValidationError, match="整数分"):
        ledger.create_batch(conn, [("A", "1.25")])


def test_business_date_is_optional_and_validated(conn):
    batch = ledger.create_batch(conn, [("A", 1)], biz_date="2026-11-27")
    assert batch.biz_date == "2026-11-27"
    ledger.fail_batch(conn, batch.id)
    with pytest.raises(ValidationError, match="YYYY-MM-DD"):
        ledger.create_batch(conn, [("A", 1)], biz_date="2026/11/27")
    other = ledger.create_batch(conn, [("A", 1)])
    assert other.biz_date is None
