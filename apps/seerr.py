"""Backup/restore driver for Seerr's config folder.

Seerr has no API that exports or imports its data, so its config folder
(/app/config in the official image) is mounted into Backuparr as data_dir,
and the driver works on the two files Seerr's backup guide covers:

- db/db.sqlite3: users, requests, issues, the blocklist, watchlists and
  signed-in sessions. It's copied with SQLite's online backup, which takes
  a consistent snapshot while Seerr keeps writing to it - through a
  read-only mount too.
- settings.json: everything on Seerr's Settings pages - the Plex, Jellyfin
  or Emby connection, Radarr/Sonarr, notification agents - plus its API
  key and clientId, the id Plex knows this Seerr by. So a restored Seerr
  keeps working with Plex and with everything that calls its API.

Left out: the image cache and logs.

On PostgreSQL (#301; checked on Seerr v3.5.2, source at 18a90b4ed962, and
in a probe on PostgreSQL 16, 17 and 18), the data is in the database, not
the folder, and only Seerr's DB_TYPE environment variable says so
(server/utils/dbType.ts): its API doesn't. So the card's "Uses PostgreSQL"
switch says it, and the run dumps the database with the card's database
login (apps/postgres.py) beside a zip of settings.json and
backuparr-seerr.json: the same shape as every PostgreSQL backup. Seerr's
database settings are only ever environment variables, never in
settings.json, so its settings go back to any target.

The database must be the one this Seerr uses now, on SQLite too: its owner
account (user 1, which Seerr never deletes: its email and creation time)
must be the one Seerr's API shows, and its media and request counts those
the API gives just before or just after reading it. A Seerr moved to
PostgreSQL keeps its old db/db.sqlite3 in its folder: backing that up
would miss everything since the move. An unchanged copy of the same Seerr
can't be told apart.

A restore writes the files back, and is only possible while Seerr is
stopped: overwriting the database of a running server would corrupt it.
Seerr doesn't close its database on shutdown, so its -wal file stays behind
and says nothing about whether it's running. Instead the restore asks
SQLite for sole use of the database - refused while Seerr has it open -
which also folds a stopped Seerr's leftover -wal into the database, so no
stale log is replayed over the restored one. On PostgreSQL, the database is
restored first, all or nothing, refused while any other session is on it,
then settings.json is written; the user starts Seerr afterwards.

Auth: the API key goes in the X-Api-Key header, which leaves Authorization
free for a reverse proxy's own credentials. Seerr only accepts it once its
setup has created the admin account.
"""
import json
import logging
import os
import shutil
import sqlite3
import tempfile
import zipfile
from datetime import datetime, timedelta, timezone

import requests

from apps import mounted, postgres, sqlite_snapshot
from apps.base import AppError
from apps.servarr import SameHostSession

logger = logging.getLogger(f"backuparr.{__name__}")

MANIFEST = "backuparr-seerr.json"
DATABASE = "db/db.sqlite3"
SETTINGS = "settings.json"
_MEMBERS = {MANIFEST, DATABASE, SETTINGS}
# On PostgreSQL (#301): Backuparr's zip of Seerr's settings, beside the dump.
OWN_BACKUP = "seerr.zip"
_OWN_MEMBERS = {MANIFEST, SETTINGS}
# Seerr's own tables (#301's probe, v3.5.2): other apps' databases don't have them.
_TABLES = {"user", "media", "media_request", "season_request", "migrations"}
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
_TURN_ON = "if Seerr uses PostgreSQL, turn on Uses PostgreSQL and add its database login."


class SeerrError(AppError):
    pass


class DatabaseLoginRequiredError(SeerrError):
    """Seerr's card says it uses PostgreSQL and has no database login. Test
    connection then shows the card's database settings."""
    needs_database = True


