import io
import json
import logging
import os
import sqlite3
import tarfile
from urllib.parse import parse_qs, urlsplit

import pytest
import requests
from urllib3.exceptions import MaxRetryError, NewConnectionError

from backups import backup, restore_actions
from apps import sqlite_snapshot
from apps.lazylibrarian import LazyLibrarianApp, LazyLibrarianError
from core.config_store import app_meta, restore_supported

KEY = "0123456789abcdef0123456789abcdef"
ARCHIVE = "api_Tue_Nov__3_08_28_49_2026.tgz"
HELP_FULL = "<html><table><tr><td>getVersion</td></tr><tr><td>backup</td><td>Backup database and config files</td></tr></table>"
HELP_READ_ONLY = "<html><table><tr><td>getVersion</td></tr></table>"


def make_db(path, rows=("book",), wal=False):
    db = sqlite3.connect(path)
    if wal:
        db.execute("PRAGMA journal_mode=WAL")
    db.execute("CREATE TABLE IF NOT EXISTS books (name TEXT)")
    db.execute("DELETE FROM books")
    db.executemany("INSERT INTO books VALUES (?)", [(r,) for r in rows])
    db.commit()
    return db


def rows(path):
    db = sqlite3.connect(path)
    try:
        return [r[0] for r in db.execute("SELECT name FROM books ORDER BY name")]
    finally:
        db.close()


def config_ini(key=KEY, port=5299):
    return f"[General]\nebook_dir = /books\n\n[API]\napi_enabled = True\napi_key = {key}\n\n[WebServer]\nhttp_port = {port}\n"


def make_tgz(path, members):
    with tarfile.open(path, "w:gz") as tar:
        for name, data in members.items():
            if isinstance(data, tarfile.TarInfo):
                tar.addfile(data)
                continue
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return str(path)


@pytest.fixture
def folder(tmp_path):
    """A stopped LazyLibrarian's /config folder."""
    root = tmp_path / "lazylibrarian"
    (root / "cache").mkdir(parents=True)
    (root / "config.ini").write_text(config_ini())
    (root / "dicts.json").write_text('{"&": "and"}')
    (root / "scheduled_Mon_Nov__2_03_00_00_2026.tgz").write_bytes(b"its own scheduled backup")
    make_db(root / "lazylibrarian.db").close()
    return root


@pytest.fixture
def server(monkeypatch, folder):
    """Answers /api by cmd; `backup` writes an archive into the folder like
    LazyLibrarian's dbbackup and answers with its path in LazyLibrarian's container."""
    state = type("Server", (), {})()
    state.sent = []
    state.down = None  # what every request raises instead

    def write_backup():
        snapshot = folder / "snapshot.db"
        source = sqlite3.connect(folder / "lazylibrarian.db")
        target = sqlite3.connect(snapshot)
        source.backup(target)
        source.close()
        target.close()
        make_tgz(folder / ARCHIVE, {"lazylibrarian.db": snapshot.read_bytes(),
                                    "config.ini": (folder / "config.ini").read_bytes(),
                                    "dicts.json": (folder / "dicts.json").read_bytes()})
        snapshot.unlink()
        return {"Success": True, "Data": f"/config/{ARCHIVE}", "Error": {"Code": 200, "Message": ""}}

    state.routes = {
        "getVersion": lambda: {"Success": True, "current_version": "fc698c6c", "install_type": "source DOCKER"},
        "help": lambda: HELP_FULL,
        "backup": write_backup,
    }

    def send(_adapter, request, **kwargs):
        state.sent.append(request.copy())
        if state.down is not None:
            raise state.down
        parts = urlsplit(request.url)
        query = parse_qs(parts.query)
        res = requests.Response()
        res.request, res.url = request, request.url
        handler = state.routes.get(query.get("cmd", [""])[0]) if parts.path == "/api" else None
        if isinstance(handler, Exception):
            raise handler
        if parts.path == "/api" and not query:
            res.status_code, body = 200, {"Success": False, "Data": "", "Error": {"Code": 460, "Message": "Missing parameter: apikey"}}
        elif handler is None:
            res.status_code, body = 404, "not found"
        elif query.get("apikey", [""])[0] != KEY:
            res.status_code, body = 200, {"Success": False, "Data": "", "Error": {"Code": 401, "Message": "Incorrect API key"}}
        else:
            res.status_code, body = 200, handler()
        res._content = (body if isinstance(body, str) else json.dumps(body)).encode()
        res.raw = io.BytesIO(res._content)
        return res

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    return state


