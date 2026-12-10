"""Vaultwarden on PostgreSQL (#301): Test connection, the backup run and the
restore against a fake Vaultwarden, with apps/postgres.py's calls stood in
for (tests/test_postgres.py and tests/test_postgres_server.py cover those).
Vaultwarden's API doesn't say which database it uses, so the card's switch
does; on PostgreSQL its data folder holds no database, and the database is
proved its own through /alive, which runs SELECT 1 on one of its
connections (#301's probe, 1.37.5)."""
import io
import json
import os
import shutil
import time
import types
import zipfile
import zlib

import pytest
import requests

from apps import postgres, vaultwarden
from apps.vaultwarden import VaultwardenError
from backups import archive_check, backup, manifest_backfill, restore_actions, restore_version
import test_driver_vaultwarden
from test_driver_vaultwarden import RSA_KEY, stop

# test_driver_vaultwarden's fixtures: a stopped Vaultwarden's /data, and the
# Vaultwarden answering /api/version and /alive.
folder = test_driver_vaultwarden.folder
server = test_driver_vaultwarden.server

DB = {"db_postgresql": True, "db_host": "postgres", "db_port": "5432", "db_name": "vaultwarden",
      "db_username": "vaultwarden", "db_password": "secret"}
FILES = ["attachments/cipher-1/file-1", "config.json", "rsa_key.pem", "sends/send-1/file-2"]


@pytest.fixture
def pg_folder(folder):
    """A Vaultwarden on PostgreSQL's /data: no database."""
    os.remove(folder / "db.sqlite3")
    return folder


class FakePostgres:
    """Stands in for apps.postgres's calls the driver makes."""

    def __init__(self, server):
        self.server = server
        self.tables = {"users", "ciphers", "devices", "organizations", "__diesel_schema_migrations", "sends"}
        self.role, self.login = ("vaultwarden", False), ("vaultwarden", False)
        self.calls = []
        self.on_restore = None
        # The right-database check: Vaultwarden's sessions that ran SELECT 1
        # since the clock was read (a count, or the counts in turn), whether
        # PostgreSQL tracks them, and Vaultwarden's tables in another schema.
        self.alive_sessions = 1
        self.tracking = "on"
        self.other_schema = "0"
        # The database's attachments (cipher, file id): the folder's file.
        self.attachment_rows = [["cipher-1", "file-1"]]
        # Other sessions on the database once it's restored (a Vaultwarden starting).
        self.sessions_after = 0
        server.routes["GET /alive"] = self.alive

    def alive(self):
        self.calls.append(("alive",))
        return 200, "2026-12-09T22:40:33Z"

    def check_readable(self, label, settings):
        self.calls.append(("check_readable", settings.database, settings.username))
        return 17

    def table_names(self, label, settings, major):
        return set(self.tables)

    def app_role(self, label, settings, major):
        return self.role

    def login_role(self, label, settings, major):
        return self.login

    def query(self, label, settings, sql, *, major=None, options=()):
        sql = " ".join(sql.split())
        if "clock_timestamp())" in sql and "pg_stat_activity" not in sql:
            self.calls.append(("clock",))
            return [["1765320033.25"]]
        if "pg_stat_activity" in sql:
            self.calls.append(("sessions", sql))
            found = self.alive_sessions.pop(0) if isinstance(self.alive_sessions, list) else self.alive_sessions
            return [[str(found), self.tracking]]
        if "nspname <> 'public'" in sql:
            self.calls.append(("other_schema",))
            return [[self.other_schema]]
        if "public.attachments" in sql:
            self.calls.append(("attachments", sql))
            return [list(row) for row in self.attachment_rows]
        raise AssertionError(f"unexpected query: {sql}")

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
def pg(monkeypatch, server):
    fake = FakePostgres(server)
    monkeypatch.setattr(postgres, "_SESSIONS_WAIT_S", 0)
    monkeypatch.setattr(vaultwarden, "_ALIVE_WAIT_S", 0)
    for name in ("check_readable", "table_names", "app_role", "login_role", "query", "dump", "dump_contents",
                 "check_restore", "restore", "other_sessions"):
        monkeypatch.setattr(postgres, name, getattr(fake, name))
    return fake


def vw_app(folder, **fields):
    return backup.build_app("vaultwarden", {"url": "http://vaultwarden", "api_key": "", "data_dir": str(folder),
                                            **fields})


def make_archive(app, tmp_path):
    archive = str(tmp_path / "vaultwarden_20261209_030000.zip")
    backup.zip_dir(app.backup(str(tmp_path / "work")), archive)
    return archive


def steps(pg):
    return [call[0] for call in pg.calls]


# --- Test connection and backups ------------------------------------------------

