import io
import json
import os
import shutil
import sqlite3
import zipfile

import pytest
import requests

from backups import backup, restore_actions
from apps import seerr
from apps.seerr import MANIFEST, SeerrApp, SeerrError
from core.config_store import always_encrypted, restore_supported

KEY = "seerr-secret-key"
CLIENT_ID = "d6d9ae99-b67f-4729-b41d-cfa5b287eaaf"
MIGRATION = 1789257612345
# Seerr's owner account (user 1), as its SQLite database keeps it: the
# creation time in UTC, to the second.
OWNER = ("admin@lab.local", "2026-12-06 18:19:38")


def make_db(path, rows=("request",), migration=MIGRATION, wal=False, media=2, owner=OWNER, users=1, issues=(1,),
            statuses=None):
    """Seerr's database, with what the right-database check reads: the
    owner (user 1) and more users, media, requests (status 1, pending,
    unless statuses gives each one's) and issues (their statuses)."""
    db = sqlite3.connect(path)
    if wal:
        db.execute("PRAGMA journal_mode=WAL")
    db.execute("CREATE TABLE IF NOT EXISTS migrations (id INTEGER PRIMARY KEY, timestamp BIGINT, name TEXT)")
    db.execute('CREATE TABLE IF NOT EXISTS media_request (name TEXT, status INTEGER, "mediaId" INTEGER)')
    db.execute('CREATE TABLE IF NOT EXISTS "user" (id INTEGER PRIMARY KEY, email TEXT, "createdAt" DATETIME)')
    db.execute("CREATE TABLE IF NOT EXISTS media (id INTEGER PRIMARY KEY)")
    db.execute("CREATE TABLE IF NOT EXISTS issue (id INTEGER PRIMARY KEY, status INTEGER)")
    for table in ("migrations", "media_request", '"user"', "media", "issue"):
        db.execute(f"DELETE FROM {table}")
    db.execute("INSERT INTO migrations (timestamp, name) VALUES (?, 'Latest')", (migration,))
    statuses = statuses or [1] * len(rows)
    db.executemany('INSERT INTO media_request (name, status, "mediaId") VALUES (?, ?, 1)', zip(rows, statuses))
    db.execute('INSERT INTO "user" (id, email, "createdAt") VALUES (1, ?, ?)', owner)
    db.executemany('INSERT INTO "user" (id, email) VALUES (?, ?)', [(i, f"user{i}@lab.local") for i in range(2, users + 1)])
    db.executemany("INSERT INTO media (id) VALUES (?)", [(i,) for i in range(1, media + 1)])
    db.executemany("INSERT INTO issue (status) VALUES (?)", [(status,) for status in issues])
    db.commit()
    return db


def live_data(path):
    """What a running Seerr's API says of the database at path, by route:
    the owner (user/1), the media and request totals (settings/about),
    requests by status (request/count), issues (issue/count) and the user
    total (user's pageInfo)."""
    try:
        db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            email, created = db.execute('SELECT email, "createdAt" FROM "user" WHERE id = 1').fetchone()

            def count(sql):
                return db.execute(sql).fetchone()[0]

            media, requests_made = count("SELECT count(*) FROM media"), count("SELECT count(*) FROM media_request")
            by_status = {status: count('SELECT count(*) FROM media_request r JOIN media m ON m.id = r."mediaId" '
                                       f"WHERE r.status = {status}") for status in (1, 2, 3)}
            users, issues = count('SELECT count(*) FROM "user"'), count("SELECT count(*) FROM issue")
            open_issues = count("SELECT count(*) FROM issue WHERE status = 1")
        finally:
            db.close()
    except sqlite3.Error:  # gone or damaged: the fixture's data, as kept elsewhere
        (email, created), media, requests_made, by_status, users, issues, open_issues = (
            OWNER, 2, 1, {1: 1, 2: 0, 3: 0}, 1, 1, 1)
    return {
        "user/1": {"id": 1, "email": email.lower(), "createdAt": created.replace(" ", "T") + ".000Z"},
        "settings/about": {"version": "3.5.1", "totalMediaItems": media, "totalRequests": requests_made},
        "request/count": {"total": requests_made, "pending": by_status[1], "approved": by_status[2],
                          "declined": by_status[3]},
        "issue/count": {"total": issues, "open": open_issues, "closed": issues - open_issues},
        "user": {"pageInfo": {"results": users}, "results": []},
    }


