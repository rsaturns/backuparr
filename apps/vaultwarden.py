"""Backup/restore driver for Vaultwarden's data folder.

Vaultwarden has no API that exports its data (the admin page's "Backup
database" only writes a copy of the SQLite file next to the original), so
its data folder (/data in the official image) is mounted into Backuparr as
data_dir, and the driver works on what Vaultwarden's backup guide lists
(https://github.com/dani-garcia/vaultwarden/wiki/Backing-up-your-vault):

- db.sqlite3: users, organisations, every vault item (encrypted with its
  owner's keys), devices, 2FA. Copied with SQLite's online backup, which
  takes a consistent snapshot while Vaultwarden keeps writing to it.
- rsa_key*: the key that signs login tokens; without it everyone is signed
  out and open invitations stop working.
- config.json: what the admin page saved, admin token and SMTP password
  included - only there if the admin page was ever used.
- attachments/ and sends/: file attachments and Send files, which aren't in
  the database.

Left out: icon_cache/ and tmp/, which Vaultwarden rebuilds itself. Backups
are always encrypted (config.json and the RSA key are plain text).

On PostgreSQL (#301; checked on Vaultwarden 1.37.5, source at
6ed6921cc2b0, and in a probe on PostgreSQL 17, 18 and 19), the data is in
the database, not the folder, and only its DATABASE_URL says so: no route
says which database it uses, except the admin page's diagnostics behind the
admin token. So the card's "Uses PostgreSQL" switch says it, and the run
dumps the database with the card's database login (apps/postgres.py) beside
a zip of the folder's other files and backuparr-vaultwarden.json: the same
shape as every PostgreSQL backup. MySQL isn't supported.

The database must be the one the Vaultwarden at the URL uses now. Its card
has no login, so the proof is its /alive, which takes a pooled database
connection, checked with SELECT 1 (src/api/web.rs L245-248, src/db/mod.rs
L100-103): a session on this database that ran SELECT 1 since Backuparr's
request is Vaultwarden's. An old copy, another Vaultwarden's database, or
a Vaultwarden really on SQLite or MySQL leaves none. Its tables must be in
the public schema, the only one Backuparr's PostgreSQL code reads.

The URL is otherwise only asked for Vaultwarden's version (GET
/api/version, no login) and, before a restore, whether it's still running
(GET /alive).

A restore writes the backup's files back while Vaultwarden is stopped:
overwriting the database of a running server would corrupt it. Vaultwarden
keeps its database open while it runs, so the restore asks SQLite for sole
use of it - refused until it has stopped - which also folds a stopped
Vaultwarden's leftover -wal into the database, so no stale log is replayed
over the restored one. Files the backup doesn't have are left alone. On
PostgreSQL, the database is restored first, all or nothing, refused while
any other session is on it - a running Vaultwarden always keeps one or more
open (DATABASE_MIN_CONNS, never below 1) - then the files are written; the
user starts Vaultwarden afterwards. On a different target, a backup's
config.json naming a database (database_url, which config.json can hold
and which then wins over the environment) is left out: it would point the
restored Vaultwarden at the original database.
"""
import json
import logging
import os
import re
import shutil
import sqlite3
import stat
import tempfile
import zipfile

import requests

from apps import mounted, postgres, sqlite_snapshot
from apps.base import AppError
from apps.servarr import SameHostSession

logger = logging.getLogger(f"backuparr.{__name__}")

