"""Signed-in sessions listed on the server, so signing out ends them for a
copied cookie too (session_store.py)."""
import errno
import json
import os

import pytest

from core import session_store
from conftest import PASSWORD

LOGIN = {"username": "admin", "password": PASSWORD}


def signed_in(webui):
    client = webui.app.test_client()
    assert client.post("/api/login", json=LOGIN).status_code == 200
    return client


def copy_of(webui, client):
    """Another browser holding a copy of client's session cookie."""
    other = webui.app.test_client()
    other.set_cookie("session", client.get_cookie("session").value)
    return other


def test_signing_out_ends_the_session_for_a_copy_of_its_cookie(authed_client, isolated_webui):
    browser = signed_in(isolated_webui)
    thief = copy_of(isolated_webui, browser)
    assert thief.get("/api/config").status_code == 200
    assert browser.post("/api/logout", json={}).status_code == 200
    assert thief.get("/api/config").status_code == 401
    assert authed_client.get("/api/config").status_code == 200  # another browser's own session goes on


def test_a_cookie_from_before_session_ids_is_signed_out(authed_client, isolated_webui):
    old = isolated_webui.app.test_client()
    with old.session_transaction() as session:
        session["authed"] = True  # what a session held before
    response = old.get("/api/config")
    assert response.status_code == 401
    assert any(c.startswith("session=;") for c in response.headers.getlist("Set-Cookie"))  # forgotten
    # The login page shows rather than sending it round in circles.
    assert old.get("/login").status_code == 200


def test_a_password_change_ends_every_other_session(authed_client, isolated_webui):
    other = signed_in(isolated_webui)
    response = authed_client.post("/api/password", json={
        "current_password": PASSWORD, "new_password": "a-new-password", "confirm_password": "a-new-password"})
    assert response.status_code == 200
    assert other.get("/api/config").status_code == 401
    assert authed_client.get("/api/config").status_code == 200


def restart(monkeypatch):
    monkeypatch.setattr(session_store, "_sessions", None)  # the list comes back from the file


def test_sessions_last_across_a_restart(authed_client, isolated_webui, monkeypatch):
    restart(monkeypatch)
    assert authed_client.get("/api/config").status_code == 200


def test_the_file_holds_hashes_never_the_ids(authed_client):
    with authed_client.session_transaction() as session:
        sid = session["sid"]
    stored = open(session_store.SESSIONS_PATH).read()
    assert sid not in stored and len(json.loads(stored)["sessions"]) == 1
    assert oct(os.stat(session_store.SESSIONS_PATH).st_mode & 0o777) == "0o600"


def test_a_session_is_noted_used_at_most_once_a_day(monkeypatch):
    now = [1_000_000.0]
    monkeypatch.setattr(session_store.time, "time", lambda: now[0])
    writes = []
    real_save = session_store._save
    monkeypatch.setattr(session_store, "_save", lambda: writes.append(1) or real_save())
    sid = session_store.start()
    for _ in range(50):
        now[0] += 60
        assert session_store.valid(sid)
    assert len(writes) == 1  # just the start
    now[0] += session_store.TOUCH_EVERY
    assert session_store.valid(sid) and len(writes) == 2


def test_an_unused_session_expires_and_is_dropped(monkeypatch):
    now = [1_000_000.0]
    monkeypatch.setattr(session_store.time, "time", lambda: now[0])
    stale = session_store.start()
    now[0] += session_store.LIFETIME + session_store.TOUCH_EVERY + 1
    assert not session_store.valid(stale)
    fresh = session_store.start()  # starting one sweeps the expired
    assert session_store.valid(fresh) and len(session_store._load()) == 1


def test_reset_removes_the_list(authed_client, isolated_webui):
    assert os.path.exists(session_store.SESSIONS_PATH)
    authed_client.post("/api/reset", json={"confirm": isolated_webui.auth.RESET_CONFIRM_PHRASE})
    assert not os.path.exists(session_store.SESSIONS_PATH)


def test_a_reset_signs_everyone_out_though_the_list_cant_be_deleted(authed_client, isolated_webui, monkeypatch):
    other, remove = signed_in(isolated_webui), os.remove

    def busy(path, *args, **kwargs):
        if path == session_store.SESSIONS_PATH:
            raise OSError(errno.EBUSY, "Device or resource busy", path)
        return remove(path, *args, **kwargs)
    monkeypatch.setattr(os, "remove", busy)
    assert authed_client.post("/api/reset", json={"confirm": isolated_webui.auth.RESET_CONFIRM_PHRASE}).status_code == 200
    assert isolated_webui.app.test_client().post("/api/setup", json=LOGIN).status_code == 200
    assert other.get("/api/config").status_code == 401


def test_an_unreadable_list_signs_everyone_out(authed_client, monkeypatch):
    with open(session_store.SESSIONS_PATH, "w") as f:
        f.write("{not json")
    restart(monkeypatch)
    assert authed_client.get("/api/config").status_code == 401


# --- a disk that can't be written ------------------------------------------

@pytest.fixture
def full_disk(monkeypatch):
    def full(path, data):
        raise OSError(errno.ENOSPC, "No space left on device")

    return lambda: monkeypatch.setattr(session_store.atomic_file, "write_private", full)


def test_signing_in_works_on_a_full_disk(authed_client, isolated_webui, full_disk, caplog):
    # Old backups are deleted from History, so it's how space is freed.
    assert authed_client.get("/api/config").status_code == 200  # config.json is there already
    full_disk()
    client = isolated_webui.app.test_client()
    assert client.post("/api/login", json={"username": "admin", "password": PASSWORD}).status_code == 200
    assert client.get("/api/config").status_code == 200
    assert "couldn't save who is signed in (No space left on device)" in caplog.text


def test_a_session_open_for_days_keeps_working_on_a_full_disk(monkeypatch, full_disk):
    now = [1_000_000.0]
    monkeypatch.setattr(session_store.time, "time", lambda: now[0])
    sid = session_store.start()
    full_disk()
    now[0] += 2 * session_store.TOUCH_EVERY
    assert session_store.valid(sid)


@pytest.mark.parametrize("end", [lambda sid: session_store.end(sid), lambda sid: session_store.end_all()])
def test_a_session_ended_on_a_full_disk_is_still_ended_after_a_restart(full_disk, end, monkeypatch):
    sid = session_store.start()
    full_disk()
    end(sid)
    restart(monkeypatch)
    assert not session_store.valid(sid)


def test_ending_a_session_fails_when_the_list_can_neither_be_written_nor_removed(full_disk, monkeypatch):
    sid = session_store.start()
    full_disk()
    monkeypatch.setattr(session_store.os, "remove", lambda path: (_ for _ in ()).throw(PermissionError(errno.EROFS, "Read-only file system")))
    with pytest.raises(OSError):
        session_store.end(sid)
