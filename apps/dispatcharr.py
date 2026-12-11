"""Backup/restore driver for Dispatcharr (#292).

Dispatcharr makes, lists, downloads, uploads and restores its own backups
over its API (apps/backups/ at v0.34.1, 7448c4ad4e39), for users at the
Admin level only (user_level 10), with an API key sent as X-API-Key:

BACKUP: POST /api/backups/create/ starts one in its background workers
(Celery) and returns a task_id; GET /api/backups/status/<task_id>/ says
"completed" (with the file's name and size), "failed", or another state
("pending" while it's queued, and for an unknown id). The file,
dispatcharr-backup-<YYYY.MM.DD.HH.MM.SS>.zip in Dispatcharr's own time
zone, holds a database dump (pg_dump -Fc, or a copy of the SQLite
database) and metadata.json, which has no Dispatcharr version: the version
recorded comes from GET /api/core/version/ (no login), read before the
backup is made. GET /api/backups/ lists every dispatcharr-backup-*.zip,
newest first by name; GET <file>/download/ downloads one and DELETE
<file>/delete/ deletes one.

Dispatcharr's own schedule (daily at 03:00 by default) starts on the
minute, and two backups made in the same second share one file, so a
backup here never starts in a minute's first 15 seconds. A name already
listed before the run isn't this run's: it's never deleted, and the run
fails. The copy Dispatcharr keeps is deleted once Backuparr's own backup is
confirmed good (#304, backups.app_copies). Its cleanup, after each
scheduled backup, counts every listed file, Backuparr's too.

Backuparr's archive is a zip holding Dispatcharr's zip unchanged, under its
own name, and backuparr-dispatcharr.json; with a Data folder (Dispatcharr's
/data, mounted here), also the files its backups leave out, under data/:
logos, uploaded and watched M3U and EPG files, plugins with their data, and
scripts, each with its mode. Plugin databases are copied with SQLite's
online backup (sqlite_snapshot.folder_files()). Never db (PostgreSQL's
files), jwt (the secret key), cache, models, logs, backups or recordings.

RESTORE: only backups Backuparr recorded when it made them, from the
installed version (restore_version.RECORDED_ONLY). The archive and the
whole dump are checked first (pg_restore reads it, without a database).
Dispatcharr then makes a backup of its own, kept, and if that fails
nothing is restored. The backup's zip is uploaded (POST upload/, which
returns the name it used), downloaded again and compared byte for byte,
then restored (POST <file>/restore/), its status read with the task's
token, as the restore replaces the users and their API keys. Whatever the
restore reports, Dispatcharr must have an admin afterwards (GET
/api/accounts/initialize-superuser/, no login); without one, the log says
to set it up straight away and restore the backup it made first. The Data
folder's files are written back last, with Dispatcharr running: files of
the same name are replaced, others kept; executable files go back 0755,
others 0644. Then the key the restore used is checked: if it works, the
uploaded file is deleted, else the log names it. Restored plugins are
loaded by its background workers, but on 0.34.1 its web process lists
them as missing until it reloads its plugins (0.20.0 lists them), so
Backuparr asks for that reload (POST /api/plugins/plugins/reload/, what its
Plugins page does) when the key still works; otherwise the log says to
restart it if it lists them as missing.
"""
import hashlib
import json
import logging
import os
import re
import shutil
import sqlite3
import stat
import tempfile
import time
import zipfile
from types import SimpleNamespace
from urllib.parse import quote

import requests

from apps import cert_pin, mounted, postgres, sqlite_snapshot
from apps.base import AppError, listed, note_copy, note_late, poll_until, reached_app, save_stream
from apps.multipart import MultipartFile
from apps.servarr import SameHostSession

logger = logging.getLogger(f"backuparr.{__name__}")

MIN_VERSION = (0, 20, 0)
MANIFEST = "backuparr-dispatcharr.json"
DATA = "data"
# Dispatcharr's folders in /data that its backups leave out and Backuparr
# copies, with a Data folder (docker/init/03-init-dispatcharr.sh).
FOLDERS = ("logos", "uploads", "m3us", "epgs", "plugins", "scripts")
# The folders its API lists files in (logos, M3U accounts, EPG sources).
_LISTED = ("logos", "uploads", "m3us", "epgs")
# The folders every Dispatcharr makes in /data, which tell its folder from
# an empty mount.
_ITS_OWN = ("logos", "m3us", "epgs")
# Its own name for a backup, and an upload of one it already holds (-1, -2...).
_BACKUP_NAME = re.compile(r"dispatcharr-backup-\d{4}(?:\.\d{2}){5}(?:-\d+)?\.zip")
_KEY_WHERE = "the API & XC tab of an Admin-level user in Dispatcharr"
_START_AFTER_S = 15  # into the minute: Dispatcharr's own schedule starts on it
_BACKUP_TIMEOUT_S = 60 * 60
_RESTORE_TIMEOUT_S = 60 * 60
_UPLOAD_TIMEOUT_S = 30 * 60
_POLL_S = 2
# How long the admin check after a restore waits for a clear answer: the web
# process can answer with errors for a moment after its database is replaced.
_ADMIN_WAIT_S = 2 * 60
_PAGE_SIZE = 1000
_MAX_PAGES = 1000
_MIB = 1024 * 1024
# pg_dump's own messages that name the likely cause, never shown as they are
# (they can hold the database's address and login).
_VERSION_MISMATCH = re.compile(r"server version mismatch|aborting because of server version", re.I)
_LOGIN_FAILED = re.compile(r"password authentication failed|no pg_hba\.conf entry|role \S+ does not exist", re.I)
_TYPE_MISMATCH = "Database type mismatch"