def test_without_a_database_login_test_connection_and_backups_ask_for_one(pg_folder, server, pg, tmp_path):
    app = vw_app(pg_folder, db_postgresql=True)
    for attempt in (app.test_connection, lambda: app.backup(str(tmp_path / "work"))):
        with pytest.raises(vaultwarden.DatabaseLoginRequiredError) as exc:
            attempt()
        assert str(exc.value) == "vaultwarden: Vaultwarden uses PostgreSQL: add its database login."
        assert exc.value.needs_database
    assert pg.calls == []


def test_with_the_switch_off_a_folder_without_sqlite_says_to_turn_it_on(pg_folder, server, pg):
    with pytest.raises(VaultwardenError, match="if it uses PostgreSQL, turn on Vaultwarden uses PostgreSQL and add its "
                                               r"database login \(MySQL isn't supported\)"):
        vw_app(pg_folder).test_connection()


def test_test_connection_proves_the_database_through_alive(pg_folder, server, pg):
    app = vw_app(pg_folder, **DB)
    assert app.test_connection() == ("vaultwarden 1.37.5 reachable, data folder OK, its PostgreSQL 17 database "
                                     "readable")
    assert app.card_info == {"database": "postgresql"}
    assert pg.calls[0] == ("check_readable", "vaultwarden", "vaultwarden")
    # The server's clock, then /alive, then the sessions that ran SELECT 1 since.
    assert steps(pg)[1:] == ["clock", "alive", "sessions", "attachments"]
    sql = pg.calls[3][1]
    assert "btrim(query, E' \\t\\r\\n;') = 'SELECT 1'" in sql and "query_start >= to_timestamp(1765320033.25)" in sql
    assert "application_name IS DISTINCT FROM 'backuparr'" in sql and "pid <> pg_backend_pid()" in sql


def test_vaultwarden_on_sqlite_doesnt_use_the_database_settings(folder, server, pg):
    app = vw_app(folder, **{**DB, "db_postgresql": False})
    assert app.test_connection() == ("vaultwarden 1.37.5 reachable, data folder OK; it keeps its data in SQLite, so "
                                     "the database settings aren't used")
    assert pg.calls == []


@pytest.mark.parametrize("change, says", [
    ({"tables": {"Movies", "Config"}}, "this database isn't Vaultwarden's: enter Vaultwarden's database."),
    ({"tables": set(), "other_schema": "1"},
     "Vaultwarden's tables aren't in the public schema, the only one Backuparr supports."),
    ({"role": None}, "this database isn't Vaultwarden's: enter Vaultwarden's database."),
    ({"login": ("postgres", True)}, "enter Vaultwarden's own database login, vaultwarden, which owns its tables: "
                                    "Backuparr reads the database with no other."),
    # An old copy, another Vaultwarden's database, or one on SQLite or MySQL.
    ({"alive_sessions": 0}, "this database isn't the one this Vaultwarden uses now: check the database's host and "
                            "name."),
    ({"tracking": "off"}, "PostgreSQL's track_activities is off, so Backuparr can't tell this is the database "
                          "Vaultwarden uses: turn it on."),
])
def test_another_database_or_login_is_refused_before_any_backup(pg_folder, server, pg, tmp_path, change, says):
    for name, value in change.items():
        setattr(pg, name, value)
    app = vw_app(pg_folder, **DB)
    for attempt in (app.test_connection, lambda: app.backup(str(tmp_path / "work"))):
        with pytest.raises(VaultwardenError) as exc:
            attempt()
        assert str(exc.value) == f"vaultwarden: {says}"
    assert "dump" not in steps(pg)


def test_the_check_asks_alive_again_before_refusing(pg_folder, server, pg, monkeypatch):
    """#301's review: Vaultwarden's pool hands /alive's connection to the next
    request first, so a busy Vaultwarden is asked again a little later."""
    waits = []
    monkeypatch.setattr(vaultwarden, "time", types.SimpleNamespace(sleep=waits.append, localtime=time.localtime))
    monkeypatch.setattr(vaultwarden, "_ALIVE_WAIT_S", 2)
    pg.alive_sessions = [0, 0, 1]
    vw_app(pg_folder, **DB).test_connection()
    assert steps(pg).count("alive") == vaultwarden._ALIVE_TRIES and waits == [2, 2]
    pg.calls.clear()
    pg.alive_sessions = 0
    with pytest.raises(VaultwardenError, match="isn't the one this Vaultwarden uses now"):
        vw_app(pg_folder, **DB).test_connection()
    assert steps(pg).count("alive") == vaultwarden._ALIVE_TRIES


def test_vaultwarden_not_answering_is_reported(pg_folder, server, pg):
    stop(server)
    with pytest.raises(Exception, match="502"):
        vw_app(pg_folder, **DB)._prove_its_own(None, 17)


def test_the_superuser_login_of_the_postgres_image_is_its_own(pg_folder, server, pg):
    """A compose file's POSTGRES_USER, a superuser, as Vaultwarden's login: it
    owns the tables, so it's Vaultwarden's own (#301's probe on 19)."""
    pg.role, pg.login = ("vaultwarden", True), ("vaultwarden", True)
    vw_app(pg_folder, **DB).test_connection()


