"""apps/navidrome.py (#290): a Navidrome data folder laid out as v0.66.0
writes it, and its web UI's page as 0.44.0 and 0.66.0 answer it."""
import contextlib
import io
import json
import os
import re
import sqlite3
import stat
import subprocess
import sys
import zipfile

import pytest
import requests
from navidrome_backup import db_bytes, make_backup, make_db, make_kv, open_db, rows

from apps import mounted, navidrome, sqlite_snapshot
from apps.navidrome import MANIFEST, NavidromeApp, NavidromeError
from backups import archive_check, backup, manifest_backfill, restore_actions, restore_version
from core.config_store import always_encrypted, app_meta, restore_supported

URL = "http://navidrome:4533"


def page(version, **config):
    """The web UI's page: the settings are a JSON text in a JavaScript string."""
    settings = json.dumps({"baseURL": "", **({} if version is None else {"version": version}), **config})
    return (200, f"<!doctype html><html><head><script>\n      window.__APP_CONFIG__ = {json.dumps(settings)}\n"
                 f"    </script></head></html>")


@pytest.fixture
def server(monkeypatch):
    """Answers each path from `routes` (status, text), or raises one that's
    an exception; records the requests."""
    state = type("Server", (), {})()
    state.sent = []
    state.routes = {"/app/": page("0.66.0 (759695ae)"), "/ping": (200, ".")}

    def send(_adapter, request, **kwargs):
        state.sent.append(request.copy())
        answer = state.routes.get(request.path_url.split("?")[0], (404, "404 page not found"))
        if isinstance(answer, Exception):
            raise answer
        res = requests.Response()
        res.request, res.url, res.status_code = request, request.url, answer[0]
        res._content = answer[1].encode()
        res.headers["Content-Type"] = "text/html; charset=utf-8"
        res.raw = io.BytesIO(res._content)
        return res

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    return state


def stop(server):
    """A proxy in front of a stopped Navidrome."""
    server.routes = {"/app/": (502, "Bad Gateway"), "/ping": (502, "Bad Gateway")}


@pytest.fixture
def data(tmp_path):
    """A stopped Navidrome's data folder."""
    root = tmp_path / "navidrome"
    for sub in ("artwork/artist", "artwork/playlist", "artwork/hashed/ab", "cache/images", "resources/i18n",
                "plugins/lyrics/storage/sub"):
        (root / sub).mkdir(parents=True)
    (root / "plugins").chmod(0o700)
    make_db(root / "navidrome.db")
    (root / "navidrome.toml").write_text('PasswordEncryptionKey = "mine"\n')
    (root / "navidrome.toml").chmod(0o600)
    (root / "artwork/artist/a1_cover.png").write_bytes(b"\x89PNG artist")
    (root / "artwork/playlist/p1.jpg").write_bytes(b"\xff\xd8\xff playlist")
    (root / "artwork/hashed/ab/abcdef").write_bytes(b"its own store")
    (root / "cache/images/x").write_bytes(b"cache")
    (root / "resources/i18n/en.json").write_text("{}")
    (root / "plugins/lyrics.ndp").write_bytes(b"PK plugin")
    (root / "plugins/README.md").write_text("not a plugin")
    make_kv(root / "plugins/lyrics/kvstore.db").close()
    make_kv(root / "plugins/lyrics/sqlite.db", "own database").close()
    make_kv(root / "plugins/lyrics/taskqueue.db", "send a message").close()
    (root / "plugins/lyrics/storage/note.txt").write_text("a note")
    (root / "plugins/lyrics/storage/sub/taskqueue.db").write_text("the plugin's own file")
    (root / "navidrome.log").write_text("log")
    return root