def rows(path):
    db = sqlite3.connect(path)
    try:
        return [r[0] for r in db.execute("SELECT name FROM media_request ORDER BY name")]
    finally:
        db.close()


def settings(client_id=CLIENT_ID, title="Seerr"):
    return json.dumps({"clientId": client_id, "main": {"apiKey": KEY, "applicationTitle": title}})


@pytest.fixture
def folder(tmp_path):
    """A stopped Seerr's config folder."""
    root = tmp_path / "seerr"
    for sub in ("db", "logs", "cache/images"):
        (root / sub).mkdir(parents=True)
    (root / "settings.json").write_text(settings())
    (root / "settings.old.json").write_text(settings())
    (root / "logs/seerr-2026-10-29.log").write_text("log")
    (root / "cache/images/x.jpg").write_bytes(b"jpg")
    make_db(root / "db/db.sqlite3").close()
    return root


@pytest.fixture
def server(monkeypatch, folder):
    """Answers each "METHOD /path" from `routes` (status, body, or a function
    returning them); records requests. By default it's the Seerr using the
    folder's database: its owner and counts come from there."""
    state = type("Server", (), {})()
    state.sent = []
    database = folder / "db/db.sqlite3"
    state.routes = {
        **{f"GET /api/v1/{route}": (lambda route=route: (200, live_data(database)[route]))
           for route in ("user/1", "settings/about", "request/count", "issue/count", "user")},
        "GET /api/v1/settings/public": (200, {"plexClientIdentifier": CLIENT_ID, "initialized": True}),
    }

    def send(_adapter, request, **kwargs):
        state.sent.append(request.copy())
        route = state.routes.get(f"{request.method} {request.path_url.split('?')[0]}", (404, {}))
        status, body = route() if callable(route) else route
        if isinstance(body, Exception):
            raise body
        res = requests.Response()
        res.request, res.url, res.status_code = request, request.url, status
        res._content = json.dumps(body).encode()
        res.raw = io.BytesIO(res._content)
        return res

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    return state


@pytest.fixture
def app(folder):
    return SeerrApp("http://seerr:5055/", KEY, data_dir=str(folder))


def make_backup(app, tmp_path):
    archive = str(tmp_path / "seerr_20261029_030000.zip")
    backup.zip_dir(app.backup(str(tmp_path / "work")), archive)
    return archive


def stop_seerr(server):
    server.routes["GET /api/v1/status"] = (502, {})  # A proxy in front of a stopped Seerr.


# --- connection --------------------------------------------------------------

def test_the_key_goes_in_its_own_header_never_the_url(app, server):
    assert app.test_connection() == "seerr 3.5.1 reachable, data folder OK"
    request = server.sent[0]
    assert request.url == "http://seerr:5055/api/v1/settings/about"
    assert request.headers["X-Api-Key"] == KEY and KEY not in request.url and "Authorization" not in request.headers


@pytest.mark.parametrize("status", [401, 403])
def test_a_rejected_key_says_where_the_key_lives(app, server, status):
    server.routes["GET /api/v1/settings/about"] = (status, {})
    with pytest.raises(SeerrError, match=r"Settings > General.*finish Seerr's setup"):
        app.test_connection()


def test_the_data_folder_must_be_set_exist_and_be_seerr_s(server, tmp_path, folder):
    with pytest.raises(SeerrError, match="set the data folder"):
        SeerrApp("http://seerr:5055", KEY).test_connection()
    with pytest.raises(SeerrError, match="doesn't exist in this container"):
        SeerrApp("http://seerr:5055", KEY, data_dir=str(tmp_path / "missing")).test_connection()
    with pytest.raises(SeerrError, match="doesn't look like Seerr's config folder"):
        SeerrApp("http://seerr:5055", KEY, data_dir=str(folder / "db")).test_connection()


