import io

from refund_audit import ledger
from refund_audit.db import get_db

CSV_FULL = (
    "page,store,net_refund\n"
    "1,S001,0\n1,S002,0\n"
    "2,S001,1200\n2,S002,-300\n"
    "3,S001,1200\n3,S002,-300\n"
)


def seed(app):
    with app.app_context():
        conn = get_db()
        b1 = ledger.create_batch(conn, [("S001", "1200"), ("S002", "-300")])
        ledger.commit_batch(conn, b1.id)


def upload(client, text, filename="report.csv"):
    return client.post(
        "/audit",
        data={"report": (io.BytesIO(text.encode()), filename)},
        content_type="multipart/form-data",
        follow_redirects=True,
    )


def test_healthz(client):
    response = client.get("/healthz")
    assert response.status_code == 200
    assert response.get_json() == {"status": "ok"}


def test_index_renders(app, client):
    seed(app)
    response = client.get("/")
    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert "已入账最高批号" in body
    assert "批次记录" in body


def test_full_audit_flow(app, client):
    seed(app)
    response = upload(client, CSV_FULL)
    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert "可以拼出完整导出" in body
    assert "整表同批" in body
    # page 1 and 2 both show batch 0/1 balances; page 3 repeats page 2.
    assert "第 3 页" in body


def test_break_page_reported(app, client):
    seed(app)
    text = (
        "page,store,net_refund\n"
        "1,S001,1200\n1,S002,-300\n"
        "2,S001,1200\n2,S002,-300\n"
        "3,S001,999\n3,S002,-300\n"
    )
    response = upload(client, text)
    body = response.get_data(as_text=True)
    assert "无法拼全整表" in body
    assert "第 3 页" in body


def test_audit_still_works_while_supplementary_batch_is_staged(app, client):
    seed(app)
    with app.app_context():
        conn = get_db()
        ledger.create_batch(conn, [("S001", "9999")])
        assert ledger.active_batch(conn) is not None
    response = upload(client, CSV_FULL)
    body = response.get_data(as_text=True)
    assert "可以拼出完整导出" in body
    assert "处于补账中" in body


def test_audit_snapshot_stable_after_new_postings(app, client):
    seed(app)
    upload(client, CSV_FULL)
    with app.app_context():
        conn = get_db()
        b2 = ledger.create_batch(conn, [("S001", "1")])
        ledger.commit_batch(conn, b2.id)
    page = client.get("/audit/1").get_data(as_text=True)
    assert "历史快照" in page


def test_invalid_csv_shows_error(app, client):
    response = upload(client, "page,store,net_refund\n1,A,1.5\n")
    assert response.status_code == 200
    assert "整数分" in response.get_data(as_text=True)


def test_missing_file_shows_error(app, client):
    response = client.post("/audit", data={}, follow_redirects=True)
    assert "请选择日报 CSV 文件" in response.get_data(as_text=True)


def test_audit_run_not_found_redirects(app, client):
    response = client.get("/audit/999", follow_redirects=True)
    assert "核查记录不存在" in response.get_data(as_text=True)


def test_json_export(app, client):
    seed(app)
    upload(client, CSV_FULL)
    response = client.get("/audit/1/export.json")
    assert response.status_code == 200
    payload = response.get_json()
    assert payload["full_export"] is True
    assert payload["pages"][0]["page_no"] == 1


def test_batch_form_commit_and_fail(app, client):
    response = client.post(
        "/batches",
        data={"store": ["S001"], "amount": ["100"], "note": "n"},
        follow_redirects=True,
    )
    assert "已暂存" in response.get_data(as_text=True)
    # only one active batch allowed
    response = client.post(
        "/batches", data={"store": ["S001"], "amount": ["5"]}, follow_redirects=True
    )
    assert "处于“补账中”" in response.get_data(as_text=True)
    response = client.post("/batches/1/commit", follow_redirects=True)
    assert "已入账为第 1 批" in response.get_data(as_text=True)
    response = client.post("/batches/1/fail", follow_redirects=True)
    assert "只有“补账中”" in response.get_data(as_text=True)


def test_batch_form_validation_error(app, client):
    response = client.post(
        "/batches", data={"store": ["S001"], "amount": ["abc"]}, follow_redirects=True
    )
    assert "整数分" in response.get_data(as_text=True)


def test_csrf_required_when_enabled(app):
    app.config["CSRF_ENABLED"] = True
    client = app.test_client()
    response = client.post(
        "/batches", data={"store": ["A"], "amount": ["1"]}, follow_redirects=True
    )
    assert "表单已过期" in response.get_data(as_text=True)

    page = client.get("/").get_data(as_text=True)
    import re

    token = re.search(r'name="csrf_token" value="([^"]+)"', page).group(1)
    response = client.post(
        "/batches",
        data={"store": ["A"], "amount": ["1"], "csrf_token": token},
        follow_redirects=True,
    )
    assert "已暂存" in response.get_data(as_text=True)


def test_audit_storage_is_not_a_per_batch_ledger_copy(app, client):
    from refund_audit import ledger
    from refund_audit.db import get_db

    with app.app_context():
        conn = get_db()
        for i in range(20):
            batch = ledger.create_batch(conn, [("S001", str(i + 1)), ("S002", "0")])
            ledger.commit_batch(conn, batch.id)
        delta_rows = conn.execute("SELECT COUNT(*) FROM batch_deltas").fetchone()[0]
        # 20 batches x 2 stores: only deltas, no cumulative copies.
        assert delta_rows == 40
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        assert "balances" not in tables
        assert "batch_balances" not in tables

    upload(client, CSV_FULL)
    with app.app_context():
        conn = get_db()
        # One audit saved exactly the uploaded six rows, once.
        assert conn.execute("SELECT COUNT(*) FROM audit_observations").fetchone()[0] == 6
        assert conn.execute("SELECT COUNT(*) FROM audit_runs").fetchone()[0] == 1


def test_audit_with_no_posted_batches_only_matches_zero(app, client):
    response = upload(client, "page,store,net_refund\n1,A,0\n2,A,0\n")
    body = response.get_data(as_text=True)
    assert "可以拼出完整导出" in body
    assert "整表同批" in body
    assert "可以" in body


def test_audit_with_no_posted_batches_reports_break(app, client):
    response = upload(client, "page,store,net_refund\n1,A,5\n")
    body = response.get_data(as_text=True)
    assert "第 1 页" in body
    assert "都没有匹配" in body


def test_oversized_upload_is_rejected(app, client):
    big = "page,store,net_refund\n1,A,0\n".encode() + b"#" * (6 * 1024 * 1024)
    response = client.post(
        "/audit",
        data={"report": (io.BytesIO(big), "big.csv")},
        content_type="multipart/form-data",
        follow_redirects=True,
    )
    assert response.status_code == 200
    assert "过大" in response.get_data(as_text=True)


def test_pages_may_cover_different_store_subsets(app, client):
    with app.app_context():
        conn = get_db()
        b1 = ledger.create_batch(conn, [("S001", "100"), ("S002", "50")])
        ledger.commit_batch(conn, b1.id)
    # Page 1 only lists S001; page 2 only lists S002. Both from batch 1.
    response = upload(client, "page,store,net_refund\n1,S001,100\n2,S002,50\n")
    body = response.get_data(as_text=True)
    assert "可以拼出完整导出" in body
