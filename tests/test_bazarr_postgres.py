"""Bazarr on PostgreSQL (#301): Test connection, the backup run and the
restore against a fake Bazarr over HTTP, with apps/postgres.py's calls
stood in for (tests/test_postgres.py and tests/test_postgres_server.py
cover those). The fake answers as Bazarr 1.6.2 did in #301's Bazarr lab
trial: its restore needs config.yaml and bazarr.db, and restarts Bazarr
inside the request."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
import re
import threading
from urllib.parse import parse_qs, urlsplit
import zipfile

import pytest

from apps import bazarr, postgres
from backups import archive_check, backup, restore_actions

DB = {"db_host": "postgres", "db_port": "5432", "db_name": "bazarr", "db_username": "bazarr", "db_password": "secret"}
CONFIG = "auth:\n  apikey: card-key\npostgresql:\n  database: bazarr\n  enabled: false\n  host: localhost\n"
WIKI_CONFIG = ("auth:\n  apikey: card-key\npostgresql:\n  database: bazarr\n  enabled: true\n  host: postgres\n"
               "  password: secret\n  port: 5432\n  url: ''\n  username: bazarr\n")


def own_zip(config=CONFIG, members=()):
    """Bazarr's own backup on PostgreSQL: config.yaml only, unless members
    adds more (name, bytes)."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("config.yaml", config)
        for name, data in members:
            archive.writestr(name, data)
    return buffer.getvalue()


@pytest.fixture
def server(tmp_path):
    backup_dir = tmp_path / "bazarr-backup"
    backup_dir.mkdir()
    state = {"engine": "Postgresql 17.12", "key": "card-key", "start": 100.0, "running": True, "requests": [],
             "files": [], "archive": own_zip(), "series": [{"sonarrSeriesId": 7, "title": "Severance"}],
             "movies": [], "patched": [], "restored": None, "backup_dir": str(backup_dir), "handed": {},
             "deleted": []}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def reply(self, status, body=None):
            data = b"" if body is None else (body if isinstance(body, bytes) else json.dumps(body).encode())
            self.send_response(status)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def handle_one(self, method):
            parts = urlsplit(self.path)
            state["requests"].append((method, parts.path))
            if not state["running"]:
                self.close_connection = True  # stopped: nothing answers
                return None
            if parts.path.startswith("/api/") and self.headers.get("X-API-KEY") != state["key"]:
                return self.reply(401)
            return parts

        def do_GET(self):
            parts = self.handle_one("GET")
            if parts is None or not isinstance(parts, tuple):
                return
            if parts.path == "/api/system/status":
                return self.reply(200, {"data": {"bazarr_version": "1.6.2", "database_engine": state["engine"],
                                                 "start_time": state["start"]}})
            if parts.path == "/api/system/backups":
                return self.reply(200, {"data": [{"type": "backup", "filename": name, "size": "1 KB",
                                                  "date": "Dec 05 2026"} for name in state["files"]]})
            if parts.path == "/api/series":
                return self.reply(200, {"data": state["series"], "total": len(state["series"])})
            if parts.path == "/api/movies":
                return self.reply(200, {"data": state["movies"], "total": len(state["movies"])})
            if parts.path.startswith("/system/backup/download/"):
                return self.reply(200, state["archive"])
            return self.reply(404)

        def do_POST(self):
            parts = self.handle_one("POST")
            if parts is None or not isinstance(parts, tuple):
                return
            if parts.path == "/api/system/backups":
                state["files"].append("bazarr_backup_v1.6.2_2026.12.05_18.25.24.zip")
                return self.reply(204)
            return self.reply(404)

        def do_PATCH(self):
            parts = self.handle_one("PATCH")
            if parts is None or not isinstance(parts, tuple):
                return
            name = parse_qs(parts.query)["filename"][0]
            state["patched"].append(name)
            with zipfile.ZipFile(os.path.join(state["backup_dir"], name)) as placed:
                names = placed.namelist()
                config = placed.read("config.yaml").decode() if "config.yaml" in names else ""
                state["handed"] = {member: placed.read(member) for member in names}
            # utilities/backup.py L138: both files, or "Cannot restore a partial backup".
            state["restored"] = "config.yaml" in names and "bazarr.db" in names
            if state["restored"]:
                key = re.search(r"apikey:\s*(\S+)", config)
                state["key"] = key.group(1) if key else state["key"]
            state["start"] += 1  # it restarts within the request
            self.close_connection = True

        def do_DELETE(self):
            parts = self.handle_one("DELETE")
            if parts is None or not isinstance(parts, tuple):
                return
            name = parse_qs(parts.query)["filename"][0]
            os.remove(os.path.join(state["backup_dir"], name))
            state["deleted"].append(name)
            return self.reply(204)

    http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=http.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{http.server_port}", state
    http.shutdown()
    http.server_close()
    thread.join()