MANIFEST = "backuparr-vaultwarden.json"
DATABASE = "db.sqlite3"
CONFIG = "config.json"
FOLDERS = ("attachments", "sends")
# rsa_key.pem, plus the .der/.pub files older versions wrote beside it.
_RSA_KEY = re.compile(r"rsa_key(\.pub)?\.(pem|der)")
# A file inside attachments/ or sends/: <uuid>/<file id>, kept to plain names.
_FOLDER_FILE = re.compile(r"(attachments|sends)(/[A-Za-z0-9][A-Za-z0-9._-]*)+")
# On PostgreSQL (#301): Backuparr's zip of Vaultwarden's files, beside the dump.
OWN_BACKUP = "vaultwarden.zip"
# Vaultwarden's own tables (#301's probe, 1.37.5): other apps' databases don't have them.
_TABLES = {"users", "ciphers", "devices", "organizations", "__diesel_schema_migrations"}
_TURN_ON = "if Vaultwarden uses PostgreSQL, turn on Uses PostgreSQL and add its database login (MySQL isn't supported)."
_OTHER_SCHEMA = "Vaultwarden's tables aren't in the public schema, the only one Backuparr supports."
# The right-database check (#301): how often Backuparr asks /alive and looks
# for the session that answered it before refusing the database.
_ALIVE_TRIES = 3
# A session on this database, not Backuparr's, that ran Vaultwarden's
# connection check (SELECT 1, give or take spaces and a semicolon) since
# {since} (seconds since 1970, the server's clock), and whether PostgreSQL
# tracks what sessions run (track_activities).
_ALIVE_SQL = """
SELECT (SELECT count(*) FROM pg_stat_activity
        WHERE datname = current_database() AND pid <> pg_backend_pid()
          AND application_name IS DISTINCT FROM {app_name} AND btrim(query, E' \\t\\r\\n;') = 'SELECT 1'
          AND query_start >= to_timestamp({since}) AND query_start <= clock_timestamp()),
       current_setting('track_activities')"""
_IN_ANOTHER_SCHEMA_SQL = """
SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE c.relkind IN ('r', 'p') AND c.relname = '__diesel_schema_migrations' AND n.nspname <> 'public'
  AND EXISTS (SELECT 1 FROM pg_class t WHERE t.relnamespace = n.oid AND t.relname = 'ciphers')"""


class VaultwardenError(AppError):
    pass


class DatabaseLoginRequiredError(VaultwardenError):
    """Vaultwarden's card says it uses PostgreSQL and has no database login.
    Test connection then shows the card's database settings."""
    needs_database = True


def migration_level(path):
    """The newest of Vaultwarden's database migrations applied to the
    database at path - Vaultwarden migrates older databases forward on
    start, but an older Vaultwarden can't use a newer one."""
    db = sqlite_snapshot.open_ro(path)
    try:
        return db.execute("SELECT max(version) FROM __diesel_schema_migrations").fetchone()[0] or ""
    finally:
        db.close()


def is_vaultwarden_backup(path):
    return mounted.is_backup_zip(path, {MANIFEST, DATABASE})


def names_database(config_path):
    """Whether a config.json names a database: database_url, which then wins
    over Vaultwarden's environment (src/config.rs L1548-1550 at
    6ed6921cc2b0). One that can't be parsed is taken to, to be safe."""
    try:
        with open(config_path, encoding="utf-8") as f:
            settings = json.load(f)
    except (OSError, ValueError):
        return True
    return not isinstance(settings, dict) or bool(settings.get("database_url"))


def _allowed_member(name):
    return name in (MANIFEST, DATABASE, CONFIG) or bool(_RSA_KEY.fullmatch(name)) or (
        bool(_FOLDER_FILE.fullmatch(name)) and ".." not in name.split("/"))