def test_a_seerr_without_its_sqlite_database_is_pointed_to_the_switch(app, server, folder):
    os.remove(folder / "db/db.sqlite3")
    with pytest.raises(SeerrError) as exc:
        app.test_connection()
    assert str(exc.value) == (f"seerr: {folder} has no db/db.sqlite3: if Seerr uses PostgreSQL, turn on Uses "
                              "PostgreSQL and add its database login.")


def test_another_servers_folder_is_the_wrong_mount(app, server, folder):
    (folder / "settings.json").write_text(settings(client_id="someotherseerr"))
    with pytest.raises(SeerrError, match="holds another Seerr server's data .*someotherseerr"):
        app.test_connection()


def test_a_broken_settings_file_is_reported(app, server, folder):
    (folder / "settings.json").write_text("{not json")
    with pytest.raises(SeerrError, match="can't read settings.json"):
        app.test_connection()


def test_a_read_only_folder_still_passes_with_a_note(app, server, monkeypatch):
    monkeypatch.setattr(seerr.os, "access", lambda path, mode: mode != os.W_OK)
    assert app.test_connection() == "seerr 3.5.1 reachable; data folder is read-only, so backups work but restores won't"


def test_an_unreadable_database_is_reported(app, server, folder):
    (folder / "db/db.sqlite3").write_bytes(b"not a database, just some bytes" * 200)
    with pytest.raises(SeerrError, match="can't read db/db.sqlite3"):
        app.test_connection()


def test_connection_failures_are_left_for_the_shared_explanation(app, server):
    server.routes["GET /api/v1/settings/about"] = (0, requests.ConnectionError("refused"))
    with pytest.raises(requests.ConnectionError):
        app.test_connection()


# --- backup ------------------------------------------------------------------

def test_backup_takes_the_database_and_settings_but_not_cache_or_logs(app, server, tmp_path):
    with zipfile.ZipFile(make_backup(app, tmp_path)) as zf:
        names = set(zf.namelist())
        manifest = json.loads(zf.read(MANIFEST))
        assert json.loads(zf.read("settings.json"))["clientId"] == CLIENT_ID
    assert names == {MANIFEST, "db/db.sqlite3", "settings.json"}
    assert manifest == {"seerr_version": "3.5.1", "client_id": CLIENT_ID, "migration": MIGRATION}


def test_a_live_database_is_snapshotted_with_its_unflushed_changes(app, server, folder, tmp_path):
    writer = make_db(folder / "db/db.sqlite3", rows=("before",), wal=True)
    writer.execute("PRAGMA wal_autocheckpoint=0")
    writer.execute("INSERT INTO media_request (name, status, \"mediaId\") VALUES ('in the wal', 1, 1)")
    writer.commit()  # Seerr keeps the connection open, so the change stays in db.sqlite3-wal.
    assert (folder / "db/db.sqlite3-wal").stat().st_size > 0
    archive = make_backup(app, tmp_path)
    writer.close()
    with zipfile.ZipFile(archive) as zf:
        zf.extract("db/db.sqlite3", tmp_path / "out")
    assert rows(tmp_path / "out/db/db.sqlite3") == ["before", "in the wal"]


def test_backup_refuses_another_servers_folder(app, server, tmp_path):
    server.routes["GET /api/v1/settings/public"] = (200, {"plexClientIdentifier": "different"})
    with pytest.raises(SeerrError, match="holds another Seerr server's data"):
        app.backup(str(tmp_path / "work"))


def test_backup_is_built_through_the_app_registry(folder):
    app = backup.build_app("seerr", {"url": "http://seerr:5055", "api_key": KEY, "data_dir": str(folder)})
    assert isinstance(app, SeerrApp) and app.data_dir == str(folder)
    assert restore_supported("seerr")
    # #332's review: password hashes, Plex and Jellyfin tokens, sessions, keys.
    assert always_encrypted("seerr")


# --- restore -----------------------------------------------------------------