class DispatcharrError(AppError):
    pass


class _BackupFailed(DispatcharrError):
    """Dispatcharr said its backup failed: there's no file to look for."""


def _version_tuple(text):
    match = re.match(r"v?(\d+)\.(\d+)\.(\d+)", text or "")
    return tuple(int(part) for part in match.groups()) if match else None


def _reload_file(relative):
    """Dispatcharr's own plugin reload signals, never copied."""
    name = relative.removeprefix("plugins/")
    return "/" not in name and (name == ".reload_token" or (name.startswith(".plugin-reload-") and name.endswith(".lock")))


def _data_name(name):
    """A member's path in the Data folder, or None for a name a restore
    never writes: only under data/<one of FOLDERS>/, without empty, "."
    or ".." parts."""
    parts = name.split("/")
    if len(parts) < 3 or parts[0] != DATA or parts[1] not in FOLDERS:
        return None
    if any(part in ("", ".", "..") or "\x00" in part or "\\" in part for part in parts[1:]):
        return None
    relative = "/".join(parts[1:])
    return None if _reload_file(relative) else relative


def _left_out(relative):
    """Whether a Data folder file isn't backed up: Dispatcharr's reload
    signals, and a name a restore would refuse (_data_name(): a backslash,
    say) or a zip can't hold (not UTF-8), which would otherwise fail every
    backup (#292's review). Those two are named in the log."""
    if _reload_file(relative):
        return True
    try:
        relative.encode("utf-8")
    except UnicodeEncodeError:
        logger.warning("dispatcharr: left out %s - its name isn't UTF-8, which a backup can't hold: rename it to back "
                       "it up", relative.encode("utf-8", "backslashreplace").decode("ascii", "backslashreplace"))
        return True
    if _data_name(f"{DATA}/{relative}") is None:
        logger.warning("dispatcharr: left out %s - a restore couldn't write that name back: rename it to back it up",
                       relative)
        return True
    return False


def _restored_mode(info):
    """The mode a file had when it was backed up, so a script stays
    executable and a private file private, but never group- or
    world-writable (Tim, #292's review). 0644 when the backup holds none."""
    mode = (info.external_attr >> 16) & 0o777
    return mode & ~0o022 if mode else 0o644


def _zip_time(seconds):
    """A file's time as zip holds it: 1980 to 2107 only."""
    try:
        when = time.localtime(seconds)[:6]
    except (OverflowError, OSError, ValueError):
        return (2107, 12, 31, 23, 59, 59) if seconds > 0 else (1980, 1, 1, 0, 0, 0)
    return min(max(when, (1980, 1, 1, 0, 0, 0)), (2107, 12, 31, 23, 59, 59))


# The archive check, for a backup and again before a restore ---------------

def _read_manifest(archive):
    try:
        manifest = json.loads(archive.read(MANIFEST))
    except KeyError:
        raise DispatcharrError(f"dispatcharr: {MANIFEST} is missing from it") from None
    except ValueError:
        raise DispatcharrError(f"dispatcharr: {MANIFEST} in it isn't valid JSON") from None
    if not isinstance(manifest, dict) or not isinstance(manifest.get("backup"), str) \
            or not _BACKUP_NAME.fullmatch(manifest["backup"]):
        raise DispatcharrError(f"dispatcharr: {MANIFEST} in it doesn't name Dispatcharr's backup")
    return manifest


def _check_dump(path):
    """Reads the whole PostgreSQL dump at path with pg_restore, without a
    database: the client of the pg_dump that made it, or the newest."""
    try:
        made_by = postgres.dump_contents("dispatcharr", None, postgres.NEWEST, path).client_version
        major = int(made_by.split(".")[0]) if made_by else None
        postgres.check_dump("dispatcharr", None, major if major in postgres.SUPPORTED_MAJORS else postgres.NEWEST,
                            path)
    except postgres.PostgresError as exc:
        reason = str(exc).partition(": ")[2] or str(exc)
        raise DispatcharrError(f"dispatcharr: its database dump failed PostgreSQL's check ({reason.rstrip('.')})") \
            from None


def _check_sqlite(path):
    try:
        db = sqlite3.connect(f"file:{quote(path)}?mode=ro&immutable=1", uri=True)
        try:
            problems = sqlite_snapshot.quick_check(db)
        finally:
            db.close()
    except sqlite3.Error as exc:
        raise DispatcharrError(f"dispatcharr: its SQLite database can't be read ({exc})") from None
    if problems:
        raise DispatcharrError(f"dispatcharr: its SQLite database failed SQLite's quick check ({problems[0]})")


