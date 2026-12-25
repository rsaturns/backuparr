"""The Servarr apps on PostgreSQL (#301): Test connection and the backup run
against a fake Lidarr, with apps/postgres.py's calls stood in for (see
tests/test_postgres.py for those, and tests/test_postgres_server.py against
real servers)."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
import threading
from urllib.parse import urlsplit
import zipfile

import pytest

from apps import postgres, servarr
from backups import archive_check, backup

TASKS = [{"id": 1, "lastExecution": "2026-12-04T05:17:26Z"}, {"id": 2, "lastExecution": "2026-12-04T05:17:25Z"},
         {"id": 3, "lastExecution": "0001-01-01T00:00:00Z"}]
OWN_ZIP = "/backup/manual/lidarr_backup_v3.1.6.5079_2026.12.04_05.34.55.zip"
DB = {"db_host": "postgres", "db_port": "5432", "db_name": "lidarr-main", "db_username": "lidarr",
      "db_password": "secret"}


@pytest.fixture
def lidarr():
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as output:
        output.writestr("config.xml", "<Config />")
        output.writestr("INFO", "3.1.6.5079\n")
    state = {"requests": [], "archive": archive.getvalue(), "database": "postgreSQL", "echo_agent": True}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def reply(self, status, body=b""):
            self.send_response(status)
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            path = urlsplit(self.path).path
            state["requests"].append(("GET", path))
            if path == "/api/v1/system/status":
                return self.reply(200, json.dumps({"version": "3.1.6.5079", "databaseType": state["database"],
                                                   "databaseVersion": "17.12"}).encode())
            if path == "/api/v1/system/task":
                return self.reply(200, json.dumps(TASKS).encode())
            if path == "/api/v1/command/12":
                agent = state.get("agent") if state["echo_agent"] else None
                return self.reply(200, json.dumps({"id": 12, "status": "completed", "queued": "2026-12-04T05:34:55Z",
                                                   "body": {"clientUserAgent": agent}}).encode())
            if path == "/api/v1/system/backup":
                commanded = any(r == ("POST", "/api/v1/command") for r in state["requests"])
                return self.reply(200, json.dumps([{"id": 4, "type": "manual", "path": OWN_ZIP,
                                                    "time": "2026-12-04T05:34:55Z"}][:1 if commanded else 0]).encode())
            if path == OWN_ZIP:
                return self.reply(200, state["archive"])
            return self.reply(404)

        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length", "0")))
            path = urlsplit(self.path).path
            state["requests"].append(("POST", path))
            if path == "/api/v1/command":
                state["agent"] = self.headers.get("UserAgent")
                return self.reply(201, b'{"id":12}')
            return self.reply(404)

    http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=http.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{http.server_port}", state
    http.shutdown()
    http.server_close()
    thread.join()


class FakePostgres:
    """Stands in for apps.postgres's calls the driver makes."""

    def __init__(self):
        self.tables = {"Commands", "ScheduledTasks", "Artists", "Albums", "VersionInfo"}
        self.task_rows = [["1", "2026-12-04T05:17:26"], ["2", "2026-12-04T05:17:25"], ["3", "0001-01-01T00:00:00"]]
        self.commands_found = "1"
        # The role owning the database's tables, and the login: the app's own.
        self.role, self.login = ("lidarr", False), ("lidarr", False)
        self.calls = []

    def check_readable(self, label, settings):
        self.calls.append(("check_readable", settings))
        return 17

    def table_names(self, label, settings, major):
        return set(self.tables)

    def query(self, label, settings, sql, *, major, options=()):
        self.calls.append(("query", sql, major, tuple(options)))
        if '"ScheduledTasks"' in sql:
            return self.task_rows
        if '"Commands"' in sql:
            return [[self.commands_found]]
        raise AssertionError(sql)

    def dump(self, label, settings, major, path):
        self.calls.append(("dump", major, os.path.basename(path)))
        with open(path, "wb") as f:
            f.write(b"PGDMP fake")

    def dump_contents(self, label, settings, major, path):
        return postgres.DumpContents("17.12", "17.12", (), frozenset())

    def app_role(self, label, settings, major):
        self.calls.append(("app_role", major))
        return self.role

    def login_role(self, label, settings, major):
        self.calls.append(("login_role", major))
        return self.login


