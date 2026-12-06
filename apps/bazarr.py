"""Backup/restore driver for Bazarr's own backup feature.

Bazarr's backup zip (bazarr.db via SQLite's .backup(), plus config.yaml) is
created, listed and deleted through /api/system/backups with the X-API-KEY
header. Its quirks:

- The download route, /system/backup/download/<filename>, is outside the
  /api blueprint and gated by Bazarr's web auth (Settings > General >
  Security) instead of the API key: it works with "None" or "Basic" (the
  card's username and password), not "Forms".
- A backup is listed as soon as the file is created, before a large
  database is written, and downloading it then returns a truncated zip with
  no error. backup() downloads again until the zip reads back whole.
- When its own SQLite backup fails, Bazarr logs it and still writes the zip
  with config.yaml alone, so a backup without a dump must hold a bazarr.db
  with Bazarr's tables (#301).
- There's no upload restore: Bazarr only restores a file already in its own
  backup folder, named bazarr_backup_v<anything>.zip (anything else is a
  500). restore_from_file() copies the archive into that mounted folder
  under such a name, then calls the restore API. Bazarr restores it at its
  next start, before its web server answers, and restarts itself through
  its own launcher, also in Docker; every restore waits for it to answer
  again and checks the API key.

The backup run deletes Bazarr's copy once Backuparr's own backup is
confirmed good (#304, backups.app_copies). Bazarr lists a backup's size and
date only as text (such as "1.2 MB" and "Nov 30 2026"); they're saved once
the download reads back whole, as the size grows while it's written.

On PostgreSQL (#301; checked on Bazarr 1.6.2, source at 8c68f16a1e12, and
in the lab on PostgreSQL 16, 17 and 18), Bazarr's own backup holds only
config.yaml (utilities/backup.py L87), so the run also dumps its database
with the card's database login (apps/postgres.py) and returns a folder
holding Bazarr's backup unchanged, the dump and backuparr-postgresql.json.
Its status API says which database it uses (since 1.4.5). The database must
be Bazarr's: it has Bazarr's tables, and isn't missing every series and
movie Bazarr's API lists first. Bazarr keeps nothing about a backup in its
database, so that's as close as the check gets: two Bazarrs of the same
Sonarr and Radarr look alike.

Its restore needs both config.yaml and bazarr.db, and on PostgreSQL skips
bazarr.db without deleting it (L138-L176), so it restores nothing from its
own PostgreSQL backups. Backuparr adds an empty bazarr.db to the copy it
hands over, only once Bazarr says it uses PostgreSQL: on SQLite, Bazarr's
restore puts that file in place of its database. The empty file stays in
Bazarr's restore folder.
"""
import logging
import os
import re
import shutil
import sqlite3
import tempfile
import time
import zipfile

import requests

from apps import mounted, postgres
from apps.base import AppError, listed, note_copy, note_late, poll_until, reached_app, save_stream
from apps.servarr import START_WAIT_S, SameHostSession

logger = logging.getLogger(f"backuparr.{__name__}")

# Bazarr's own tables (#301's Bazarr lab trial, 1.6.2): other apps' databases
# don't have them.
_TABLES = {"system", "table_shows", "table_movies", "table_settings_languages"}
# How many series and movies the right-database check asks Bazarr for.
_LISTED = 25
# How long a restore waits for Bazarr to answer again after its own restore:
# two restarts, about 30 s in the lab, padded for a Pi or an HDD.
BACK_UP_S = 5 * 60
_BACK_POLL_S = 3
_START_POLL_S = 5
_NO_DATABASE = ("bazarr: Bazarr's backup holds no database: see Bazarr's log, and if Bazarr uses PostgreSQL, update "
                "it to 1.4.5 or later.")


class BazarrError(AppError):
    pass


def _on_postgres(status):
    """Whether Bazarr's status (/api/system/status's data) says it keeps its
    data in PostgreSQL: "Postgresql 18.7". Bazarr before 1.4.5 doesn't say."""
    return str(status.get("database_engine") or "").lower().startswith("postgres")


