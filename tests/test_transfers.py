import pytest

from refund_audit import ledger, transfers
from refund_audit.db import get_db
from refund_audit.util import ConflictError, ValidationError


def post(conn, rows, kind_note="补账"):
    batch = ledger.create_batch(conn, rows, kind_note)
    return ledger.commit_batch(conn, batch.id)


def balance(conn, store, watermark):
    row = conn.execute(
        """
        SELECT COALESCE(SUM(d.delta_cents), 0) AS total
          FROM batches b JOIN batch_deltas d ON d.batch_id = b.id
         WHERE b.status = 'posted' AND b.seq <= ? AND d.store_code = ?
        """,
        (watermark, store),
    ).fetchone()
    return int(row["total"])


@pytest.fixture()
def seeded(conn):
    """Batches 1-3, S002 holds 1200 then -200 then 300 (total 1300)."""
    post(conn, [("S001", 0), ("S002", 1200)])   # 1
    post(conn, [("S002", -200)])                 # 2
    post(conn, [("S003", 50), ("S002", 300)])    # 3
    return conn


def test_preview_lists_original_movements_and_total(seeded):
    run = transfers.preview(seeded, "S002", "S001", "1", "3")
    assert [item.batch_seq for item in run.items] == [1, 2, 3]
    assert [item.delta_cents for item in run.items] == [1200, -200, 300]
    assert run.total_cents == 1300
    assert run.status == "preview"
    assert run.batch_id is None
    # Preview does not touch the ledger.
    assert ledger.posted_watermark(seeded) == 3


def test_preview_respects_batch_range(seeded):
    run = transfers.preview(seeded, "S002", "S001", "1", "2")
    assert [item.batch_seq for item in run.items] == [1, 2]
    assert run.total_cents == 1000


def test_preview_validation(seeded):
    with pytest.raises(ValidationError, match="不能相同"):
        transfers.preview(seeded, "S001", "S001", "1", "2")
    with pytest.raises(ValidationError, match="不能小于"):
        transfers.preview(seeded, "S002", "S001", "3", "2")
    with pytest.raises(ValidationError, match="超过当前已入账水位"):
        transfers.preview(seeded, "S002", "S001", "1", "4")
    with pytest.raises(ValidationError, match="从 1 起"):
        transfers.preview(seeded, "S002", "S001", "0", "2")


def test_confirm_posts_migration_batch_with_next_seq(seeded):
    run = transfers.preview(seeded, "S002", "S001", "1", "3")
    committed, batch, already = transfers.confirm(seeded, run.id)
    assert not already
    assert batch.seq == 4
    assert batch.kind == "migration"
    assert batch.status == "posted"
    assert batch.deltas == (("S001", 1300), ("S002", -1300))
    assert committed.status == "committed"
    assert committed.batch_id == batch.id
    # Original batch entries are untouched.
    assert balance(seeded, "S002", 3) == 1300
    # After the migration batch, movements cancel out on the wrong store and
    # appear on the right store.
    assert balance(seeded, "S002", 4) == 0
    assert balance(seeded, "S001", 4) == 1300


def test_negative_total_is_handled(conn):
    post(conn, [("S002", -500)])   # 1
    post(conn, [("S002", -100)])   # 2
    run = transfers.preview(conn, "S002", "S001", "1", "2")
    assert run.total_cents == -600
    _run, batch, _ = transfers.confirm(conn, run.id)
    assert batch.deltas == (("S001", -600), ("S002", 600))
    assert balance(conn, "S002", 3) == 0
    assert balance(conn, "S001", 3) == -600


def test_zero_total_still_posts(conn):
    post(conn, [("S002", 100)])   # 1
    post(conn, [("S002", -100)])  # 2
    run = transfers.preview(conn, "S002", "S001", "1", "2")
    assert run.total_cents == 0
    _run, batch, _ = transfers.confirm(conn, run.id)
    assert batch.seq == 3
    assert batch.deltas == (("S001", 0), ("S002", 0))
    assert ledger.posted_watermark(conn) == 3


def test_each_original_movement_transferred_only_once(seeded):
    first = transfers.preview(seeded, "S002", "S001", "1", "3")
    transfers.confirm(seeded, first.id)

    second = transfers.preview(seeded, "S002", "S001", "1", "3")
    assert all(item.claimed for item in second.items)
    with pytest.raises(ConflictError, match="原批号 1、2、3"):
        transfers.confirm(seeded, second.id)
    # Rejection consumes no batch number and leaves no claim behind.
    assert ledger.posted_watermark(seeded) == 4
    assert ledger.next_seq(seeded) == 5


def test_conflict_reports_only_conflicting_source_batches(seeded):
    first = transfers.preview(seeded, "S002", "S001", "1", "2")
    transfers.confirm(seeded, first.id)
    # Range 2-3: batch 2 already claimed, batch 3 is free.
    second = transfers.preview(seeded, "S002", "S001", "2", "3")
    with pytest.raises(ConflictError, match="原批号 2"):
        transfers.confirm(seeded, second.id)
    assert ledger.posted_watermark(seeded) == 4


def test_reconfirming_same_preview_returns_existing_batch(seeded):
    run = transfers.preview(seeded, "S002", "S001", "1", "3")
    _, batch1, already1 = transfers.confirm(seeded, run.id)
    _, batch2, already2 = transfers.confirm(seeded, run.id)
    assert not already1 and already2
    assert batch1.id == batch2.id
    assert ledger.posted_watermark(seeded) == 4