def migration_level(path):
    """The newest of Seerr's database migrations applied to the database at
    path - Seerr migrates older databases forward on start, but can't read
    a newer one."""
    db = sqlite_snapshot.open_ro(path)
    try:
        return db.execute("SELECT max(timestamp) FROM migrations").fetchone()[0] or 0
    finally:
        db.close()


def is_seerr_backup(path):
    return mounted.is_backup_zip(path, {MANIFEST})


def created_ms(value):
    """A creation time as Seerr gives it ("2026-12-06T18:19:37.601Z" from its
    API, "2026-12-06 18:19:38" in UTC from its SQLite database), in whole
    milliseconds since 1970, or None. Its API drops anything finer than a
    millisecond, as JavaScript's dates do."""
    text = str(value or "").strip().replace(" ", "T", 1)
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return (moment - _EPOCH) // timedelta(milliseconds=1)


def _number(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def sqlite_data(path):
    """What the right-database check compares in the SQLite database at
    path: ((the owner's email, its creation time), media, requests)."""
    db = sqlite_snapshot.open_ro(path)
    try:
        owner = db.execute('SELECT email, "createdAt" FROM "user" WHERE id = 1').fetchone()
        media = db.execute("SELECT count(*) FROM media").fetchone()[0]
        requests_made = db.execute("SELECT count(*) FROM media_request").fetchone()[0]
    finally:
        db.close()
    return ((owner[0], created_ms(owner[1])) if owner else None), media, requests_made


class SeerrApp(postgres.AppDatabase):
    name = "seerr"
    label = "Seerr"
    # PostgreSQL (#301): what postgres.AppDatabase needs.
    db_error = SeerrError
    db_login_required = DatabaseLoginRequiredError
    db_not_theirs = "this database isn't Seerr's: enter Seerr's database."

    def __init__(self, url, api_key, data_dir=None, timeout=30, db_postgresql=False, db_host=None, db_port=None,
                 db_name=None, db_username=None, db_password=None, db_tls=False, db_trusted_cert=None):
        self.url = url.rstrip("/")
        self.data_dir = data_dir or None
        self.timeout = timeout
        self.session = SameHostSession(self.url)
        self.session.headers.update({"X-Api-Key": api_key, "Accept": "application/json"})
        # The card's switch: Seerr's API doesn't say which database it uses.
        self.uses_postgresql = bool(db_postgresql)
        self._db = (db_host, db_port, db_name, db_username, db_password, bool(db_tls), db_trusted_cert)

    def _get(self, path):
        res = self.session.get(f"{self.url}/api/v1/{path}", timeout=10)
        if res.status_code in (401, 403):
            raise SeerrError(
                "seerr: unauthorized - check the API key (Settings > General), "
                "and finish Seerr's setup first"
            )
        res.raise_for_status()
        data = res.json()
        if not isinstance(data, dict):
            raise SeerrError(f"seerr: unexpected answer from /api/v1/{path}")
        return data

    def identity(self):
        """Seerr's version (from an admin-only endpoint, so it also proves
        the API key) and its clientId."""
        version = self._get("settings/about").get("version")
        public = self.session.get(f"{self.url}/api/v1/settings/public", timeout=10)
        public.raise_for_status()
        return version, public.json().get("plexClientIdentifier")

    def _path(self, *parts):
        return os.path.join(self.data_dir, *parts)

    @staticmethod
    def _settings(path):
        try:
            with open(path, encoding="utf-8") as f:
                settings = json.load(f)
        except (OSError, ValueError) as exc:
            raise SeerrError(f"seerr: can't read {SETTINGS} ({exc})") from exc
        if not isinstance(settings, dict) or not isinstance(settings.get("main"), dict):
            raise SeerrError(f"seerr: {SETTINGS} isn't Seerr's settings file")
        return settings

    def _require_folder(self, client_id=None, database=True):
        """database: the folder must hold Seerr's SQLite database, as it does
        unless Seerr uses PostgreSQL."""
        mounted.require_dir(self.data_dir, SeerrError, "seerr", "data folder", "Seerr's /app/config folder",
                            "mount the folder Seerr has at /app/config there")
        if not os.path.isfile(self._path(SETTINGS)):
            raise SeerrError(
                f"seerr: {self.data_dir} doesn't look like Seerr's config folder (no {SETTINGS}) - "
                "mount the folder Seerr has at /app/config, not a folder inside it (a new install creates it on first start)"
            )
        if database and not os.path.isfile(self._path(*DATABASE.split("/"))):
            raise SeerrError(f"seerr: {self.data_dir} has no {DATABASE}: {_TURN_ON}")
        found = self._settings(self._path(SETTINGS)).get("clientId")
        if client_id and found and found != client_id:
            raise SeerrError(
                f"seerr: {self.data_dir} holds another Seerr server's data (client id {found}, "
                f"this server is {client_id}) - check the volume mount"
            )

    def app_version(self):
        return self.identity()[0]

    def database_type(self):
        """"postgresql" or "sqlite", as the card's switch says (#301)."""
        return "postgresql" if self.uses_postgresql else "sqlite"

    # The database this Seerr uses now (#301) --------------------------------

    def _api_data(self):
        """What Seerr's API says the right-database check compares:
        ((the owner's email, its creation time), media, requests)."""
        owner = self._get("user/1")
        about = self._get("settings/about")
        return ((owner.get("email"), created_ms(owner.get("createdAt"))),
                _number(about.get("totalMediaItems")), _number(about.get("totalRequests")))

    def _check_data(self, read, refusal, before=None):
        """Refuses a database that isn't the one this Seerr uses now: its
        owner account must be the one Seerr's API shows, and its media and
        request counts those the API gives just before (before, if given,
        else read now) or just after read() returns the database's own, as
        sqlite_data() does. Raises SeerrError("seerr: " + refusal)."""
        before = before or self._api_data()
        found = read()
        if found[0] is None or (found != before and found != self._api_data()):
            raise SeerrError(f"seerr: {refusal}")

    def _check_sqlite(self, path, before=None):
        self._check_data(lambda: sqlite_data(path),
                         f"{DATABASE} in {self.data_dir} isn't the database this Seerr uses now: {_TURN_ON}", before)

    # PostgreSQL (#301): what postgres.AppDatabase needs ---------------------

    def _uses_postgresql(self, status):
        """The card's switch: Seerr's API doesn't say."""
        return self.uses_postgresql

    @staticmethod
    def _tables_problem(tables):
        """Why these tables aren't Seerr's, or None."""
        return None if _TABLES <= tables else SeerrApp.db_not_theirs

    def _postgres_data(self, settings, major):
        """sqlite_data()'s values from Seerr's PostgreSQL database."""
        rows = postgres.query("seerr", settings, """
            SELECT u.id, u.email, floor(extract(epoch FROM u."createdAt") * 1000)::bigint,
                   (SELECT count(*) FROM ONLY public.media), (SELECT count(*) FROM ONLY public.media_request)
            FROM (SELECT 1) AS one LEFT JOIN ONLY public."user" AS u ON u.id = 1""", major=major)
        owner_id, email, created, media, requests_made = rows[0] if rows and len(rows[0]) == 5 else (None,) * 5
        owner = (email, _number(created)) if owner_id is not None else None
        return owner, _number(media), _number(requests_made)

    def _prove_its_own(self, settings, major):
        """Test connection's and each backup's proof (postgres.AppDatabase):
        the database is the one this Seerr uses now."""
        self._check_data(lambda: self._postgres_data(settings, major),
                         "this database isn't the one this Seerr uses now: check the database's host and name.")

    # Test connection and backups --------------------------------------------

    def test_connection(self):
        version, client_id = self.identity()
        self._require_folder(client_id, database=not self.uses_postgresql)
        if not self.uses_postgresql:
            try:
                migration_level(self._path(*DATABASE.split("/")))
                self._check_sqlite(self._path(*DATABASE.split("/")))
            except sqlite3.Error as exc:
                raise SeerrError(f"seerr: can't read {DATABASE} in {self.data_dir} ({exc}) - check its permissions") from exc
        clause = self._database_clause(None)
        if not os.access(self.data_dir, os.W_OK):
            return f"seerr {version or '?'} reachable{clause}; data folder is read-only, so backups work but restores won't"
        return f"seerr {version or '?'} reachable, data folder OK{clause}"

    def backup(self, dest_dir):
        version, client_id = self.identity()
        self._require_folder(client_id, database=not self.uses_postgresql)
        if self.uses_postgresql:
            return postgres.backup_with_database("seerr", "Seerr", self._postgres_for(None), dest_dir,
                                                 self._check_database,
                                                 lambda: self._settings_backup(dest_dir, version, client_id))
        logger.info("seerr: copying the database and settings (no image cache or logs)...")
        os.makedirs(os.path.join(dest_dir, "db"), exist_ok=True)

        database = os.path.join(dest_dir, *DATABASE.split("/"))
        before = self._api_data()
        problems = sqlite_snapshot.snapshot(self._path(*DATABASE.split("/")), database)
        if problems:
            raise SeerrError(f"seerr: the copy of {DATABASE} failed SQLite's integrity check "
                             f"({'; '.join(problems[:3])})")
        self._check_sqlite(database, before)
        settings = os.path.join(dest_dir, SETTINGS)
        shutil.copyfile(self._path(SETTINGS), settings)
        self._settings(settings)

        manifest = {"seerr_version": version, "client_id": client_id, "migration": migration_level(database)}
        with open(os.path.join(dest_dir, MANIFEST), "w") as f:
            json.dump(manifest, f, indent=2)
        logger.info("seerr: backed up the database and settings from Seerr %s", version or "?")
        return dest_dir

    def _settings_backup(self, dest_dir, version, client_id):
        """On PostgreSQL: a zip of settings.json and backuparr-seerr.json, which
        goes beside the dump."""
        logger.info("seerr: copying the settings (the database is dumped next)...")
        os.makedirs(dest_dir, exist_ok=True)
        work = tempfile.mkdtemp(prefix="seerr-settings-", dir=dest_dir)
        try:
            settings = os.path.join(work, SETTINGS)
            shutil.copyfile(self._path(SETTINGS), settings)
            self._settings(settings)
            path = os.path.join(dest_dir, OWN_BACKUP)
            with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
                zf.write(settings, SETTINGS)
                zf.writestr(MANIFEST, json.dumps({"seerr_version": version, "client_id": client_id}, indent=2))
        finally:
            shutil.rmtree(work, ignore_errors=True)
        return path

    # Restores ---------------------------------------------------------------

    def _answering(self):
        try:
            return self.session.get(f"{self.url}/api/v1/status", timeout=5).ok
        except requests.RequestException:
            return False

    def _check_stopped(self):
        if self._answering():
            raise SeerrError("seerr: stop Seerr before restoring - it's still answering at " + self.url)
        mounted.claim_database(self._path(*DATABASE.split("/")), SeerrError, "seerr", "Seerr")

    def _require_writable(self, paths):
        if not all(os.access(p, os.W_OK) for p in (self.data_dir, *paths)):
            raise SeerrError(
                f"seerr: Seerr's files in {self.data_dir} aren't writable - mount the data folder "
                "read-write to restore, and run Backuparr as Seerr's user (1000:1000 in the official image)"
            )

    def restore_from_file(self, local_zip_path):
        """Writes the backup's database and settings.json over Seerr's while
        Seerr is stopped. Files are rewritten in place, so they keep Seerr's
        owner and permissions."""
        if not is_seerr_backup(local_zip_path):
            raise SeerrError("seerr: this file isn't a Seerr backup made by Backuparr")
        with zipfile.ZipFile(local_zip_path) as zf:
            names = {i.filename for i in zf.infolist() if not i.is_dir()}
        if names != _MEMBERS:
            unexpected = sorted(names - _MEMBERS) or sorted(_MEMBERS - names)
            raise SeerrError(f"seerr: unexpected contents in the backup: {unexpected[0]!r}")
        if self.uses_postgresql:
            raise SeerrError("seerr: this backup holds a SQLite database and Seerr now uses PostgreSQL.")
        # First: the folder check reads settings.json.
        mounted.refuse_links(self.data_dir, [DATABASE, SETTINGS], SeerrError, "seerr")
        self._require_folder()
        target = self._path(*DATABASE.split("/"))
        settings = self._path(SETTINGS)
        self._require_writable((os.path.dirname(target), target, settings))

        with tempfile.TemporaryDirectory(prefix="seerr-restore-") as work:
            with zipfile.ZipFile(local_zip_path) as zf:
                restored = zf.extract(DATABASE, work)
                restored_settings = zf.extract(SETTINGS, work)
            client_id = self._settings(restored_settings).get("clientId")
            try:
                backup_level = migration_level(restored)
            except sqlite3.Error as exc:
                raise SeerrError(f"seerr: the backup's database can't be read ({exc})") from exc
            installed = migration_level(target)
            if backup_level > installed:
                raise SeerrError(
                    "seerr: this backup comes from a newer Seerr than the one installed - update Seerr first"
                )
            self._check_stopped()
            mounted.copy_in_place(restored, self.data_dir, DATABASE, SeerrError, "seerr")
            mounted.copy_in_place(restored_settings, self.data_dir, SETTINGS, SeerrError, "seerr")
        mounted.remove_journal_files(target)
        logger.info("seerr: restored the database and settings (client id %s) into %s - start Seerr to load them",
                    client_id or "?", self.data_dir)

    def _own_settings(self, own, work_dir):
        """settings.json from Backuparr's zip of Seerr's settings (own),
        extracted into work_dir and checked."""
        with zipfile.ZipFile(own) as zf:
            names = {i.filename for i in zf.infolist() if not i.is_dir()}
            if names != _OWN_MEMBERS:
                unexpected = sorted(names - _OWN_MEMBERS) or sorted(_OWN_MEMBERS - names)
                raise SeerrError(f"seerr: unexpected contents in the backup's settings: {unexpected[0]!r}")
            path = zf.extract(SETTINGS, os.path.join(work_dir, "settings"))
        self._settings(path)
        return path

    def restore_with_database(self, archive, work_dir, database, elsewhere=False, card_key=None):
        """Restores a backup with a PostgreSQL dump (#301) while Seerr is
        stopped, database first: refused while Seerr answers or any other
        session is on its database, and before anything changes when
        settings.json can't be written; then the database is replaced, all
        or nothing, and settings.json written in place. database: Settings
        with Seerr's own login. Seerr's settings never name its database, so
        they're restored to a different target too (elsewhere and card_key
        aren't needed).

        Returns postgres.restore_while_stopped's result."""
        if not self.uses_postgresql:
            raise SeerrError("seerr: this backup holds a PostgreSQL database and Seerr now uses SQLite.")
        extracted = {}

        def ready(own):
            extracted["settings"] = self._own_settings(own, work_dir)
            mounted.refuse_links(self.data_dir, [SETTINGS], SeerrError, "seerr")
            self._require_folder(database=False)
            self._require_writable((self._path(SETTINGS),))

        def restore_settings(_own):
            mounted.copy_in_place(extracted["settings"], self.data_dir, SETTINGS, SeerrError, "seerr")
            logger.info("seerr: restored the settings into %s - start Seerr to load them", self.data_dir)

        return postgres.restore_while_stopped("seerr", "Seerr", archive, work_dir, database, error=SeerrError,
                                              still_running=self._answering, ready=ready,
                                              restore_settings=restore_settings)