class FakePostgres:
    """Stands in for apps.postgres's calls the driver makes."""

    def __init__(self, state):
        self.state = state
        self.tables = {"system", "table_shows", "table_movies", "table_settings_languages", "alembic_version"}
        self.role, self.login = ("bazarr", False), ("bazarr", False)
        self.rows = {"table_shows": [["7", "Severance"]], "table_movies": []}
        self.calls = []
        self.start_on_restore = True

    def check_readable(self, label, settings):
        self.calls.append(("check_readable", settings.database, settings.username))
        return 17

    def table_names(self, label, settings, major):
        return set(self.tables)

    def app_role(self, label, settings, major):
        return self.role

    def login_role(self, label, settings, major):
        return self.login

    def query(self, label, settings, sql, *, major, options=()):
        self.calls.append(("query", sql))
        table = re.search(r"FROM ONLY public\.(\w+)", sql).group(1)
        return self.rows[table]

    def dump(self, label, settings, major, path):
        self.calls.append(("dump", major))
        with open(path, "wb") as f:
            f.write(b"PGDMP fake")

    def dump_contents(self, label, settings, major, path):
        return postgres.DumpContents("17.12", "17.12", (), frozenset())

    def check_restore(self, label, settings, contents):
        self.calls.append(("check_restore", settings.username, settings.password))
        return 17

    def restore(self, label, settings, major, path):
        self.calls.append(("restore", major))
        # The user starts Bazarr once the log says so.
        self.state["running"] = self.start_on_restore


@pytest.fixture
def pg(monkeypatch, server):
    fake = FakePostgres(server[1])
    for name in ("check_readable", "table_names", "app_role", "login_role", "query", "dump", "dump_contents",
                 "check_restore", "restore"):
        monkeypatch.setattr(postgres, name, getattr(fake, name))
    return fake


def bazarr_app(url, **fields):
    return backup.build_app("bazarr", {"url": url, "api_key": "card-key", **fields})


# --- Test connection and backups ------------------------------------------------

def test_without_a_database_login_test_connection_and_backups_ask_for_one(server, pg, tmp_path):
    url, _state = server
    for attempt in (lambda: bazarr_app(url).test_connection(), lambda: bazarr_app(url).backup(str(tmp_path))):
        with pytest.raises(bazarr.DatabaseLoginRequiredError) as exc:
            attempt()
        assert str(exc.value) == "bazarr: Bazarr uses PostgreSQL: add its database login."
        assert exc.value.needs_database
    assert pg.calls == []


def test_test_connection_checks_the_database_and_shows_its_settings(server, pg):
    url, _state = server
    app = bazarr_app(url, **DB)
    assert app.test_connection() == ("bazarr reachable (0 existing backup(s) on server), its PostgreSQL 17 database "
                                     "readable")
    assert app.card_info == {"database": "postgresql"}
    assert pg.calls[0] == ("check_readable", "bazarr", "bazarr")
    # The series Bazarr lists, looked up by id with the server's own client.
    assert pg.calls[1] == ("query", 'SELECT "sonarrSeriesId", title FROM ONLY public.table_shows '
                                    'WHERE "sonarrSeriesId" IN (7)')


def test_bazarr_on_sqlite_doesnt_use_the_database_settings(server, pg):
    url, state = server
    state["engine"] = "Sqlite 3.53.4"
    assert bazarr_app(url, **DB).test_connection().endswith("; it keeps its data in SQLite, so the database "
                                                            "settings aren't used")
    assert pg.calls == []