def test_restore_brings_back_the_database_and_settings(app, server, folder, tmp_path):
    archive = make_backup(app, tmp_path)
    make_db(folder / "db/db.sqlite3", rows=("after the backup",)).close()
    (folder / "settings.json").write_text(settings(title="Changed"))
    (folder / "db/db.sqlite3-shm").write_bytes(b"stale")
    stop_seerr(server)

    app.restore_from_file(archive)

    assert rows(folder / "db/db.sqlite3") == ["request"]
    assert json.loads((folder / "settings.json").read_text())["main"]["applicationTitle"] == "Seerr"
    assert not (folder / "db/db.sqlite3-shm").exists() and not (folder / "db/db.sqlite3-wal").exists()
    # Not part of a backup, so left alone.
    assert (folder / "logs/seerr-2026-10-29.log").exists() and (folder / "settings.old.json").exists()


def test_a_stopped_seerrs_leftover_wal_is_never_replayed_over_the_restore(app, server, folder, tmp_path):
    # Seerr doesn't close its database on shutdown, so its -wal stays behind.
    archive = make_backup(app, tmp_path)
    writer = make_db(folder / "db/db.sqlite3", rows=("before",), wal=True)
    writer.execute("PRAGMA wal_autocheckpoint=0")
    writer.execute("INSERT INTO media_request (name, status, \"mediaId\") VALUES ('left in the wal', 1, 1)")
    writer.commit()
    stale_wal = (folder / "db/db.sqlite3-wal").read_bytes()
    writer.close()
    (folder / "db/db.sqlite3-wal").write_bytes(stale_wal)  # As a killed Seerr leaves it.
    stop_seerr(server)

    app.restore_from_file(archive)

    assert not (folder / "db/db.sqlite3-wal").exists()
    assert rows(folder / "db/db.sqlite3") == ["request"]


def test_restore_keeps_each_files_owner_and_mode(app, server, folder, tmp_path):
    archive = make_backup(app, tmp_path)
    os.chmod(folder / "settings.json", 0o640)
    os.chmod(folder / "db/db.sqlite3", 0o600)
    stop_seerr(server)
    app.restore_from_file(archive)
    assert (folder / "settings.json").stat().st_mode & 0o777 == 0o640
    assert (folder / "db/db.sqlite3").stat().st_mode & 0o777 == 0o600


def test_restore_is_refused_while_seerr_answers(app, server, folder, tmp_path):
    archive = make_backup(app, tmp_path)
    server.routes["GET /api/v1/status"] = (200, {"version": "3.5.1"})
    with pytest.raises(SeerrError, match="it's still answering at seerr:5055"):
        app.restore_from_file(archive)
    assert all(r.method == "GET" for r in server.sent)


def test_restore_is_refused_while_something_has_the_database_open(app, server, folder, tmp_path):
    # Seerr running where Backuparr can't reach it: its open database still gives it away.
    archive = make_backup(app, tmp_path)
    running = make_db(folder / "db/db.sqlite3", rows=("current",), wal=True)
    stop_seerr(server)
    try:
        with pytest.raises(SeerrError, match="its database is in use"):
            app.restore_from_file(archive)
    finally:
        running.close()
    assert rows(folder / "db/db.sqlite3") == ["current"]


def refused(url):
    """A refused connection, as requests raises it: the app's port is gone."""
    from urllib3.exceptions import MaxRetryError, NewConnectionError
    return requests.ConnectionError(MaxRetryError(None, url, NewConnectionError(None, "Connection refused")))


def test_an_unreachable_seerr_counts_as_stopped(app, server, folder, tmp_path):
    archive = make_backup(app, tmp_path)
    server.routes["GET /api/v1/status"] = (0, refused("/api/v1/status"))
    make_db(folder / "db/db.sqlite3", rows=("current",)).close()
    app.restore_from_file(archive)
    assert rows(folder / "db/db.sqlite3") == ["request"]