def check_inner(path, work_dir):
    """Raises DispatcharrError unless path is a sound Dispatcharr backup:
    its zip reads back intact, and holds metadata.json (format
    "dispatcharr-backup") and the database it names, a PostgreSQL dump read
    whole by pg_restore or a SQLite database that passes quick_check.
    Returns its metadata."""
    try:
        with zipfile.ZipFile(path) as inner:
            bad = inner.testzip()
            if bad:
                raise DispatcharrError(f"dispatcharr: {bad} in Dispatcharr's backup is damaged")
            try:
                metadata = json.loads(inner.read("metadata.json"))
            except KeyError:
                raise DispatcharrError("dispatcharr: Dispatcharr's backup has no metadata.json") from None
            except ValueError:
                raise DispatcharrError("dispatcharr: metadata.json in Dispatcharr's backup isn't valid JSON") from None
            if not isinstance(metadata, dict) or metadata.get("format") != "dispatcharr-backup":
                raise DispatcharrError("dispatcharr: this isn't a Dispatcharr backup (metadata.json says otherwise)")
            kind = metadata.get("database_type", "postgresql")
            name = metadata.get("database_file", "database.dump")
            if kind not in ("postgresql", "sqlite") or not isinstance(name, str) or "/" in name or name in ("", ".", ".."):
                raise DispatcharrError("dispatcharr: metadata.json in Dispatcharr's backup names no database it can hold")
            try:
                inner.getinfo(name)
            except KeyError:
                raise DispatcharrError(f"dispatcharr: {name} is missing from Dispatcharr's backup") from None
            database = os.path.join(work_dir, "database")
            with inner.open(name) as src, open(database, "wb") as dst:
                shutil.copyfileobj(src, dst, _MIB)
    except zipfile.BadZipFile:
        raise DispatcharrError("dispatcharr: Dispatcharr's backup isn't a zip it can read") from None
    try:
        if kind == "postgresql":
            _check_dump(database)
        else:
            _check_sqlite(database)
    finally:
        os.remove(database)
    return metadata


def check_backup(path):
    """The archive check (archive_check's _SINGLE_FILE): Backuparr's zip
    reads back intact, holds backuparr-dispatcharr.json, Dispatcharr's
    backup it names (checked by check_inner()) and only data/ files a
    restore would write, each SQLite database there passing quick_check.
    Returns Dispatcharr's metadata.json."""
    work_dir = tempfile.mkdtemp(prefix="backuparr-check-", dir=os.path.dirname(path) or None)
    try:
        try:
            archive = zipfile.ZipFile(path)
        except (OSError, zipfile.BadZipFile) as exc:
            raise DispatcharrError(f"dispatcharr: it can't be opened ({type(exc).__name__})") from None
        with archive:
            bad = archive.testzip()
            if bad:
                raise DispatcharrError(f"dispatcharr: {bad} in it is damaged")
            manifest = _read_manifest(archive)
            names = [info for info in archive.infolist() if not info.is_dir()]
            others = [info.filename for info in names if info.filename not in (MANIFEST, manifest["backup"])]
            stray = next((name for name in others if _data_name(name) is None), None)
            if stray is not None:
                raise DispatcharrError(f"dispatcharr: {stray} in it isn't a file Backuparr backs up")
            if manifest["backup"] not in archive.namelist():
                raise DispatcharrError(f"dispatcharr: {manifest['backup']} is missing from it")
            inner = os.path.join(work_dir, "dispatcharr.zip")
            with archive.open(manifest["backup"]) as src, open(inner, "wb") as dst:
                shutil.copyfileobj(src, dst, _MIB)
            metadata = check_inner(inner, work_dir)
            os.remove(inner)
            for name in others:
                with archive.open(name) as src:
                    if src.read(len(sqlite_snapshot.HEADER)) != sqlite_snapshot.HEADER:
                        continue
                copy = os.path.join(work_dir, "plugin.db")
                with archive.open(name) as src, open(copy, "wb") as dst:
                    shutil.copyfileobj(src, dst, _MIB)
                try:
                    _check_sqlite(copy)
                except DispatcharrError as exc:
                    raise DispatcharrError(f"dispatcharr: {name} in it failed SQLite's quick check "
                                           f"({str(exc).rpartition('(')[2].rstrip(')')})") from None
                finally:
                    os.remove(copy)
        return metadata
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


def _missing_text(missing, data_dir):
    """Names the listed files that aren't in the Data folder, at most 3."""
    named = ", ".join(missing[:3]) + (f" and {len(missing) - 3} more" if len(missing) > 3 else "")
    return (f"Dispatcharr lists {named}, which {'isn' if len(missing) == 1 else 'aren'}'t in {data_dir}, so "
            f"{'it isn' if len(missing) == 1 else 'they aren'}'t backed up")


def _failure_message(error):
    """Backuparr's own message for a failed Dispatcharr backup: never
    pg_dump's text, which can name the database's address and login."""
    error = str(error or "")
    if _VERSION_MISMATCH.search(error):
        cause = ("its PostgreSQL is newer than the pg_dump in Dispatcharr's image (version 17): use PostgreSQL 17 for "
                 "Dispatcharr's database")
    elif _LOGIN_FAILED.search(error):
        cause = "it couldn't sign in to its database: check the database login Dispatcharr is given"
    else:
        cause = ("with PostgreSQL in its own container, check Dispatcharr's database login, and that it's "
                 "PostgreSQL 17")
    return f"dispatcharr: Dispatcharr couldn't make its backup - its log says why; {cause}"