@pytest.mark.parametrize("change, says", [
    ({"tables": {"Movies", "Config"}}, "this database isn't Bazarr's: enter Bazarr's database."),
    ({"role": None}, "this database isn't Bazarr's: enter Bazarr's database."),
    ({"login": ("backuparr_ro", False)},
     "enter Bazarr's own database login, bazarr, which owns its tables: Backuparr reads the database with no other."),
    ({"rows": {"table_shows": [["7", "Another show"]], "table_movies": []}},
     "this database's series and movies aren't this Bazarr's: check the database's host and name."),
    ({"rows": {"table_shows": [], "table_movies": []}},
     "this database's series and movies aren't this Bazarr's: check the database's host and name."),
])
def test_another_database_or_login_is_refused_before_any_backup(server, pg, tmp_path, change, says):
    url, state = server
    for name, value in change.items():
        setattr(pg, name, value)
    for attempt in (lambda: bazarr_app(url, **DB).test_connection(), lambda: bazarr_app(url, **DB).backup(str(tmp_path))):
        with pytest.raises(bazarr.BazarrError) as exc:
            attempt()
        assert str(exc.value) == f"bazarr: {says}"
    assert state["files"] == [] and not any(call[0] == "dump" for call in pg.calls)


def test_a_bazarr_with_nothing_listed_is_told_by_its_tables_alone(server, pg):
    url, state = server
    state["series"] = []
    bazarr_app(url, **DB).test_connection()
    assert not any(call[0] == "query" for call in pg.calls)


def test_one_listed_movie_found_is_enough(server, pg):
    """A sync between the two reads changes little: the check refuses only a
    database holding none of them."""
    url, state = server
    state["movies"] = [{"radarrId": 3, "title": "Arrival"}, {"radarrId": 4, "title": "Dune"}]
    pg.rows = {"table_shows": [], "table_movies": [["4", "Dune"]]}
    bazarr_app(url, **DB).test_connection()


@pytest.mark.archive_check
def test_a_backup_holds_bazarrs_own_zip_the_dump_and_their_versions(server, pg, tmp_path, monkeypatch):
    url, state = server
    folder = bazarr_app(url, **DB).backup(str(tmp_path))
    assert sorted(os.listdir(folder)) == ["backuparr-postgresql.json", "bazarr_backup_v1.6.2_2026.12.05_18.25.24.zip",
                                          "postgresql.dump"]
    with open(os.path.join(folder, "bazarr_backup_v1.6.2_2026.12.05_18.25.24.zip"), "rb") as f:
        assert f.read() == state["archive"]  # unchanged
    assert json.load(open(os.path.join(folder, "backuparr-postgresql.json"))) == {"server_version": "17.12",
                                                                                 "client_version": "17.12"}
    # As the backup run zips it, it passes the pre-upload check.
    monkeypatch.setattr(postgres, "check_dump", lambda *args: None)
    archive = tmp_path / "bazarr_20261205_182524.zip"
    backup.zip_dir(folder, str(archive))
    archive_check.check("bazarr", str(archive))
    assert archive_check.holds_postgresql(str(archive))


@pytest.mark.archive_check
def test_a_sqlite_bazarr_backup_without_its_database_fails_the_check(tmp_path):
    path = tmp_path / "bazarr_20261205_182524.zip"
    path.write_bytes(own_zip())
    with pytest.raises(archive_check.ArchiveCheckError, match="bazarr.db is missing from it"):
        archive_check.check("bazarr", str(path), own_file=True)


@pytest.mark.parametrize("config, names", [
    (WIKI_CONFIG, True),
    (CONFIG, False),
    ("auth:\n  apikey: k\n", False),
    ("postgresql: {enabled: true, host: postgres}\n", True),
    ("postgresql:\n  enabled: True\n", True),
    ("postgresql:\n  enabled: false\nother:\n  enabled: true\n", False),
    # Keys quoted by hand, which Bazarr reads the same (#328's review).
    ('"postgresql":\n  "enabled": true\n', True),
    ("'postgresql': {'enabled': true}\n", True),
    ('"postgresql":\n  "enabled": false\n', False),
    # A section whose setting can't be read counts as naming one.
    ("postgresql:\n  host: postgres\n", True),
    ("postgresql:\n", True),
])
def test_settings_naming_a_database(tmp_path, config, names):
    path = tmp_path / "own.zip"
    path.write_bytes(own_zip(config))
    assert bazarr.names_database(str(path)) is names


# --- Restores ---------------------------------------------------------------------