def test_restore_needs_writable_files(app, server, folder, tmp_path, monkeypatch):
    archive = make_backup(app, tmp_path)
    make_db(folder / "db/db.sqlite3", rows=("current",)).close()
    stop_seerr(server)
    locked = str(folder / "settings.json")
    monkeypatch.setattr(seerr.os, "access", lambda path, mode: not (path == locked and mode == os.W_OK))
    with pytest.raises(SeerrError, match="aren't writable - mount the data folder read-write"):
        app.restore_from_file(archive)
    assert rows(folder / "db/db.sqlite3") == ["current"]


def test_a_backup_from_a_newer_seerr_is_refused(app, server, folder, tmp_path):
    archive = make_backup(app, tmp_path)
    make_db(folder / "db/db.sqlite3", rows=("current",), migration=MIGRATION - 1).close()
    stop_seerr(server)
    with pytest.raises(SeerrError, match="newer Seerr than the one installed - update Seerr first"):
        app.restore_from_file(archive)
    assert rows(folder / "db/db.sqlite3") == ["current"]


def test_a_backup_from_an_older_seerr_is_restored_for_seerr_to_migrate(app, server, folder, tmp_path):
    archive = make_backup(app, tmp_path)
    make_db(folder / "db/db.sqlite3", rows=("current",), migration=MIGRATION + 1).close()
    stop_seerr(server)
    app.restore_from_file(archive)
    assert rows(folder / "db/db.sqlite3") == ["request"]


def test_restore_onto_a_fresh_install_brings_back_the_original_identity(app, server, folder, tmp_path):
    archive = make_backup(app, tmp_path)
    (folder / "settings.json").write_text(settings(client_id="fresh-install"))
    stop_seerr(server)
    app.restore_from_file(archive)
    assert json.loads((folder / "settings.json").read_text())["clientId"] == CLIENT_ID


def test_restore_refuses_a_file_that_isnt_a_seerr_backup(app, server, tmp_path):
    other = tmp_path / "seerr_x.zip"
    with zipfile.ZipFile(other, "w") as zf:
        zf.writestr("db/db.sqlite3", "x")
    with pytest.raises(SeerrError, match="isn't a Seerr backup made by Backuparr"):
        app.restore_from_file(str(other))
    assert server.sent == []


@pytest.mark.parametrize("extra", ["../escape.txt", "db/db.sqlite3-wal", "logs/x.log", "/etc/passwd", None])
def test_restore_refuses_anything_but_what_a_backup_holds(app, server, folder, tmp_path, extra):
    archive = tmp_path / "seerr_bad.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr(MANIFEST, json.dumps({"seerr_version": "3.5.1"}))
        zf.writestr("db/db.sqlite3", (folder / "db/db.sqlite3").read_bytes())
        if extra:
            zf.writestr(extra, "x")
            zf.writestr("settings.json", settings())
    stop_seerr(server)
    with pytest.raises(SeerrError, match="unexpected contents in the backup"):
        app.restore_from_file(str(archive))
    assert not (tmp_path / "escape.txt").exists()


def test_a_backup_with_a_broken_database_is_refused_before_any_write(app, server, folder, tmp_path):
    archive = tmp_path / "seerr_bad.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr(MANIFEST, json.dumps({"seerr_version": "3.5.1"}))
        zf.writestr("db/db.sqlite3", b"not a database, just some bytes" * 200)
        zf.writestr("settings.json", settings(title="From the bad backup"))
    stop_seerr(server)
    with pytest.raises(SeerrError, match="the backup's database can't be read"):
        app.restore_from_file(str(archive))
    assert json.loads((folder / "settings.json").read_text())["main"]["applicationTitle"] == "Seerr"


def test_the_restore_action_uses_the_data_folder(app, server, folder, tmp_path):
    archive = make_backup(app, tmp_path)
    make_db(folder / "db/db.sqlite3", rows=("current",)).close()
    stop_seerr(server)
    cfg = {"url": "http://seerr:5055", "api_key": KEY, "data_dir": str(folder)}
    assert restore_actions.restore_app("seerr", cfg, str(tmp_path), archive) == {"kind": "seerr"}
    assert rows(folder / "db/db.sqlite3") == ["request"]