class DispatcharrApp:
    def __init__(self, url, api_key, data_dir=None, trusted_cert=None, timeout=60):
        self.url = url.rstrip("/").removesuffix("/api")
        self.api_key = api_key
        self.data_dir = data_dir or None
        self.timeout = timeout
        self.session = SameHostSession(self.url)
        self.session.headers.update({"Accept": "application/json"})
        cert_pin.pin(self.session, "dispatcharr", trusted_cert)
        self._read_version = None

    # ----------------------------------------------------------------- API --
    def _request(self, method, path, key=True, **kwargs):
        headers = kwargs.pop("headers", {})
        if key:
            headers["X-API-Key"] = self.api_key
        kwargs.setdefault("timeout", self.timeout)
        return self.session.request(method, f"{self.url}{path}", headers=headers, **kwargs)

    @staticmethod
    def _refused(res):
        """The DispatcharrError for a refused key, or None."""
        if res.status_code == 401:
            return DispatcharrError(f"dispatcharr: the API key was refused - check it ({_KEY_WHERE})")
        if res.status_code == 403:
            return DispatcharrError("dispatcharr: the API key's user isn't an admin - use a key of a user at the "
                                    "Admin level")
        if res.status_code == 429:
            return DispatcharrError("dispatcharr: Dispatcharr is refusing Backuparr's address after too many wrong API "
                                    "keys - try again in a minute")
        return None

    def _call(self, method, path, **kwargs):
        res = self._request(method, path, **kwargs)
        refused = self._refused(res)
        if refused:
            raise refused
        res.raise_for_status()
        return res

    def _json(self, method, path, **kwargs):
        try:
            return self._call(method, path, **kwargs).json()
        except ValueError:
            raise DispatcharrError(f"dispatcharr: Dispatcharr's answer to {path} wasn't what Backuparr expects") \
                from None

    def app_version(self):
        """Dispatcharr's version, e.g. "0.34.1": the one read before this
        backup was made, else asked now (no login needed)."""
        return self._read_version or self._version()

    def _version(self):
        try:
            res = self.session.get(f"{self.url}/api/core/version/", timeout=self.timeout)
            version = res.json().get("version") if res.ok else None
        except (ValueError, AttributeError):
            version = None
        if not isinstance(version, str) or _version_tuple(version) is None:
            raise DispatcharrError("dispatcharr: no Dispatcharr 0.20.0 or newer at this URL - check it (e.g. "
                                   "http://dispatcharr:9191)")
        if _version_tuple(version) < MIN_VERSION:
            error = DispatcharrError(f"dispatcharr: Dispatcharr {version} is too old - update it to 0.20.0 or newer, "
                                     "the first with API keys")
            error.refusal = True
            raise error
        return version

    def _backup_entries(self, key=True):
        """Each backup Dispatcharr lists, in note_copy()'s form."""
        body = self._json("GET", "/api/backups/", key=key)
        if not isinstance(body, list):
            raise DispatcharrError("dispatcharr: Dispatcharr's list of backups didn't come back as expected")
        return [{"name": entry["name"], "size": entry.get("size")}
                for entry in body if isinstance(entry, dict) and isinstance(entry.get("name"), str)]

    def _backups(self):
        return [entry["name"] for entry in self._backup_entries()]

    def _pages(self, path):
        """Every item of a list route, paged (logos) or not."""
        items = []
        for page in range(1, _MAX_PAGES + 1):
            body = self._json("GET", path, params={"page": page, "page_size": _PAGE_SIZE})
            if isinstance(body, list):
                return items + body
            if not isinstance(body, dict) or not isinstance(body.get("results"), list):
                raise DispatcharrError(f"dispatcharr: Dispatcharr's answer to {path} wasn't what Backuparr expects")
            items += body["results"]
            if not body.get("next"):
                return items
        return items

    # -------------------------------------------------------- app copies --
    def copy_place(self):
        return self.url

    def copy_present(self, copy):
        return listed(copy, self._backup_entries())

    def copies_now(self):
        return [entry for entry in self._backup_entries() if _BACKUP_NAME.fullmatch(entry["name"])]

    def delete_copy(self, copy):
        self._call("DELETE", f"/api/backups/{copy['name']}/delete/")

    # ------------------------------------------------------- Data folder --
    def _require_folder(self):
        mounted.require_dir(self.data_dir, DispatcharrError, "dispatcharr", "data folder", "Dispatcharr's /data folder",
                            "mount the folder Dispatcharr has at /data there")
        missing = [name for name in _ITS_OWN if not os.path.isdir(os.path.join(self.data_dir, name))]
        if missing:
            raise DispatcharrError(f"dispatcharr: {self.data_dir} doesn't look like Dispatcharr's /data folder (no "
                                   f"{', '.join(missing)} folder) - mount the folder Dispatcharr has at /data")

    def _listed_files(self):
        """The files Dispatcharr's API lists in the folders Backuparr copies:
        logos stored in /data/logos, and the M3U accounts' and EPG sources'
        files. Paths elsewhere (a URL, a cached download) aren't its files."""
        paths = [logo.get("url") for logo in self._pages("/api/channels/logos/") if isinstance(logo, dict)]
        for route in ("/api/m3u/accounts/", "/api/epg/sources/"):
            paths += [entry.get("file_path") for entry in self._pages(route) if isinstance(entry, dict)]
        found = set()
        for path in paths:
            if not isinstance(path, str) or not path.startswith("/data/"):
                continue
            relative = os.path.normpath(path).removeprefix("/data/")
            if relative.split("/")[0] in _LISTED and ".." not in relative.split("/"):
                found.add(relative)
        return sorted(found)

    def _check_files(self):
        """The files the API lists, checked in the Data folder: one Backuparr
        can't read stops it, as does none of them being there (the wrong
        folder). Some missing is only logged: Dispatcharr keeps a logo whose
        watched file was deleted (its watcher never removes one), and a link
        isn't followed. Returns (how many it lists, those missing)."""
        files = self._listed_files()
        missing = []
        for relative in files:
            try:
                src = mounted.open_in_place(self.data_dir, relative)
            except PermissionError:
                raise DispatcharrError(f"dispatcharr: Backuparr can't read {relative} in {self.data_dir} - run it "
                                       "with Dispatcharr's PUID:PGID, or give it read access to Dispatcharr's files") \
                    from None
            if src is None:
                missing.append(relative)
            else:
                src.close()
        if files and len(missing) == len(files):
            raise DispatcharrError(f"dispatcharr: none of the {len(files)} files Dispatcharr lists (such as "
                                   f"{missing[0]}) is a file in {self.data_dir} - mount the folder Dispatcharr has at "
                                   "/data")
        if missing:
            logger.warning("dispatcharr: %s - deleted since, or a link, which Backuparr doesn't follow: delete %s in "
                           "Dispatcharr if %s gone", _missing_text(missing, self.data_dir),
                           "it" if len(missing) == 1 else "them", "it's" if len(missing) == 1 else "they're")
        return len(files), missing

    def _unwritable(self):
        """The first path in the Data folder a restore might write and
        Backuparr can't, or None: each folder Backuparr copies and what's in
        it (links left out, as a restore never writes through one), or the
        Data folder for a folder it would make. uploads itself is skipped:
        Dispatcharr's image leaves it to root, and a restore writes only in
        its own folders. Dispatcharr's modular setup runs its background
        workers as root, so files they make (plugin data) can be root's."""
        for name in FOLDERS:
            top = os.path.join(self.data_dir, name)
            if os.path.islink(top):
                continue
            if not os.path.isdir(top):
                if not os.access(self.data_dir, os.W_OK):
                    return name
                continue
            for here, dirs, files in os.walk(top):
                dirs[:] = [d for d in dirs if not os.path.islink(os.path.join(here, d))]
                paths = ([] if here == os.path.join(self.data_dir, "uploads") else [here]) + \
                    [os.path.join(here, f) for f in files if not os.path.islink(os.path.join(here, f))]
                for path in paths:
                    relative = os.path.relpath(path, self.data_dir).replace(os.sep, "/")
                    if not _reload_file(relative) and not os.access(path, os.W_OK):
                        return relative
        return None

    # ------------------------------------------------------------- test --
    def test_connection(self):
        version = self._version()
        count = len(self._backup_entries())
        found = f"dispatcharr {version} reachable, the API key can back up and restore, " \
                f"{count} backup{'' if count == 1 else 's'} in Dispatcharr"
        if not self.data_dir:
            return found
        self._require_folder()
        listed_files, missing = self._check_files()
        found_count = listed_files - len(missing)
        note = f", data folder OK ({found_count} listed file{'' if found_count == 1 else 's'} found)"
        if missing:
            note += f"; {_missing_text(missing, self.data_dir)}"
        unwritable = self._unwritable()
        if unwritable:
            return (f"{found}{note}; Backuparr can't write {unwritable} there, so backups work but restores won't "
                    "write the files back (mount it read-write, with Dispatcharr's files Backuparr's user's, to restore)")
        return found + note

    # ----------------------------------------------------------- backup --
    @staticmethod
    def _wait_for_second():
        """Never in a minute's first 15 seconds, when Dispatcharr's own
        schedule starts its backup: two in one second share one file."""
        into = time.time() % 60
        if into < _START_AFTER_S:
            logger.info("dispatcharr: waiting until 15 seconds past the minute, after the time Dispatcharr's own "
                        "schedule starts its backups...")
            time.sleep(_START_AFTER_S - into)

    def _make_backup(self, before, what="its backup"):
        """Has Dispatcharr make a backup, and returns it as listed:
        {"name", "size"}. A file whose name was listed before isn't this
        backup: it's never Backuparr's to delete, and fails the run."""
        self._wait_for_second()
        logger.info("dispatcharr: asking Dispatcharr to make %s...", what)
        try:
            started = self._json("POST", "/api/backups/create/")
        except Exception as exc:
            if reached_app(exc):  # Dispatcharr got the request: it may still make it
                note_late(self, "dispatcharr", before=before)
            raise
        task = started.get("task_id") if isinstance(started, dict) else None
        if not isinstance(task, str) or not re.fullmatch(r"[\w-]{1,128}", task):
            note_late(self, "dispatcharr", before=before)
            raise DispatcharrError("dispatcharr: Dispatcharr didn't say which task makes its backup")

        def done():
            try:
                status = self._json("GET", f"/api/backups/status/{task}/")
            except requests.RequestException:
                return None  # asked again: one lost answer isn't the end
            state = status.get("state") if isinstance(status, dict) else None
            if state == "failed":
                raise _BackupFailed(_failure_message(status.get("error")))
            if state == "completed":
                result = status.get("result")
                return result if isinstance(result, dict) else {}
            return None

        try:
            result = poll_until(done, _BACKUP_TIMEOUT_S, _POLL_S, lambda waited: logger.info(
                "dispatcharr: waiting for Dispatcharr's backup (%ds)...", waited))
        except _BackupFailed:
            raise
        except Exception:
            note_late(self, "dispatcharr", before=before)
            raise
        if result is None:
            note_late(self, "dispatcharr", before=before)
            raise DispatcharrError("dispatcharr: Dispatcharr's backup didn't finish within 1 hour - check its "
                                   "background workers are running")
        name = result.get("filename")
        if not isinstance(name, str) or not _BACKUP_NAME.fullmatch(name):
            raise DispatcharrError("dispatcharr: Dispatcharr named its backup unexpectedly")
        if name in before:
            raise DispatcharrError(f"dispatcharr: Dispatcharr saved this backup over {name}, which it already had (two "
                                   "backups started in the same second): it's left as it is - back up again")
        entry = next((entry for entry in self._backup_entries() if entry["name"] == name), None)
        if entry is None:
            raise DispatcharrError(f"dispatcharr: Dispatcharr reported {name}, but doesn't list it")
        return entry

    def _download(self, name, path):
        with self._call("GET", f"/api/backups/{name}/download/", stream=True) as res:
            save_stream(res, path)

    def backup(self, dest_dir):
        os.makedirs(dest_dir, exist_ok=True)
        self._read_version = None
        version = self._version()
        if self.data_dir:
            self._require_folder()
            self._check_files()
        before = set(self._backups())
        entry = self._make_backup(before)
        self._read_version = version
        name = entry["name"]
        note_copy(self, "dispatcharr", name, size=entry.get("size"))
        work = tempfile.mkdtemp(prefix="dispatcharr-", dir=dest_dir)
        try:
            inner = os.path.join(work, name)
            self._download(name, inner)
            if entry.get("size") is not None and os.path.getsize(inner) != entry["size"]:
                raise DispatcharrError(f"dispatcharr: the download of {name} was cut short - back up again")
            logger.info("dispatcharr: downloaded %s (%d bytes)", name, os.path.getsize(inner))
            return self._archive(dest_dir, work, inner, name, version)
        finally:
            shutil.rmtree(work, ignore_errors=True)

    def _archive(self, dest_dir, work, inner, name, version):
        """Backuparr's zip: Dispatcharr's backup as it is, then the Data
        folder's files, then backuparr-dispatcharr.json."""
        path = os.path.join(dest_dir, "dispatcharr.zip")
        files = size = 0
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED, strict_timestamps=False) as zf:
            zf.write(inner, name, compress_type=zipfile.ZIP_STORED)
            if self.data_dir:
                logger.info("dispatcharr: copying the Data folder's logos, uploads, M3U and EPG files, plugins and "
                            "scripts...")
                for folder in FOLDERS:
                    for relative, src, mode in sqlite_snapshot.folder_files(
                            self.data_dir, folder, os.path.join(work, "sqlite"), "dispatcharr", "Dispatcharr",
                            DispatcharrError, leave_out=_left_out):
                        entry = zipfile.ZipInfo(f"{DATA}/{relative}", _zip_time(os.fstat(src.fileno()).st_mtime))
                        entry.external_attr = (stat.S_IFREG | mode) << 16
                        entry.compress_type = zipfile.ZIP_DEFLATED
                        # Its size up front: zip64 for a file over 2 GiB.
                        entry.file_size = os.fstat(src.fileno()).st_size
                        with zf.open(entry, "w") as dst:
                            shutil.copyfileobj(src, dst, _MIB)
                        files += 1
                        size += entry.file_size
            zf.writestr(MANIFEST, json.dumps({"dispatcharr_version": version, "backup": name,
                                              "data_folder": bool(self.data_dir), "files": files}, indent=2))
        if self.data_dir:
            logger.info("dispatcharr: copied %d files (%.1f MB) from the Data folder", files, size / 1e6)
        return path

    # ---------------------------------------------------------- restore --
    def _has_admin(self):
        """Whether Dispatcharr has an admin: True, False, or None when it
        gives no clear answer (an error page, say) within 2 minutes."""
        def answer():
            try:
                res = self._request("GET", "/api/accounts/initialize-superuser/", key=False)
                exists = res.json().get("superuser_exists") if res.ok else None
            except (requests.RequestException, ValueError, AttributeError):
                exists = None
            return exists if isinstance(exists, bool) else None

        return poll_until(answer, _ADMIN_WAIT_S, _POLL_S, lambda waited: logger.info(
            "dispatcharr: waiting for Dispatcharr to say whether it has an admin (%ds)...", waited))

    def _key_works(self):
        try:
            return self._request("GET", "/api/backups/").status_code == 200
        except requests.RequestException:
            return False

    def _upload(self, path, name):
        """Uploads Dispatcharr's backup under name; returns the name it used."""
        body = MultipartFile(path, "file", name, "application/zip")
        try:
            answer = self._json("POST", "/api/backups/upload/", data=body, headers={"Content-Type": body.content_type},
                                timeout=(self.timeout, _UPLOAD_TIMEOUT_S))
        finally:
            body.close()
        used = answer.get("filename") if isinstance(answer, dict) else None
        if not isinstance(used, str) or not _BACKUP_NAME.fullmatch(used):
            raise DispatcharrError("dispatcharr: Dispatcharr didn't say what it named the uploaded backup")
        return used

    def _uploaded_matches(self, used, path, work):
        """Downloads the uploaded file again: it must be exactly what was sent."""
        copy = os.path.join(work, "uploaded.zip")
        self._download(used, copy)
        same = _sha256(copy) == _sha256(path)
        os.remove(copy)
        return same

    def _delete_uploaded(self, used):
        try:
            self._call("DELETE", f"/api/backups/{used}/delete/")
            logger.info("dispatcharr: deleted %s from Dispatcharr's backups", used)
            return True
        except (DispatcharrError, requests.RequestException) as exc:
            reason = str(exc).removeprefix("dispatcharr: ") if isinstance(exc, DispatcharrError) else type(exc).__name__
            logger.warning("dispatcharr: couldn't delete %s from Dispatcharr's backups (%s) - delete it there on its "
                           "Backup & Restore page", used, reason)
            return False

    def _run_restore(self, used, safety):
        """Starts the restore and follows it with the task's token. Returns
        "completed", "failed", "mismatch" or None when it didn't finish."""
        try:
            started = self._json("POST", f"/api/backups/{used}/restore/")
        except requests.RequestException as exc:
            # It may still have started the restore: the request reached it,
            # or something in front of it answered 5xx (a proxy's 504).
            status = getattr(getattr(exc, "response", None), "status_code", None)
            if reached_app(exc) or (isinstance(exc, requests.HTTPError) and (status or 0) >= 500):
                raise DispatcharrError(
                    f"dispatcharr: Dispatcharr didn't answer when asked to restore {used}, so it may still restore it: "
                    f"check Dispatcharr, and if its data isn't as you want it, restore {safety}, the backup it made "
                    "first, on its Backup & Restore page") from None
            raise DispatcharrError(f"dispatcharr: couldn't ask Dispatcharr to restore {used}, so nothing was restored: "
                                   f"delete {used} on its Backup & Restore page") from None
        task = started.get("task_id") if isinstance(started, dict) else None
        token = started.get("task_token") if isinstance(started, dict) else None
        if not (isinstance(task, str) and re.fullmatch(r"[\w-]{1,128}", task) and isinstance(token, str)):
            raise DispatcharrError(f"dispatcharr: Dispatcharr didn't say which task restores the backup - check it; "
                                   f"{safety} is the backup it made first")

        def done():
            try:
                res = self._request("GET", f"/api/backups/status/{task}/", key=False, params={"token": token})
                status = res.json() if res.ok else None
            except (requests.RequestException, ValueError):
                return None  # its database is being replaced: asked again
            state = status.get("state") if isinstance(status, dict) else None
            if state == "failed":
                return "mismatch" if _TYPE_MISMATCH in str(status.get("error") or "") else "failed"
            return "completed" if state == "completed" else None

        return poll_until(done, _RESTORE_TIMEOUT_S, _POLL_S, lambda waited: logger.info(
            "dispatcharr: waiting for Dispatcharr's restore (%ds)...", waited))

    def _data_members(self, archive, manifest):
        """The Data folder's files in the backup, as (member, path in the
        folder)."""
        members = []
        for info in archive.infolist():
            if info.is_dir() or info.filename in (MANIFEST, manifest["backup"]):
                continue
            relative = _data_name(info.filename)
            if relative is None:
                raise DispatcharrError(f"dispatcharr: {info.filename} in the backup isn't a file Backuparr writes")
            members.append((info, relative))
        return members

    def _check_folder_writable(self, archive, members):
        """Refuses, before anything changes, a Data folder the restore
        couldn't write: read-only, a link on the way, or a file it can't
        replace. For a plugin database, also its -wal and -shm, and its
        folder, which SQLite writes to restore into it: in Dispatcharr's
        modular setup they can be root's."""
        self._require_folder()
        names = []
        for info, relative in members:
            names.append(relative)
            with archive.open(info) as src:
                if src.read(len(sqlite_snapshot.HEADER)) != sqlite_snapshot.HEADER:
                    continue
            names += [f"{relative}-wal", f"{relative}-shm"]
            if "/" in relative:
                names.append(relative.rsplit("/", 1)[0])
        targets = [SimpleNamespace(filename=name) for name in names]
        mounted.check_writable(targets, self.data_dir, DispatcharrError, "dispatcharr", "Dispatcharr")

    def _write_files(self, archive, members, work):
        """Writes the Data folder's files back. A SQLite database (a plugin's)
        goes into the one already there through SQLite itself, as a plugin
        may hold it open (sqlite_snapshot.restore_in_place()). Returns (files
        written, names that couldn't be written, names whose mode couldn't be
        set)."""
        written, failed, unmoded = 0, [], []
        for info, relative in members:
            try:
                with archive.open(info) as src:
                    database = src.read(len(sqlite_snapshot.HEADER)) == sqlite_snapshot.HEADER
                if database:
                    copy = os.path.join(work, "restored.db")
                    with archive.open(info) as src, open(copy, "wb") as dst:
                        shutil.copyfileobj(src, dst, _MIB)
                    try:
                        if sqlite_snapshot.restore_in_place(copy, self.data_dir, relative, DispatcharrError,
                                                            "dispatcharr"):
                            written += 1
                            continue
                    finally:
                        os.remove(copy)
                with archive.open(info) as src:
                    if not mounted.write_in_place(src, self.data_dir, relative, DispatcharrError, "dispatcharr",
                                                  mode=_restored_mode(info)):
                        unmoded.append(relative)
                written += 1
            except (OSError, sqlite3.Error, DispatcharrError) as exc:
                reason = str(exc).removeprefix("dispatcharr: ") if isinstance(exc, DispatcharrError) \
                    else getattr(exc, "strerror", None) or str(exc) or type(exc).__name__
                logger.error("dispatcharr: couldn't write %s in %s (%s); the database was restored", relative,
                             self.data_dir, reason)
                failed.append(relative)
        return written, failed, unmoded

    def _reload_plugins(self):
        """Has Dispatcharr's web process load the plugins written back.
        True once it has."""
        try:
            return self._request("POST", "/api/plugins/plugins/reload/", json={}).status_code == 200
        except requests.RequestException:
            return False

    def restore_from_file(self, local_zip_path):
        """Restores Backuparr's archive of Dispatcharr. Returns {"key_ok":
        the key the restore used works afterwards, "uploaded": the name
        Dispatcharr gave the upload, "cleaned": it was deleted, "safety":
        the backup Dispatcharr made first, "files": files written back,
        "files_failed", "files_unmoded", "files_left": the backup's files
        weren't written (no Data folder given), "plugins_loaded": False when
        Dispatcharr may need a restart to list the plugins written back}."""
        work = tempfile.mkdtemp(prefix="dispatcharr-restore-", dir=os.path.dirname(local_zip_path) or None)
        try:
            logger.info("dispatcharr: checking the backup and its whole database dump...")
            kind = check_backup(local_zip_path).get("database_type", "postgresql")
            with zipfile.ZipFile(local_zip_path) as archive:
                manifest = _read_manifest(archive)
                members = self._data_members(archive, manifest)
                inner = os.path.join(work, manifest["backup"])
                with archive.open(manifest["backup"]) as src, open(inner, "wb") as dst:
                    shutil.copyfileobj(src, dst, _MIB)
                self._version()
                if not self._key_works():
                    self._call("GET", "/api/backups/")  # says why
                    raise DispatcharrError(f"dispatcharr: the API key can't use Dispatcharr's backups ({_KEY_WHERE})")
                if members and self.data_dir:
                    self._check_folder_writable(archive, members)
                # Dispatcharr's own backup first: kept, whatever happens next.
                safety = self._make_backup(set(self._backups()), what="a backup of its data as it is now")["name"]
                logger.info("dispatcharr: Dispatcharr saved its data as it is now as %s, which stays there", safety)
                logger.info("dispatcharr: uploading the backup to Dispatcharr...")
                used = self._upload(inner, manifest["backup"])
                if not self._uploaded_matches(used, inner, work):
                    self._delete_uploaded(used)
                    raise DispatcharrError("dispatcharr: the backup Dispatcharr saved isn't the one Backuparr sent, so "
                                           "nothing was restored")
                logger.info("dispatcharr: restoring %s in Dispatcharr - it replaces its database...", used)
                state = self._run_restore(used, safety)
                admin = self._has_admin()
                if admin is not True:
                    told = "has no admin" if admin is False else "doesn't answer whether it has an admin"
                    raise DispatcharrError(
                        f"dispatcharr: after the restore, Dispatcharr {told}: open it now and, if it shows its setup "
                        f"page, set it up straight away, then restore {safety}, the backup it made first, on its "
                        "Backup & Restore page")
                if state == "mismatch":
                    other = "SQLite" if kind == "postgresql" else "PostgreSQL"
                    self._delete_uploaded(used)
                    raise DispatcharrError(f"dispatcharr: this backup is of a Dispatcharr on "
                                           f"{'PostgreSQL' if kind == 'postgresql' else 'SQLite'} and this one uses "
                                           f"{other}: Dispatcharr refused it, and nothing changed")
                if state != "completed":
                    what = "didn't finish within 1 hour" if state is None else "failed - its log says why"
                    raise DispatcharrError(f"dispatcharr: Dispatcharr's restore {what}. If its data isn't as it was, "
                                           f"restore {safety}, the backup it made first, on its Backup & Restore page; "
                                           f"{used} is the uploaded backup")
                result = {"safety": safety, "uploaded": used, "files": 0, "files_failed": [], "files_unmoded": [],
                          "files_left": bool(members) and not self.data_dir}
                if members and self.data_dir:
                    logger.info("dispatcharr: writing back %d files into the Data folder...", len(members))
                    result["files"], result["files_failed"], result["files_unmoded"] = \
                        self._write_files(archive, members, work)
                elif members:
                    logger.warning("dispatcharr: the backup's %d Data folder files weren't written back, as no Data "
                                   "folder was given", len(members))
            result["key_ok"] = self._key_works()
            plugins = any(relative.startswith("plugins/") for _info, relative in members) and result["files"]
            if plugins:
                result["plugins_loaded"] = result["key_ok"] and self._reload_plugins()
                if result["plugins_loaded"]:
                    logger.info("dispatcharr: Dispatcharr reloaded its plugins")
                else:
                    logger.warning("dispatcharr: if Dispatcharr lists the plugins written back as missing, restart it")
            if result["key_ok"]:
                result["cleaned"] = self._delete_uploaded(used)
            else:
                result["cleaned"] = False
                logger.warning("dispatcharr: the API key the restore used no longer works: the restored database has "
                               "the API keys it was backed up with. Delete %s on Dispatcharr's Backup & Restore page, "
                               "and add a key from the restored Dispatcharr", used)
            return result
        finally:
            shutil.rmtree(work, ignore_errors=True)


def _sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(_MIB):
            digest.update(chunk)
    return digest.hexdigest()