def test_the_backup_holds_vaultwardens_files_the_dump_and_the_versions(pg_folder, server, pg, tmp_path):
    archive = make_archive(vw_app(pg_folder, **DB), tmp_path)
    with zipfile.ZipFile(archive) as zf:
        assert sorted(zf.namelist()) == [postgres.INFO_NAME, postgres.DUMP_NAME, vaultwarden.OWN_BACKUP]
        assert zf.read(postgres.DUMP_NAME) == b"PGDMP fake"
        assert json.loads(zf.read(postgres.INFO_NAME)) == {"server_version": "17.12", "client_version": "17.12"}
        with zipfile.ZipFile(zf.open(vaultwarden.OWN_BACKUP)) as own:
            # No icon cache or tmp, as on SQLite.
            assert sorted(own.namelist()) == sorted([vaultwarden.MANIFEST, *FILES])
            assert own.read("rsa_key.pem").decode() == RSA_KEY
            assert json.loads(own.read(vaultwarden.MANIFEST)) == {"vaultwarden_version": "1.37.5"}
            # Encrypted by Vaultwarden's clients already: stored as they are.
            assert own.getinfo("attachments/cipher-1/file-1").compress_type == zipfile.ZIP_STORED
    assert manifest_backfill.read_version("vaultwarden", archive) == "1.37.5"
    # The check before the dump, then the dump.
    assert steps(pg)[-1] == "dump" and "sessions" in steps(pg)


@pytest.mark.parametrize("left", [[], ["attachments"]])
def test_a_folder_without_vaultwardens_key_or_tmp_folder_is_refused_on_postgresql(tmp_path, server, pg, left):
    """#301's review: an empty or wrong mount would pass, as no database file
    shows it. Vaultwarden makes rsa_key.pem and tmp/ at every start."""
    folder = tmp_path / "mount"
    folder.mkdir()
    for name in left:
        (folder / name).mkdir()
    app = vw_app(folder, **DB)
    for attempt in (app.test_connection, lambda: app.backup(str(tmp_path / "work"))):
        with pytest.raises(VaultwardenError, match="doesn't look like Vaultwarden's data folder"):
            attempt()
    assert pg.calls == []
    (folder / "tmp").mkdir()
    app.test_connection()


@pytest.mark.parametrize("postgresql", [True, False])
def test_a_file_swapped_for_a_link_while_backing_up_is_left_out(folder, server, pg, tmp_path, postgresql, caplog):
    """#301's review: a file listed for the backup, then swapped for a link
    (a compromised Vaultwarden), never takes Backuparr's own files in."""
    secret = tmp_path / "backuparr-secret"
    secret.write_text("Backuparr's own")
    app = vw_app(folder, **(DB if postgresql else {}))
    listed = app._files()

    def swapped():
        os.remove(folder / "attachments/cipher-1/file-1")
        os.symlink(secret, folder / "attachments/cipher-1/file-1")
        return listed
    app._files = swapped
    archive = make_archive(app, tmp_path)
    with zipfile.ZipFile(archive) as zf:
        names = zf.namelist()
        if postgresql:
            with zipfile.ZipFile(zf.open(vaultwarden.OWN_BACKUP)) as own:
                names = own.namelist()
        assert "attachments/cipher-1/file-1" not in names and "rsa_key.pem" in names
    assert "left out attachments/cipher-1/file-1" in caplog.text


def test_a_stale_sqlite_file_in_a_postgresql_vaultwardens_folder_is_left_out(folder, server, pg, tmp_path):
    """A Vaultwarden moved to PostgreSQL keeps its old db.sqlite3: with the
    switch on, it isn't backed up."""
    with zipfile.ZipFile(make_archive(vw_app(folder, **DB), tmp_path)) as zf:
        assert vaultwarden.DATABASE not in zf.namelist() and postgres.DUMP_NAME in zf.namelist()
        with zipfile.ZipFile(zf.open(vaultwarden.OWN_BACKUP)) as own:
            assert vaultwarden.DATABASE not in own.namelist()


@pytest.mark.archive_check
def test_the_archive_check_reads_the_files_and_the_dump(pg_folder, server, pg, tmp_path, monkeypatch):
    checked = []
    monkeypatch.setattr(postgres, "check_dump", lambda label, settings, major, path: checked.append(major))
    archive_check.check("vaultwarden", make_archive(vw_app(pg_folder, **DB), tmp_path))
    assert checked == [17]


@pytest.mark.archive_check
def test_the_archive_check_refuses_vaultwardens_files_without_its_manifest(tmp_path, monkeypatch):
    monkeypatch.setattr(postgres, "check_dump", lambda *args: None)
    archive = tmp_path / "vaultwarden_20261209_030000.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        with zf.open(vaultwarden.OWN_BACKUP, "w") as own_file, zipfile.ZipFile(own_file, "w") as own:
            own.writestr("rsa_key.pem", RSA_KEY)
        zf.writestr(postgres.DUMP_NAME, b"PGDMP fake")
        zf.writestr(postgres.INFO_NAME, json.dumps({"server_version": "17.12", "client_version": "17.12"}))
    with pytest.raises(archive_check.ArchiveCheckError, match="backuparr-vaultwarden.json is missing"):
        archive_check.check("vaultwarden", str(archive))


