"""Seerr on PostgreSQL (#301): Test connection, the backup run and the
restore against a fake Seerr, with apps/postgres.py's calls stood in for
(tests/test_postgres.py and tests/test_postgres_server.py cover those).
Seerr's API doesn't say which database it uses, so the card's switch does;
on PostgreSQL its config folder holds only settings.json (#301's probe,
v3.5.2)."""
import json
import os
import zipfile

import pytest

from apps import postgres, seerr
from apps.seerr import SeerrError
from backups import archive_check, backup, manifest_backfill, restore_actions, restore_version
from destinations import rclone_util
import test_driver_seerr
from test_driver_seerr import CLIENT_ID, KEY, OWNER, settings, stop_seerr

# test_driver_seerr's fixtures: a stopped Seerr's config folder, and the
# Seerr answering from its database.
folder = test_driver_seerr.folder
server = test_driver_seerr.server

DB = {"db_postgresql": True, "db_host": "postgres", "db_port": "5432", "db_name": "seerr", "db_username": "seerr",
      "db_password": "secret"}
CREATED_MS = 1796581178000  # OWNER's creation time


@pytest.fixture
def pg_folder(folder):
    """A Seerr on PostgreSQL's config folder: no db folder."""
    for name in os.listdir(folder / "db"):
        os.remove(folder / "db" / name)
    os.rmdir(folder / "db")
    return folder


# The fake database's data as the driver's query returns it: user 1's id,
# email and creation time, then 4 media, 2 requests (1 pending, 1 approved,
# none declined), 3 users, 2 issues (1 open).
DATA = ["1", OWNER[0], str(CREATED_MS), "4", "2", "1", "1", "0", "3", "2", "1"]


@pytest.fixture
def api(server):
    """The Seerr using the fake database: its owner and counts (DATA)."""
    server.routes["GET /api/v1/settings/about"] = (200, {"version": "3.5.2", "totalMediaItems": 4,
                                                         "totalRequests": 2})
    server.routes["GET /api/v1/user/1"] = (200, {"id": 1, "email": OWNER[0], "createdAt": "2026-12-06T18:19:38.000Z"})
    server.routes["GET /api/v1/request/count"] = (200, {"total": 2, "pending": 1, "approved": 1, "declined": 0})
    server.routes["GET /api/v1/issue/count"] = (200, {"total": 2, "open": 1, "closed": 1})
    server.routes["GET /api/v1/user"] = (200, {"pageInfo": {"results": 3}, "results": []})
    return server


def data(**change):
    """DATA with values changed by position name."""
    names = ["id", "email", "created", "media", "requests", "pending", "approved", "declined", "users", "issues",
             "open_issues"]
    row = list(DATA)
    for name, value in change.items():
        row[names.index(name)] = value
    return row


class FakePostgres:
    """Stands in for apps.postgres's calls the driver makes."""

    def __init__(self):
        self.tables = {"user", "media", "media_request", "season_request", "migrations", "session", "blocklist"}
        self.role, self.login = ("seerr", False), ("seerr", False)
        self.data = list(DATA)
        self.calls = []
        self.on_restore = None
        # Other sessions on the database once it's restored (a Seerr starting).
        self.sessions_after = 0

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
        self.calls.append(("query", " ".join(sql.split())))
        return [list(self.data)]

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
        if self.on_restore:
            self.on_restore()

    def other_sessions(self, label, settings, major=None):
        """sessions_after: a count, or the counts read in turn (then the last)."""
        if isinstance(self.sessions_after, list):
            return self.sessions_after.pop(0) if len(self.sessions_after) > 1 else self.sessions_after[0]
        return self.sessions_after


@pytest.fixture
def pg(monkeypatch):
    fake = FakePostgres()
    monkeypatch.setattr(postgres, "_SESSIONS_WAIT_S", 0)
    for name in ("check_readable", "table_names", "app_role", "login_role", "query", "dump", "dump_contents",
                 "check_restore", "restore", "other_sessions"):
        monkeypatch.setattr(postgres, name, getattr(fake, name))
    return fake