def database_backup(tmp_path, config=CONFIG, members=()):
    path = tmp_path / "bazarr_20261205_182524.zip"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("bazarr_backup_v1.6.2_2026.12.05_18.25.24.zip", own_zip(config, members))
        archive.writestr("postgresql.dump", b"PGDMP fake")
        archive.writestr("backuparr-postgresql.json", json.dumps({"server_version": "17.12",
                                                                  "client_version": "17.12"}))
    return str(path)


def restore(url, state, tmp_path, archive, **options):
    app_cfg = {"url": url, "api_key": "card-key", **DB, **options.pop("app_cfg", {})}
    options = {"check": {"database": "postgresql", "postgresql": True}, "card_key": "card-key",
               "bazarr_backup_dir": state["backup_dir"], **options}
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    return restore_actions.restore_app("bazarr", app_cfg, str(work), archive, **options)


def test_database_first_then_bazarrs_own_restore_with_an_empty_database(server, pg, tmp_path):
    url, state = server
    state["running"] = False  # stopped by the user, as the Restore tab says
    result = restore(url, state, tmp_path, database_backup(tmp_path))
    assert result["settings"] == "restored" and not result["attention"]
    # The card's own login, at the card's database.
    assert [call for call in pg.calls if call[0] in ("check_restore", "restore")] == [
        ("check_restore", "bazarr", "secret"), ("restore", 17)]
    # Bazarr restored its settings: it needs a bazarr.db, which Backuparr added.
    assert state["patched"] == ["bazarr_backup_vbazarr_20261205_182524.zip"] and state["restored"] is True
    assert sorted(state["handed"]) == ["bazarr.db", "config.yaml"] and state["handed"]["bazarr.db"] == b""
    # Then deleted from Bazarr's backups: it holds that empty bazarr.db (#328's review).
    assert state["deleted"] == state["patched"] and os.listdir(state["backup_dir"]) == []
    assert restore_actions.restore_message("bazarr", result) == (
        "bazarr restore complete, its database restored and the app restarted with the backup's settings")


def test_an_empty_database_from_environment_variables_goes_as_it_is(server, pg, tmp_path):
    url, state = server
    state["running"] = False
    restore(url, state, tmp_path, database_backup(tmp_path, members=[("bazarr.db", b"")]))
    assert sorted(state["handed"]) == ["bazarr.db", "config.yaml"]


@pytest.mark.parametrize("answer", ["status", "key refused"])
def test_a_running_bazarr_is_refused_before_anything_changes(server, pg, tmp_path, answer, monkeypatch):
    url, state = server
    # Were it not refused, no 15-minute wait for a start: the test fails at once.
    monkeypatch.setattr(bazarr, "START_WAIT_S", 0)
    if answer == "key refused":
        state["key"] = "another-key"  # Bazarr answers, just not to the card's key
    with pytest.raises(bazarr.BazarrError, match=r"^bazarr: stop Bazarr before restoring its database: it's still "
                                                 r"answering\.$"):
        restore(url, state, tmp_path, database_backup(tmp_path))
    assert pg.calls == [] and state["patched"] == []


def test_bazarr_not_started_in_time_keeps_its_settings(server, pg, tmp_path, monkeypatch):
    url, state = server
    state["running"] = False
    pg.start_on_restore = False
    monkeypatch.setattr(bazarr, "START_WAIT_S", 0)
    result = restore(url, state, tmp_path, database_backup(tmp_path))
    assert result["settings"] == "not_started" and result["attention"] and state["patched"] == []
    assert restore_actions.restore_message("bazarr", result) == (
        "bazarr database restored, but the app didn't start within 15 minutes, so its settings were left as they were")


def test_bazarr_back_on_sqlite_after_its_database_restore_keeps_its_settings(server, pg, tmp_path, monkeypatch):
    """The empty bazarr.db would replace its database on SQLite: Bazarr's own
    status decides when it's back, not the earlier check (#328's review)."""
    url, state = server
    state["running"] = False
    real_restore = pg.restore

    def restore_then_sqlite(*args):
        real_restore(*args)
        state["engine"] = "Sqlite 3.53.4"  # its container came back without POSTGRES_ENABLED
    monkeypatch.setattr(postgres, "restore", restore_then_sqlite)
    result = restore(url, state, tmp_path, database_backup(tmp_path))
    assert result["settings"] == "not_postgresql" and result["attention"] and state["patched"] == []
    assert restore_actions.restore_message("bazarr", result) == (
        "bazarr database restored, but the app came back without PostgreSQL, so its settings were left as they were")