# --- Restores -------------------------------------------------------------------

@pytest.fixture
def archive(pg_folder, server, pg, tmp_path):
    """A PostgreSQL backup, then files changed since, and Vaultwarden stopped."""
    path = make_archive(vw_app(pg_folder, **DB), tmp_path)
    (pg_folder / "rsa_key.pem").write_text("changed since")
    (pg_folder / "config.json").write_text(json.dumps({"admin_token": "changed"}))
    (pg_folder / "attachments/cipher-1/file-1").write_bytes(b"changed")
    (pg_folder / "attachments/cipher-1/added-since").write_bytes(b"added since")
    stop(server)
    pg.calls.clear()
    return path


def restored(folder):
    """Whether the folder holds the backup's files again."""
    return ((folder / "rsa_key.pem").read_text() == RSA_KEY
            and (folder / "attachments/cipher-1/file-1").read_bytes() == b"attachment")


def restore(folder, archive, tmp_path, check="postgresql", **options_and_fields):
    """restore_app()'s result and message for Vaultwarden's card (DB) with
    fields changed; elsewhere is passed as the restore's option."""
    elsewhere = options_and_fields.pop("elsewhere", False)
    cfg = {"url": "http://vaultwarden", "api_key": "", "data_dir": str(folder), **DB, **options_and_fields}
    work = tmp_path / "restore"
    work.mkdir(exist_ok=True)
    result = restore_actions.restore_app("vaultwarden", cfg, str(work), archive, check={"database": check},
                                         elsewhere=elsewhere)
    return result, restore_actions.restore_message("vaultwarden", result)


def test_the_database_is_restored_then_the_files(pg_folder, archive, pg, tmp_path):
    written = []
    pg.on_restore = lambda: written.append((pg_folder / "rsa_key.pem").read_text())
    result, message = restore(pg_folder, archive, tmp_path)
    assert steps(pg) == ["check_restore", "restore"]
    assert pg.calls[0] == ("check_restore", "vaultwarden", "secret")
    assert written == ["changed since"] and restored(pg_folder)
    assert json.loads((pg_folder / "config.json").read_text())["admin_token"] == "secret"
    # Files the backup doesn't have are left, as on SQLite.
    assert (pg_folder / "attachments/cipher-1/added-since").read_bytes() == b"added since"
    assert result["database"] and result["settings"] == "restored" and not result["attention"]
    assert message == ("vaultwarden restore complete, its database and files restored: start Vaultwarden again to "
                       "load them")
    assert (restore_actions.restore_step("vaultwarden", postgresql=True)
            == "restoring vaultwarden's database first, then its files")


def test_a_running_vaultwarden_is_refused_before_anything_changes(pg_folder, archive, server, pg, tmp_path):
    server.routes["GET /alive"] = (200, "2026-12-09T22:40:33Z")
    with pytest.raises(VaultwardenError) as exc:
        restore(pg_folder, archive, tmp_path)
    assert str(exc.value) == ("vaultwarden: stop Vaultwarden before restoring - it's still answering at "
                              "http://vaultwarden")
    assert pg.calls == [] and not restored(pg_folder)


def test_files_that_cant_be_written_are_refused_before_the_database(pg_folder, archive, pg, tmp_path, monkeypatch):
    locked = str(pg_folder / "rsa_key.pem")
    monkeypatch.setattr(vaultwarden.os, "access", lambda path, mode: not (path == locked and mode == os.W_OK))
    with pytest.raises(VaultwardenError, match="can't write .*rsa_key.pem - mount the data folder read-write"):
        restore(pg_folder, archive, tmp_path)
    assert pg.calls == []


def test_a_link_among_the_files_is_refused_before_the_database(pg_folder, archive, pg, tmp_path):
    outside = tmp_path / "backuparr-key.pem"
    outside.write_text("Backuparr's own")
    os.remove(pg_folder / "rsa_key.pem")
    os.symlink(outside, pg_folder / "rsa_key.pem")
    with pytest.raises(VaultwardenError, match="rsa_key.pem in .* is a link"):
        restore(pg_folder, archive, tmp_path)
    assert pg.calls == [] and outside.read_text() == "Backuparr's own"


@pytest.mark.parametrize("failure", [OSError(28, "No space left on device"),
                                     # #301's review: a broken deflate stream, after the database is restored.
                                     zlib.error("Error -3 while decompressing data: invalid stored block lengths")])