@pytest.mark.parametrize("linked", ["settings.json", "db"])
def test_restore_never_writes_through_a_link_in_seerrs_folder(app, server, folder, tmp_path, linked):
    """GHSA-r2gf-f7v8-j7g2: Seerr's settings.json (or its db folder) made a
    link to Backuparr's own files mustn't turn a restore into a write there."""
    archive = make_backup(app, tmp_path)
    outside = tmp_path / "backuparr-config"
    outside.mkdir()
    (outside / "settings.json").write_text("Backuparr's login")
    (outside / "db.sqlite3").write_text("Backuparr's file")
    if linked == "db":
        shutil.rmtree(folder / "db")
        (folder / "db").symlink_to(outside)
    else:
        (folder / "settings.json").unlink()
        (folder / "settings.json").symlink_to(outside / "settings.json")
    stop_seerr(server)
    with pytest.raises(SeerrError, match=f"^seerr: {linked} in .* is a link - Backuparr won't write through it$"):
        app.restore_from_file(archive)
    assert (outside / "settings.json").read_text() == "Backuparr's login"
    assert (outside / "db.sqlite3").read_text() == "Backuparr's file"


# --- the database this Seerr uses now (#301) ------------------------------------

def stale(server, **change):
    """Seerr answering from another database than the folder's: one it moved
    to (PostgreSQL), where change says what's different since (the folder's
    fixture by default: owner, 2 media, 1 pending request, 1 user, 1 open
    issue)."""
    answers = {"email": OWNER[0], "media": 2, "requests_made": 1, "pending": 1, "approved": 0, "declined": 0,
               "users": 1, "issues": 1, "open_issues": 1, **change}
    server.routes["GET /api/v1/user/1"] = (200, {"id": 1, "email": answers["email"],
                                                 "createdAt": "2026-12-06T18:19:38.000Z"})
    server.routes["GET /api/v1/settings/about"] = (200, {"version": "3.5.1", "totalMediaItems": answers["media"],
                                                         "totalRequests": answers["requests_made"]})
    server.routes["GET /api/v1/request/count"] = (200, {"pending": answers["pending"], "approved": answers["approved"],
                                                        "declined": answers["declined"]})
    server.routes["GET /api/v1/issue/count"] = (200, {"total": answers["issues"], "open": answers["open_issues"]})
    server.routes["GET /api/v1/user"] = (200, {"pageInfo": {"results": answers["users"]}})


@pytest.mark.parametrize("change", [
    {"media": 3}, {"requests_made": 0}, {"email": "admin@other.local"},
    # #332's review: what the media and request totals miss - a new user, an
    # approval, a new or closed issue.
    {"users": 2}, {"pending": 0, "approved": 1}, {"declined": 1, "pending": 0}, {"issues": 2, "open_issues": 2},
    {"open_issues": 0},
    # A count that changes alone: an approved request completed, a declined one deleted.
    {"approved": 1}, {"declined": 1},
])
def test_a_database_seerr_no_longer_uses_is_refused(app, server, folder, tmp_path, change):
    """#301's probe: a Seerr moved to PostgreSQL keeps its old db.sqlite3, and
    3.0.x backed that up as current."""
    stale(server, **change)
    says = (f"seerr: db/db.sqlite3 in {folder} isn't the database this Seerr uses now: if Seerr uses PostgreSQL, "
            "turn on Uses PostgreSQL and add its database login.")
    for attempt in (app.test_connection, lambda: app.backup(str(tmp_path / "work"))):
        with pytest.raises(SeerrError) as exc:
            attempt()
        assert str(exc.value) == says


def test_another_owner_creation_time_is_refused(app, server, folder):
    server.routes["GET /api/v1/user/1"] = (200, {"id": 1, "email": OWNER[0], "createdAt": "2026-12-06T18:19:39.000Z"})
    with pytest.raises(SeerrError, match="isn't the database this Seerr uses now"):
        app.test_connection()