@pytest.fixture
def app(folder):
    return LazyLibrarianApp("http://lazylibrarian:5299/", KEY, data_dir=str(folder))


def make_backup(app, tmp_path):
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    return app.backup(str(work))


def stop(server):
    server.down = requests.ConnectionError(MaxRetryError(None, "/", reason=NewConnectionError(None, "refused")))


# --- connection --------------------------------------------------------------

def test_the_key_goes_in_the_query_string_like_lazylibrarians_api_expects(app, server):
    assert app.test_connection() == "lazylibrarian fc698c6c reachable, data folder OK"
    assert [parse_qs(urlsplit(r.url).query) for r in server.sent] == [
        {"apikey": [KEY], "cmd": ["getVersion"]}, {"apikey": [KEY], "cmd": ["help"]}]
    assert server.sent[0].url.startswith("http://lazylibrarian:5299/api?")


def test_a_wrong_key_is_reported_though_lazylibrarian_answers_200(folder, server):
    with pytest.raises(LazyLibrarianError, match="unauthorized - check the API key"):
        LazyLibrarianApp("http://lazylibrarian:5299", "f" * 32, data_dir=str(folder)).test_connection()


def test_the_read_only_key_is_refused_since_it_cant_run_a_backup(app, server):
    server.routes["help"] = lambda: HELP_READ_ONLY
    with pytest.raises(LazyLibrarianError, match="read-only API key - use the full-access API key"):
        app.test_connection()


def test_something_else_at_the_url_is_reported(app, server):
    server.routes["getVersion"] = lambda: "<html>a login page</html>"
    with pytest.raises(LazyLibrarianError, match="didn't return LazyLibrarian's API answer"):
        app.test_connection()


def test_connection_errors_never_carry_the_key(app, server):
    server.routes["getVersion"] = requests.ConnectionError(f"http://lazylibrarian:5299/api?apikey={KEY}&cmd=getVersion")
    with pytest.raises(requests.ConnectionError) as caught:
        app.test_connection()
    assert KEY not in str(caught.value) and caught.value.__cause__ is None and caught.value.__suppress_context__


def test_the_data_folder_must_be_set_exist_and_be_lazylibrarians(server, tmp_path, folder):
    for data_dir, message in ((None, "set the data folder"), (str(tmp_path / "nope"), "doesn't exist in this container"),
                              (str(tmp_path), "doesn't look like LazyLibrarian's data folder")):
        with pytest.raises(LazyLibrarianError, match=message):
            LazyLibrarianApp("http://lazylibrarian:5299", KEY, data_dir=data_dir).test_connection()


def test_another_lazylibrarians_folder_is_the_wrong_mount(app, server, folder):
    (folder / "config.ini").write_text(config_ini(key="9" * 32))
    with pytest.raises(LazyLibrarianError, match="holds another LazyLibrarian's data"):
        app.test_connection()


def test_a_read_only_folder_passes_with_a_note(app, server, monkeypatch):
    monkeypatch.setattr(os, "access", lambda path, mode: mode != os.W_OK)
    assert app.test_connection() == ("lazylibrarian fc698c6c reachable; data folder is read-only, so each "
                                     "backup's file stays in it and restores won't work")