def test_files_that_fail_once_the_database_is_restored_say_so(pg_folder, archive, pg, tmp_path, monkeypatch, failure):
    def broken(*args, **kwargs):
        raise failure
    monkeypatch.setattr(vaultwarden.mounted, "write_in_place", broken)
    result, message = restore(pg_folder, archive, tmp_path)
    assert steps(pg) == ["check_restore", "restore"]
    assert result["settings"] == "damaged" and result["attention"]
    assert message.startswith("vaultwarden database restored, but its files couldn't be written (")
    assert message.endswith("and may be damaged: restore again before starting Vaultwarden")


def test_files_arent_written_once_vaultwarden_answers_again(pg_folder, archive, server, pg, tmp_path):
    pg.on_restore = lambda: server.routes.__setitem__("GET /alive", (200, "2026-12-09T22:40:33Z"))
    result, message = restore(pg_folder, archive, tmp_path)
    assert steps(pg) == ["check_restore", "restore"]
    assert result["settings"] == "app_running" and result["attention"] and not restored(pg_folder)
    assert message == ("vaultwarden database restored, but Vaultwarden may have started again before its files were "
                       "written, so they were left as they were: stop Vaultwarden and restore again")


def test_files_arent_written_while_vaultwarden_starts(pg_folder, archive, pg, tmp_path):
    """A Vaultwarden starting runs its migrations on a session of its own
    before it answers."""
    pg.sessions_after = 1
    result, message = restore(pg_folder, archive, tmp_path)
    assert result["settings"] == "app_running" and not restored(pg_folder)
    assert "may have started again" in message


def test_the_restore_tabs_check_proves_the_database_vaultwarden_uses(pg_folder, server, pg):
    """Checked while Vaultwarden still runs: the database a restore will
    replace is the one it uses now."""
    vw_app(pg_folder, **DB).check_restore_target()
    assert steps(pg) == ["check_readable", "clock", "alive", "sessions", "attachments"]
    pg.alive_sessions = 0
    with pytest.raises(VaultwardenError, match="this database isn't the one this Vaultwarden uses now"):
        vw_app(pg_folder, **DB).check_restore_target()


def test_a_postgresql_backup_onto_vaultwarden_on_sqlite_is_refused(pg_folder, archive, pg, tmp_path):
    with pytest.raises(Exception, match="this backup holds a PostgreSQL database and Vaultwarden now uses SQLite."):
        restore(pg_folder, archive, tmp_path, check="sqlite", db_postgresql=False)
    app = vw_app(pg_folder, **{**DB, "db_postgresql": False})
    with pytest.raises(VaultwardenError, match="this backup holds a PostgreSQL database and Vaultwarden now uses "
                                               "SQLite."):
        app.restore_with_database(archive, str(tmp_path / "w"), None)
    assert pg.calls == []


def test_a_sqlite_backup_onto_vaultwarden_on_postgresql_is_refused(folder, server, pg, tmp_path):
    archive = str(tmp_path / "vaultwarden_20261209_030000.zip")
    backup.zip_dir(vw_app(folder).backup(str(tmp_path / "work")), archive)
    stop(server)
    before = (folder / "db.sqlite3").read_bytes()
    with pytest.raises(VaultwardenError) as exc:
        restore(folder, archive, tmp_path)
    assert str(exc.value) == "vaultwarden: this backup holds a SQLite database and Vaultwarden now uses PostgreSQL."
    assert (folder / "db.sqlite3").read_bytes() == before and pg.calls == []


@pytest.mark.filterwarnings("ignore:Duplicate name")
@pytest.mark.parametrize("member", ["../escape.json", "db.sqlite3", "icon_cache/example.com.png",
                                    "rsa_key.pem"])  # #301's review: a name twice
def test_files_vaultwarden_doesnt_have_are_refused_before_the_database(pg_folder, archive, pg, tmp_path, member):
    tampered = tmp_path / "vaultwarden_20261209_040000.zip"
    with zipfile.ZipFile(archive) as source, zipfile.ZipFile(tampered, "w") as zf:
        for name in source.namelist():
            if name != vaultwarden.OWN_BACKUP:
                zf.writestr(name, source.read(name))
        with zf.open(vaultwarden.OWN_BACKUP, "w") as own_file, zipfile.ZipFile(own_file, "w") as own:
            own.writestr(vaultwarden.MANIFEST, "{}")
            own.writestr("rsa_key.pem", RSA_KEY)
            own.writestr(member, "{}")
    with pytest.raises(VaultwardenError, match=f"unexpected contents in the backup's files: '{member}'"):
        restore(pg_folder, str(tampered), tmp_path)
    assert pg.calls == [] and not (tmp_path / "escape.json").exists()