def test_a_database_without_an_owner_is_refused(app, server, folder):
    db = sqlite3.connect(folder / "db/db.sqlite3")
    db.execute('DELETE FROM "user"')
    db.commit()
    db.close()
    stale(server, media=2, requests_made=1)
    with pytest.raises(SeerrError, match="isn't the database this Seerr uses now"):
        app.test_connection()


def about_answers(server, media_counts):
    """Seerr's about route answering these media counts in turn (then the
    last one), with its 1 request."""
    answers = iter(media_counts)
    last = [media_counts[-1]]

    def about():
        media = next(answers, last[0])
        return 200, {"version": "3.5.1", "totalMediaItems": media, "totalRequests": 1}

    server.routes["GET /api/v1/settings/about"] = about


def test_counts_growing_while_theyre_read_lie_within_the_answers(app, server, folder, tmp_path):
    """#332's review: media added during the copy and again after it - the
    copy's count lies between the API's answers before and after."""
    # The version check's answer, then the one before the copy, then the one after.
    about_answers(server, [2, 1, 3])
    with zipfile.ZipFile(make_backup(app, tmp_path)) as zf:
        assert "db/db.sqlite3" in zf.namelist()


def test_counts_that_change_back_and_forth_are_read_again(app, server, folder):
    """Neither answer brackets the database's count at first (one added and
    one removed); the next reads do."""
    about_answers(server, [2, 3, 3, 2])
    assert app.test_connection().startswith("seerr 3.5.1 reachable")


def test_counts_that_never_match_are_refused_after_three_tries(app, server, folder):
    about_answers(server, [2, 5])
    with pytest.raises(SeerrError, match="isn't the database this Seerr uses now"):
        app.test_connection()
    abouts = [r for r in server.sent if r.path_url == "/api/v1/settings/about"]
    # The version check's, the first one before, then one after each try (the next try's before).
    assert len(abouts) == 2 + seerr._DATA_TRIES


def test_an_owner_email_stored_with_capitals_is_seerrs_own(app, server, folder, tmp_path):
    """#332's review: Seerr lowercases emails as it reads them, and a row from
    before it did keeps its capitals."""
    make_db(folder / "db/db.sqlite3", owner=("Admin@Lab.Local", OWNER[1])).close()
    assert app.test_connection() == "seerr 3.5.1 reachable, data folder OK"
    with zipfile.ZipFile(make_backup(app, tmp_path)) as zf:
        assert "db/db.sqlite3" in zf.namelist()


def test_a_database_without_seerrs_tables_says_so(app, server, folder, tmp_path):
    db = sqlite3.connect(folder / "db/db.sqlite3")
    db.execute("DROP TABLE media")
    db.commit()
    db.close()
    stale(server)
    for attempt in (app.test_connection, lambda: app.backup(str(tmp_path / "work"))):
        with pytest.raises(SeerrError) as exc:
            attempt()
        assert str(exc.value) == f"seerr: db/db.sqlite3 in {folder} isn't Seerr's database (no such table: media)."


def test_the_restore_tabs_check_refuses_a_database_seerr_no_longer_uses(app, server, folder):
    """#332's review: a SQLite backup restored onto a Seerr moved to
    PostgreSQL said the restore was complete while its data stayed as it was."""
    app.check_restore_target()
    stale(server, users=2)
    with pytest.raises(SeerrError, match="isn't the database this Seerr uses now: if Seerr uses PostgreSQL, turn on"):
        app.check_restore_target()
    (folder / "settings.json").write_text(settings(client_id="someotherseerr"))
    with pytest.raises(SeerrError, match="holds another Seerr server's data"):
        app.check_restore_target()


def test_a_seerr_that_times_out_isnt_restored_over(app, server, folder, tmp_path):
    """#332's second review: a status request that times out says Seerr may
    still run (busy or hung), so the restore refuses after three tries."""
    archive = make_backup(app, tmp_path)
    make_db(folder / "db/db.sqlite3", rows=("current",)).close()
    server.routes["GET /api/v1/status"] = (0, requests.ReadTimeout("read timed out"))
    with pytest.raises(SeerrError, match="gave no clear answer in 3 tries, so Backuparr can't tell it's stopped: "
                                         "stop it, then restore again"):
        app.restore_from_file(archive)
    assert rows(folder / "db/db.sqlite3") == ["current"]