def seerr_app(folder, **fields):
    return backup.build_app("seerr", {"url": "http://seerr:5055", "api_key": KEY, "data_dir": str(folder), **fields})


def make_archive(app, tmp_path):
    archive = str(tmp_path / "seerr_20261206_030000.zip")
    backup.zip_dir(app.backup(str(tmp_path / "work")), archive)
    return archive


# --- Test connection and backups ------------------------------------------------

def test_without_a_database_login_test_connection_and_backups_ask_for_one(pg_folder, api, pg, tmp_path):
    app = seerr_app(pg_folder, db_postgresql=True)
    for attempt in (app.test_connection, lambda: app.backup(str(tmp_path / "work"))):
        with pytest.raises(seerr.DatabaseLoginRequiredError) as exc:
            attempt()
        assert str(exc.value) == "seerr: Seerr uses PostgreSQL: add its database login."
        assert exc.value.needs_database
    assert pg.calls == []


def test_test_connection_checks_the_database_and_shows_its_settings(pg_folder, api, pg):
    app = seerr_app(pg_folder, **DB)
    assert app.test_connection() == "seerr 3.5.2 reachable, data folder OK, its PostgreSQL 17 database readable"
    assert app.card_info == {"database": "postgresql"}
    assert pg.calls[0] == ("check_readable", "seerr", "seerr")
    # The owner account and the counts, read with the server's own client.
    assert pg.calls[1][0] == "query" and 'LEFT JOIN ONLY public."user" AS u ON u.id = 1' in pg.calls[1][1]


def test_seerr_on_sqlite_doesnt_use_the_database_settings(folder, server, pg):
    app = seerr_app(folder, **{**DB, "db_postgresql": False})
    assert app.test_connection() == ("seerr 3.5.1 reachable, data folder OK; it keeps its data in SQLite, so the "
                                     "database settings aren't used")
    assert pg.calls == []


@pytest.mark.parametrize("change, says", [
    ({"tables": {"Movies", "Config"}}, "this database isn't Seerr's: enter Seerr's database."),
    ({"role": None}, "this database isn't Seerr's: enter Seerr's database."),
    ({"login": ("postgres", True)},
     "enter Seerr's own database login, seerr, which owns its tables: Backuparr reads the database with no other."),
    *(({"data": data(**change)}, "this database isn't the one this Seerr uses now: check the database's host and name.")
      for change in ({"email": "admin@other.local"}, {"created": str(CREATED_MS + 1)},
                     {"id": None, "email": None, "created": None}, {"media": "3"}, {"requests": "1"},
                     # #332's review: what the media and request totals miss.
                     {"users": "2"}, {"pending": "0", "approved": "2"}, {"declined": "1"}, {"issues": "3"},
                     {"open_issues": "2"})),
])
def test_another_database_or_login_is_refused_before_any_backup(pg_folder, api, pg, tmp_path, change, says):
    for name, value in change.items():
        setattr(pg, name, value)
    app = seerr_app(pg_folder, **DB)
    for attempt in (app.test_connection, lambda: app.backup(str(tmp_path / "work"))):
        with pytest.raises(SeerrError) as exc:
            attempt()
        assert str(exc.value) == f"seerr: {says}"
    assert not any(call[0] == "dump" for call in pg.calls)


def test_counts_that_change_while_theyre_read_match_the_answer_after(pg_folder, api, pg):
    # The version check's answer, then the one before the database is read, then the one after.
    answers = iter([4, 3, 4])
    api.routes["GET /api/v1/settings/about"] = lambda: (200, {"version": "3.5.2", "totalMediaItems": next(answers, 4),
                                                              "totalRequests": 2})
    seerr_app(pg_folder, **DB).test_connection()


def test_an_owner_email_stored_with_capitals_is_seerrs_own(pg_folder, api, pg):
    """#332's review: Seerr lowercases emails as it reads them."""
    pg.data = data(email="Admin@Lab.Local")
    seerr_app(pg_folder, **DB).test_connection()


def test_the_superuser_login_of_seerrs_own_compose_file_is_its_own(pg_folder, api, pg):
    """Seerr's compose.postgres.yaml makes POSTGRES_USER, a superuser, Seerr's
    login: it owns the tables, so it's Seerr's own."""
    pg.role, pg.login = ("seerr", True), ("seerr", True)
    seerr_app(pg_folder, **DB).test_connection()