@pytest.fixture
def pg(monkeypatch):
    fake = FakePostgres()
    for name in ("check_readable", "table_names", "query", "dump", "dump_contents", "app_role", "login_role"):
        monkeypatch.setattr(servarr.postgres, name, getattr(fake, name))
    return fake


def lidarr_app(url, **fields):
    return backup.build_app("lidarr", {"url": url, "api_key": "k", **fields})


def test_without_a_database_login_test_connection_and_backups_ask_for_one(lidarr, pg, tmp_path):
    url, _state = lidarr
    for attempt in (lambda: lidarr_app(url).test_connection(), lambda: lidarr_app(url).backup(str(tmp_path))):
        with pytest.raises(servarr.DatabaseLoginRequiredError) as exc:
            attempt()
        assert str(exc.value) == "lidarr: Lidarr uses PostgreSQL: add its database login."
    assert pg.calls == []


def test_test_connection_checks_the_database_and_shows_its_settings(lidarr, pg):
    url, _state = lidarr
    app = lidarr_app(url, **DB)
    assert app.test_connection() == "lidarr 3.1.6.5079 reachable, its PostgreSQL 17 database readable"
    assert app.card_info == {"database": "postgresql"}
    settings = pg.calls[0][1]
    assert (settings.host, settings.port, settings.database, settings.username) == ("postgres", 5432, "lidarr-main",
                                                                                     "lidarr")
    # The app's own login, then the tables read with the server's own client, times in UTC.
    assert [call[0] for call in pg.calls[1:3]] == ["app_role", "login_role"]
    assert pg.calls[3][2:] == (17, ("TimeZone=UTC",))


@pytest.mark.parametrize("tables, says", [
    ({"Logs", "UpdateHistory", "VersionInfo"}, "this is Lidarr's log database: enter its main database."),
    ({"HttpResponse", "VersionInfo"}, "this is Lidarr's cache database: enter its main database."),
    ({"Movies", "Config"}, "this database isn't Lidarr's: enter its main database."),
])
def test_another_database_is_refused(lidarr, pg, tables, says):
    url, _state = lidarr
    pg.tables = tables
    with pytest.raises(servarr.ServarrError) as exc:
        lidarr_app(url, **DB).test_connection()
    assert str(exc.value) == f"lidarr: {says}"


@pytest.mark.parametrize("login", [("backuparr", False), ("postgres", True)])
def test_only_the_apps_own_login_reads_its_tables(lidarr, pg, tmp_path, login):
    """What the app put in its database (a cast, an index's condition) runs
    with the reader's rights (#326's sixth review): another login is
    refused before anything reads them, at Test connection and each backup."""
    url, state = lidarr
    pg.login = login
    for step in (lambda app: app.test_connection(), lambda app: app.backup(str(tmp_path))):
        with pytest.raises(servarr.ServarrError) as exc:
            step(lidarr_app(url, **DB))
        assert str(exc.value) == ("lidarr: enter Lidarr's own database login, lidarr, which owns its tables: Backuparr "
                                  "reads the database with no other.")
    assert not any(call[0] in ("query", "dump") for call in pg.calls)


def test_a_database_without_tables_isnt_the_apps(lidarr, pg):
    """No table says whose it is: never the database's owner (#326's seventh review)."""
    url, _state = lidarr
    pg.role = None
    with pytest.raises(servarr.ServarrError, match="this database isn't Lidarr's: enter its main database"):
        lidarr_app(url, **DB).test_connection()


def test_a_superuser_reads_what_a_superuser_owns(lidarr, pg):
    """The Servarr wiki's setup: the app's login is PostgreSQL's superuser."""
    url, _state = lidarr
    pg.role, pg.login = ("postgres", True), ("admin", True)
    assert lidarr_app(url, **DB).test_connection().endswith("its PostgreSQL 17 database readable")


def test_another_installs_task_history_is_refused(lidarr, pg):
    url, _state = lidarr
    pg.task_rows = [["1", "2026-12-01T00:00:00"], ["2", "2026-12-01T00:00:01"], ["3", "0001-01-01T00:00:00"]]
    with pytest.raises(servarr.ServarrError, match="this database's task history isn't this Lidarr's"):
        lidarr_app(url, **DB).test_connection()


def test_one_matching_task_is_enough_as_tasks_run_meanwhile(lidarr, pg):
    url, _state = lidarr
    pg.task_rows = [["1", "2026-12-04T05:17:26"], ["2", "2026-12-04T05:40:00"]]
    lidarr_app(url, **DB).test_connection()