def test_a_connection_that_never_opens_is_a_stopped_seerr(app, server, folder, tmp_path):
    """#332's third review: a firewall that drops connections once Seerr's
    port is gone gives a connect timeout, which isn't a Seerr that's slow
    to answer."""
    archive = make_backup(app, tmp_path)
    make_db(folder / "db/db.sqlite3", rows=("current",)).close()
    server.routes["GET /api/v1/status"] = (0, requests.ConnectTimeout("connect timed out"))
    app.restore_from_file(archive)
    assert rows(folder / "db/db.sqlite3") == ["request"]
    # #332's fourth review: on every try, as lost packets to a running Seerr look the same once.
    assert len([r for r in server.sent if r.path_url == "/api/v1/status"]) == seerr._STATUS_TRIES


def test_a_count_that_changes_back_while_its_copied_is_copied_again(app, server, folder, tmp_path, monkeypatch):
    """#332's second review: each try takes a fresh copy, as a request made
    and approved during the copy leaves one count out of the answers."""
    real, copies = seerr.sqlite_snapshot.snapshot, []

    def snapshot(src, dest):
        problems = real(src, dest)
        copies.append(dest)
        if len(copies) == 1:  # caught mid-change: one more pending request than either answer
            db = sqlite3.connect(dest)
            db.execute('INSERT INTO media_request (name, status, "mediaId") VALUES (\'passing\', 1, 1)')
            db.commit()
            db.close()
        return problems

    monkeypatch.setattr(seerr.sqlite_snapshot, "snapshot", snapshot)
    with zipfile.ZipFile(make_backup(app, tmp_path)) as zf:
        zf.extract("db/db.sqlite3", tmp_path / "out")
    assert len(copies) == 2 and rows(tmp_path / "out/db/db.sqlite3") == ["request"]


def test_creation_times_are_compared_to_the_millisecond():
    assert seerr.created_ms("2026-12-06T18:19:37.601Z") == 1796581177601
    assert seerr.created_ms("2026-12-06 18:19:38") == seerr.created_ms("2026-12-06T18:19:38.000Z")
    # Seerr's API drops anything finer, as JavaScript's dates do.
    assert seerr.created_ms("2026-12-06T18:19:37.601999+00:00") == 1796581177601
    assert seerr.created_ms("not a time") is None and seerr.created_ms(None) is None


def test_a_restore_that_stopped_partway_can_be_done_again(app, server, folder, tmp_path, restored_again):
    archive = make_backup(app, tmp_path)
    stop_seerr(server)
    assert restored_again(lambda: app.restore_from_file(archive), folder) == ["db/db.sqlite3", "settings.json"]


def test_another_apps_database_is_never_replaced(app, server, folder, tmp_path, another_apps_database):
    archive = make_backup(app, tmp_path)
    stop_seerr(server)
    theirs = another_apps_database(folder / "db/db.sqlite3")
    with pytest.raises(sqlite3.OperationalError, match="no such table"):
        app.restore_from_file(archive)
    assert (folder / "db/db.sqlite3").read_bytes() == theirs


def test_a_restore_the_disk_fills_up_under_says_to_restore_again(app, server, folder, tmp_path, disk_fills_up):
    archive = make_backup(app, tmp_path)
    stop_seerr(server)
    disk_fills_up()
    with pytest.raises(SeerrError) as caught:
        app.restore_from_file(archive)
    assert str(caught.value) == ("seerr: the restore stopped partway (No space left on device) - restore again before "
                                 "starting Seerr")


def test_a_restore_without_room_changes_nothing(app, server, folder, tmp_path, no_room):
    archive = make_backup(app, tmp_path)
    (folder / "settings.json").write_text(settings(title="S"))
    stop_seerr(server)
    no_room()
    with pytest.raises(SeerrError, match="so nothing was restored - free some space first"):
        app.restore_from_file(archive)
    assert (folder / "settings.json").read_text() == settings(title="S")