def test_it_is_a_restorable_app_with_a_data_folder():
    meta = app_meta("lazylibrarian")
    assert restore_supported("lazylibrarian")
    assert [f["name"] for f in meta["extra_fields"]] == ["data_dir"]


# --- backup ------------------------------------------------------------------

def test_backup_collects_lazylibrarians_own_archive_and_tidies_it_away(app, server, folder, tmp_path):
    path = make_backup(app, tmp_path)
    assert os.path.basename(path) == ARCHIVE and backup.archive_suffix(path) == ".tgz"
    with tarfile.open(path) as tar:
        assert sorted(tar.getnames()) == ["config.ini", "dicts.json", "lazylibrarian.db"]
    # The archive stays until the backup run deletes it (#304).
    copy = app.made_copy
    info = (folder / ARCHIVE).stat()
    assert copy == {"name": ARCHIVE, "size": info.st_size, "time": int(info.st_mtime)}
    assert app.copy_present(copy) and not app.copy_present({**copy, "time": copy["time"] + 1})
    app.delete_copy(copy)
    assert not (folder / ARCHIVE).exists(), "the API's archive must not pile up in LazyLibrarian's folder"
    assert (folder / "scheduled_Mon_Nov__2_03_00_00_2026.tgz").exists(), "LazyLibrarian's own backups are left alone"
    with pytest.raises(LazyLibrarianError, match="unexpected backup file name"):
        app.delete_copy({"name": "scheduled_Mon_Nov__2_03_00_00_2026.tgz"})


def test_a_read_only_folder_keeps_the_archive_and_says_so(app, server, folder, tmp_path, monkeypatch, caplog):
    real_access = os.access
    monkeypatch.setattr(os, "access", lambda path, mode: mode != os.W_OK and real_access(path, mode))
    with caplog.at_level(logging.WARNING):
        path = make_backup(app, tmp_path)
    assert os.path.exists(path) and (folder / ARCHIVE).exists()
    assert getattr(app, "made_copy", None) is None  # nothing for the backup run to delete
    assert "mount it read-write so backups don't pile up there" in caplog.text


def test_an_archive_lazylibrarian_wrote_elsewhere_means_the_wrong_mount(app, server, folder, tmp_path):
    server.routes["backup"] = lambda: {"Success": True, "Data": f"/config/{ARCHIVE}"}
    with pytest.raises(LazyLibrarianError, match="isn't in .* mount the folder LazyLibrarian has at /config"):
        make_backup(app, tmp_path)


@pytest.mark.parametrize("data", ["/config/../../etc/passwd", "/config/notes.txt", "", None])
def test_only_an_api_archive_name_is_ever_read_or_removed(app, server, folder, tmp_path, data):
    server.routes["backup"] = lambda: {"Success": True, "Data": data}
    with pytest.raises(LazyLibrarianError, match="unexpected backup file name"):
        make_backup(app, tmp_path)


def test_a_failed_backup_reports_lazylibrarians_message(app, server, tmp_path):
    server.routes["backup"] = lambda: {"Success": False, "Data": "", "Error": {"Code": 200, "Message": "disk full"}}
    with pytest.raises(LazyLibrarianError, match="lazylibrarian: disk full"):
        make_backup(app, tmp_path)


def test_backup_refuses_another_lazylibrarians_folder(app, server, folder, tmp_path):
    (folder / "config.ini").write_text(config_ini(key="9" * 32))
    with pytest.raises(LazyLibrarianError, match="holds another LazyLibrarian's data"):
        make_backup(app, tmp_path)
    assert not (folder / ARCHIVE).exists()


def test_backup_is_built_through_the_app_registry(folder):
    app = backup.build_app("lazylibrarian", {"url": "http://lazylibrarian:5299", "api_key": KEY, "data_dir": str(folder)})
    assert isinstance(app, LazyLibrarianApp) and app.data_dir == str(folder)


# --- restore -----------------------------------------------------------------