class VaultwardenApp(postgres.AppDatabase):
    name = "vaultwarden"
    label = "Vaultwarden"
    # PostgreSQL (#301): what postgres.AppDatabase needs.
    db_error = VaultwardenError
    db_login_required = DatabaseLoginRequiredError
    db_not_theirs = "this database isn't Vaultwarden's: enter Vaultwarden's database."

    def __init__(self, url, data_dir=None, timeout=30, db_postgresql=False, db_host=None, db_port=None, db_name=None,
                 db_username=None, db_password=None, db_tls=False, db_trusted_cert=None):
        self.url = url.rstrip("/")
        self.data_dir = data_dir or None
        self.timeout = timeout
        self.session = SameHostSession(self.url)
        self.session.headers.update({"Accept": "application/json"})
        # The card's switch: Vaultwarden's API doesn't say which database it uses.
        self.uses_postgresql = bool(db_postgresql)
        self._db = (db_host, db_port, db_name, db_username, db_password, bool(db_tls), db_trusted_cert)

    def app_version(self):
        """Vaultwarden's own version, e.g. "1.37.5". /api/version needs no
        login, and answers with a JSON string."""
        res = self.session.get(f"{self.url}/api/version", timeout=10)
        if res.status_code == 404:
            raise VaultwardenError(f"vaultwarden: {self.url} doesn't look like Vaultwarden (no /api/version) - check the URL")
        res.raise_for_status()
        try:
            version = res.json()
        except ValueError:
            version = None
        if not isinstance(version, str):
            raise VaultwardenError(f"vaultwarden: {self.url} doesn't look like Vaultwarden - check the URL")
        return version or None

    def _path(self, *parts):
        return os.path.join(self.data_dir, *parts)

    def _require_folder(self, database=True):
        """database: the folder must hold Vaultwarden's SQLite database, as it
        does unless Vaultwarden uses PostgreSQL."""
        mounted.require_dir(self.data_dir, VaultwardenError, "vaultwarden", "data folder", "Vaultwarden's /data folder",
                            "mount the folder Vaultwarden has at /data there")
        if database and not os.path.isfile(self._path(DATABASE)):
            raise VaultwardenError(
                f"vaultwarden: {self.data_dir} has no {DATABASE} - mount the folder Vaultwarden has at /data; {_TURN_ON}")

    def _writable(self):
        """Whether a restore could write Vaultwarden's files: its folder, its
        SQLite database and whatever else is already there."""
        paths = [self.data_dir] + ([] if self.uses_postgresql else [self._path(DATABASE)])
        for name in os.listdir(self.data_dir):
            if name == CONFIG or _RSA_KEY.fullmatch(name) or name in FOLDERS:
                paths.append(self._path(name))
        return all(os.access(p, os.W_OK) for p in paths)

    def database_type(self):
        """"postgresql" or "sqlite", as the card's switch says (#301)."""
        return "postgresql" if self.uses_postgresql else "sqlite"

    # PostgreSQL (#301): what postgres.AppDatabase needs ---------------------

    def _uses_postgresql(self, status):
        """The card's switch: Vaultwarden's API doesn't say."""
        return self.uses_postgresql

    @staticmethod
    def _tables_problem(tables):
        """Why these tables, in the public schema, aren't Vaultwarden's, or None."""
        return None if _TABLES <= tables else VaultwardenApp.db_not_theirs

    def _check_database(self, settings):
        """The shared checks (postgres.AppDatabase), saying so when
        Vaultwarden's tables are in another schema: its wiki shows how, and
        Backuparr's PostgreSQL code reads only public (#301)."""
        def tables_problem(tables):
            problem = self._tables_problem(tables)
            if problem and postgres.query(self.name, settings, _IN_ANOTHER_SCHEMA_SQL) != [["0"]]:
                return _OTHER_SCHEMA
            return problem
        return postgres.check_app_database(self.name, self.label, settings, self.db_error, tables_problem,
                                           self.db_not_theirs, self._prove_its_own)

    def _alive(self):
        """Asks Vaultwarden's /alive, which takes one of its database
        connections, checked with SELECT 1 first."""
        self.session.get(f"{self.url}/alive", timeout=10).raise_for_status()

    def _prove_its_own(self, settings, major):
        """Test connection's and each backup's proof (postgres.AppDatabase):
        the Vaultwarden at the URL uses this database now. Reads the server's
        clock, asks /alive, then looks for a session that ran its SELECT 1
        since; up to _ALIVE_TRIES times. Changes nothing."""
        for _try in range(_ALIVE_TRIES):
            rows = postgres.query(self.name, settings, "SELECT extract(epoch FROM clock_timestamp())", major=major)
            try:
                since = float(rows[0][0])
            except (IndexError, TypeError, ValueError):
                raise VaultwardenError("vaultwarden: PostgreSQL didn't say its time.") from None
            self._alive()
            rows = postgres.query(self.name, settings, _ALIVE_SQL.format(
                app_name=postgres.literal(postgres.APPLICATION_NAME), since=repr(since)), major=major)
            try:
                found, tracked = int(rows[0][0]), rows[0][1]
            except (IndexError, TypeError, ValueError):
                raise VaultwardenError("vaultwarden: PostgreSQL didn't answer the database check.") from None
            if tracked != "on":
                raise VaultwardenError("vaultwarden: PostgreSQL's track_activities is off, so Backuparr can't tell "
                                       "this is the database Vaultwarden uses: turn it on.")
            if found:
                return
        raise VaultwardenError("vaultwarden: this database isn't the one this Vaultwarden uses now: check the "
                               "database's host and name.")

    # Test connection and backups --------------------------------------------

    def _checked(self):
        """Test connection's checks, which change nothing: the folder holds
        Vaultwarden's files, and on PostgreSQL the database is the one it
        uses now. Returns (Vaultwarden's version, the database's clause for
        the message)."""
        version = self.app_version()
        self._require_folder(database=not self.uses_postgresql)
        if not self.uses_postgresql:
            try:
                migration_level(self._path(DATABASE))
            except sqlite3.Error as exc:
                raise VaultwardenError(f"vaultwarden: can't read {DATABASE} in {self.data_dir} ({exc}) - check its "
                                       "permissions") from exc
        return version, self._database_clause(None)

    def check_restore_target(self):
        """The Restore tab's check, while Vaultwarden still runs (#301): the
        folder and the database a restore will replace are this
        Vaultwarden's, as for a backup. A restore then refuses while it
        answers, or while any other session is on its database."""
        self._checked()

    def test_connection(self):
        version, clause = self._checked()
        if not self._writable():
            return (f"vaultwarden {version or '?'} reachable{clause}; Backuparr can't write its files, so backups work "
                    "but restores won't (run Vaultwarden as Backuparr's user to restore here)")
        return f"vaultwarden {version or '?'} reachable, data folder OK{clause}"

    def _files(self):
        """(path relative to the data folder, absolute path) of every file
        backed up besides the database."""
        found = []
        for name in sorted(os.listdir(self.data_dir)):
            path = self._path(name)
            if (name == CONFIG or _RSA_KEY.fullmatch(name)) and os.path.isfile(path) and not os.path.islink(path):
                found.append((name, path))
        for folder in FOLDERS:
            top = self._path(folder)
            if not os.path.isdir(top) or os.path.islink(top):
                continue
            for root, dirs, files in os.walk(top):
                dirs[:] = sorted(d for d in dirs if not os.path.islink(os.path.join(root, d)))
                for name in sorted(files):
                    path = os.path.join(root, name)
                    relative = os.path.relpath(path, self.data_dir).replace(os.sep, "/")
                    if os.path.islink(path) or not stat.S_ISREG(os.stat(path).st_mode):
                        continue
                    if not _allowed_member(relative):
                        logger.warning("vaultwarden: left out %s - not a name Vaultwarden gives its files", relative)
                        continue
                    found.append((relative, path))
        return found

    def backup(self, dest_dir):
        version = self.app_version()
        self._require_folder(database=not self.uses_postgresql)
        if self.uses_postgresql:
            return postgres.backup_with_database("vaultwarden", "Vaultwarden", self._postgres_for(None), dest_dir,
                                                 self._check_database, lambda: self._files_backup(dest_dir, version))
        logger.info("vaultwarden: copying the database, RSA key, settings, attachments and Sends (no icon cache)...")
        os.makedirs(dest_dir, exist_ok=True)
        database = os.path.join(dest_dir, DATABASE)
        problems = sqlite_snapshot.snapshot(self._path(DATABASE), database)
        if problems:
            raise VaultwardenError(f"vaultwarden: the copy of {DATABASE} failed SQLite's integrity check "
                                   f"({'; '.join(problems[:3])})")
        files = self._files()
        size = 0
        for relative, path in files:
            target = os.path.join(dest_dir, *relative.split("/"))
            os.makedirs(os.path.dirname(target), exist_ok=True)
            shutil.copyfile(path, target)
            size += os.path.getsize(target)
        if not any(_RSA_KEY.fullmatch(relative) for relative, _path in files):
            logger.warning("vaultwarden: no rsa_key.pem in %s - restoring this backup signs everyone out", self.data_dir)

        manifest = {"vaultwarden_version": version, "migration": migration_level(database)}
        with open(os.path.join(dest_dir, MANIFEST), "w") as f:
            json.dump(manifest, f, indent=2)
        attachments = sum(1 for relative, _path in files if relative.startswith(tuple(f"{f}/" for f in FOLDERS)))
        logger.info("vaultwarden: backed up the database and %d other files (%d attachment and Send files, %.1f MB) "
                    "from Vaultwarden %s", len(files), attachments, size / 1e6, version or "?")
        return dest_dir

    def _files_backup(self, dest_dir, version):
        """On PostgreSQL: a zip of the folder's files (_files()) and
        backuparr-vaultwarden.json, which goes beside the dump. Attachments
        and Sends are encrypted by Vaultwarden's clients, so they're stored
        as they are."""
        logger.info("vaultwarden: copying the RSA key, settings, attachments and Sends (the database is dumped next)...")
        os.makedirs(dest_dir, exist_ok=True)
        files = self._files()
        path = os.path.join(dest_dir, OWN_BACKUP)
        size = 0
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED, strict_timestamps=False) as zf:
            zf.writestr(MANIFEST, json.dumps({"vaultwarden_version": version}, indent=2))
            for relative, source in files:
                stored = relative.startswith(tuple(f"{folder}/" for folder in FOLDERS))
                zf.write(source, relative, compress_type=zipfile.ZIP_STORED if stored else zipfile.ZIP_DEFLATED)
                size += os.path.getsize(source)
        if not any(_RSA_KEY.fullmatch(relative) for relative, _path in files):
            logger.warning("vaultwarden: no rsa_key.pem in %s - restoring this backup signs everyone out", self.data_dir)
        attachments = sum(1 for relative, _path in files if relative.startswith(tuple(f"{f}/" for f in FOLDERS)))
        logger.info("vaultwarden: copied %d files (%d attachment and Send files, %.1f MB) from Vaultwarden %s",
                    len(files), attachments, size / 1e6, version or "?")
        return path

    def _unwritable(self, names, database=True):
        """The first path a restore of these members would need to write and
        can't: the file if it's there, else the nearest folder that is.
        database: the SQLite database too."""
        for name in [DATABASE, *names] if database else names:
            path = self._path(*name.split("/"))
            while not os.path.lexists(path):
                path = os.path.dirname(path)
            if not os.access(path, os.W_OK):
                return path
        return None

    def _answering(self):
        """Whether Vaultwarden answers its /alive: running."""
        try:
            return self.session.get(f"{self.url}/alive", timeout=5).ok
        except requests.RequestException:
            return False

    def _require_stopped(self):
        if self._answering():
            raise VaultwardenError("vaultwarden: stop Vaultwarden before restoring - it's still answering at " + self.url)

    def _check_stopped(self):
        self._require_stopped()
        mounted.claim_database(self._path(DATABASE), VaultwardenError, "vaultwarden", "Vaultwarden")

    def _write(self, zf, info, relative):
        """Writes one member in place: an existing file keeps Vaultwarden's
        owner and mode, a new one (and a new folder) is made readable."""
        with zf.open(info) as src:
            mounted.write_in_place(src, self.data_dir, relative, VaultwardenError, "vaultwarden")

    def restore_from_file(self, local_zip_path):
        """Writes the backup's database and files over Vaultwarden's while
        it's stopped."""
        if not is_vaultwarden_backup(local_zip_path):
            raise VaultwardenError("vaultwarden: this file isn't a Vaultwarden backup made by Backuparr")
        with zipfile.ZipFile(local_zip_path) as zf:
            members = [i for i in zf.infolist() if not i.is_dir()]
        unexpected = sorted(i.filename for i in members if not _allowed_member(i.filename))
        if unexpected:
            raise VaultwardenError(f"vaultwarden: unexpected contents in the backup: {unexpected[0]!r}")
        if self.uses_postgresql:
            raise VaultwardenError("vaultwarden: this backup holds a SQLite database and Vaultwarden now uses PostgreSQL.")
        self._require_folder()
        # Checked before anything is written, so a restore never stops halfway.
        mounted.refuse_links(self.data_dir, [DATABASE, *(i.filename for i in members)], VaultwardenError, "vaultwarden")
        blocked = self._unwritable(i.filename for i in members if i.filename != MANIFEST)
        if blocked:
            raise VaultwardenError(
                f"vaultwarden: Backuparr can't write {blocked} - mount the data folder read-write to restore, "
                "and run Vaultwarden as Backuparr's user (it runs as root by default)"
            )

        target = self._path(DATABASE)
        with tempfile.TemporaryDirectory(prefix="vaultwarden-restore-") as work:
            with zipfile.ZipFile(local_zip_path) as zf:
                restored = zf.extract(DATABASE, work)
            try:
                backup_level = migration_level(restored)
            except sqlite3.Error as exc:
                raise VaultwardenError(f"vaultwarden: the backup's database can't be read ({exc})") from exc
            if backup_level > migration_level(target):
                raise VaultwardenError("vaultwarden: this backup comes from a newer Vaultwarden than the one installed - "
                                       "update Vaultwarden first")
            self._check_stopped()
            mounted.copy_in_place(restored, self.data_dir, DATABASE, VaultwardenError, "vaultwarden")
        mounted.remove_journal_files(target)
        written = 0
        with zipfile.ZipFile(local_zip_path) as zf:
            for info in members:
                if info.filename not in (MANIFEST, DATABASE):
                    self._write(zf, info, info.filename)
                    written += 1
        logger.info("vaultwarden: restored the database and %d other files into %s - start Vaultwarden to load them",
                    written, self.data_dir)

    def _own_members(self, own):
        """The names in Backuparr's zip of Vaultwarden's files (own), checked:
        its manifest, and only names Vaultwarden gives its files, never a
        database."""
        with zipfile.ZipFile(own) as zf:
            names = [info.filename for info in zf.infolist() if not info.is_dir()]
        unexpected = sorted(name for name in names if name == DATABASE or not _allowed_member(name))
        if unexpected:
            raise VaultwardenError(f"vaultwarden: unexpected contents in the backup's files: {unexpected[0]!r}")
        if MANIFEST not in names:
            raise VaultwardenError(f"vaultwarden: the backup's files have no {MANIFEST}, so Backuparr didn't make them")
        return [name for name in names if name != MANIFEST]

    def restore_with_database(self, archive, work_dir, database, elsewhere=False, card_key=None):
        """Restores a backup with a PostgreSQL dump (#301) while Vaultwarden is
        stopped, database first: refused while Vaultwarden answers or any
        other session is on its database, and before anything changes when
        its files can't be written; then the database is replaced, all or
        nothing, and the files written in place. database: Settings with
        Vaultwarden's own login. On a different target (elsewhere), a
        config.json that names a database is left out. card_key isn't
        needed: Vaultwarden's card has no key.

        Returns postgres.restore_while_stopped's result, with "what":
        "files" for its messages, and "settings": "names_database" when
        config.json was left out."""
        if not self.uses_postgresql:
            raise VaultwardenError("vaultwarden: this backup holds a PostgreSQL database and Vaultwarden now uses SQLite.")
        self._require_stopped()
        chosen = {}

        def ready(own):
            names = self._own_members(own)
            if elsewhere and CONFIG in names:
                with zipfile.ZipFile(own) as zf:
                    config = zf.extract(CONFIG, os.path.join(work_dir, "config"))
                if names_database(config):
                    names.remove(CONFIG)
                    chosen["kept_config"] = True
            self._require_folder(database=False)
            mounted.refuse_links(self.data_dir, names, VaultwardenError, "vaultwarden")
            blocked = self._unwritable(names, database=False)
            if blocked:
                raise VaultwardenError(
                    f"vaultwarden: Backuparr can't write {blocked} - mount the data folder read-write to restore, "
                    "and run Vaultwarden as Backuparr's user (it runs as root by default)")
            chosen["names"] = names

        def restore_files(own):
            written = 0
            try:
                with zipfile.ZipFile(own) as zf:
                    for name in chosen["names"]:
                        self._write(zf, zf.getinfo(name), name)
                        written += 1
            except (AppError, OSError, zipfile.BadZipFile) as exc:
                # Some of the backup's files may be written and others not.
                exc.settings_damaged = True
                raise
            logger.info("vaultwarden: restored %d files into %s - start Vaultwarden to load them", written,
                        self.data_dir)

        result = postgres.restore_while_stopped("vaultwarden", "Vaultwarden", archive, work_dir, database,
                                                error=VaultwardenError, still_running=self._answering, ready=ready,
                                                restore_settings=restore_files)
        result["what"] = "files"
        if result["settings"] == "restored" and chosen.get("kept_config"):
            logger.info("vaultwarden: left %s as it was: the backup's names a database, and this restore goes to a "
                        "different target", CONFIG)
            result["settings"] = "names_database"
        return result
