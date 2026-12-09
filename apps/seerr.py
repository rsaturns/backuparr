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
account (user 1, which Seerr never deletes: its email, which Seerr
lowercases, and its creation time) must be the one Seerr's API shows, and
its counts - media, requests, pending, approved and declined requests,
users, issues and open issues - within what the API gives just before and
just after reading it. A Seerr moved to PostgreSQL keeps its old
db/db.sqlite3 in its folder: backing that up would miss everything since
the move. A copy of the same Seerr none of whose counts have changed can't
be told apart. The Restore tab's check, run while Seerr is still up, runs
the same checks on the folder and database a restore will replace, so the
restore's check that Seerr is stopped is about that Seerr.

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
import io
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
from apps.servarr import SameHostSession, UnsafeRedirectError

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
# How often the right-database check reads Seerr's API and the database
# again before refusing: a request or scan can change a count in between.
_DATA_TRIES = 3
# Seerr's request and issue statuses (server/constants/media.ts and
# issue.ts at 18a90b4ed962): PENDING 1, APPROVED 2, DECLINED 3; OPEN 1.
_REQUEST_STATUSES = (1, 2, 3)
_OPEN_ISSUE = 1
# How often a restore asks Seerr's status again when the request times out:
# a busy or hung Seerr still runs, and on PostgreSQL nothing else shows it
# (#332's review).
_STATUS_TRIES = 3
_STATUS_TIMEOUT_S = 5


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


def _email(value):
    """An email as Seerr's API gives it: Seerr lowercases it when reading it
    (server/entity/User.ts L61-67 at 18a90b4ed962), and an owner row from
    before that can still hold capitals."""
    return str(value or "").lower()


def _counts_sql(table):
    """The counts the right-database check compares, as one SELECT of
    columns c1..c8, the same order as Seerr's API gives them (_api_data()).
    table(name) names a table for the database's engine. Requests by status
    count only those with their media, as Seerr's /request/count does."""
    requests = f'{table("media_request")} AS r JOIN {table("media")} AS m ON m.id = r."mediaId"'
    parts = [f'SELECT count(*) FROM {table("media")}', f'SELECT count(*) FROM {table("media_request")}',
             *(f"SELECT count(*) FROM {requests} WHERE r.status = {status}" for status in _REQUEST_STATUSES),
             f'SELECT count(*) FROM {table("user")}', f'SELECT count(*) FROM {table("issue")}',
             f'SELECT count(*) FROM {table("issue")} WHERE status = {_OPEN_ISSUE}']
    return "SELECT " + ", ".join(f"({part}) AS c{index}" for index, part in enumerate(parts, 1))


def sqlite_data(path):
    """What the right-database check compares in the SQLite database at
    path: ((the owner's email, its creation time) or None, (the counts))."""
    db = sqlite_snapshot.open_ro(path)
    try:
        owner = db.execute('SELECT email, "createdAt" FROM "user" WHERE id = 1').fetchone()
        counts = db.execute(_counts_sql(lambda name: f'"{name}"')).fetchone()
    finally:
        db.close()
    return ((_email(owner[0]), created_ms(owner[1])) if owner else None), tuple(counts)