def test_restore_brings_back_the_database_and_settings(app, server, folder, tmp_path):
    archive = make_backup(app, tmp_path)
    make_db(folder / "lazylibrarian.db", rows=("added later",)).close()
    (folder / "config.ini").write_text(config_ini(port=9999))
    (folder / "dicts.json").write_text("{}")
    stop(server)
    app.restore_from_file(archive)
    assert rows(folder / "lazylibrarian.db") == ["book"]
    assert "http_port = 5299" in (folder / "config.ini").read_text()
    assert (folder / "dicts.json").read_text() == '{"&": "and"}'


def test_a_stopped_lazylibrarians_leftover_wal_is_never_replayed_over_the_restore(app, server, folder, tmp_path):
    archive = make_backup(app, tmp_path)
    # A change only in the -wal, as a killed LazyLibrarian leaves it.
    db = make_db(folder / "lazylibrarian.db", wal=True)
    db.execute("PRAGMA wal_autocheckpoint=0")
    db.execute("INSERT INTO books VALUES ('only in the wal')")
    db.commit()
    os.link(folder / "lazylibrarian.db-wal", tmp_path / "kept-wal")
    db.close()
    os.link(tmp_path / "kept-wal", folder / "lazylibrarian.db-wal")
    stop(server)
    app.restore_from_file(archive)
    assert rows(folder / "lazylibrarian.db") == ["book"]
    assert not (folder / "lazylibrarian.db-wal").exists() and not (folder / "lazylibrarian.db-shm").exists()


def test_restore_keeps_each_files_mode(app, server, folder, tmp_path):
    archive = make_backup(app, tmp_path)
    os.chmod(folder / "config.ini", 0o600)
    stop(server)
    app.restore_from_file(archive)
    assert os.stat(folder / "config.ini").st_mode & 0o777 == 0o600


def test_restore_is_refused_while_lazylibrarian_answers(app, server, folder, tmp_path):
    archive = make_backup(app, tmp_path)
    make_db(folder / "lazylibrarian.db", rows=("current",)).close()
    with pytest.raises(LazyLibrarianError, match="it's still answering at lazylibrarian:5299"):
        app.restore_from_file(archive)
    assert rows(folder / "lazylibrarian.db") == ["current"]


def test_restore_is_refused_while_something_has_the_database_open(app, server, folder, tmp_path):
    archive = make_backup(app, tmp_path)
    running = make_db(folder / "lazylibrarian.db", rows=("current",), wal=True)
    stop(server)
    try:
        with pytest.raises(LazyLibrarianError, match="its database is in use"):
            app.restore_from_file(archive)
    finally:
        running.close()
    assert rows(folder / "lazylibrarian.db") == ["current"]


def test_restore_needs_writable_files(app, server, folder, tmp_path, monkeypatch):
    archive = make_backup(app, tmp_path)
    stop(server)
    monkeypatch.setattr(os, "access", lambda path, mode: not str(path).endswith("config.ini"))
    with pytest.raises(LazyLibrarianError, match="aren't writable - mount the data folder read-write"):
        app.restore_from_file(archive)


def test_restore_refuses_a_file_that_isnt_a_lazylibrarian_backup(app, server, tmp_path):
    (tmp_path / "x.tgz").write_bytes(b"PK\x03\x04 not a tarball")
    with pytest.raises(LazyLibrarianError, match="isn't a LazyLibrarian backup"):
        app.restore_from_file(str(tmp_path / "x.tgz"))
    no_db = make_tgz(tmp_path / "y.tgz", {"config.ini": b"[API]\n"})
    with pytest.raises(LazyLibrarianError, match="no database"):
        app.restore_from_file(no_db)


def _link(name, target):
    info = tarfile.TarInfo(name)
    info.type, info.linkname = tarfile.SYMTYPE, target
    return info


@pytest.mark.parametrize("member", [("../escape.txt", b"x"), ("cache/x.jpg", b"x"), ("notes.txt", b"x"),
                                    ("dicts.json", _link("dicts.json", "/etc/passwd"))])
