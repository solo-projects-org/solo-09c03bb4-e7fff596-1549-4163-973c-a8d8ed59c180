import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from refund_audit import create_app  # noqa: E402
from refund_audit.db import get_db  # noqa: E402


@pytest.fixture()
def app(tmp_path):
    application = create_app(
        {
            "TESTING": True,
            "SECRET_KEY": "test",
            "DATABASE_PATH": str(tmp_path / "test.sqlite3"),
            "MAX_BATCHES_SCANNED": 2000,
            "CSRF_ENABLED": False,
        }
    )
    yield application


@pytest.fixture()
def conn(app):
    with app.app_context():
        yield get_db()


@pytest.fixture()
def client(app):
    return app.test_client()