def test_claim_only_covers_the_one_store_movement(seeded):
    # S003 only exists in batch 3; claiming S002 from batch 3 must not block S003.
    first = transfers.preview(seeded, "S002", "S001", "3", "3")
    transfers.confirm(seeded, first.id)
    other = transfers.preview(seeded, "S003", "S001", "3", "3")
    assert [item.delta_cents for item in other.items] == [50]
    _run, batch, _ = transfers.confirm(seeded, other.id)
    assert batch.seq == 5


def test_migration_entries_are_invisible_to_previews(seeded):
    first = transfers.preview(seeded, "S002", "S001", "1", "3")
    _run, batch, _ = transfers.confirm(seeded, first.id)  # seq 4 holds S002 -1300
    # A preview over 1-4 must not pick up the migration entry at seq 4.
    second = transfers.preview(seeded, "S002", "S001", "1", "4")
    assert [item.batch_seq for item in second.items] == [1, 2, 3]
    assert second.total_cents == 1300


def test_confirmation_works_while_supplementary_batch_is_staged(seeded):
    staged = ledger.create_batch(seeded, [("S009", 77)])
    run = transfers.preview(seeded, "S002", "S001", "1", "3")
    _run, batch, _ = transfers.confirm(seeded, run.id)
    assert batch.seq == 4
    assert ledger.active_batch(seeded).id == staged.id
    assert ledger.get_batch(seeded, staged.id).seq is None


def test_movement_added_after_preview_does_not_change_confirm(seeded):
    run = transfers.preview(seeded, "S002", "S001", "1", "3")
    # A new unrelated batch posts after the preview.
    post(seeded, [("S004", 999)])
    _, batch, _ = transfers.confirm(seeded, run.id)
    assert batch.seq == 5
    assert batch.deltas == (("S001", 1300), ("S002", -1300))


def test_old_audits_keep_original_watermark(seeded):
    from refund_audit.reconcile import analyze
    from refund_audit.reports import save_run
    from refund_audit.reports import ParsedReport
    from refund_audit.reconcile import PageObservation
    from refund_audit import reports

    pages = [PageObservation(1, (("S002", 1300),))]
    result = analyze(seeded, pages, watermark=3)
    parsed = ParsedReport(pages=pages, row_count=1)
    run_id = save_run(
        seeded, watermark=3, filename="r.csv", parsed=parsed, result=result
    )

    transfer = transfers.preview(seeded, "S002", "S001", "1", "3")
    transfers.confirm(seeded, transfer.id)
    assert ledger.posted_watermark(seeded) == 4

    saved = reports.load_run(seeded, run_id)
    assert saved["watermark"] == 3
    assert saved["full_export"] is True
    # A fresh audit at the new watermark sees the moved balance.
    fresh = analyze(seeded, [PageObservation(1, (("S001", 1300),))], watermark=4)
    assert fresh.full_export
    assert fresh.pages[0].candidates == (4,)


# --------------------------------------------------------------------- HTTP


def seed_http(app):
    with app.app_context():
        conn = get_db()
        post(conn, [("S001", 0), ("S002", 1200)])
        post(conn, [("S002", 300)])


def test_http_preview_and_confirm(app):
    seed_http(app)
    client = app.test_client()
    page = client.post(
        "/transfers/preview",
        data={"from_store": "S002", "to_store": "S001",
              "start_seq": "1", "end_seq": "2"},
        follow_redirects=True,
    )
    assert page.status_code == 200
    body = page.get_data(as_text=True)
    assert "预览 #1" in body
    assert "S002" in body and "S001" in body
    assert "1500" in body

    page = client.post("/transfers/1/confirm", follow_redirects=True)
    body = page.get_data(as_text=True)
    assert "已确认" in body
    assert "第 3 批" in body
    with app.app_context():
        conn = get_db()
        batch = ledger.get_batch(conn, 3)
        assert batch.kind == "migration"
        assert batch.seq == 3

    # Re-submitting the same preview does not create a new batch.
    page = client.post("/transfers/1/confirm", follow_redirects=True)
    body = page.get_data(as_text=True)
    assert "本次未新建批次" in body
    with app.app_context():
        assert ledger.posted_watermark(get_db()) == 3


def test_http_conflict_lists_source_batches_and_keeps_number(app):
    seed_http(app)
    client = app.test_client()
    for _ in range(2):
        client.post(
            "/transfers/preview",
            data={"from_store": "S002", "to_store": "S001",
                  "start_seq": "1", "end_seq": "2"},
        )
    client.post("/transfers/1/confirm")
    page = client.post("/transfers/2/confirm", follow_redirects=True)
    body = page.get_data(as_text=True)
    assert "整单退回" in body
    assert "原批号 1、2" in body
    with app.app_context():
        conn = get_db()
        assert ledger.posted_watermark(conn) == 3
        assert conn.execute("SELECT COUNT(*) FROM transfer_claims").fetchone()[0] == 2


def test_http_preview_requires_csrf(app):
    app.config["CSRF_ENABLED"] = True
    client = app.test_client()
    response = client.post(
        "/transfers/preview",
        data={"from_store": "A", "to_store": "B", "start_seq": "1", "end_seq": "1"},
        follow_redirects=True,
    )
    assert "表单已过期" in response.get_data(as_text=True)


def test_http_transfer_page_and_nav(app):
    client = app.test_client()
    page = client.get("/transfers")
    assert page.status_code == 200
    body = page.get_data(as_text=True)
    assert "门店迁账" in body
    assert "错记门店" in body
    assert client.get("/transfers/999", follow_redirects=True).status_code == 200