@pytest.fixture
def running(data, server, monkeypatch):
    """The folder while Navidrome runs: a connection holds navidrome.db open
    in another process, so it has its -wal and its lock. On a local disk (a
    bind-mounted folder is; where the tests run, /tmp can be an overlay)."""
    monkeypatch.setattr(sqlite_snapshot, "filesystem_type", lambda path: "ext4")
    monkeypatch.setattr(sqlite_snapshot, "HELD_WAIT_S", 0)
    holder = subprocess.Popen([sys.executable, "-c", (
        "import sqlite3, sys; db = sqlite3.connect(sys.argv[1]); db.execute(\"INSERT INTO user VALUES ('in the wal')\"); "
        "db.commit(); print('open', flush=True); sys.stdin.read()"), str(data / "navidrome.db")],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    assert holder.stdout.readline().strip() == "open"
    yield data
    holder.stdin.close()
    holder.wait(timeout=30)


@pytest.fixture
def app(data):
    return NavidromeApp(f"{URL}/", data_dir=str(data))


def contents(path):
    with zipfile.ZipFile(path) as archive:
        return {name: archive.read(name) for name in archive.namelist()}


# --- Navidrome's version ----------------------------------------------------

def test_it_has_no_key_and_is_always_encrypted(data):
    app = backup.build_app("navidrome", {"url": URL, "api_key": "", "data_dir": str(data)})
    assert isinstance(app, NavidromeApp) and app.data_dir == str(data)
    assert always_encrypted("navidrome") and restore_supported("navidrome")
    assert app_meta("navidrome")["category"] == "media-servers"


@pytest.mark.parametrize("shown, version", [
    ("0.66.0 (759695ae)", "0.66.0"), ("0.44.0 (b16d473d)", "0.44.0"), ("v0.66.0 (759695ae)", "0.66.0"),
    ("0.65.0 (b2debbb31c4c75cfede0c9f757c1abd03de476d4)", "0.65.0"), ("0.65.0 (0.65.0-r1)", "0.65.0"), ("1.2.3", "1.2.3")])
def test_only_the_release_number_is_kept(app, server, shown, version):
    server.routes["/app/"] = page(shown)
    assert app.app_version() == version
    assert [r.url for r in server.sent] == [f"{URL}/app/"]


@pytest.mark.parametrize("shown", ["0.66.0-SNAPSHOT (759695ae)", "dev", "master (9ed35cb)", "0.66 (x)", "0.66.0\nx"])
def test_a_build_that_isnt_a_release_is_refused(app, server, shown):
    server.routes["/app/"] = page(shown)
    with pytest.raises(NavidromeError, match=f"^navidrome: Navidrome {re.escape(' '.join(shown.split()))} isn't a release") as exc:
        app.app_version()
    assert exc.value.refusal is True


@pytest.mark.parametrize("answer, says", [
    (page("0.43.0 (abc)"), "Navidrome 0.43.0 is too old - update it to 0.44.0 or newer"),
    (page(None), "doesn't give its version - update it to 0.44.0 or newer")])
def test_a_version_before_the_minimum_is_told_to_update(app, server, answer, says):
    server.routes["/app/"] = answer
    with pytest.raises(NavidromeError, match=says) as exc:
        app.app_version()
    assert exc.value.refusal is True


@pytest.mark.parametrize("answer", [(404, "not found"), (200, "<html>Jellyfin</html>"),
                                    (200, 'window.__APP_CONFIG__ = "not json"'), (200, 'window.__APP_CONFIG__ = "[]"')])
def test_something_else_at_the_url_is_reported(app, server, answer):
    server.routes["/app/"] = answer
    with pytest.raises(NavidromeError, match="^navidrome: the URL doesn't look like Navidrome's - check it$"):
        app.app_version()


def test_no_error_shows_a_login_in_the_url(server, data, tmp_path):
    """#290's second review: an error reaches the log and notifications."""
    app = NavidromeApp("http://someone:S3cret@navidrome:4533", data_dir=str(data))
    with pytest.raises(NavidromeError, match="still answering") as running:
        app.restore_from_file(make_backup(tmp_path / "b.zip"))
    server.routes["/app/"] = (200, "<html>a proxy's page</html>")
    with pytest.raises(NavidromeError, match="doesn't look like") as wrong:
        app.test_connection()
    for error in (running, wrong):
        assert "S3cret" not in str(error.value) and "http" not in str(error.value)


# --- Test connection --------------------------------------------------------

def test_connection_checks_the_version_and_the_folder(app, running, server):
    assert app.test_connection() == "navidrome 0.66.0 reachable, data folder OK"
    app.check_restore_target()


def test_the_folder_must_be_set_and_hold_navidromes_database(server, data):
    with pytest.raises(NavidromeError, match="set the data folder - Navidrome's /data folder"):
        NavidromeApp(URL).test_connection()
    with pytest.raises(NavidromeError, match="doesn't exist in this container"):
        NavidromeApp(URL, data_dir=str(data / "missing")).test_connection()
    with pytest.raises(NavidromeError, match=r"has no navidrome.db - mount the folder Navidrome has at /data \(DbPath "
                                             "in its settings can move"):
        NavidromeApp(URL, data_dir=str(data / "cache")).test_connection()


def test_a_linked_database_is_refused(app, server, data):
    os.rename(data / "navidrome.db", data / "real.db")
    (data / "navidrome.db").symlink_to(data / "real.db")
    with pytest.raises(NavidromeError, match="navidrome.db in .* is a link"):
        app.test_connection()


@pytest.mark.parametrize("make, says", [
    (lambda path: make_db(path, wal=False), "isn't in WAL mode, which Backuparr needs to copy it safely - turn it back "
                                            r"on \(DbPath in Navidrome's settings can turn it off\)"),
    (lambda path: path.write_bytes(b"not a database" * 100), "isn't a SQLite database"),
    # Stopped, or another Navidrome's: nothing has it open, so it has no -wal.
    (make_db, "Navidrome is running but isn't using navidrome.db in .* - mount the folder Navidrome has at /data")])
def test_a_database_that_cant_be_copied_while_its_used_is_refused(app, server, data, tmp_path, make, says):
    os.remove(data / "navidrome.db")
    make(data / "navidrome.db")
    for act in (app.test_connection, app.check_restore_target, lambda: app.backup(str(tmp_path / "work"))):
        with pytest.raises(NavidromeError, match=says):
            act()


def test_a_copy_of_a_running_navidromes_folder_warns_and_refuses_a_restore(app, running, server, tmp_path, caplog):
    """A copy made while Navidrome ran has a -wal too (v0.66.0), but nothing
    has it open. So does a folder reached by another path on Unraid, which
    backs up fine: only the Restore tab refuses (Tim, #290)."""
    copy = tmp_path / "old-copy"
    subprocess.run(["cp", "-a", str(running), str(copy)], check=True)
    assert (copy / "navidrome.db-wal").exists()
    old = NavidromeApp(URL, data_dir=str(copy))
    says = f"Navidrome may not be using navidrome.db in {copy} - mount the folder Navidrome has at /data, by the same path"
    assert old.test_connection() == f"navidrome 0.66.0 reachable, data folder OK; {says}"
    with pytest.raises(NavidromeError) as exc:
        old.check_restore_target()
    assert str(exc.value) == f"navidrome: restore refused: {says}"
    navidrome.check_backup(old.backup(str(tmp_path / "work")))
    assert f"{says} - backing it up anyway" in caplog.text


def test_files_backuparr_cant_write_pass_with_a_note(app, running, monkeypatch):
    real = os.access
    monkeypatch.setattr(mounted.os, "access", lambda path, mode: mode != os.W_OK and real(path, mode))
    assert app.test_connection() == (
        "navidrome 0.66.0 reachable; Backuparr can't write its files, so backups work but restores won't (mount the "
        "folder read-write, with Navidrome run as Backuparr's user, to restore here)")


# --- plugins/ that can't be read --------------------------------------------

@pytest.fixture
def closed(running):
    """plugins/ as Backuparr finds it when Navidrome runs as another user."""
    if os.geteuid() == 0:
        pytest.skip("root reads every folder")
    (running / "plugins").chmod(0)
    yield running
    (running / "plugins").chmod(0o700)


def test_unreadable_plugins_stop_it_when_any_are_installed(app, closed, tmp_path):
    for act in (app.test_connection, lambda: app.backup(str(tmp_path / "work"))):
        with pytest.raises(NavidromeError, match="^navidrome: Backuparr can't read plugins in .* - run Navidrome and "
                                                 "Backuparr as the same user$"):
            act()


def _set_plugins(folder, sql):
    db = sqlite3.connect(folder / "navidrome.db")
    db.execute(sql)
    db.commit()
    db.close()


def test_unreadable_plugins_dont_matter_with_none_installed(app, closed, tmp_path):
    """The official image's default: Navidrome runs as root and makes plugins/ private."""
    _set_plugins(closed, "DELETE FROM plugin")
    assert "reachable" in app.test_connection()
    path = app.backup(str(tmp_path / "work"))
    names = contents(path)
    assert "navidrome.db" in names and not any(name.startswith("plugins/") for name in names)
    assert json.loads(names[MANIFEST])["plugins"] == []


def test_a_database_that_cant_say_which_plugins_there_are_counts_as_some(app, closed):
    """0.58 and 0.59 had plugins, off by default, and no table of them."""
    _set_plugins(closed, "DROP TABLE plugin")
    with pytest.raises(NavidromeError, match="can't read plugins in"):
        app.test_connection()


def test_one_unreadable_plugin_file_is_named(app, running):
    if os.geteuid() == 0:
        pytest.skip("root reads every file")
    (running / "plugins/lyrics/taskqueue.db").chmod(0)  # never backed up
    assert app.test_connection().endswith("data folder OK")
    (running / "plugins/lyrics/storage/note.txt").chmod(0)
    with pytest.raises(NavidromeError, match="can't read plugins/lyrics/storage/note.txt in"):
        app.test_connection()


@pytest.mark.parametrize("name", ["navidrome.toml", "artwork/artist", "resources/i18n/en.json"])
def test_an_unreadable_file_or_folder_shows_in_test_connection(app, running, name, tmp_path):
    if os.geteuid() == 0:
        pytest.skip("root reads every file")
    (running / "artwork/hashed").chmod(0)  # never backed up
    assert app.test_connection().endswith("data folder OK")
    (running / name).chmod(0)
    try:
        for act in (app.test_connection, lambda: app.backup(str(tmp_path / "work"))):
            with pytest.raises(NavidromeError, match=f"^navidrome: Backuparr can't read {name} in .* - run Navidrome and "
                                                     "Backuparr as the same user$"):
                act()
    finally:
        (running / name).chmod(0o755)
        (running / "artwork/hashed").chmod(0o755)


def test_a_folder_that_can_be_listed_but_not_entered_shows_in_test_connection(app, running):
    """#290's second review: its files looked deleted, so only backups failed."""
    if os.geteuid() == 0:
        pytest.skip("root enters every folder")
    (running / "artwork/artist").chmod(0o644)
    try:
        with pytest.raises(NavidromeError, match="can't read artwork/artist/a1_cover.png in"):
            app.test_connection()
    finally:
        (running / "artwork/artist").chmod(0o755)


def test_a_linked_plugins_folder_is_refused_with_plugins_installed(app, running, tmp_path):
    os.rename(running / "plugins", tmp_path / "elsewhere")
    (running / "plugins").symlink_to(tmp_path / "elsewhere")
    with pytest.raises(NavidromeError, match="plugins in .* is a link, which Backuparr doesn't follow"):
        app.test_connection()
    _set_plugins(running, "DELETE FROM plugin")
    assert "reachable" in app.test_connection()


# --- backup -----------------------------------------------------------------

@pytest.mark.archive_check
def test_a_backup_holds_what_navidrome_needs_and_nothing_else(app, running, tmp_path, caplog):
    path = app.backup(str(tmp_path / "work"))
    found = contents(path)
    assert sorted(found) == [
        "artwork/artist/a1_cover.png", "artwork/playlist/p1.jpg", MANIFEST, "navidrome.db", "navidrome.toml",
        "plugins/lyrics.ndp", "plugins/lyrics/kvstore.db", "plugins/lyrics/sqlite.db",
        "plugins/lyrics/storage/note.txt", "plugins/lyrics/storage/sub/taskqueue.db", "resources/i18n/en.json"]
    assert json.loads(found[MANIFEST]) == {"navidrome_version": "0.66.0", "plugins": ["lyrics"],
                                           "plugin_files_elsewhere": []}
    (tmp_path / "copy.db").write_bytes(found["navidrome.db"])
    assert rows(tmp_path / "copy.db") == ["alice", "in the wal"]
    with zipfile.ZipFile(path) as archive:
        assert stat.S_IMODE(archive.getinfo("navidrome.toml").external_attr >> 16) == 0o600
    assert os.listdir(tmp_path / "work") == ["navidrome.zip"]
    assert "isn't in" not in caplog.text and "left out" not in caplog.text
    archive_check.check("navidrome", path)
    assert manifest_backfill.read_version("navidrome", path) == "0.66.0"


@pytest.mark.parametrize("later", [page("0.67.0 (abcdef)"), (502, "Bad Gateway"), page("0.67.0-SNAPSHOT (x)")])
def test_the_record_gets_the_version_the_backup_was_made_from(app, running, server, tmp_path, later):
    """#290's review: a run asks for the version again once the backup is
    checked, and an update meanwhile would record the wrong one, or none."""
    app.backup(str(tmp_path / "work"))
    server.routes["/app/"] = later
    assert backup._app_version(app, "navidrome", URL) == "0.66.0"
    with pytest.raises((NavidromeError, requests.HTTPError)) if later[0] == 502 or "SNAPSHOT" in later[1] \
            else contextlib.nullcontext():
        app.backup(str(tmp_path / "again"))
        assert app.app_version() == "0.67.0"


def test_a_file_deleted_while_the_folder_is_checked_isnt_called_unreadable(app, running, monkeypatch):
    """#290's review: a plugin's own temporary file, gone since it was listed."""
    passing = running / "plugins/lyrics/storage/passing.tmp"
    passing.write_text("x")
    real = os.access

    def access(path, mode):
        if str(path) == str(passing):
            passing.unlink(missing_ok=True)
        return real(path, mode)
    monkeypatch.setattr(navidrome.os, "access", access)
    assert app.test_connection().endswith("data folder OK") and not passing.exists()


def test_a_plugin_databases_newest_rows_are_in_its_copy(app, running, tmp_path):
    live = sqlite3.connect(running / "plugins/lyrics/sqlite.db")
    live.execute("PRAGMA wal_autocheckpoint=0")
    live.execute("INSERT INTO kvstore VALUES ('still in the wal')")
    live.commit()
    try:
        found = contents(app.backup(str(tmp_path / "work")))
    finally:
        live.close()
    (tmp_path / "copy.db").write_bytes(found["plugins/lyrics/sqlite.db"])
    assert rows(tmp_path / "copy.db", "kvstore") == ["own database", "still in the wal"]
    assert not any(name.endswith(("-wal", "-shm")) for name in found)


@pytest.mark.archive_check
def test_a_damaged_database_in_a_plugins_storage_is_copied_as_it_is(app, running, tmp_path):
    """One copied mid-write mustn't stop the whole backup, nor its check (#290)."""
    damaged = sqlite_snapshot.HEADER + b"\xff" * 5000
    (running / "plugins/lyrics/storage/own.db").write_bytes(damaged)
    (running / "plugins/lyrics/storage/own.db-wal").write_bytes(b"its log")
    path = app.backup(str(tmp_path / "work"))
    found = contents(path)
    assert found["plugins/lyrics/storage/own.db"] == damaged
    assert found["plugins/lyrics/storage/own.db-wal"] == b"its log"
    archive_check.check("navidrome", path)


def test_a_damaged_plugin_database_outside_storage_stops_the_backup(app, running, tmp_path):
    (running / "plugins/lyrics/kvstore.db").write_bytes(sqlite_snapshot.HEADER + b"\xff" * 5000)
    with pytest.raises(NavidromeError, match="plugins/lyrics/kvstore.db"):
        app.backup(str(tmp_path / "work"))


def test_a_plugin_file_kept_elsewhere_is_named(app, running, tmp_path, caplog):
    """ND_PLUGINS_FOLDER moves the plugin files, not the plugins' data."""
    os.remove(running / "plugins/lyrics.ndp")
    found = contents(app.backup(str(tmp_path / "work")))
    assert json.loads(found[MANIFEST])["plugin_files_elsewhere"] == ["lyrics"]
    assert "plugins/lyrics/kvstore.db" in found
    assert "the plugin file of lyrics isn't in" in caplog.text
    assert navidrome._no_file(["a", "b"]) == "the plugin files of a, b aren't"


@pytest.mark.archive_check
def test_a_small_old_navidrome_is_backed_up(app, running, server, tmp_path):
    """0.44.0 has no plugin table, plugins/, artwork/ or resources/."""
    server.routes["/app/"] = page("0.44.0 (b16d473d)")
    _set_plugins(running, "DROP TABLE plugin")
    for folder in ("plugins", "artwork", "resources"):
        subprocess.run(["rm", "-r", str(running / folder)], check=True)
    os.remove(running / "navidrome.toml")
    path = app.backup(str(tmp_path / "work"))
    assert sorted(contents(path)) == [MANIFEST, "navidrome.db"]
    archive_check.check("navidrome", path)


def test_links_and_names_a_backup_cant_keep_are_left_out_and_named(app, running, tmp_path, caplog):
    secret = tmp_path / "secret"
    secret.mkdir()
    (secret / "key").write_text("Backuparr's own")
    os.remove(running / "navidrome.toml")
    (running / "navidrome.toml").symlink_to(secret / "key")
    (running / "artwork/artist/linked.png").symlink_to(secret / "key")
    (running / "artwork/artist/a\\b.png").write_bytes(b"png")
    subprocess.run(["rm", "-r", str(running / "resources")], check=True)
    (running / "resources").symlink_to(secret)
    found = contents(app.backup(str(tmp_path / "work")))
    assert not any(b"Backuparr's own" in data for data in found.values())
    for name in ("navidrome.toml", "artwork/artist/linked.png", "resources", "artwork/artist/a\\b.png"):
        assert f"navidrome: left out {name} - " in caplog.text


# --- the archive check ------------------------------------------------------

@pytest.mark.archive_check
def test_a_sound_backup_passes(tmp_path):
    archive_check.check("navidrome", make_backup(tmp_path / "b.zip"))


@pytest.mark.archive_check
@pytest.mark.parametrize("members, says", [
    ({"navidrome.db": None}, "navidrome.db is missing from it"),
    ({MANIFEST: None}, "backuparr-navidrome.json is missing from it"),
    ({MANIFEST: b"{"}, "isn't valid JSON"),
    ({MANIFEST: b"{}"}, "doesn't say Navidrome's version"),
    ({"navidrome.db": b"not a database"}, "navidrome.db in it can't be read"),
    ({"plugins/lyrics/sqlite.db": sqlite_snapshot.HEADER + b"\xff" * 5000}, "plugins/lyrics/sqlite.db in it"),
    ({"plugins/lyrics/taskqueue.db": b"x"}, "plugins/lyrics/taskqueue.db in it isn't a file Backuparr backs up"),
    ({"artwork/hashed/ab/x": b"x"}, "isn't a file Backuparr backs up"),
    ({"plugins/evil.sh": b"x"}, "isn't a file Backuparr backs up"),
    ({"plugins/../../x.ndp": b"x"}, "isn't a file Backuparr backs up"),
    ({"/etc/passwd": b"x"}, "isn't a file Backuparr backs up"),
    ({"cache/x": b"x"}, "isn't a file Backuparr backs up")])
def test_the_archive_check_says_whats_wrong(tmp_path, members, says):
    with pytest.raises(archive_check.ArchiveCheckError, match=re.escape(says)):
        archive_check.check("navidrome", make_backup(tmp_path / "b.zip", members))


@pytest.mark.archive_check
def test_a_file_twice_or_a_damaged_zip_fails_the_check(tmp_path):
    twice = make_backup(tmp_path / "twice.zip")
    with pytest.warns(UserWarning, match="Duplicate name"), zipfile.ZipFile(twice, "a") as archive:
        archive.writestr("navidrome.toml", "other")
    with pytest.raises(archive_check.ArchiveCheckError, match="navidrome.toml in it isn't a file"):
        archive_check.check("navidrome", twice)
    (tmp_path / "cut.zip").write_bytes(open(make_backup(tmp_path / "whole.zip"), "rb").read()[:-200])
    with pytest.raises(archive_check.ArchiveCheckError, match="it can't be opened"):
        archive_check.check("navidrome", str(tmp_path / "cut.zip"))


# --- restore ----------------------------------------------------------------

def restore(data, path, tmp_path):
    result = restore_actions.restore_app("navidrome", {"url": URL, "data_dir": str(data)}, str(tmp_path), path)
    return result, restore_actions.restore_message("navidrome", result)


def test_a_restore_writes_everything_back(server, data, tmp_path, caplog):
    stop(server)
    caplog.set_level("INFO")
    for name in ("navidrome.db", "plugins/lyrics/kvstore.db"):
        (data / f"{name}-wal").write_bytes(b"")
        (data / f"{name}-shm").write_bytes(b"\0" * 32768)
    result, message = restore(data, make_backup(tmp_path / "b.zip"), tmp_path)
    assert result == {"kind": "navidrome", "files_elsewhere": [], "attention": False}
    assert message == "navidrome restore complete, check its music is there, then start Navidrome again to load it"
    assert rows(data / "navidrome.db") == ["restored"]
    assert rows(data / "plugins/lyrics/kvstore.db", "kvstore") == ["restored"]
    assert (data / "plugins/lyrics/storage/note.txt").read_text() == "restored note"
    assert not list(data.rglob("*-wal")) and not list(data.rglob("*-shm"))
    # What the backup doesn't have stays: tasks still waiting, a plugin added since, Navidrome's own store.
    assert rows(data / "plugins/lyrics/taskqueue.db", "kvstore") == ["send a message"]
    assert (data / "plugins/lyrics/sqlite.db").exists() and (data / "artwork/hashed/ab/abcdef").exists()
    assert "make sure its music is there before starting Navidrome" in caplog.text


def test_new_files_get_the_backups_mode_and_existing_ones_keep_theirs(server, tmp_path):
    """navidrome.toml can hold PasswordEncryptionKey and other services' keys (Tim, #290)."""
    stop(server)
    new = tmp_path / "new"
    new.mkdir()
    make_db(new / "navidrome.db")
    (new / "navidrome.db").chmod(0o640)
    path = make_backup(tmp_path / "b.zip", modes={"navidrome.toml": 0o600, "plugins/lyrics.ndp": 0o666,
                                                  "navidrome.db": 0o644})
    old_umask = os.umask(0o077)
    try:
        restore(new, path, tmp_path)
    finally:
        os.umask(old_umask)

    def mode(name):
        return stat.S_IMODE((new / name).stat().st_mode)
    assert [mode(n) for n in ("navidrome.toml", "plugins/lyrics.ndp", "navidrome.db")] == [0o600, 0o644, 0o640]
    assert [mode(n) for n in ("plugins", "plugins/lyrics", "artwork", "artwork/artist")] == [0o700, 0o700, 0o755, 0o755]


def test_plugin_files_the_backup_lacks_are_named_until_theyre_there(server, data, tmp_path, caplog):
    stop(server)
    os.remove(data / "plugins/lyrics.ndp")
    path = make_backup(tmp_path / "b.zip", {"plugins/lyrics.ndp": None}, elsewhere=["lyrics"])
    result, message = restore(data, path, tmp_path)
    assert result["attention"] and "the plugin files of lyrics, which aren't in the backup" in message
    assert "put back the plugin files of lyrics before starting Navidrome" in caplog.text
    (data / "plugins/lyrics.ndp").write_bytes(b"put back")
    assert restore(data, path, tmp_path)[0]["attention"] is False


@pytest.mark.parametrize("routes, says", [
    ({"/ping": (200, "."), "/app/": (502, "")}, "stop Navidrome before restoring - it's still answering"),
    # A proxy that only passes some paths on.
    ({"/ping": (404, ""), "/app/": page("0.66.0 (759695ae)")}, "stop Navidrome before restoring - it's still answering"),
    ({"/ping": requests.ReadTimeout("slow"), "/app/": (502, "")}, "gave no clear answer in 3 tries")])
def test_a_navidrome_that_may_run_refuses_a_restore_before_anything_is_written(server, data, tmp_path, routes, says):
    server.routes = routes
    with pytest.raises(NavidromeError, match=says):
        restore(data, make_backup(tmp_path / "b.zip"), tmp_path)
    assert rows(data / "navidrome.db") == ["alice"]
    assert (data / "navidrome.toml").read_text() == 'PasswordEncryptionKey = "mine"\n'


@pytest.mark.parametrize("name", ["navidrome.db", "plugins/lyrics/kvstore.db"])
def test_a_database_in_use_refuses_a_restore_before_anything_is_written(server, data, tmp_path, name):
    """Navidrome doesn't answer at the URL, but still has a database open."""
    stop(server)
    live = sqlite3.connect(data / name)
    live.execute("SELECT * FROM sqlite_master").fetchall()
    try:
        with pytest.raises(NavidromeError, match="stop Navidrome before restoring - its database is in use"):
            restore(data, make_backup(tmp_path / "b.zip"), tmp_path)
    finally:
        live.close()
    assert rows(data / "navidrome.db") == ["alice"]
    assert rows(data / "plugins/lyrics/kvstore.db", "kvstore") == ["marker"]
    assert (data / "navidrome.toml").read_text() == 'PasswordEncryptionKey = "mine"\n'


def test_a_damaged_database_is_replaced(server, data, tmp_path, caplog):
    """What a restore is for: it can't be claimed, and nothing has it open."""
    stop(server)
    whole = (data / "navidrome.db").read_bytes()
    (data / "navidrome.db").write_bytes(whole[:100] + b"\xff" * (len(whole) - 100))
    restore(data, make_backup(tmp_path / "b.zip"), tmp_path)
    assert rows(data / "navidrome.db") == ["restored"]
    assert "navidrome.db is damaged" in caplog.text


def test_a_damaged_database_thats_still_open_refuses_a_restore(server, data, tmp_path, monkeypatch):
    stop(server)
    whole = (data / "navidrome.db").read_bytes()
    damaged = whole[:100] + b"\xff" * (len(whole) - 100)
    (data / "navidrome.db").write_bytes(damaged)
    monkeypatch.setattr(sqlite_snapshot, "held_open", lambda path: True)
    with pytest.raises(NavidromeError, match="stop Navidrome before restoring - navidrome.db is in use"):
        restore(data, make_backup(tmp_path / "b.zip"), tmp_path)
    assert (data / "navidrome.db").read_bytes() == damaged


@pytest.mark.parametrize("linked", ["navidrome.toml", "artwork", "plugins/lyrics", "navidrome.db-wal"])
def test_a_restore_never_writes_through_a_link(server, data, tmp_path, linked):
    stop(server)
    target = tmp_path / "outside"
    target.mkdir()
    subprocess.run(["rm", "-rf", str(data / linked)], check=True)
    (data / linked).symlink_to(target)
    with pytest.raises(NavidromeError, match="is a link - Backuparr won't write through it"):
        restore(data, make_backup(tmp_path / "b.zip"), tmp_path)
    (data / linked).unlink()
    assert os.listdir(target) == [] and rows(data / "navidrome.db") == ["alice"]


def test_a_read_only_folder_refuses_a_restore_before_anything_is_written(server, data, tmp_path, monkeypatch):
    if os.geteuid() == 0:
        pytest.skip("root writes every file")
    stop(server)
    (data / "plugins/lyrics").chmod(0o500)
    try:
        with pytest.raises(NavidromeError, match="plugins/lyrics is read-only - make it writable, then restore again"):
            restore(data, make_backup(tmp_path / "b.zip"), tmp_path)
    finally:
        (data / "plugins/lyrics").chmod(0o755)
    monkeypatch.setattr(mounted.os, "access", lambda path, mode: not mode & os.W_OK)  # a read-only mount
    with pytest.raises(NavidromeError, match="can't write .*navidrome.* - mount the data folder read-write"):
        restore(data, make_backup(tmp_path / "b.zip"), tmp_path)
    assert rows(data / "navidrome.db") == ["alice"]


def test_a_read_only_file_in_a_backup_doesnt_block_the_next_restore(server, tmp_path):
    """#290's second review: a new file is always writable by its owner."""
    stop(server)
    new = tmp_path / "new"
    new.mkdir()
    make_db(new / "navidrome.db")
    path = make_backup(tmp_path / "b.zip", modes={"resources/i18n/en.json": 0o444})
    for _again in range(2):
        restore(new, path, tmp_path)
    assert stat.S_IMODE((new / "resources/i18n/en.json").stat().st_mode) == 0o644


def _restore_as(us, owner, tmp_path, monkeypatch):
    """A restore onto a new install whose navidrome.db is owner's, with
    Backuparr as us. Returns ({name: mode}, [(name, uid, gid) given away])."""
    new = tmp_path / "new"
    new.mkdir()
    make_db(new / "navidrome.db")
    given, real = [], os.stat
    monkeypatch.setattr(navidrome.os, "geteuid", lambda: us)
    monkeypatch.setattr(mounted.os, "fchown", lambda fd, uid, gid: given.append(
        (os.path.relpath(os.readlink(f"/proc/self/fd/{fd}"), new), uid, gid)))

    def owned(path, *args, **kwargs):
        info = real(path, *args, **kwargs)
        if str(path) != str(new / "navidrome.db"):
            return info
        return os.stat_result([*info[:4], owner, 100, *info[6:10]])
    monkeypatch.setattr(navidrome.os, "stat", owned)
    restore(new, make_backup(tmp_path / "b.zip", modes={"navidrome.toml": 0o600}), tmp_path)
    monkeypatch.undo()
    return {n: stat.S_IMODE((new / n).stat().st_mode) for n in ("plugins", "plugins/lyrics", "navidrome.toml")}, given


def test_as_root_new_files_are_navidromes(server, tmp_path, monkeypatch):
    """#290's second review: made by root, its private folders would be closed to it."""
    stop(server)
    modes, given = _restore_as(0, 1000, tmp_path, monkeypatch)
    assert modes == {"plugins": 0o700, "plugins/lyrics": 0o700, "navidrome.toml": 0o600}
    assert {name for name, _uid, _gid in given} == {
        "navidrome.toml", "artwork", "artwork/artist", "artwork/artist/a1_cover.png", "resources", "resources/i18n",
        "resources/i18n/en.json", "plugins", "plugins/lyrics.ndp", "plugins/lyrics", "plugins/lyrics/kvstore.db",
        "plugins/lyrics/storage", "plugins/lyrics/storage/note.txt"}
    assert {(uid, gid) for _name, uid, gid in given} == {(1000, 100)}


@pytest.mark.parametrize("owner, folders, warned", [(1000, 0o700, False), (2000, 0o755, True), (0, 0o700, False)])
def test_as_another_user_new_folders_stay_open_to_navidrome(server, tmp_path, monkeypatch, caplog, owner, folders, warned):
    """It can't give files away: a private one is named. As root, Navidrome reads them all."""
    stop(server)
    modes, given = _restore_as(1000, owner, tmp_path, monkeypatch)
    assert modes == {"plugins": folders, "plugins/lyrics": folders, "navidrome.toml": 0o600} and not given
    assert ("navidrome.toml is private, and Backuparr's user made it" in caplog.text) is warned


@pytest.mark.parametrize("name", ["plugins/lyrics/storage/note.txt", "navidrome.toml", "plugins/lyrics/kvstore.db-wal"])
def test_a_folder_where_the_backup_has_a_file_refuses_before_anything_is_written(server, data, tmp_path, name):
    stop(server)
    (data / name).unlink(missing_ok=True)
    (data / name).mkdir()
    with pytest.raises(NavidromeError, match=f"^navidrome: {name} in .* isn't a file - Backuparr won't write over it$"):
        restore(data, make_backup(tmp_path / "b.zip"), tmp_path)
    assert rows(data / "navidrome.db") == ["alice"]


def test_a_plugins_folder_of_another_user_refuses_a_restore_in_plain_words(server, data, tmp_path, monkeypatch):
    if os.geteuid() == 0:
        pytest.skip("root reads every folder")
    stop(server)
    monkeypatch.setattr(navidrome.os, "geteuid", lambda: 12345)  # the folder is then someone else's
    (data / "plugins").chmod(0)
    try:
        with pytest.raises(NavidromeError, match="can't write .*/plugins - mount the data folder read-write to restore, "
                                                 "and run Navidrome as Backuparr's user"):
            restore(data, make_backup(tmp_path / "b.zip"), tmp_path)
    finally:
        (data / "plugins").chmod(0o700)
    assert rows(data / "navidrome.db") == ["alice"]


def test_a_storage_database_loses_a_stale_log_but_keeps_the_backups(server, data, tmp_path):
    """Copied as it is, its own log comes with it; one left here would be replayed over it."""
    stop(server)
    for suffix in ("", "-wal", "-journal"):
        (data / f"plugins/lyrics/storage/own.db{suffix}").write_bytes(b"old")
    own = db_bytes(kv="own")
    restore(data, make_backup(tmp_path / "b.zip", {"plugins/lyrics/storage/own.db": own,
                                                   "plugins/lyrics/storage/own.db-wal": b"the backup's"}), tmp_path)
    assert (data / "plugins/lyrics/storage/own.db").read_bytes() == own
    assert (data / "plugins/lyrics/storage/own.db-wal").read_bytes() == b"the backup's"
    assert not (data / "plugins/lyrics/storage/own.db-journal").exists()


def test_a_restore_that_stopped_partway_can_be_done_again(server, data, tmp_path, restored_again):
    stop(server)
    backup = make_backup(tmp_path / "b.zip")
    assert "navidrome.db" in restored_again(lambda: restore(data, backup, tmp_path), data)


@pytest.mark.parametrize("error, reason", [
    (OSError(28, "No space left on device"), "No space left on device"),
    (NavidromeError("navidrome: plugins/lyrics.ndp in /x is a link"), "plugins/lyrics.ndp in /x is a link")])
def test_a_restore_that_stops_partway_says_to_restore_again(server, data, tmp_path, monkeypatch, error, reason):
    stop(server)
    real = mounted.write_in_place

    def full(src, root, name, *args, **kwargs):
        if name == "plugins/lyrics.ndp":
            raise error
        return real(src, root, name, *args, **kwargs)
    monkeypatch.setattr(navidrome.mounted, "write_in_place", full)
    with pytest.raises(NavidromeError, match=rf"^navidrome: the restore stopped partway \({re.escape(reason)}\) - restore "
                                             "again before starting Navidrome$"):
        restore(data, make_backup(tmp_path / "b.zip"), tmp_path)


def test_a_file_that_isnt_its_backup_is_refused(server, data, tmp_path):
    stop(server)
    (tmp_path / "x.zip").write_bytes(b"not a zip")
    with pytest.raises(NavidromeError, match="this backup can't be restored: it can't be opened"):
        restore(data, str(tmp_path / "x.zip"), tmp_path)


def test_a_backup_goes_back_where_it_came_from(app, running, server, tmp_path):
    """The whole way round, onto a new install that was started once."""
    path = app.backup(str(tmp_path / "work"))
    new = tmp_path / "new"
    (new / "plugins").mkdir(parents=True, mode=0o700)
    make_db(new / "navidrome.db", users=("new",), plugins=())
    stop(server)
    restore(new, path, tmp_path)
    assert rows(new / "navidrome.db") == ["alice", "in the wal"]
    assert rows(new / "plugins/lyrics/sqlite.db", "kvstore") == ["own database"]
    assert sorted(contents(path)) == sorted([MANIFEST, *(str(p.relative_to(new)) for p in new.rglob("*") if p.is_file())])


# --- the version check ------------------------------------------------------

@pytest.mark.version_check
def test_its_checked_while_it_runs_and_only_recorded_backups_go_back(running, server, monkeypatch):
    file = "navidrome_20261222_030000.zip"
    assert restore_version.stopped_for_restore("navidrome", file) and restore_version.recorded_only("navidrome")
    cfg = {"url": URL, "data_dir": str(running)}
    entry = {"app_version": "0.66.0", "backuparr_version": "3.5.0"}
    monkeypatch.setattr(restore_version.manifest, "get", lambda app, name: entry)
    assert restore_version.check("navidrome", file, cfg)["status"] == "match"
    entry["app_version"] = "0.65.0"
    with pytest.raises(restore_version.RestoreVersionError, match="is from Navidrome 0.65.0 and Navidrome 0.66.0 is "
                                                                  "installed. Install Navidrome 0.65.0, then restore."):
        restore_version.check("navidrome", file, cfg)
    entry = None
    with pytest.raises(restore_version.BackupRefused, match="wasn't recorded when Backuparr made it"):
        restore_version.check("navidrome", file, cfg)


def test_the_open_database_helper_is_what_a_running_navidrome_does(tmp_path):
    db = open_db(tmp_path / "navidrome.db")
    assert (tmp_path / "navidrome.db-wal").exists()
    db.close()
    assert not (tmp_path / "navidrome.db-wal").exists()


def test_a_restore_without_room_changes_nothing(server, data, tmp_path, no_room):
    stop(server)
    before = rows(data / "navidrome.db")
    backup = make_backup(tmp_path / "b.zip", {"artwork/radio/new.jpg": b"x" * 10_000})
    no_room()
    with pytest.raises(NavidromeError, match="so nothing was restored - free some space first"):
        restore(data, backup, tmp_path)
    assert rows(data / "navidrome.db") == before and not (data / "artwork/radio/new.jpg").exists()