def test_the_backup_holds_seerrs_settings_the_dump_and_the_versions(pg_folder, api, pg, tmp_path):
    archive = make_archive(seerr_app(pg_folder, **DB), tmp_path)
    with zipfile.ZipFile(archive) as zf:
        assert sorted(zf.namelist()) == [postgres.INFO_NAME, postgres.DUMP_NAME, seerr.OWN_BACKUP]
        assert zf.read(postgres.DUMP_NAME) == b"PGDMP fake"
        assert json.loads(zf.read(postgres.INFO_NAME)) == {"server_version": "17.12", "client_version": "17.12"}
        with zipfile.ZipFile(zf.open(seerr.OWN_BACKUP)) as own:
            assert sorted(own.namelist()) == [seerr.MANIFEST, seerr.SETTINGS]
            assert json.loads(own.read(seerr.SETTINGS))["clientId"] == CLIENT_ID
            assert json.loads(own.read(seerr.MANIFEST)) == {"seerr_version": "3.5.2", "client_id": CLIENT_ID}
    assert manifest_backfill.read_version("seerr", archive) == "3.5.2"


def test_a_stale_sqlite_file_in_a_postgresql_seerrs_folder_is_left_out(folder, api, pg, tmp_path):
    """A Seerr moved to PostgreSQL keeps its old db.sqlite3: with the switch
    on, it isn't backed up."""
    with zipfile.ZipFile(make_archive(seerr_app(folder, **DB), tmp_path)) as zf:
        assert seerr.DATABASE not in zf.namelist() and postgres.DUMP_NAME in zf.namelist()


@pytest.mark.archive_check
def test_the_archive_check_reads_the_settings_and_the_dump(pg_folder, api, pg, tmp_path, monkeypatch):
    checked = []
    monkeypatch.setattr(postgres, "check_dump", lambda label, settings, major, path: checked.append(major))
    archive_check.check("seerr", make_archive(seerr_app(pg_folder, **DB), tmp_path))
    assert checked == [17]


@pytest.mark.archive_check
def test_the_archive_check_refuses_seerrs_settings_without_its_manifest(tmp_path, monkeypatch):
    monkeypatch.setattr(postgres, "check_dump", lambda *args: None)
    archive = tmp_path / "seerr_20261206_030000.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        with zf.open(seerr.OWN_BACKUP, "w") as own_file, zipfile.ZipFile(own_file, "w") as own:
            own.writestr(seerr.SETTINGS, settings())
        zf.writestr(postgres.DUMP_NAME, b"PGDMP fake")
        zf.writestr(postgres.INFO_NAME, json.dumps({"server_version": "17.12", "client_version": "17.12"}))
    with pytest.raises(archive_check.ArchiveCheckError, match="backuparr-seerr.json is missing"):
        archive_check.check("seerr", str(archive))


# --- Restores -------------------------------------------------------------------

@pytest.fixture
def archive(pg_folder, api, pg, tmp_path):
    """A PostgreSQL backup, then settings changed since, and Seerr stopped."""
    path = make_archive(seerr_app(pg_folder, **DB), tmp_path)
    (pg_folder / "settings.json").write_text(settings(title="Changed since"))
    stop_seerr(api)
    pg.calls.clear()
    return path


def title(folder):
    return json.loads((folder / "settings.json").read_text())["main"]["applicationTitle"]


def restore(folder, archive, tmp_path, check="postgresql", **options_and_fields):
    """restore_app()'s result and message for Seerr's card (DB) with fields
    changed; elsewhere is passed as the restore's option."""
    elsewhere = options_and_fields.pop("elsewhere", False)
    cfg = {"url": "http://seerr:5055", "api_key": KEY, "data_dir": str(folder), **DB, **options_and_fields}
    work = tmp_path / "restore"
    work.mkdir(exist_ok=True)
    result = restore_actions.restore_app("seerr", cfg, str(work), archive, check={"database": check},
                                         elsewhere=elsewhere)
    return result, restore_actions.restore_message("seerr", result)