def test_a_different_target_keeps_its_config_when_the_backups_names_a_database(pg_folder, server, pg, tmp_path):
    """config.json can hold database_url, which wins over Vaultwarden's
    environment: the backup's would point another Vaultwarden at this one's
    database. Onto Vaultwarden's own, naming the same database, it's restored."""
    (pg_folder / "config.json").write_text(json.dumps({"database_url": "postgresql://vw@postgres/vaultwarden"}))
    path = make_archive(vw_app(pg_folder, **DB), tmp_path)
    (pg_folder / "config.json").write_text(json.dumps({"admin_token": "the target's"}))
    (pg_folder / "rsa_key.pem").write_text("changed since")
    original = (pg_folder / "config.json").read_text()
    stop(server)
    pg.calls.clear()
    result, message = restore(pg_folder, path, tmp_path, elsewhere=True)
    assert steps(pg) == ["check_restore", "restore"]
    assert json.loads((pg_folder / "config.json").read_text()) == {"admin_token": "the target's"}
    assert (pg_folder / "rsa_key.pem").read_text() == RSA_KEY
    assert result["settings"] == "names_database" and result["attention"]
    assert message == ("vaultwarden database and files restored, except its config.json, as the backup's names "
                       "another database or storage than Vaultwarden's own: start Vaultwarden again to load them")
    assert (pg_folder / "config.json").read_text() == original
    # Onto a Vaultwarden whose own config.json names that database, it comes back.
    (pg_folder / "config.json").write_text(json.dumps({"database_url": "postgresql://vw@postgres/vaultwarden",
                                                       "admin_token": "changed"}))
    pg.calls.clear()
    result, _message = restore(pg_folder, path, tmp_path, elsewhere=True)
    assert result["settings"] == "restored"
    assert json.loads((pg_folder / "config.json").read_text()) == {"database_url": "postgresql://vw@postgres/vaultwarden"}


def test_a_target_whose_config_names_a_database_keeps_it(pg_folder, archive, pg, tmp_path):
    """#301's review: the backup's config.json names none, the target's own
    does: restoring the backup's would move Vaultwarden off the database just
    restored, to its environment's or to SQLite."""
    own = json.dumps({"database_url": "postgresql://vw@postgres/vaultwarden"})
    for elsewhere in (True, False):
        (pg_folder / "config.json").write_text(own)
        result, _message = restore(pg_folder, archive, tmp_path, elsewhere=elsewhere)
        assert result["settings"] == "names_database" and (pg_folder / "config.json").read_text() == own
        assert restored(pg_folder)


def test_a_different_target_gets_a_config_that_names_no_database(pg_folder, archive, pg, tmp_path):
    result, _message = restore(pg_folder, archive, tmp_path, elsewhere=True)
    assert result["settings"] == "restored" and restored(pg_folder)
    assert json.loads((pg_folder / "config.json").read_text())["admin_token"] == "secret"


def test_a_file_dated_after_2107_is_backed_up_with_zips_latest_date(pg_folder, server, pg, tmp_path):
    """#301's review: zip holds dates from 1980 to 2107; one past that broke
    every PostgreSQL backup."""
    future = time.mktime((2150, 1, 1, 0, 0, 0, 0, 0, -1))
    os.utime(pg_folder / "attachments/cipher-1/file-1", (future, future))
    with zipfile.ZipFile(make_archive(vw_app(pg_folder, **DB), tmp_path)) as zf:
        with zipfile.ZipFile(zf.open(vaultwarden.OWN_BACKUP)) as own:
            assert own.getinfo("attachments/cipher-1/file-1").date_time == (2107, 12, 31, 23, 59, 58)


def test_a_file_dated_past_what_the_system_holds_is_backed_up(pg_folder, server, pg, tmp_path, monkeypatch):
    """#301's review: time.localtime refuses some dates (OSError, Value too large)."""
    real = time.localtime

    def localtime(seconds=None):
        if seconds is not None and seconds > 4e9:
            raise OSError(75, "Value too large for defined data type")
        return real(seconds)
    monkeypatch.setattr(vaultwarden, "time", types.SimpleNamespace(sleep=time.sleep, localtime=localtime))
    os.utime(pg_folder / "attachments/cipher-1/file-1", (1e10, 1e10))
    with zipfile.ZipFile(make_archive(vw_app(pg_folder, **DB), tmp_path)) as zf:
        with zipfile.ZipFile(zf.open(vaultwarden.OWN_BACKUP)) as own:
            assert own.getinfo("attachments/cipher-1/file-1").date_time == (2107, 12, 31, 23, 59, 58)


def test_a_config_that_cant_be_read(pg_folder):
    """#301's reviews: a backup's that can't be read never goes back; a
    target's that can't be parsed names no database, as Vaultwarden ignores
    it, so a backup's naming none replaces it."""
    app = vw_app(pg_folder, **DB)
    (pg_folder / "config.json").write_text("not json")
    assert app._keeps_config(io.BytesIO(b"also not json"))
    assert not app._keeps_config(io.BytesIO(b'{"admin_token": "x"}'))
    assert app._keeps_config(io.BytesIO(b'{"database_url": "postgresql://x"}'))
    (pg_folder / "config.json").write_text('{"admin_token": "y"}')
    assert app._keeps_config(io.BytesIO(b"also not json"))
    assert not app._keeps_config(io.BytesIO(b'{"admin_token": "x"}'))  # neither names a database


