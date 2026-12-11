"""Test fixtures.

Requests must run without an outer app context: Flask reuses an active app context for
requests, so `g` (and Flask-Login's cached user) would leak between requests and clients.
Tests that call core code directly use the `ctx` fixture or `with app.app_context()`.
"""

from __future__ import annotations

from itertools import count

import pyotp
import pytest

from app import create_app
from app.config import TestingConfig
from app.core.extensions import db
from app.features.account import account_core
from app.features.claude import codex_history, terminal_core

USERNAME = "owner"
PASSWORD = "correct horse battery staple"


@pytest.fixture()
def app(tmp_path, monkeypatch):
    # Lifecycle tests exercise both Flask requests and the terminal reader's database session.
    databases = count()
    monkeypatch.setattr(
        TestingConfig,
        "database_uri",
        classmethod(lambda cls: f"sqlite:///{tmp_path}/test-{next(databases)}.db"),
    )
    monkeypatch.setattr(codex_history, "home", lambda: tmp_path / "codex")
    monkeypatch.delenv("CODEX_SQLITE_HOME", raising=False)
    for name in ("CAIRN_KIMAI_URL", "CAIRN_KIMAI_TOKEN"):
        monkeypatch.setenv(name, "")  # set, so that .env cannot: tests never reach a real time tracking
    app = create_app("testing")
    app.config["CAIRN_UPLOAD_DIR"] = tmp_path / "uploads"
    app.config["CAIRN_DATA_DIR"] = tmp_path / "data"  # never the real data folder
    app.config["CAIRN_DATA_DIR"].mkdir()
    with app.app_context():
        db.create_all()
    yield app
    terminal_core.close_all(survivors=True)  # before the database goes: each reader records its session's end
    with app.app_context():
        db.session.remove()
        db.drop_all()
        db.engine.dispose()  # close pooled SQLite connections (ResourceWarning on Python 3.13+)


@pytest.fixture()
def ctx(app):
    with app.app_context():
        yield app


@pytest.fixture()
def client(app):
    return app.test_client()


@pytest.fixture()
def owner(app):
    with app.app_context():
        account_core.create_owner(USERNAME, PASSWORD)
    return USERNAME


@pytest.fixture()
def signed_in(client, owner):
    response = client.post("/login", data={"username": USERNAME, "password": PASSWORD})
    assert response.status_code == 302
    return client


def load_owner(app):
    with app.app_context():
        found = account_core.get_owner()
        db.session.expunge(found)
        return found


def enable_totp(app, client) -> str:
    """Turn on TOTP through the real routes; return the seed."""
    from app.core.security.secret_core import get_secret

    client.post("/account/security/totp/start")
    with app.app_context():
        seed = get_secret(account_core.TOTP_PENDING_NAME)
    client.post("/account/security/totp/confirm", data={"code": pyotp.TOTP(seed).now()})
    return seed
