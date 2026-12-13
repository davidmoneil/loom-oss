"""PATCH /api/config/server must not accept unsafe log settings (CWE-73/22)."""

import pytest
from fastapi.testclient import TestClient

from loom.logging_setup import validate_log_settings


@pytest.fixture()
def client(tmp_path, monkeypatch):
    from loom.gateway.app import app

    monkeypatch.chdir(tmp_path)
    srv = app.state.gateway.config.server
    prev = (srv.log_level, srv.log_format, srv.log_destination, srv.log_file)
    yield TestClient(app), srv, tmp_path
    srv.log_level, srv.log_format, srv.log_destination, srv.log_file = prev


@pytest.mark.parametrize(
    "path",
    ["/tmp/evil/loom.log", "../escape.log", "logs/../../escape.log", "other/loom.log", "logs", ""],
)
def test_rejects_unsafe_log_file(path):
    assert validate_log_settings("info", "plain", "file", path) is not None


def test_accepts_default_and_nested_log_file():
    assert validate_log_settings("info", "plain", "file", "logs/loom.log") is None
    assert validate_log_settings("DEBUG", "json", "stderr", "logs/sub/a.log") is None


def test_rejects_symlink_escape(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (tmp_path / "logs").mkdir()
    (tmp_path / "logs" / "link").symlink_to(outside)
    assert validate_log_settings("info", "plain", "file", "logs/link/x.log") is not None


def test_patch_rejects_absolute_path_without_side_effects(client):
    c, srv, tmp = client
    before = srv.log_file
    r = c.patch(
        "/api/config/server",
        json={"log_destination": "file", "log_file": str(tmp / "evil" / "x.log")},
    )
    assert r.status_code == 400
    assert srv.log_file == before
    assert not (tmp / "evil").exists()


def test_patch_rejects_bad_level_and_traversal(client):
    c, srv, _ = client
    assert c.patch("/api/config/server", json={"log_level": "bogus"}).status_code == 400
    assert c.patch("/api/config/server", json={"log_file": "../x.log"}).status_code == 400
    assert srv.log_level != "bogus"


def test_patch_accepts_valid_level(client):
    c, srv, _ = client
    r = c.patch("/api/config/server", json={"log_level": "warning"})
    assert r.status_code == 200
    assert srv.log_level == "warning"