@pytest.mark.parametrize("answer, says", [
    ((0, requests.ReadTimeout("read timed out")), "gave no clear answer in 3 tries"),
    ((429, {}), "gave no clear answer in 3 tries"),
    # #301's review: an auth proxy refusing Backuparr, or a connection cut off once made.
    ((401, {}), "gave no clear answer in 3 tries"),
    ((403, {}), "gave no clear answer in 3 tries"),
    ((407, {}), "gave no clear answer in 3 tries"),
    ((0, requests.ConnectionError(requests.packages.urllib3.exceptions.ProtocolError(
        "Connection aborted.", ConnectionResetError(104, "Connection reset by peer")))),
     "gave no clear answer in 3 tries"),
    ((200, "2026-12-09T22:40:33Z"), "it's still answering"),
])
def test_a_vaultwarden_that_may_run_is_never_taken_as_stopped(pg_folder, archive, server, pg, tmp_path, answer,
                                                              says):
    """#301's review: a busy Vaultwarden that times out still runs
    (servarr.stopped(), shared with Seerr)."""
    server.routes["GET /alive"] = answer
    with pytest.raises(VaultwardenError, match=says):
        restore(pg_folder, archive, tmp_path)
    assert pg.calls == [] and not restored(pg_folder)


def test_a_vaultwarden_whose_port_never_connects_is_stopped(pg_folder, archive, server, pg, tmp_path):
    server.routes["GET /alive"] = (0, requests.ConnectTimeout("connect timed out"))
    result, _message = restore(pg_folder, archive, tmp_path)
    assert result["settings"] == "restored"


def test_a_config_over_a_mib_isnt_judged(pg_folder):
    """#301's reviews: a target's config.json is read before a restore, up to
    a MiB; Vaultwarden may still use a bigger one, so it's never replaced,
    and a backup's that big never goes back."""
    big = b'{"admin_token": "' + b"x" * (1024 * 1024) + b'"}'
    assert vaultwarden.config_locations(io.BytesIO(big)) is vaultwarden._UNJUDGED
    padded = b'{"database_url": "postgresql://x"}' + b" " * (1024 * 1024)  # valid JSON, over a MiB
    assert vaultwarden.config_locations(io.BytesIO(padded)) is vaultwarden._UNJUDGED
    app = vw_app(pg_folder, **DB)
    (pg_folder / "config.json").write_bytes(padded)
    assert app._keeps_config(io.BytesIO(b'{"admin_token": "x"}'))
    (pg_folder / "config.json").write_text("{}")
    assert app._keeps_config(io.BytesIO(big))


NOWHERE = (None,) * len(vaultwarden.LOCATIONS)


@pytest.mark.parametrize("data, locations", [
    (b'{"database_url": "postgresql://x"}', ("postgresql://x", None, None, None, None)),
    (b'{"attachments_folder": "s3://prod/attachments"}', (None, None, "s3://prod/attachments", None, None)),
    (b'{"admin_token": "x"}', NOWHERE),
    (b'{"database_url": null}', NOWHERE),
    # What Vaultwarden's own parser refuses, ignoring the whole file (#301's review).
    (b"not json", vaultwarden._UNREADABLE), (b"[]", vaultwarden._UNREADABLE),
    (b'\xef\xbb\xbf{"database_url": "postgresql://x"}', vaultwarden._UNREADABLE),
    (b'{"database_url": "postgresql://a", "database_url": "postgresql://b"}', vaultwarden._UNREADABLE),
    (b'{"admin_token": "x", "admin_token": "y"}', vaultwarden._UNREADABLE),
    (b'{"database_url": "postgresql://x", "x": NaN}', vaultwarden._UNREADABLE),
    (b'{"sends_folder": 5}', vaultwarden._UNREADABLE),
])
def test_where_a_config_says_vaultwardens_data_is(data, locations):
    assert vaultwarden.config_locations(io.BytesIO(data)) == locations
    assert vaultwarden.config_locations(None) == NOWHERE


@pytest.mark.parametrize("key", ["data_folder", "attachments_folder", "sends_folder", "rsa_key_filename"])
def test_a_config_naming_other_storage_doesnt_go_back(pg_folder, key):
    """#301's review: Vaultwarden takes s3:// for these from config.json, over
    its environment, so the backup's would point a copy at the original's."""
    app = vw_app(pg_folder, **DB)
    (pg_folder / "config.json").write_text('{"admin_token": "y"}')
    assert app._keeps_config(io.BytesIO(json.dumps({key: "s3://prod-bucket/x"}).encode()))
    (pg_folder / "config.json").write_text(json.dumps({key: "s3://prod-bucket/x", "admin_token": "y"}))
    assert not app._keeps_config(io.BytesIO(json.dumps({key: "s3://prod-bucket/x"}).encode()))