def test_the_database_is_restored_then_the_settings(pg_folder, archive, pg, tmp_path):
    written = []
    pg.on_restore = lambda: written.append(title(pg_folder))
    result, message = restore(pg_folder, archive, tmp_path)
    assert [call[0] for call in pg.calls] == ["check_restore", "restore"]
    assert pg.calls[0] == ("check_restore", "seerr", "secret")
    assert written == ["Changed since"] and title(pg_folder) == "Seerr"
    assert result["database"] and result["settings"] == "restored" and not result["attention"]
    assert message == "seerr restore complete, its database and settings restored: start Seerr again to load them"
    assert restore_actions.restore_step("seerr", postgresql=True) == "restoring seerr's database first, then its settings"


def test_a_running_seerr_is_refused_before_anything_changes(pg_folder, archive, api, pg, tmp_path):
    api.routes["GET /api/v1/status"] = (200, {"version": "3.5.2"})
    with pytest.raises(SeerrError) as exc:
        restore(pg_folder, archive, tmp_path)
    assert str(exc.value) == "seerr: stop Seerr before restoring - it's still answering at seerr:5055"
    assert pg.calls == [] and title(pg_folder) == "Changed since"


def test_settings_that_cant_be_written_are_refused_before_the_database(pg_folder, archive, pg, tmp_path, monkeypatch):
    locked = str(pg_folder / "settings.json")
    monkeypatch.setattr(seerr.os, "access", lambda path, mode: not (path == locked and mode == os.W_OK))
    with pytest.raises(SeerrError, match="aren't writable - mount the data folder read-write"):
        restore(pg_folder, archive, tmp_path)
    assert pg.calls == []


def test_a_settings_link_is_refused_before_the_database(pg_folder, archive, pg, tmp_path):
    outside = tmp_path / "backuparr-config.json"
    outside.write_text("Backuparr's own")
    os.remove(pg_folder / "settings.json")
    os.symlink(outside, pg_folder / "settings.json")
    with pytest.raises(SeerrError, match="settings.json in .* is a link"):
        restore(pg_folder, archive, tmp_path)
    assert pg.calls == [] and outside.read_text() == "Backuparr's own"


def test_settings_that_fail_once_the_database_is_restored_say_so(pg_folder, archive, pg, tmp_path, monkeypatch):
    def full(*args, **kwargs):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(seerr.mounted, "copy_in_place", full)
    result, message = restore(pg_folder, archive, tmp_path)
    assert [call[0] for call in pg.calls] == ["check_restore", "restore"]
    assert result["settings"] == "upload_failed" and result["attention"]
    assert message.startswith("seerr database restored, but its settings couldn't be restored (")
    assert message.endswith("), so they were left as they were: start Seerr again")
    assert title(pg_folder) == "Changed since"