class DatabaseLoginRequiredError(BazarrError):
    """Bazarr keeps its data in PostgreSQL and the card has no database
    login. Test connection then shows the card's database settings."""
    needs_database = True


def _complete_zip(path):
    """Whether every member reads back with the right CRC. testzip() returns
    the first bad member's name rather than raising."""
    try:
        with zipfile.ZipFile(path) as archive:
            return archive.testzip() is None
    except (zipfile.BadZipFile, OSError):
        return False


def database_tables(path):
    """The tables of the bazarr.db in Bazarr's backup zip at path: None
    when it has no bazarr.db, an empty set when that isn't a database with
    tables (an empty file, as Bazarr makes with its PostgreSQL settings in
    environment variables)."""
    with zipfile.ZipFile(path) as archive:
        if "bazarr.db" not in archive.namelist():
            return None
        work_dir = tempfile.mkdtemp(prefix="backuparr-bazarr-")
        try:
            db_path = os.path.join(work_dir, "bazarr.db")
            with archive.open("bazarr.db") as src, open(db_path, "wb") as dst:
                shutil.copyfileobj(src, dst, 1024 * 1024)
            try:
                db = sqlite3.connect(f"file:{db_path}?mode=ro&immutable=1", uri=True)
                try:
                    return {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
                finally:
                    db.close()
            except sqlite3.DatabaseError:
                return set()
        finally:
            shutil.rmtree(work_dir, ignore_errors=True)


def holds_database(path):
    """Whether Bazarr's backup zip at path holds its SQLite database."""
    tables = database_tables(path)
    return bool(tables) and _TABLES <= tables


def _config_yaml(path):
    """The text of config.yaml in Bazarr's backup zip at path, or ""."""
    try:
        with zipfile.ZipFile(path) as archive:
            name = next((n for n in archive.namelist() if n.lower() == "config.yaml"), None)
            return archive.read(name).decode("utf-8", "replace") if name else ""
    except (OSError, zipfile.BadZipFile):
        return ""


_SECTION = re.compile(r"""^["']?postgresql["']?\s*:\s*(.*)$""")
_ENABLED = re.compile(r"""(?:^|[\s{,])["']?enabled["']?\s*:\s*["']?(\w+)""")


def names_database(path):
    """Whether the config.yaml in Bazarr's backup zip at path turns PostgreSQL
    on, so it points Bazarr at the database it names: its postgresql
    section's enabled setting (app/config.py), keys quoted or not. A section
    whose setting can't be read counts as naming one: the safe side, as its
    settings are then left alone."""
    lines = _config_yaml(path).splitlines()
    for index, line in enumerate(lines):
        section = _SECTION.match(line)
        if not section:
            continue
        block = [section.group(1)]
        for following in lines[index + 1:]:
            if following.strip() and not following[:1].isspace():
                break
            block.append(following)
        values = [match.group(1).lower() for match in map(_ENABLED.search, block) if match]
        return not values or values[0] in ("true", "yes", "on")
    return False


def _api_key_in(path):
    """The API key in the config.yaml of Bazarr's backup zip at path, or None."""
    lines = _config_yaml(path).splitlines()
    for index, line in enumerate(lines):
        if not re.match(r"""^["']?auth["']?\s*:\s*$""", line):
            continue
        for following in lines[index + 1:]:
            if following.strip() and not following[:1].isspace():
                break
            key = re.match(r"""^\s+["']?apikey["']?\s*:\s*["']?([^\s'"#]+)""", following)
            if key:
                return key.group(1)
    return None


def _with_empty_database(path, work_dir):
    """A copy of Bazarr's backup zip at path, in work_dir, with an empty
    bazarr.db added: Bazarr's restore needs one, and on PostgreSQL leaves
    it unused."""
    target = os.path.join(work_dir, "bazarr-settings.zip")
    with zipfile.ZipFile(path) as source, zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as output:
        for info in source.infolist():
            with source.open(info) as src, output.open(info, "w") as dst:
                shutil.copyfileobj(src, dst, 1024 * 1024)
        output.writestr("bazarr.db", b"")
    return target


class BazarrApp:
    # Its id and its name as people know it, for messages shared with the
    # Servarr apps' database restore (restore_actions._with_database).
    name = "bazarr"
    label = "Bazarr"

    def __init__(self, url, api_key, username=None, password=None, timeout=30, db_host=None, db_port=None,
                 db_name=None, db_username=None, db_password=None, db_tls=False, db_trusted_cert=None):
        self.url = url.rstrip("/")
        self.timeout = timeout
        self.session = SameHostSession(self.url)
        self.session.headers.update({"X-API-KEY": api_key, "Accept": "application/json"})
        self.download_auth = (username, password) if username and password else None
        # The card's database settings (#301), used when Bazarr is on PostgreSQL.
        self._db = (db_host, db_port, db_name, db_username, db_password, bool(db_tls), db_trusted_cert)

    def _status(self):
        res = self.session.get(f"{self.url}/api/system/status", timeout=10)
        if res.status_code == 401:
            raise BazarrError("bazarr: unauthorized - check the API key")
        res.raise_for_status()
        data = res.json().get("data")
        return data if isinstance(data, dict) else {}

    def test_connection(self):
        res = self.session.get(f"{self.url}/api/system/backups", timeout=10)
        if res.status_code == 401:
            raise BazarrError("bazarr: unauthorized - check the API key")
        res.raise_for_status()
        count = len(res.json().get("data", []))
        reached = f"bazarr reachable ({count} existing backup(s) on server)"
        database = self._postgres_for(self._status())
        if database is not None:
            major = self._check_database(database)
            self.card_info = {"database": "postgresql"}
            return f"{reached}, its PostgreSQL {major} database readable"
        if any(self._db[:5]):
            return f"{reached}; it keeps its data in SQLite, so the database settings aren't used"
        return reached

    def app_version(self):
        return self._status().get("bazarr_version")

    def database_type(self):
        """"postgresql" or "sqlite": what Bazarr keeps its data in (#301). A
        Bazarr older than 1.4.5 doesn't say, and counts as SQLite."""
        return "postgresql" if _on_postgres(self._status()) else "sqlite"

    # PostgreSQL (#301) ------------------------------------------------------

    def _database_settings(self):
        """The card's database settings, or None when none are filled in."""
        host, port, name, username, password, tls, trusted = self._db
        if not any((host, port, name, username, password)):
            return None
        return postgres.make_settings("bazarr", host, port, name, username, password, tls, trusted)

    def _postgres_for(self, status):
        """The database settings when Bazarr keeps its data in PostgreSQL, None
        for SQLite. With PostgreSQL and no database login, Test connection and
        backups fail."""
        if not _on_postgres(status):
            return None
        settings = self._database_settings()
        if settings is None:
            raise DatabaseLoginRequiredError("bazarr: Bazarr uses PostgreSQL: add its database login.")
        return settings

    def _check_database(self, settings):
        """Checks the login can read the whole database, that it's Bazarr's own
        login, and that the database is this Bazarr's, changing nothing.
        Returns the server's major version."""
        major = postgres.check_readable("bazarr", settings)
        if not _TABLES <= postgres.table_names("bazarr", settings, major):
            raise BazarrError("bazarr: this database isn't Bazarr's: enter Bazarr's database.")
        # Only Bazarr's own login reads its tables: what an app puts in its
        # database runs with the reader's rights (#326's sixth review).
        role = postgres.app_role("bazarr", settings, major)
        if role is None:
            raise BazarrError("bazarr: this database isn't Bazarr's: enter Bazarr's database.")
        if not postgres.is_apps_login(postgres.login_role("bazarr", settings, major), role):
            raise BazarrError(f"bazarr: enter Bazarr's own database login, {role[0]}, which owns its tables: Backuparr "
                              "reads the database with no other.")
        self._check_library(settings, major)
        return major

    def _listed(self, kind, id_field):
        """The first series or movies Bazarr's API lists, as (id, title)."""
        res = self.session.get(f"{self.url}/api/{kind}", params={"start": 0, "length": _LISTED}, timeout=self.timeout)
        res.raise_for_status()
        items = res.json().get("data")
        return {(item[id_field], str(item.get("title") or "")) for item in items or []
                if isinstance(item, dict) and type(item.get(id_field)) is int}

    def _check_library(self, settings, major):
        """Refuses a database holding none of the first series and movies
        Bazarr lists: another Bazarr's, as Bazarr keeps nothing about a
        backup in its database to look for. Bazarr with nothing listed yet
        can't be told apart."""
        series, movies = self._listed("series", "sonarrSeriesId"), self._listed("movies", "radarrId")
        if not series and not movies:
            return

        def found(table, column, wanted):
            if not wanted:
                return False
            ids = ", ".join(str(item_id) for item_id, _title in sorted(wanted))
            rows = postgres.query("bazarr", settings, f'SELECT "{column}", title FROM ONLY public.{table} '
                                                      f'WHERE "{column}" IN ({ids})', major=major)
            have = {(int(row[0]), row[1] or "") for row in rows if len(row) == 2 and str(row[0]).isdigit()}
            return bool(have & wanted)

        if not found("table_shows", "sonarrSeriesId", series) and not found("table_movies", "radarrId", movies):
            raise BazarrError("bazarr: this database's series and movies aren't this Bazarr's: check the database's "
                              "host and name.")

    # Backups ----------------------------------------------------------------

    def list_backups(self):
        res = self.session.get(f"{self.url}/api/system/backups", timeout=self.timeout)
        res.raise_for_status()
        return res.json().get("data", [])

    def trigger_backup(self):
        res = self.session.post(f"{self.url}/api/system/backups", timeout=self.timeout)
        res.raise_for_status()

    def delete_backup(self, filename):
        res = self.session.delete(
            f"{self.url}/api/system/backups", params={"filename": filename}, timeout=self.timeout
        )
        res.raise_for_status()

    @staticmethod
    def _copy_of(backup):
        """A listed backup in apps.base.note_copy()'s form."""
        return {"name": os.path.basename(str(backup.get("filename") or "")), "size": backup.get("size"),
                "date": backup.get("date")}

    def _listed_copies(self):
        return [self._copy_of(b) for b in self.list_backups() if isinstance(b, dict)]

    def copy_place(self):
        return self.url

    def copy_present(self, copy):
        return listed(copy, self._listed_copies())

    def copies_now(self):
        return self._listed_copies()

    def delete_copy(self, copy):
        self.delete_backup(copy["name"])

    def backup(self, dest_dir, poll_interval=2, timeout_s=180):
        """Bazarr's own backup, downloaded. On PostgreSQL (#301) the database
        is checked first, then dumped beside it: a folder is returned."""
        database = self._postgres_for(self._status())
        major = self._check_database(database) if database is not None else None
        path = self._own_backup(dest_dir, poll_interval, timeout_s)
        if database is None:
            if not holds_database(path):
                raise BazarrError(_NO_DATABASE)
            return path
        return postgres.backup_folder("bazarr", "Bazarr", database, major, path, dest_dir)

    def _own_backup(self, dest_dir, poll_interval, timeout_s):
        before = {b["filename"] for b in self.list_backups()}
        try:
            self.trigger_backup()
        except Exception as exc:
            if reached_app(exc):  # Bazarr got the request: it may still make the backup
                note_late(self, "bazarr", before=[os.path.basename(name) for name in before])
            raise
        logger.info("bazarr: backup triggered, waiting for the file to appear...")

        deadline = time.monotonic() + timeout_s

        def new_file():
            new = {b["filename"] for b in self.list_backups()} - before
            return os.path.basename(sorted(new)[-1]) if new else None

        try:
            new_filename = poll_until(new_file, timeout_s, poll_interval,
                                      lambda waited: logger.info("bazarr: still waiting on the backup file (%ds)...",
                                                                 waited))
            if not new_filename:
                raise BazarrError("bazarr: backup job did not produce a new file in time")
        except Exception:
            # Bazarr took the request, but its file wasn't seen (in time, or a
            # listing failed): it may still appear. Names only.
            note_late(self, "bazarr", before=[os.path.basename(name) for name in before])
            raise
        note_copy(self, "bazarr", new_filename)

        dest = os.path.join(dest_dir, new_filename)
        download_url = f"{self.url}/system/backup/download/{new_filename}"

        # Listed before it's fully written: download until it reads back whole.
        def complete_download():
            with self.session.get(download_url, auth=self.download_auth, timeout=self.timeout, stream=True) as res:
                if res.status_code == 401:
                    raise BazarrError(
                        "bazarr: download unauthorized - if Settings > General > Security is set to "
                        "'Forms', switch it to 'None' or 'Basic' (and enter the Basic auth username and "
                        "password for Bazarr in Backuparr's Settings) for automated backups to work"
                    )
                res.raise_for_status()
                save_stream(res, dest)
            if _complete_zip(dest):
                return True
            logger.info("bazarr: backup file still being written, retrying download...")
            return None

        if not poll_until(complete_download, deadline - time.monotonic(), poll_interval):
            raise BazarrError(f"bazarr: {new_filename} never finished writing on the server in time")

        # Its size and date, now it's whole. Without them, a copy kept after
        # a failed run is matched by its name alone.
        try:
            for copy in self._listed_copies():
                if copy["name"] == new_filename:
                    self.made_copy.update({k: v for k, v in copy.items() if v is not None})
        except (requests.RequestException, ValueError, AttributeError):
            pass
        return dest

    # Restores ---------------------------------------------------------------

    def _answering(self):
        """Bazarr's status while it answers with this session's key, else
        None."""
        try:
            res = self.session.get(f"{self.url}/api/system/status", timeout=5)
            data = res.json().get("data") if res.status_code == 200 else None
            return data if isinstance(data, dict) else None
        except (requests.RequestException, ValueError, AttributeError):
            return None

    def _responds(self):
        """Whether Bazarr itself answers, whatever the key: its status, or a
        refusal of the key. Not a reverse proxy's error while it's down."""
        try:
            res = self.session.get(f"{self.url}/api/system/status", timeout=5)
        except requests.RequestException:
            return False
        if res.status_code == 401:
            return True
        try:
            return res.status_code == 200 and isinstance(res.json().get("data"), dict)
        except (ValueError, AttributeError):
            return False

    def _wait_back(self, before):
        """(back, key_ok) once Bazarr answers again after its own restore, which
        it runs at its next start, before its web server answers: a new
        start time with this session's key, or a refusal of the key, as the
        restored settings brought another. (False, None) after BACK_UP_S.
        before: its start time when the restore was asked for. Bazarr before
        1.1.0 reports none: it's back once it was seen down and answers."""
        down = []

        def answered():
            try:
                res = self.session.get(f"{self.url}/api/system/status", timeout=10)
            except requests.RequestException:
                down.append(True)
                return None
            if res.status_code == 401:
                return True, False
            if res.status_code != 200:
                down.append(True)  # a proxy's error while it restarts
                return None
            try:
                started = (res.json().get("data") or {}).get("start_time")
            except (ValueError, AttributeError):
                return None
            if before is None:
                return (True, True) if down else None
            return (True, True) if started != before else None

        def waiting(seconds):
            logger.info("bazarr: waiting for Bazarr to restore the backup and restart (%ds)...", seconds)

        return poll_until(answered, BACK_UP_S, _BACK_POLL_S, on_wait=waiting) or (False, None)

    def _restore_own(self, zip_path, backup_dir, stem, before):
        """Copies Bazarr's own backup at zip_path into its backup folder (as
        mounted here) as bazarr_backup_v<stem>.zip, asks Bazarr to restore it
        and waits for it to answer again: (back, key_ok), as _wait_back."""
        filename = f"bazarr_backup_v{stem}.zip"
        # Never through a link Bazarr left at that name; readable to Bazarr,
        # which Backuparr's private umask would stop.
        mounted.copy_in_place(zip_path, backup_dir, filename, BazarrError, "bazarr", mode=0o644)
        try:
            res = self.session.patch(
                f"{self.url}/api/system/backups", params={"filename": filename}, timeout=self.timeout
            )
        except requests.exceptions.ConnectionError:
            # Bazarr restarts within this same request: the process tearing
            # itself down before the response finishes sending is the
            # expected outcome, not a failure.
            logger.info("bazarr: connection dropped as expected during restart")
        else:
            if res.status_code in (502, 503, 504):
                # The same dropped connection, as reported by a reverse proxy.
                logger.info("bazarr: proxy returned HTTP %s as expected during restart", res.status_code)
            else:
                res.raise_for_status()
        logger.info("bazarr: Bazarr restores the backup at its next start; waiting up to %d minutes for it",
                    BACK_UP_S // 60)
        back, key_ok = self._wait_back(before)
        if back:
            self._delete_handed_over(filename, key_ok, zip_path)
        return back, key_ok

    def _delete_handed_over(self, filename, key_ok, zip_path):
        """Deletes the copy Bazarr was given, through its own API, once it's
        back: Bazarr lists it among its own backups, and one holding an empty
        bazarr.db would replace its database if restored on SQLite. When the
        restored settings brought another API key, that key - now Bazarr's,
        at this same URL - deletes it."""
        headers = None
        if key_ok is False:
            backup_key = _api_key_in(zip_path)
            if not backup_key:
                logger.warning("bazarr: couldn't delete %s from Bazarr's backups: delete it there", filename)
                return
            headers = {"X-API-KEY": backup_key}
        try:
            res = self.session.delete(f"{self.url}/api/system/backups", params={"filename": filename},
                                      headers=headers, timeout=self.timeout)
            res.raise_for_status()
            logger.info("bazarr: deleted the copy Bazarr was given, %s", filename)
        except requests.RequestException:
            logger.warning("bazarr: couldn't delete %s from Bazarr's backups: delete it there", filename)

    def restore_from_file(self, local_zip_path, bazarr_backup_dir, card_key=None, elsewhere=False):
        """Restores Bazarr's own backup (without a PostgreSQL dump) through
        Bazarr's restore: a SQLite backup onto Bazarr on SQLite, or one
        holding only settings onto Bazarr on PostgreSQL, with an empty
        bazarr.db added. What Bazarr uses comes from its status now, not the
        Restore tab's earlier check. card_key: the card's own API key, None
        for another URL; elsewhere: another URL or database than the card's.

        Returns {"back": bool, "key_ok": bool | None, "settings_only": bool,
        "elsewhere": bool}."""
        # Check Bazarr answers before the restore request: after it, a dropped
        # connection or a proxy's gateway error means a restart, not an outage.
        status = self._status()
        on_postgres = _on_postgres(status)
        tables = database_tables(local_zip_path)
        has_database = bool(tables) and _TABLES <= tables
        if has_database and on_postgres:
            raise BazarrError("bazarr: this backup holds a SQLite database and Bazarr now uses PostgreSQL.")
        if not has_database and not on_postgres:
            raise BazarrError("bazarr: this backup holds no database, and Bazarr on SQLite restores its settings only "
                              "with one.")
        if not has_database and elsewhere and names_database(local_zip_path):
            # As restore_with_database's: they'd point that Bazarr at the original database.
            raise BazarrError("bazarr: this backup's settings name a PostgreSQL database and would point that Bazarr "
                              "at it, so they aren't restored to a different target.")
        if tables is None and not names_database(local_zip_path):
            # No bazarr.db at all, and PostgreSQL off: made while Bazarr used
            # SQLite (its own backup failed). With its PostgreSQL settings in
            # environment variables, Bazarr's backups hold an empty bazarr.db.
            raise BazarrError("bazarr: this backup holds no database, and its settings would move Bazarr from "
                              "PostgreSQL to SQLite.")
        work_dir = tempfile.mkdtemp(prefix="backuparr-bazarr-")
        try:
            zip_path = local_zip_path if tables is not None else _with_empty_database(local_zip_path, work_dir)
            stem = os.path.splitext(os.path.basename(local_zip_path))[0]
            back, key_ok = self._restore_own(zip_path, bazarr_backup_dir, stem, status.get("start_time"))
        finally:
            shutil.rmtree(work_dir, ignore_errors=True)
        return {"back": back, "key_ok": key_ok, "settings_only": not has_database, "elsewhere": card_key is None}

    def restore_with_database(self, archive, work_dir, database, backup_dir=None, elsewhere=False, card_key=None):
        """Restores a backup with a PostgreSQL dump (#301), database first: with
        Bazarr stopped, its database is checked and replaced, all or nothing;
        then, once the user starts Bazarr (within START_WAIT_S), Bazarr
        restores its own backup, with an empty bazarr.db added when it has
        none, and restarts itself. database: Settings with Bazarr's own login.
        backup_dir: Bazarr's backup folder as mounted here. elsewhere: another
        URL or database than the card's, so settings naming a database are
        left out - they'd point Bazarr at the original one. card_key: the
        card's API key (None for another URL).

        Returns {"database": True, "settings": "restored" | "not_started" |
        "not_postgresql" | "names_database" | "upload_failed" (with
        "upload_error", the exception) | "not_back", "restart_unanswered":
        False, "key_changed": bool}."""
        own, dump, info = postgres.unpack_backup(archive, work_dir)
        if self._responds():
            raise BazarrError("bazarr: stop Bazarr before restoring its database: it's still answering.")
        major = postgres.info_major(info)
        if major is None:
            raise BazarrError("bazarr: this backup doesn't say which PostgreSQL version its database is from.")
        postgres.check_supported("bazarr", major)
        contents = postgres.dump_contents("bazarr", database, major, dump)
        postgres.check_restore("bazarr", database, contents)
        logger.info("bazarr: restoring Bazarr's database (PostgreSQL %d)...", major)
        postgres.restore("bazarr", database, major, dump)
        logger.info("bazarr: the database is restored. Start Bazarr now: Backuparr waits up to %d minutes to restore "
                    "its settings", START_WAIT_S // 60)

        def waiting(seconds):
            logger.info("bazarr: waiting for Bazarr to start (%ds)...", seconds)

        status = poll_until(self._answering, START_WAIT_S, _START_POLL_S, on_wait=waiting)
        result = {"database": True, "restart_unanswered": False, "key_changed": False}
        if status is None:
            return {**result, "settings": "not_started"}
        if not _on_postgres(status):
            # The empty bazarr.db would replace its database on SQLite.
            return {**result, "settings": "not_postgresql"}
        if elsewhere and names_database(own):
            return {**result, "settings": "names_database"}
        try:
            zip_path = own if database_tables(own) is not None else _with_empty_database(own, work_dir)
            stem = os.path.splitext(os.path.basename(archive))[0]
            back, key_ok = self._restore_own(zip_path, backup_dir, stem, status.get("start_time"))
        except (requests.RequestException, AppError, OSError) as exc:
            # The database is restored: say so, with why its settings aren't.
            logger.warning("bazarr: the database is restored, but Bazarr's settings couldn't be restored")
            return {**result, "settings": "upload_failed", "upload_error": exc}
        if not back:
            return {**result, "settings": "not_back"}
        return {**result, "settings": "restored", "key_changed": key_ok is False and card_key is not None}