def test_restore_refuses_anything_but_what_a_backup_holds(app, server, folder, tmp_path, member):
    name, data = member
    archive = make_tgz(tmp_path / "bad.tgz", {"lazylibrarian.db": (folder / "lazylibrarian.db").read_bytes(), name: data})
    stop(server)
    with pytest.raises(LazyLibrarianError, match="unexpected contents in the backup"):
        app.restore_from_file(archive)
    assert not (tmp_path / "escape.txt").exists()


def test_a_backup_with_a_broken_database_is_refused_before_any_write(app, server, folder, tmp_path):
    archive = make_tgz(tmp_path / "broken.tgz", {"lazylibrarian.db": b"SQLite format 3\x00" + b"\x00" * 200,
                                                 "config.ini": b"[API]\napi_key = other\n"})
    before = (folder / "config.ini").read_text()
    stop(server)
    with pytest.raises(LazyLibrarianError, match="the backup's database"):
        app.restore_from_file(archive)
    assert (folder / "config.ini").read_text() == before and rows(folder / "lazylibrarian.db") == ["book"]


def test_the_restore_action_uses_the_data_folder(app, server, folder, tmp_path):
    archive = make_backup(app, tmp_path)
    make_db(folder / "lazylibrarian.db", rows=("current",)).close()
    stop(server)
    cfg = {"url": "http://lazylibrarian:5299", "api_key": KEY, "data_dir": str(folder)}
    assert restore_actions.restore_app("lazylibrarian", cfg, str(tmp_path), archive) == {"kind": "lazylibrarian"}
    assert rows(folder / "lazylibrarian.db") == ["book"]


def test_restore_never_writes_through_a_link_in_lazylibrarians_folder(app, server, folder, tmp_path):
    """GHSA-r2gf-f7v8-j7g2."""
    archive = make_backup(app, tmp_path)
    outside = tmp_path / "auth.json"
    outside.write_text("Backuparr's login")
    (folder / "config.ini").unlink()
    (folder / "config.ini").symlink_to(outside)
    stop(server)
    with pytest.raises(LazyLibrarianError, match="^lazylibrarian: config.ini in .* is a link - Backuparr won't write through it$"):
        app.restore_from_file(archive)
    assert outside.read_text() == "Backuparr's login" and rows(folder / "lazylibrarian.db") == ["book"]


def test_a_backup_still_running_when_the_call_times_out_is_noted_as_late(app, server, folder, tmp_path, monkeypatch):
    real = app._json

    def timed_out(cmd, timeout=None):
        if cmd == "backup":
            raise requests.ReadTimeout("lazylibrarian: ReadTimeout calling backup")
        return real(cmd, timeout)

    monkeypatch.setattr(app, "_json", timed_out)
    with pytest.raises(requests.ReadTimeout):
        make_backup(app, tmp_path)
    assert app.late_copy == {"before": []}  # LazyLibrarian's own scheduled_*.tgz isn't one Backuparr makes
    assert app.copies_now() == []


def test_a_call_that_never_reached_lazylibrarian_isnt_late(app, server, folder, tmp_path, monkeypatch):
    real = app._json

    def unreachable(cmd, timeout=None):
        if cmd == "backup":
            raise requests.ConnectTimeout("lazylibrarian: ConnectTimeout calling backup")
        return real(cmd, timeout)

    monkeypatch.setattr(app, "_json", unreachable)
    with pytest.raises(requests.ConnectTimeout):
        make_backup(app, tmp_path)
    assert getattr(app, "late_copy", None) is None


@pytest.mark.parametrize("status", [504, 524])
def test_a_proxy_that_stops_waiting_leaves_a_late_backup(app, server, folder, tmp_path, monkeypatch, status):
    real = app._json

    def gateway(cmd, timeout=None):
        if cmd == "backup":
            error = LazyLibrarianError(f"lazylibrarian: HTTP {status} calling backup")
            error.status = status
            raise error
        return real(cmd, timeout)

    monkeypatch.setattr(app, "_json", gateway)
    with pytest.raises(LazyLibrarianError, match=f"HTTP {status}"):
        make_backup(app, tmp_path)
    assert app.late_copy == {"before": []}