def test_settings_naming_a_database_dont_go_to_a_different_target(server, pg, tmp_path):
    url, state = server
    state["running"] = False
    result = restore(url, state, tmp_path, database_backup(tmp_path, config=WIKI_CONFIG), elsewhere=True)
    assert result["settings"] == "names_database" and state["patched"] == []
    assert "would point it at the original database" in restore_actions.restore_message("bazarr", result)


def test_settings_naming_a_database_go_to_the_cards_own_database(server, pg, tmp_path):
    url, state = server
    state["running"] = False
    assert restore(url, state, tmp_path, database_backup(tmp_path, config=WIKI_CONFIG))["settings"] == "restored"


def test_a_settings_step_that_fails_leaves_the_database_restored(server, pg, tmp_path):
    url, state = server
    state["running"] = False
    result = restore(url, state, tmp_path, database_backup(tmp_path),
                     bazarr_backup_dir=str(tmp_path / "not-mounted"))
    assert result["settings"] == "upload_failed" and result["attention"]
    message = restore_actions.restore_message("bazarr", result)
    assert message.startswith("bazarr database restored, but its settings couldn't be restored (")
    assert message.endswith("), so they were left as they were")


def test_bazarr_not_back_after_its_own_restore_says_so(server, pg, tmp_path, monkeypatch):
    url, state = server
    state["running"] = False
    monkeypatch.setattr(bazarr, "BACK_UP_S", 0)
    real_patch = bazarr.BazarrApp._restore_own

    def never_back(self, *args):
        state["start"] -= 1  # its start time doesn't move: as if it never restarted
        return real_patch(self, *args)

    monkeypatch.setattr(bazarr.BazarrApp, "_restore_own", never_back)
    result = restore(url, state, tmp_path, database_backup(tmp_path))
    assert result["settings"] == "not_back" and result["attention"]
    assert restore_actions.restore_message("bazarr", result) == (
        "bazarr database restored and its settings handed to the app, but it didn't answer within 0 minutes: "
        "check it's running")  # the wait it used: BACK_UP_S, set to 0 above


@pytest.mark.parametrize("card_key, changed", [("card-key", True), (None, False)])
def test_a_backup_bringing_back_another_key_says_so_for_the_cards_url(server, pg, tmp_path, card_key, changed):
    url, state = server
    state["running"] = False
    result = restore(url, state, tmp_path, database_backup(tmp_path, config="auth:\n  apikey: old-key\n"),
                     card_key=card_key)
    assert result["settings"] == "restored" and result["key_changed"] is changed and state["key"] == "old-key"
    if changed:
        assert "enter that one in Settings" in restore_actions.restore_message("bazarr", result)


def test_a_postgresql_backup_onto_bazarr_on_sqlite_is_refused(server, pg, tmp_path):
    url, state = server
    with pytest.raises(Exception, match="this backup holds a PostgreSQL database and Bazarr now uses SQLite"):
        restore(url, state, tmp_path, database_backup(tmp_path), check={"database": "sqlite"})
    assert pg.calls == [] and state["patched"] == []


@pytest.mark.parametrize("result, message", [
    ({"back": True, "key_ok": True, "settings_only": False, "elsewhere": False},
     "bazarr restore complete, Bazarr restarted with the restored backup"),
    ({"back": False, "key_ok": None, "settings_only": False, "elsewhere": False},
     "bazarr restore triggered, but Bazarr didn't answer within 5 minutes: check it's running"),
    ({"back": True, "key_ok": False, "settings_only": False, "elsewhere": False},
     "bazarr restore complete, but the API key in Settings no longer works, as the backup brought back the API key "
     "it was made with: enter that one in Settings"),
    ({"back": True, "key_ok": False, "settings_only": False, "elsewhere": True},
     "bazarr restore complete, Bazarr restarted with the API key from the backup"),
    ({"back": True, "key_ok": True, "settings_only": True, "elsewhere": False},
     "bazarr settings restored and Bazarr restarted: this backup holds only its settings, not its database"),
])
def test_the_messages_of_a_restore_without_a_dump(result, message):
    assert restore_actions.restore_message("bazarr", result) == message
