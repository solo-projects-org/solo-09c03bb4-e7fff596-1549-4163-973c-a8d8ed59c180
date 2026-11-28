"""WSGI entry point used by Gunicorn and the development server."""

from refund_audit import create_app

app = create_app()

if __name__ == "__main__":  # pragma: no cover
    import os

    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8000")), debug=False)