def test_tasks_that_never_ran_prove_nothing(lidarr, pg):
    url, _state = lidarr
    pg.task_rows = [["1", "2026-12-01T00:00:00"], ["3", "0001-01-01T00:00:00"]]
    with pytest.raises(servarr.ServarrError, match="task history"):
        lidarr_app(url, **DB).test_connection()


def test_a_backup_holds_the_apps_own_backup_the_dump_and_their_versions(lidarr, pg, tmp_path, monkeypatch):
    url, state = lidarr
    folder = lidarr_app(url, **DB).backup(str(tmp_path))
    assert sorted(os.listdir(folder)) == ["backuparr-postgresql.json", "lidarr_backup_v3.1.6.5079_2026.12.04_05.34.55.zip",
                                          "postgresql.dump"]
    with open(os.path.join(folder, "lidarr_backup_v3.1.6.5079_2026.12.04_05.34.55.zip"), "rb") as f:
        assert f.read() == state["archive"]  # unchanged
    with open(os.path.join(folder, "backuparr-postgresql.json")) as f:
        assert json.load(f) == {"server_version": "17.12", "client_version": "17.12"}
    # The run's own marker proves the database is this Lidarr's, before the dump.
    proof = [call for call in pg.calls if call[0] == "query" and '"Commands"' in call[1]]
    assert len(proof) == 1 and state["agent"] in proof[0][1] and '"Id" = 12' in proof[0][1]
    # With their schema: never another table a schema named after the login holds (#326's review).
    assert all('public."Commands"' in call[1] for call in proof)
    assert all('ONLY public."ScheduledTasks"' in call[1] for call in pg.calls if call[0] == "query" and "to_char" in call[1]
               and "ScheduledTasks" in call[1])
    assert [call[0] for call in pg.calls][-1] == "dump"
    # backup.py zips the folder; the pre-upload check accepts it.
    archive = str(tmp_path / "lidarr_20261204_053455.zip")
    backup.zip_dir(folder, archive)
    monkeypatch.setattr(archive_check.postgres, "check_dump", lambda *args: None)
    archive_check.check("lidarr", archive)


def test_without_the_marker_the_command_is_found_by_its_id_and_time(lidarr, pg, tmp_path):
    url, state = lidarr
    state["echo_agent"] = False  # a proxy dropped the header
    lidarr_app(url, **DB).backup(str(tmp_path))
    proof = [call[1] for call in pg.calls if call[0] == "query" and '"Commands"' in call[1]][0]
    assert '"Id" = 12' in proof and "'2026-12-04T05:34:55'" in proof and "Backuparr/" not in proof


def test_a_database_without_the_runs_command_isnt_dumped(lidarr, pg, tmp_path):
    url, _state = lidarr
    pg.commands_found = "0"
    with pytest.raises(servarr.ServarrError) as exc:
        lidarr_app(url, **DB).backup(str(tmp_path))
    assert str(exc.value) == ("lidarr: this database has no record of the backup Lidarr just made, so it isn't this "
                              "one's: check the database's host and name.")
    assert "dump" not in [call[0] for call in pg.calls]


def test_on_sqlite_the_database_settings_are_left_alone(lidarr, pg, tmp_path):
    url, state = lidarr
    state["database"] = "sqLite"
    app = lidarr_app(url, **DB)
    assert app.test_connection() == ("lidarr 3.1.6.5079 reachable; it keeps its data in SQLite, so the database "
                                     "settings aren't used")
    assert app.backup(str(tmp_path)).endswith(".zip")
    assert pg.calls == []


def test_bad_database_settings_are_refused_in_one_sentence(lidarr, pg):
    url, _state = lidarr
    with pytest.raises(postgres.PostgresError, match=r"^lidarr: the database's port must be from 1 to 65535\.$"):
        lidarr_app(url, **{**DB, "db_port": "70000"}).test_connection()



def test_on_sqlite_half_filled_database_settings_are_left_alone(lidarr, pg):
    """Not checked as settings: they aren't used (#326's third review)."""
    url, state = lidarr
    state["database"] = "sqLite"
    assert lidarr_app(url, db_host="postgres").test_connection() == (
        "lidarr 3.1.6.5079 reachable; it keeps its data in SQLite, so the database settings aren't used")