def test_a_target_config_vaultwarden_ignores_names_nothing(pg_folder):
    """#301's review: a byte order mark makes Vaultwarden ignore the file (it
    runs on its environment), so the target names no database: a backup's
    naming one doesn't go back, one naming none does."""
    app = vw_app(pg_folder, **DB)
    (pg_folder / "config.json").write_bytes(b'\xef\xbb\xbf{"database_url": "postgresql://prod/x"}')
    assert app._keeps_config(io.BytesIO(b'{"database_url": "postgresql://prod/x"}'))
    assert not app._keeps_config(io.BytesIO(b'{"admin_token": "x"}'))


def test_the_restore_tabs_check_reads_the_switch(folder):
    assert vw_app(folder, **DB).database_type() == "postgresql"
    assert vw_app(folder).database_type() == "sqlite"
    assert restore_version.stopped_for_restore("vaultwarden", "vaultwarden_20261209_030000.zip")


def test_files_without_vaultwardens_manifest_are_refused_before_the_database(pg_folder, archive, pg, tmp_path):
    tampered = tmp_path / "vaultwarden_20261209_050000.zip"
    with zipfile.ZipFile(archive) as source, zipfile.ZipFile(tampered, "w") as zf:
        for name in source.namelist():
            if name != vaultwarden.OWN_BACKUP:
                zf.writestr(name, source.read(name))
        with zf.open(vaultwarden.OWN_BACKUP, "w") as own_file, zipfile.ZipFile(own_file, "w") as own:
            own.writestr("rsa_key.pem", RSA_KEY)
    with pytest.raises(VaultwardenError, match="the backup's files have no backuparr-vaultwarden.json"):
        restore(pg_folder, str(tampered), tmp_path)
    assert pg.calls == []


def test_a_folder_without_the_databases_attachments_is_refused(pg_folder, server, pg, tmp_path):
    """#301's review: a wrong saved folder would pair this database with
    another Vaultwarden's RSA key and attachments."""
    pg.attachment_rows = [["other-cipher", "other-file"]]
    app = vw_app(pg_folder, **DB)
    for attempt in (app.test_connection, lambda: app.backup(str(tmp_path / "work"))):
        with pytest.raises(VaultwardenError, match="the attachments in .* aren't this database's - mount the folder "
                                                   "this Vaultwarden has at /data"):
            attempt()
    assert "dump" not in steps(pg)
    sql = [call[1] for call in pg.calls if call[0] == "attachments"][0]
    assert sql == "SELECT cipher_uuid, id FROM ONLY public.attachments LIMIT 200"
    # #301's review: the Restore tab's check compares them too.
    with pytest.raises(VaultwardenError, match="aren't this database's"):
        vw_app(pg_folder, **DB).check_restore_target()


def test_a_recovery_onto_a_recreated_empty_database_goes_ahead(pg_folder, server, pg):
    """The PostgreSQL server lost, the database recreated empty, the folder
    survived with its attachments: the Restore tab's check passes, as an
    empty database can't be told apart."""
    pg.attachment_rows = []
    vw_app(pg_folder, **DB).check_restore_target()
    assert "attachments" in steps(pg)


def test_files_the_database_doesnt_know_never_count_against_the_folder(pg_folder, server, pg, tmp_path):
    """#301's third review: a restore leaves files the backup doesn't have,
    and Vaultwarden deletes a row before its file."""
    (pg_folder / "attachments/zz-orphan").mkdir()
    (pg_folder / "attachments/zz-orphan/left-behind").write_bytes(b"orphan")
    vw_app(pg_folder, **DB).test_connection()  # the database's file is there too
    os.remove(pg_folder / "attachments/cipher-1/file-1")
    pg.attachment_rows = []  # a database without attachments: only orphans in the folder
    make_archive(vw_app(pg_folder, **DB), tmp_path)


def test_a_folder_without_attachments_isnt_compared(pg_folder, server, pg):
    """Attachments kept elsewhere (S3), or none yet: nothing to compare."""
    shutil.rmtree(pg_folder / "attachments")
    vw_app(pg_folder, **DB).test_connection()
    assert "attachments" not in steps(pg)


def test_a_running_sqlite_vaultwardens_folder_is_refused_on_postgresql(folder, server, pg, tmp_path, monkeypatch):
    """#301's review: a folder whose db.sqlite3 a process holds open belongs
    to a running Vaultwarden on SQLite."""
    monkeypatch.setattr(vaultwarden.sqlite_snapshot, "held_open", lambda path: True)
    app = vw_app(folder, **DB)
    for attempt in (app.test_connection, lambda: app.backup(str(tmp_path / "work")), app.check_restore_target):
        with pytest.raises(VaultwardenError, match="is the data folder of a Vaultwarden running on SQLite"):
            attempt()
    assert pg.calls == []
    monkeypatch.setattr(vaultwarden.sqlite_snapshot, "held_open", lambda path: None)  # can't tell: a share
    app.test_connection()
