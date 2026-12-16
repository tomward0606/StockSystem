"""Test setup for the Stock System.

Run from the repository root:
    pip install -r requirements-dev.txt
    python -m pytest tests -q

The tests use a throwaway SQLite database and a fake GitHub, so they never
touch the real database or the real parts catalogue. To run against
PostgreSQL instead, point TEST_DATABASE_URL at an empty database you can
wipe (never the live one): its tables are dropped.
"""
import base64
import csv
import io
import json as jsonlib
import os
import sys
import tempfile
import time
from datetime import datetime, timedelta

import pytest
import requests

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

_db_fd, _db_path = tempfile.mkstemp(suffix=".db")
os.close(_db_fd)
os.environ["DATABASE_URL"] = os.environ.get("TEST_DATABASE_URL") or f"sqlite:///{_db_path}"
os.environ["SECRET_KEY"] = "test-secret"
for name in ("GITHUB_TOKEN", "MAIL_PASSWORD", "STOCK_ADMIN_PASSWORD"):
    os.environ.pop(name, None)

import app as stock_app  # noqa: E402

ENGINEER = "tom.ward@servitech.co.uk"

SAMPLE_ROWS = [
    ["Product Code", "Description", "Category", "Make", "Manufacturer", "image"],
    ["01-SER-SGMC", "Glass Mixing Coils", "Phoenix", "Parts", "Cambridge Glassblowing", "01-SER-SGMC.png"],
    ["2KE/GXE/000", "Sample Chamber - (for use with WS312E)", "Sampler", "Genie", "GX Environmental", ""],
    ["2KE/GXE/000", "Sample Chamber - (for use with WS312E)", "Sampler", "Watersam", "GX Environmental", ""],
    ["2KE/HAC/012", "PTFE Hose 12 × 10ID by 1m", "Hach", "", "", "2KEHAC012.png"],
    ["2SI/AB1/160", 'Side Sample Pot Elbow Fitting 3/8" BSP x10mm Aztec 600', "Samplers", "Aztec", "Servitech", ""],
    ["ABC%41", "Code with a percent sign", "Samplers", "", "", ""],
    ["TEST PART 2", "Test, with comma", "Samplers", "", "", ""],
]


def rows_to_csv(rows):
    out = io.StringIO()
    csv.writer(out, lineterminator="\r\n").writerows(rows)
    return out.getvalue()


def csv_rows(text):
    return list(csv.reader(io.StringIO(text)))


class FakeResponse:
    def __init__(self, status_code, payload=None, body=None):
        self.status_code = status_code
        self._payload = payload
        self.content = body if body is not None else jsonlib.dumps(payload or {}).encode("utf-8")
        self.text = self.content.decode("utf-8", "replace")

    def json(self):
        if self._payload is None:
            raise ValueError("not JSON")
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(str(self.status_code))


class FakeGitHub:
    """Just enough of the GitHub contents API and raw.githubusercontent.com."""

    def __init__(self, text):
        self.content = text
        self.raw_content = text          # the public copy, which can lag behind
        self.sha = "sha-0"
        self.commits = []                # (message, content)
        self.put_statuses = []           # forced answers for the next PUTs
        self.before_next_put = None      # callback, run once before the next PUT
        self.api_gets = 0

    def external_commit(self, text, message="Someone else's change"):
        self.content = text
        self.commits.append((message, text))
        self.sha = f"sha-{len(self.commits)}"

    def get(self, url, headers=None, timeout=None, **kwargs):
        if url.startswith("https://api.github.com/"):
            assert headers["Authorization"] == "Bearer test-token"
            self.api_gets += 1
            # GitHub wraps the base64 content in lines, like encodebytes does.
            encoded = base64.encodebytes(self.content.encode("utf-8")).decode("ascii")
            return FakeResponse(200, {"content": encoded, "encoding": "base64", "sha": self.sha})
        if url.startswith("https://raw.githubusercontent.com/"):
            return FakeResponse(200, body=self.raw_content.encode("utf-8"))
        raise AssertionError(f"unexpected GET {url}")

    def put(self, url, json=None, headers=None, timeout=None, **kwargs):
        assert url.startswith("https://api.github.com/")
        if self.before_next_put:
            callback, self.before_next_put = self.before_next_put, None
            callback(self)
        if self.put_statuses:
            return FakeResponse(self.put_statuses.pop(0), {"message": "forced"})
        if json["sha"] != self.sha:
            return FakeResponse(409, {"message": "sha does not match"})
        self.content = base64.b64decode(json["content"]).decode("utf-8")
        self.commits.append((json["message"], self.content))
        self.sha = f"sha-{len(self.commits)}"
        return FakeResponse(200, {"content": {"sha": self.sha}})


@pytest.fixture
def app():
    flask_app = stock_app.app
    flask_app.config.update(TESTING=True)
    stock_app.mail.state.suppress = True
    with flask_app.app_context():
        stock_app.db.drop_all()
        stock_app.db.create_all()
    yield flask_app
    with flask_app.app_context():
        stock_app.db.session.remove()


@pytest.fixture
def client(app):
    return app.test_client()


@pytest.fixture
def github(monkeypatch):
    """A fake GitHub holding SAMPLE_ROWS, with editing switched on."""
    fake = FakeGitHub(rows_to_csv(SAMPLE_ROWS))
    monkeypatch.setattr(stock_app, "GITHUB_TOKEN", "test-token")
    monkeypatch.setattr(stock_app.requests, "get", fake.get)
    monkeypatch.setattr(stock_app.requests, "put", fake.put)
    monkeypatch.setattr(time, "sleep", lambda seconds: None)
    return fake


@pytest.fixture
def public_csv(monkeypatch):
    """No token: only the public raw file is available."""
    fake = FakeGitHub(rows_to_csv(SAMPLE_ROWS))
    monkeypatch.setattr(stock_app, "GITHUB_TOKEN", None)
    monkeypatch.setattr(stock_app.requests, "get", fake.get)
    monkeypatch.setattr(stock_app.requests, "put", fake.put)
    return fake


@pytest.fixture
def make_order(app):
    """make_order(email, [(part, description, qty, sent, back_order), ...], days_ago=1) -> [item ids]"""
    def _make(email, lines, days_ago=1):
        with app.app_context():
            order = stock_app.PartsOrder(email=email, date=datetime.utcnow() - timedelta(days=days_ago))
            for part, description, qty, sent, back_order in lines:
                order.items.append(stock_app.PartsOrderItem(
                    part_number=part, description=description, quantity=qty,
                    quantity_sent=sent, back_order=back_order))
            stock_app.db.session.add(order)
            stock_app.db.session.commit()
            return [item.id for item in order.items]
    return _make


@pytest.fixture
def make_dispatch(app):
    def _make(email, lines, picker="Dan", days_ago=1):
        with app.app_context():
            note = stock_app.DispatchNote(engineer_email=email, picker_name=picker,
                                          date=datetime.utcnow() - timedelta(days=days_ago))
            for part, description, qty in lines:
                note.items.append(stock_app.DispatchItem(part_number=part, description=description, quantity_sent=qty))
            stock_app.db.session.add(note)
            stock_app.db.session.commit()
            return note.id
    return _make
