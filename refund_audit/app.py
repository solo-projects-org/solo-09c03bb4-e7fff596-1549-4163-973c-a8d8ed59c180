"""Flask application factory and HTTP routes."""

from __future__ import annotations

import hmac
import io
import os
import secrets
import sqlite3

from flask import (
    Flask,
    flash,
    redirect,
    render_template,
    request,
    send_file,
    session,
    url_for,
)
from werkzeug.exceptions import RequestEntityTooLarge

from . import ledger, reports, transfers
from .db import close_db, get_db, init_db
from .reconcile import (
    AnalysisLimitError,
    LedgerIntegrityError,
    analyze,
    format_intervals,
)
from .util import ConflictError, ValidationError

# Uploaded reports are capped at 4 MiB by our own parser; give the request
# body a little headroom so our message wins over Flask's generic 413.
MAX_CONTENT_LENGTH = 6 * 1024 * 1024


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise RuntimeError(f"环境变量 {name} 必须是整数，收到 {raw!r}") from exc
    if value < 0:
        raise RuntimeError(f"环境变量 {name} 不能为负数")
    return value


def create_app(config: dict | None = None) -> Flask:
    app = Flask(__name__)
    app.config.from_mapping(
        SECRET_KEY=os.environ.get("SECRET_KEY", "dev-only-change-me"),
        DATABASE_PATH=os.environ.get("DATABASE_PATH", "/data/refunds.sqlite3"),
        MAX_BATCHES_SCANNED=_env_int("MAX_BATCHES_SCANNED", 2000),
        MAX_CONTENT_LENGTH=MAX_CONTENT_LENGTH,
        CSRF_ENABLED=True,
    )
    if config:
        app.config.update(config)

    if app.config["SECRET_KEY"] == "dev-only-change-me":
        app.logger.warning(
            "SECRET_KEY 仍是开发默认值；生产环境请通过环境变量设置随机密钥。"
        )

    app.teardown_appcontext(close_db)
    with app.app_context():
        init_db()

    def csrf_token() -> str:
        token = session.get("csrf_token")
        if not token:
            token = secrets.token_urlsafe(32)
            session["csrf_token"] = token
        return token

    app.jinja_env.globals["csrf_token"] = csrf_token

    @app.before_request
    def verify_csrf():
        if not app.config["CSRF_ENABLED"]:
            return None
        if request.method not in ("POST", "PUT", "PATCH", "DELETE"):
            return None
        expected = session.get("csrf_token")
        supplied = request.form.get("csrf_token", "")
        if (
            not expected
            or not supplied
            or not hmac.compare_digest(expected, supplied)
        ):
            flash("表单已过期或来源不合法，请刷新页面后重试", "error")
            return redirect(url_for("index"))
        return None

    @app.after_request
    def security_headers(response):
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "same-origin")
        return response

    @app.errorhandler(RequestEntityTooLarge)
    def too_large(_exc):
        flash("上传文件过大（请求体上限 6 MiB）", "error")
        return redirect(url_for("audit_page"))

    def _render_index():
        conn = get_db()
        return render_template(
            "index.html",
            watermark=ledger.posted_watermark(conn),
            next_seq=ledger.next_seq(conn),
            batches=ledger.list_batches(conn, limit=30),
            active=ledger.active_batch(conn),
            runs=reports.list_runs(conn, limit=10),
        )

    def _render_transfer(run):
        conn = get_db()
        return render_template(
            "transfer.html",
            run=run,
            watermark=ledger.posted_watermark(conn),
            next_seq=ledger.next_seq(conn),
            active=ledger.active_batch(conn),
            transfers=transfers.list_runs(conn, limit=10),
        )

    @app.template_filter("intervals")
    def intervals_filter(values):
        return format_intervals([tuple(pair) for pair in values])

    @app.template_filter("cents")
    def cents_filter(value: int) -> str:
        sign = "-" if value < 0 else ""
        whole, frac = divmod(abs(int(value)), 100)
        return f"{sign}{whole:,}.{frac:02d}"

    @app.get("/healthz")
    def healthz():
        get_db().execute("SELECT 1").fetchone()
        return {"status": "ok"}

    @app.get("/")
    def index():
        return _render_index()

    # ------------------------------------------------------------------ ledger
    @app.post("/batches")
    def create_batch():
        conn = get_db()
        note = request.form.get("note", "")
        biz_date = request.form.get("biz_date", "")
        store_rows = request.form.getlist("store")
        amount_rows = request.form.getlist("amount")
        try:
            batch = ledger.create_batch(
                conn, list(zip(store_rows, amount_rows)), note, biz_date
            )
        except ValidationError as exc:
            flash(str(exc), "error")
        except ConflictError as exc:
            flash(str(exc), "error")
        except sqlite3.Error:
            app.logger.exception("create_batch failed")
            flash("数据库错误，批次未创建", "error")
        else:
            flash(f"批次 #{batch.id} 已暂存（补账中），复核后入账", "success")
        return redirect(url_for("index"))

    @app.post("/batches/<int:batch_id>/commit")
    def commit_batch(batch_id: int):
        conn = get_db()
        try:
            batch = ledger.commit_batch(conn, batch_id)
        except (ValidationError, ConflictError) as exc:
            flash(str(exc), "error")
        except sqlite3.Error:
            app.logger.exception("commit_batch failed")
            flash("数据库错误，入账未生效", "error")
        else:
            flash(f"批次 #{batch.id} 已入账为第 {batch.seq} 批", "success")
        return redirect(url_for("index"))

    @app.post("/batches/<int:batch_id>/fail")
    def fail_batch(batch_id: int):
        conn = get_db()
        try:
            batch = ledger.fail_batch(conn, batch_id, request.form.get("reason", ""))
        except (ValidationError, ConflictError) as exc:
            flash(str(exc), "error")
        except sqlite3.Error:
            app.logger.exception("fail_batch failed")
            flash("数据库错误，状态未变更", "error")
        else:
            flash(f"批次 #{batch.id} 已标记失败；批号未消耗", "success")
        return redirect(url_for("index"))

    # --------------------------------------------------------------- transfers
    @app.get("/transfers")
    def transfer_page():
        conn = get_db()
        return render_template(
            "transfer.html",
            run=None,
            watermark=ledger.posted_watermark(conn),
            next_seq=ledger.next_seq(conn),
            active=ledger.active_batch(conn),
            transfers=transfers.list_runs(conn, limit=20),
        )

    @app.post("/transfers/preview")
    def transfer_preview():
        conn = get_db()
        try:
            run = transfers.preview(
                conn,
                request.form.get("from_store", ""),
                request.form.get("to_store", ""),
                request.form.get("start_seq", ""),
                request.form.get("end_seq", ""),
            )
        except (ValidationError, ConflictError) as exc:
            flash(str(exc), "error")
            return redirect(url_for("index"))
        except sqlite3.Error:
            app.logger.exception("transfer_preview failed")
            flash("数据库错误，迁账预览未生成", "error")
            return redirect(url_for("index"))
        return redirect(url_for("transfer_detail", run_id=run.id))

    @app.get("/transfers/<int:run_id>")
    def transfer_detail(run_id: int):
        conn = get_db()
        run = transfers.get_run(conn, run_id)
        if run is None:
            flash("迁账预览不存在", "error")
            return redirect(url_for("index"))
        return _render_transfer(run)

    @app.post("/transfers/<int:run_id>/confirm")
    def transfer_confirm(run_id: int):
        conn = get_db()
        try:
            run, batch, already = transfers.confirm(conn, run_id)
        except ConflictError as exc:
            flash(str(exc), "error")
            return redirect(url_for("transfer_detail", run_id=run_id))
        except ValidationError as exc:
            flash(str(exc), "error")
            return redirect(url_for("transfer_detail", run_id=run_id))
        except sqlite3.Error:
            app.logger.exception("transfer_confirm failed")
            flash("数据库错误，迁账未生效；未占用批号", "error")
            return redirect(url_for("transfer_detail", run_id=run_id))
        if already:
            flash(
                f"该预览已于 {run.committed_at} 确认，迁账批号为第 {batch.seq} 批"
                "（本次未新建批次）",
                "success",
            )
        else:
            flash(
                f"迁账已入账为第 {batch.seq} 批："
                f"{run.from_store} 冲回 {-run.total_cents:+d} 分，"
                f"{run.to_store} 记入 {run.total_cents:+d} 分",
                "success",
            )
        return redirect(url_for("transfer_detail", run_id=run_id))

    # ------------------------------------------------------------------- audit
    @app.get("/audit")
    def audit_page():
        conn = get_db()
        return render_template(
            "audit.html",
            watermark=ledger.posted_watermark(conn),
            active=ledger.active_batch(conn),
        )

    @app.post("/audit")
    def run_audit():
        conn = get_db()
        upload = request.files.get("report")
        watermark = ledger.posted_watermark(conn)
        try:
            if upload is None or not upload.filename:
                raise ValidationError("请选择日报 CSV 文件")
            parsed = reports.parse_report_csv(upload.read())
            result = analyze(
                conn,
                parsed.pages,
                watermark,
                max_batches=app.config["MAX_BATCHES_SCANNED"],
            )
            run_id = reports.save_run(
                conn,
                watermark=watermark,
                filename=upload.filename[:200],
                parsed=parsed,
                result=result,
            )
        except ValidationError as exc:
            flash(str(exc), "error")
            return redirect(url_for("audit_page"))
        except AnalysisLimitError as exc:
            flash(str(exc), "error")
            return redirect(url_for("audit_page"))
        except LedgerIntegrityError as exc:
            app.logger.error("ledger integrity error: %s", exc)
            flash(f"账本一致性异常：{exc}", "error")
            return redirect(url_for("audit_page"))
        except ValueError as exc:  # defensive: analyze() invariants
            app.logger.warning("audit rejected: %s", exc)
            flash(f"核查输入不合法：{exc}", "error")
            return redirect(url_for("audit_page"))
        except sqlite3.Error:
            app.logger.exception("run_audit failed")
            flash("数据库错误，核查未保存", "error")
            return redirect(url_for("audit_page"))
        return redirect(url_for("audit_run", run_id=run_id))

    @app.get("/audit/<int:run_id>")
    def audit_run(run_id: int):
        conn = get_db()
        run = reports.load_run(conn, run_id)
        if run is None:
            flash("核查记录不存在", "error")
            return redirect(url_for("audit_page"))
        observations = conn.execute(
            "SELECT page_no, store_code, amount_cents FROM audit_observations "
            "WHERE run_id = ? ORDER BY page_no, store_code",
            (run_id,),
        ).fetchall()
        by_page: dict[int, list[dict]] = {}
        for row in observations:
            by_page.setdefault(int(row["page_no"]), []).append(
                {"store": row["store_code"], "amount": int(row["amount_cents"])}
            )
        return render_template(
            "audit_run.html",
            run=run,
            observations=by_page,
            current_watermark=ledger.posted_watermark(conn),
            active=ledger.active_batch(conn),
        )

    @app.get("/audit/<int:run_id>/export.json")
    def export_run(run_id: int):
        conn = get_db()
        row = conn.execute(
            "SELECT pages_json FROM audit_runs WHERE id = ?", (run_id,)
        ).fetchone()
        if row is None:
            flash("核查记录不存在", "error")
            return redirect(url_for("audit_page"))
        payload = io.BytesIO(row["pages_json"].encode("utf-8"))
        return send_file(
            payload,
            mimetype="application/json",
            as_attachment=True,
            download_name=f"audit-{run_id}.json",
        )

    return app