def test_settings_that_a_restore_damaged_are_replaced_by_the_next_one(pg_folder, archive, pg, tmp_path, monkeypatch):
    # As "may be damaged: restore again before starting Seerr" says to.
    whole = (pg_folder / "settings.json").read_bytes()
    (pg_folder / "settings.json").write_bytes(whole[:len(whole) // 2])
    result, _message = restore(pg_folder, archive, tmp_path)
    assert result["settings"] == "restored" and title(pg_folder) == "Seerr"

    (pg_folder / "settings.json").write_bytes(b"")

    def full(*args, **kwargs):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(seerr.mounted, "copy_in_place", full)
    _result, message = restore(pg_folder, archive, tmp_path)
    assert message.endswith("and may be damaged: restore again before starting Seerr")  # not "left as they were"


def test_settings_arent_written_once_seerr_answers_again(pg_folder, archive, api, pg, tmp_path):
    """#332's review: Seerr started during a long restore would keep its old
    settings and write them back."""
    pg.on_restore = lambda: api.routes.__setitem__("GET /api/v1/status", (200, {"version": "3.5.2"}))
    result, message = restore(pg_folder, archive, tmp_path)
    assert [call[0] for call in pg.calls] == ["check_restore", "restore"]
    assert result["settings"] == "app_running" and result["attention"] and title(pg_folder) == "Changed since"
    assert message == ("seerr database restored, but Seerr may have started again before its settings were written, "
                       "so they were left as they were: stop Seerr and restore again")


def test_settings_arent_written_while_seerr_starts(pg_folder, archive, pg, tmp_path):
    """#332's second review: a Seerr starting reads settings.json before it
    answers, but holds a session on its database while it opens it."""
    pg.sessions_after = 1
    result, message = restore(pg_folder, archive, tmp_path)
    assert result["settings"] == "app_running" and title(pg_folder) == "Changed since"
    assert "may have started again" in message


def test_a_session_still_listed_after_the_restore_is_read_again(pg_folder, archive, pg, tmp_path):
    """#332's third review: the restore's own sessions can be listed for a
    moment after they close."""
    pg.sessions_after = [1, 0]
    result, _message = restore(pg_folder, archive, tmp_path)
    assert result["settings"] == "restored" and title(pg_folder) == "Seerr"


def test_a_seerr_that_times_out_is_never_taken_as_stopped(pg_folder, archive, api, pg, tmp_path):
    """#332's second review: a busy or hung Seerr still runs, and on
    PostgreSQL no session shows it (a paused Seerr in the probe)."""
    import requests
    api.routes["GET /api/v1/status"] = (0, requests.ReadTimeout("read timed out"))
    with pytest.raises(SeerrError) as exc:
        restore(pg_folder, archive, tmp_path)
    assert str(exc.value) == ("seerr: Seerr gave no clear answer in 3 tries, so Backuparr can't tell it's stopped: "
                              "stop it, then restore again.")
    assert pg.calls == [] and title(pg_folder) == "Changed since"
    assert len([r for r in api.sent if r.path_url == "/api/v1/status"]) == seerr._STATUS_TRIES


@pytest.mark.parametrize("answer", ["429", "tls", "redirect"])
def test_an_answer_that_isnt_seerrs_is_never_taken_as_stopped(pg_folder, archive, api, pg, tmp_path, answer):
    """#332's fourth review: a proxy's 429, a TLS error or a redirect to
    another host comes from something in front of a Seerr that may run."""
    import requests
    from apps.servarr import UnsafeRedirectError
    api.routes["GET /api/v1/status"] = {
        "429": (429, {}), "tls": (0, requests.exceptions.SSLError("certificate verify failed")),
        "redirect": (0, UnsafeRedirectError("redirected to another host"))}[answer]
    with pytest.raises(SeerrError, match="can't tell it's stopped"):
        restore(pg_folder, archive, tmp_path)
    assert pg.calls == [] and title(pg_folder) == "Changed since"
    assert len([r for r in api.sent if r.path_url == "/api/v1/status"]) == seerr._STATUS_TRIES


def test_a_connect_timeout_once_is_asked_again(pg_folder, archive, api, pg, tmp_path):
    """#332's fourth review: lost packets to a running Seerr aren't a stopped
    one; only a connection that never opens on every try is."""
    import requests
    answers = iter([(0, requests.ConnectTimeout("connect timed out")), (200, {"version": "3.5.2"})])
    api.routes["GET /api/v1/status"] = lambda: next(answers)
    with pytest.raises(SeerrError, match="it's still answering"):
        restore(pg_folder, archive, tmp_path)
    assert pg.calls == []


def test_a_timeout_after_the_database_leaves_the_settings(pg_folder, archive, api, pg, tmp_path):
    import requests
    pg.on_restore = lambda: api.routes.__setitem__("GET /api/v1/status", (0, requests.ReadTimeout("timed out")))
    result, _message = restore(pg_folder, archive, tmp_path)
    assert result["settings"] == "app_running" and title(pg_folder) == "Changed since"


def test_settings_that_cant_be_written_are_put_back(pg_folder, archive, pg, tmp_path, monkeypatch):
    """#332's second review: settings.json is emptied before it's written,
    so a failed write puts Seerr's own back, and says when it couldn't."""
    original = (pg_folder / "settings.json").read_bytes()

    def full(*args, **kwargs):
        with open(pg_folder / "settings.json", "wb"):
            pass  # emptied, as write_in_place does first
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(seerr.mounted, "copy_in_place", full)
    result, message = restore(pg_folder, archive, tmp_path)
    assert result["settings"] == "upload_failed" and (pg_folder / "settings.json").read_bytes() == original
    assert message.endswith("so they were left as they were: start Seerr again")

    def broken(*args, **kwargs):
        raise OSError(5, "Input/output error")

    monkeypatch.setattr(seerr.mounted, "copy_in_place", full)
    monkeypatch.setattr(seerr.mounted, "write_in_place", broken)
    result, message = restore(pg_folder, archive, tmp_path)
    assert result["settings"] == "damaged" and result["attention"]
    assert message.startswith("seerr database restored, but its settings couldn't be written (")
    assert message.endswith("and may be damaged: restore again before starting Seerr")

    # #332's fourth review: a link with the same bytes, which the writes refuse, isn't Seerr's file.
    (pg_folder / "settings.json").write_bytes(original)

    def linked(*args, **kwargs):
        copy = tmp_path / "same-bytes.json"
        copy.write_bytes(original)
        os.remove(pg_folder / "settings.json")
        os.symlink(copy, pg_folder / "settings.json")
        raise OSError(40, "Too many levels of symbolic links")

    monkeypatch.setattr(seerr.mounted, "copy_in_place", linked)
    result, _message = restore(pg_folder, archive, tmp_path)
    assert result["settings"] == "damaged"
    os.remove(pg_folder / "settings.json")

    # #332's third review: refused before the file was touched, it's still Seerr's own.
    (pg_folder / "settings.json").write_bytes(original)
    monkeypatch.setattr(seerr.mounted, "copy_in_place", broken)
    result, message = restore(pg_folder, archive, tmp_path)
    assert result["settings"] == "upload_failed" and (pg_folder / "settings.json").read_bytes() == original
    assert message.endswith("so they were left as they were: start Seerr again")


def test_the_restore_tabs_check_reads_the_database_seerr_uses(pg_folder, api, pg):
    """#332's review: on PostgreSQL a running Seerr may hold no session, so
    the check made while it runs proves its database is the one restored."""
    seerr_app(pg_folder, **DB).check_restore_target()
    assert pg.calls[0] == ("check_readable", "seerr", "seerr")
    pg.data = data(users="9")
    with pytest.raises(SeerrError, match="this database isn't the one this Seerr uses now"):
        seerr_app(pg_folder, **DB).check_restore_target()


def test_a_postgresql_backup_onto_seerr_on_sqlite_is_refused(pg_folder, archive, pg, tmp_path):
    with pytest.raises(Exception, match="this backup holds a PostgreSQL database and Seerr now uses SQLite."):
        restore(pg_folder, archive, tmp_path, check="sqlite", db_postgresql=False)
    app = seerr_app(pg_folder, **{**DB, "db_postgresql": False})
    with pytest.raises(SeerrError, match="this backup holds a PostgreSQL database and Seerr now uses SQLite."):
        app.restore_with_database(archive, str(tmp_path / "w"), None)
    assert pg.calls == []


def test_a_sqlite_backup_onto_seerr_on_postgresql_is_refused(folder, server, pg, tmp_path):
    archive = str(tmp_path / "seerr_20261206_030000.zip")
    backup.zip_dir(seerr_app(folder).backup(str(tmp_path / "work")), archive)
    stop_seerr(server)
    before = (folder / "db/db.sqlite3").read_bytes()
    with pytest.raises(SeerrError) as exc:
        restore(folder, archive, tmp_path)
    assert str(exc.value) == "seerr: this backup holds a SQLite database and Seerr now uses PostgreSQL."
    assert (folder / "db/db.sqlite3").read_bytes() == before and pg.calls == []


def test_settings_with_more_than_seerrs_files_are_refused_before_the_database(pg_folder, archive, pg, tmp_path):
    tampered = tmp_path / "seerr_20261206_040000.zip"
    with zipfile.ZipFile(archive) as source, zipfile.ZipFile(tampered, "w") as zf:
        for name in source.namelist():
            if name != seerr.OWN_BACKUP:
                zf.writestr(name, source.read(name))
        with zf.open(seerr.OWN_BACKUP, "w") as own_file, zipfile.ZipFile(own_file, "w") as own:
            own.writestr(seerr.SETTINGS, settings())
            own.writestr(seerr.MANIFEST, "{}")
            own.writestr("../escape.json", "{}")
    with pytest.raises(SeerrError, match="unexpected contents in the backup's settings: '../escape.json'"):
        restore(pg_folder, str(tampered), tmp_path)
    assert pg.calls == [] and not (tmp_path / "escape.json").exists()


def test_a_restore_to_a_different_target_restores_the_settings_too(pg_folder, archive, pg, tmp_path):
    """Seerr's database settings are only ever environment variables, never
    in settings.json: they can't point another Seerr at this database."""
    result, _message = restore(pg_folder, archive, tmp_path, elsewhere=True)
    assert result["settings"] == "restored" and title(pg_folder) == "Seerr"


def test_the_restore_tabs_check_reads_the_switch(folder):
    assert seerr_app(folder, **DB).database_type() == "postgresql"
    assert seerr_app(folder).database_type() == "sqlite"
    assert restore_version.stopped_for_restore("seerr", "seerr_20261206_030000.zip")


# --- A backup's recorded version (#332's second review) --------------------------

def postgres_folder(work_dir, own_name, own_members):
    """What backup_with_database returns: the app's own zip, the dump and the
    versions' file."""
    folder = os.path.join(work_dir, "postgresql-backup")
    os.makedirs(folder)
    with zipfile.ZipFile(os.path.join(folder, own_name), "w") as own:
        for name, data in own_members.items():
            own.writestr(name, data)
    with open(os.path.join(folder, postgres.DUMP_NAME), "wb") as f:
        f.write(b"PGDMP fake")
    with open(os.path.join(folder, postgres.INFO_NAME), "w") as f:
        json.dump({"server_version": "17.12", "client_version": "17.12"}, f)
    return folder


@pytest.mark.parametrize("app, own_name, own_members, version", [
    ("seerr", seerr.OWN_BACKUP, {seerr.SETTINGS: "{}", seerr.MANIFEST: json.dumps({"seerr_version": "3.5.2"})},
     "3.5.2"),
    # Bazarr's own backup carries no version: the run fails before uploading it.
    ("bazarr", "bazarr_backup_v1.6.2.zip", {"config.yaml": "auth: {}\n"}, None),
])
def test_a_postgresql_backup_takes_its_version_from_the_archive(monkeypatch, app, own_name, own_members, version):
    """A run records no version when the app can't say after the backup, and
    a PostgreSQL backup is only restored with one: the archive's then, or
    the run fails before uploading one that could never be restored."""
    import requests

    class Fake:
        def backup(self, work_dir):
            return postgres_folder(work_dir, own_name, own_members)

        def app_version(self):
            raise requests.ConnectionError("gone for a moment")

    uploaded, recorded = [], {}
    monkeypatch.setattr(backup, "enabled_apps", lambda cfg: [app])
    monkeypatch.setattr(backup, "enabled_destinations", lambda cfg: ["local"])
    monkeypatch.setattr(backup.destination_util, "sync", lambda cfg: None)
    monkeypatch.setattr(backup.destination_util, "remote_root", lambda dest_id, cfg: "/dest")
    monkeypatch.setattr(backup, "build_app", lambda name, cfg: Fake())
    monkeypatch.setattr(rclone_util, "copyto", lambda src, dst: uploaded.append(dst))
    monkeypatch.setattr(backup, "apply_retention", lambda *args, **kwargs: None)
    monkeypatch.setattr(backup.manifest, "record", lambda name, file, dests, **values: recorded.update(values))
    ok, failed = backup.run_backup({"apps": {app: {}}, "destinations": {"local": {}}})
    if version:
        assert ok == [app] and recorded["app_version"] == version and recorded["postgresql"]
    else:
        assert ok == [] and uploaded == [] and not recorded
        assert failed == [f"{app}: couldn't read Bazarr's version, and a PostgreSQL backup is only restored with it, "
                          "so this one isn't uploaded: the next run tries again."]