@pytest.mark.parametrize("dropped, late", [(True, True), (False, False)])
def test_a_dropped_call_is_late_but_a_refused_one_isnt(app, server, folder, tmp_path, monkeypatch, dropped, late):
    from urllib3.exceptions import MaxRetryError, NewConnectionError, ProtocolError
    cause = ProtocolError("Connection aborted.", ConnectionResetError()) if dropped else \
        MaxRetryError(None, "/", reason=NewConnectionError(None, "refused"))
    real_get = app.session.get

    def get(url, params=None, **kwargs):
        if params and params.get("cmd") == "backup":
            raise requests.ConnectionError(cause)
        return real_get(url, params=params, **kwargs)

    monkeypatch.setattr(app.session, "get", get)
    with pytest.raises(requests.ConnectionError) as raised:
        make_backup(app, tmp_path)
    assert "apikey" not in str(raised.value)  # _call's message still leaves the key out
    assert (getattr(app, "late_copy", None) is not None) == late


@pytest.mark.parametrize("database", [None, b"damaged"])
def test_a_lazylibrarian_that_may_still_run_is_never_written_over(app, server, folder, tmp_path, monkeypatch, database):
    """A busy one that times out still runs, and whether a damaged database
    is open can't be told on every folder, such as an Unraid share."""
    archive = make_backup(app, tmp_path)
    if database:
        (folder / "lazylibrarian.db").write_bytes(database)
    before = (folder / "lazylibrarian.db").read_bytes()
    monkeypatch.setattr(sqlite_snapshot, "held_open", lambda path: None)
    server.down = requests.ReadTimeout("read timed out")
    with pytest.raises(LazyLibrarianError, match="^lazylibrarian: LazyLibrarian gave no clear answer in 3 tries, so Backuparr can't "
                                                 "tell it's stopped: stop it, then restore again$"):
        app.restore_from_file(archive)
    assert (folder / "lazylibrarian.db").read_bytes() == before


def test_asking_whether_its_stopped_never_sends_the_key(app, server, folder, tmp_path):
    archive = make_backup(app, tmp_path)
    server.sent.clear()
    with pytest.raises(LazyLibrarianError, match="stop LazyLibrarian before restoring"):
        app.restore_from_file(archive)
    assert [r.url for r in server.sent] == ["http://lazylibrarian:5299/api"]


def test_a_restore_that_stopped_partway_can_be_done_again(app, server, folder, tmp_path, restored_again):
    archive = make_backup(app, tmp_path)
    stop(server)
    assert {"lazylibrarian.db", "config.ini"} <= set(restored_again(lambda: app.restore_from_file(archive), folder))


def test_a_restore_the_disk_fills_up_under_says_to_restore_again(app, server, folder, tmp_path, disk_fills_up):
    archive = make_backup(app, tmp_path)
    stop(server)
    disk_fills_up()
    with pytest.raises(LazyLibrarianError) as caught:
        app.restore_from_file(archive)
    assert str(caught.value) == ("lazylibrarian: the restore stopped partway (No space left on device) - restore again before "
                                 "starting LazyLibrarian")


def test_a_restore_without_room_changes_nothing(app, server, folder, tmp_path, no_room):
    archive = make_backup(app, tmp_path)
    make_db(folder / "lazylibrarian.db", rows=("added later",)).close()
    (folder / "dicts.json").write_text("{}")
    stop(server)
    no_room()
    with pytest.raises(LazyLibrarianError, match="so nothing was restored - free some space first"):
        app.restore_from_file(archive)
    assert rows(folder / "lazylibrarian.db") == ["added later"]