def same_data(found, before, after=None):
    """Whether a database's data (sqlite_data()'s form) is that of the Seerr
    whose API gave before, and after if given: its owner is the one either
    answer shows, and each count lies within the two answers. A count the
    API didn't give isn't compared."""
    answers = [before] if after is None else [before, after]
    if found[0] is None or found[0] not in [answer[0] for answer in answers]:
        return False
    for index, count in enumerate(found[1]):
        given = [answer[1][index] for answer in answers]
        if None in given:
            continue
        if count is None or not min(given) <= count <= max(given):
            return False
    return True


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

    def _get(self, path, params=None):
        res = self.session.get(f"{self.url}/api/v1/{path}", params=params, timeout=10)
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
        """What Seerr's API says the right-database check compares, in
        sqlite_data()'s form."""
        owner = self._get("user/1")
        about = self._get("settings/about")
        requests_by_status = self._get("request/count")
        issues = self._get("issue/count")
        users = self._get("user", {"take": 1, "skip": 0}).get("pageInfo")
        users = users if isinstance(users, dict) else {}
        counts = (about.get("totalMediaItems"), about.get("totalRequests"), requests_by_status.get("pending"),
                  requests_by_status.get("approved"), requests_by_status.get("declined"), users.get("results"),
                  issues.get("total"), issues.get("open"))
        return (_email(owner.get("email")), created_ms(owner.get("createdAt"))), tuple(_number(c) for c in counts)

    def _check_data(self, read, refusal, before=None):
        """Refuses a database that isn't the one this Seerr uses now
        (same_data()): read() returns the database's data, compared with
        Seerr's API just before (before, if given) and just after. Tried
        _DATA_TRIES times, as a request or scan can change a count in
        between. Raises SeerrError("seerr: " + refusal)."""
        for _try in range(_DATA_TRIES):
            before = before or self._api_data()
            found = read()
            if same_data(found, before):
                return
            after = self._api_data()
            if same_data(found, before, after):
                return
            before = after
        raise SeerrError(f"seerr: {refusal}")

    def _sqlite_error(self, exc):
        """A SeerrError for an error reading Seerr's SQLite database."""
        if "no such table" in str(exc):
            return SeerrError(f"seerr: {DATABASE} in {self.data_dir} isn't Seerr's database ({exc}).")
        return SeerrError(f"seerr: can't read {DATABASE} in {self.data_dir} ({exc}) - check its permissions")

    def _check_sqlite(self, path, before=None, copy_from=None):
        """_check_data() on the SQLite database at path. copy_from: the live
        database, copied to path again for each try (a backup's snapshot),
        as a count can change and change back while it's copied."""
        def read():
            try:
                if copy_from:
                    problems = sqlite_snapshot.snapshot(copy_from, path)
                    if problems:
                        raise SeerrError(f"seerr: the copy of {DATABASE} failed SQLite's integrity check "
                                         f"({'; '.join(problems[:3])})")
                return sqlite_data(path)
            except sqlite3.Error as exc:
                raise self._sqlite_error(exc) from exc

        self._check_data(read, f"{DATABASE} in {self.data_dir} isn't the database this Seerr uses now: {_TURN_ON}",
                         before)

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
        counts = _counts_sql(lambda name: f'ONLY public."{name}"')
        rows = postgres.query("seerr", settings, f"""
            SELECT u.id, u.email, floor(extract(epoch FROM u."createdAt") * 1000)::bigint, c.*
            FROM (SELECT 1) AS one LEFT JOIN ONLY public."user" AS u ON u.id = 1 CROSS JOIN ({counts}) AS c""",
                              major=major)
        row = rows[0] if rows and len(rows[0]) == 11 else [None] * 11
        owner = (_email(row[1]), _number(row[2])) if row[0] is not None else None
        return owner, tuple(_number(count) for count in row[3:])

    def _prove_its_own(self, settings, major):
        """Test connection's and each backup's proof (postgres.AppDatabase):
        the database is the one this Seerr uses now."""
        self._check_data(lambda: self._postgres_data(settings, major),
                         "this database isn't the one this Seerr uses now: check the database's host and name.")

    # Test connection and backups --------------------------------------------

    def _checked(self):
        """Test connection's checks, which change nothing: the folder is this
        Seerr's, and so is the database it uses now, SQLite or PostgreSQL.
        Returns (Seerr's version, the database's clause for the message)."""
        version, client_id = self.identity()
        self._require_folder(client_id, database=not self.uses_postgresql)
        if not self.uses_postgresql:
            database = self._path(*DATABASE.split("/"))
            try:
                migration_level(database)
            except sqlite3.Error as exc:
                raise self._sqlite_error(exc) from exc
            self._check_sqlite(database)
        return version, self._database_clause(None)

    def check_restore_target(self):
        """The Restore tab's check, while Seerr still runs (#301): the folder
        and the database a restore will replace are this Seerr's, as for a
        backup. A restore then refuses while this Seerr answers. On
        PostgreSQL that's the only sign it runs: its connection pool closes
        idle sessions after about 10 seconds."""
        self._checked()

    def test_connection(self):
        version, clause = self._checked()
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
        self._check_sqlite(database, before, copy_from=self._path(*DATABASE.split("/")))
        try:
            migration = migration_level(database)
        except sqlite3.Error as exc:
            raise self._sqlite_error(exc) from exc
        settings = os.path.join(dest_dir, SETTINGS)
        shutil.copyfile(self._path(SETTINGS), settings)
        self._settings(settings)

        manifest = {"seerr_version": version, "client_id": client_id, "migration": migration}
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

    def _stopped(self):
        """For a restore: False while Seerr answers its status; True for any
        other answer or a request that never connects (refused, a name that
        doesn't resolve, or a connection that times out on every try: a
        firewall dropping it once Seerr's port is gone). What says neither
        is asked again, _STATUS_TRIES times in all, then None is returned:
        a connection made that gets no answer in time (a busy or hung Seerr
        still runs), a proxy's 429 (too many requests), a TLS error or a
        redirect to another host (#332's reviews)."""
        never_connected = 0
        for _try in range(_STATUS_TRIES):
            try:
                res = self.session.get(f"{self.url}/api/v1/status", timeout=_STATUS_TIMEOUT_S)
            except requests.ConnectTimeout:  # a Timeout too: lost packets, or nothing there
                never_connected += 1
                continue
            except (requests.Timeout, requests.exceptions.SSLError, UnsafeRedirectError):
                continue
            except requests.RequestException:
                return True
            if res.status_code == 429:
                continue
            return not res.ok
        return True if never_connected == _STATUS_TRIES else None

    def _require_stopped(self):
        stopped = self._stopped()
        if stopped is None:
            raise SeerrError(f"seerr: Seerr gave no clear answer in {_STATUS_TRIES} tries, so Backuparr can't tell it's "
                             "stopped: stop it, then restore again.")
        if not stopped:
            raise SeerrError("seerr: stop Seerr before restoring - it's still answering at " + self.url)

    def _check_stopped(self):
        self._require_stopped()
        mounted.claim_database(self._path(*DATABASE.split("/")), SeerrError, "seerr", "Seerr")

    def _holds(self, name, content):
        """Whether the file name in the data folder still holds content: a
        link, which the writes refuse, never does."""
        try:
            fd = os.open(self._path(name), os.O_RDONLY | os.O_NOFOLLOW)
        except OSError:
            return False
        with os.fdopen(fd, "rb") as f:
            return f.read() == content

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
        self._require_stopped()
        extracted = {}

        def ready(own):
            extracted["settings"] = self._own_settings(own, work_dir)
            mounted.refuse_links(self.data_dir, [SETTINGS], SeerrError, "seerr")
            self._require_folder(database=False)
            self._require_writable((self._path(SETTINGS),))
            with open(self._path(SETTINGS), "rb") as f:
                extracted["original"] = f.read()

        def restore_settings(_own):
            try:
                mounted.copy_in_place(extracted["settings"], self.data_dir, SETTINGS, SeerrError, "seerr")
            except (AppError, OSError) as exc:
                # The file was emptied before the copy: put Seerr's own back.
                try:
                    mounted.write_in_place(io.BytesIO(extracted["original"]), self.data_dir, SETTINGS, SeerrError,
                                           "seerr")
                except (AppError, OSError):
                    exc.settings_damaged = not self._holds(SETTINGS, extracted["original"])
                raise
            logger.info("seerr: restored the settings into %s - start Seerr to load them", self.data_dir)

        return postgres.restore_while_stopped("seerr", "Seerr", archive, work_dir, database, error=SeerrError,
                                              still_running=lambda: self._stopped() is not True, ready=ready,
                                              restore_settings=restore_settings)
