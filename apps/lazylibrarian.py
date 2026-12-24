"""Backup/restore driver for LazyLibrarian.

Checked against LazyLibrarian master (fc698c6c, gitlab.com/LazyLibrarian)
and the linuxserver.io image, which upstream lists as its Docker package:

- `/api?apikey=...&cmd=backup` (full-access key only) runs LazyLibrarian's
  own backup, common.dbbackup: an online SQLite copy of the database plus
  config.ini, dicts.json, genres.json and any filetemplate.*.text /
  logintemplate.*.text, written as `api_<asctime>.tgz` into its data folder
  (/config in the linuxserver.io image). The API answers with that path
  inside LazyLibrarian's container, never the file, so the data folder is
  mounted into Backuparr as data_dir to collect it. The .tgz is kept as is.
  The backup run removes it from the data folder once Backuparr's own
  backup is confirmed good (#304, backups.app_copies), when the mount is
  writable.
- Every API answer is HTTP 200 JSON with "Success" and an "Error" code, a
  bad key included. The key travels in the query string, so error messages
  are built without the request URL.

There's no restore API. A restore writes the archive's files back into the
data folder while LazyLibrarian is stopped: replacing the database of a
running LazyLibrarian would corrupt it. It runs its database in WAL mode;
asking SQLite for sole use of it is refused while LazyLibrarian has it open,
and on a stopped one folds any leftover -wal into the database, so no stale
log is replayed over the restored one.
"""
import configparser
import logging
import os
import re
import shutil
import sqlite3
import stat
import tarfile
import tempfile

import requests

from apps import mounted, sqlite_snapshot
from apps.base import PROXY_GAVE_UP, AppError, note_copy, note_late, reached_app, where
from apps.servarr import SameHostSession, UnsafeRedirectError, stopped

logger = logging.getLogger(f"backuparr.{__name__}")

# How often a restore asks LazyLibrarian again when the request times out: a
# busy or hung one still runs.
_STATUS_TRIES = 3
_STATUS_TIMEOUT_S = 5

DATABASE = "lazylibrarian.db"
CONFIG = "config.ini"
# Everything dbbackup can put in its archive - and so all a restore writes.
_MEMBER = re.compile(r"(lazylibrarian\.db|config\.ini|dicts\.json|genres\.json|"
                     r"(?:file|login)template\.[A-Za-z0-9_.-]+\.text)")
# The name dbbackup gives an archive made through the API.
_API_ARCHIVE = re.compile(r"api_[A-Za-z0-9_]+\.tgz")


class LazyLibrarianError(AppError):
    pass


def archive_members(path):
    """The archive's file names, or a LazyLibrarianError if it isn't a
    LazyLibrarian backup: only its known flat files, the database included."""
    try:
        with tarfile.open(path, "r:gz") as tar:
            members = tar.getmembers()
    except (tarfile.TarError, OSError, EOFError) as exc:
        raise LazyLibrarianError("lazylibrarian: this file isn't a LazyLibrarian backup") from exc
    names = [m.name for m in members]
    bad = [m.name for m in members if not m.isfile() or not _MEMBER.fullmatch(m.name)]
    if bad or len(set(names)) != len(names) or DATABASE not in names:
        raise LazyLibrarianError(
            f"lazylibrarian: unexpected contents in the backup: {(bad or names)[0]!r}"
            if bad else "lazylibrarian: this file isn't a LazyLibrarian backup (no database)")
    return names


class LazyLibrarianApp:
    def __init__(self, url, api_key, data_dir=None, timeout=60):
        self.url = url.rstrip("/")
        self.api_key = api_key
        self.data_dir = data_dir or None
        self.timeout = timeout
        self.session = SameHostSession(self.url)

    def _call(self, cmd, timeout=None):
        try:
            res = self.session.get(f"{self.url}/api", params={"apikey": self.api_key, "cmd": cmd},
                                   timeout=timeout or self.timeout)
        except UnsafeRedirectError:
            raise  # its message says what to do, and holds no URL
        except requests.RequestException as exc:
            # requests' messages embed the full URL, apikey included. Whether
            # it reached LazyLibrarian is kept, as the message can't say.
            error = type(exc)(f"lazylibrarian: {type(exc).__name__} calling {cmd}")
            error.reached_app = reached_app(exc)
            raise error from None
        if res.status_code != 200:
            error = LazyLibrarianError(f"lazylibrarian: HTTP {res.status_code} calling {cmd}")
            error.status = res.status_code
            raise error
        return res

    def _json(self, cmd, timeout=None):
        try:
            data = self._call(cmd, timeout).json()
        except ValueError:
            raise LazyLibrarianError(f"lazylibrarian: {cmd} didn't return LazyLibrarian's API answer - check the URL") from None
        if not isinstance(data, dict):
            raise LazyLibrarianError(f"lazylibrarian: {cmd} didn't return LazyLibrarian's API answer - check the URL")
        if not data.get("Success"):
            error = data.get("Error") or {}
            if error.get("Code") == 401:
                raise LazyLibrarianError("lazylibrarian: unauthorized - check the API key (Config > Interface > API)")
            raise LazyLibrarianError(f"lazylibrarian: {error.get('Message') or cmd + ' failed'}")
        return data

    def version(self):
        """getVersion works with either key; help lists backup only for the
        full-access one, which the backup needs."""
        version = self._json("getVersion", timeout=10).get("current_version")
        if "<td>backup</td>" not in self._call("help", timeout=10).text:
            raise LazyLibrarianError(
                "lazylibrarian: this is the read-only API key - use the full-access API key (Config > Interface > API)")
        return version

    def app_version(self):
        return self._json("getVersion", timeout=10).get("current_version")

    def _path(self, name):
        return os.path.join(self.data_dir, name)

    def _require_folder(self, match_key=True):
        mounted.require_dir(self.data_dir, LazyLibrarianError, "lazylibrarian", "data folder",
                            "LazyLibrarian's /config folder", "mount the folder LazyLibrarian has at /config there")
        if not os.path.isfile(self._path(DATABASE)) or not os.path.isfile(self._path(CONFIG)):
            raise LazyLibrarianError(
                f"lazylibrarian: {self.data_dir} doesn't look like LazyLibrarian's data folder (no {DATABASE} "
                f"and {CONFIG}) - mount the folder LazyLibrarian has at /config")
        if match_key:
            config = configparser.ConfigParser(interpolation=None)
            try:
                config.read(self._path(CONFIG), encoding="utf-8")
            except (configparser.Error, OSError, UnicodeError) as exc:
                raise LazyLibrarianError(f"lazylibrarian: can't read {CONFIG} in {self.data_dir} ({exc})") from exc
            if config.get("API", "api_key", fallback=None) != self.api_key:
                raise LazyLibrarianError(
                    f"lazylibrarian: {self.data_dir} holds another LazyLibrarian's data (its {CONFIG} has a "
                    "different API key) - check the volume mount")

    def test_connection(self):
        version = self.version()
        self._require_folder()
        if not os.access(self.data_dir, os.W_OK):
            return (f"lazylibrarian {version or '?'} reachable; data folder is read-only, so each backup's "
                    "file stays in it and restores won't work")
        return f"lazylibrarian {version or '?'} reachable, data folder OK"

    def backup(self, dest_dir):
        version = self.version()
        self._require_folder()
        logger.info("lazylibrarian: running LazyLibrarian's backup (database and settings)...")
        writable = os.access(self.data_dir, os.W_OK)
        before = None
        if writable:
            try:
                before = [copy["name"] for copy in self.copies_now()]
            except OSError:
                pass  # no late copy to name, then; the backup itself goes ahead
        try:
            made = self._json("backup", timeout=max(self.timeout, 600)).get("Data") or ""
        except requests.RequestException as exc:
            if before is not None and getattr(exc, "reached_app", reached_app(exc)):  # it may still make it
                note_late(self, "lazylibrarian", before=before)
            raise
        except LazyLibrarianError as exc:
            if getattr(exc, "status", None) in PROXY_GAVE_UP and before is not None:
                note_late(self, "lazylibrarian", before=before)  # a proxy stopped waiting
            raise
        name = made.replace("\\", "/").rsplit("/", 1)[-1]
        if not _API_ARCHIVE.fullmatch(name):
            raise LazyLibrarianError(f"lazylibrarian: unexpected backup file name {name!r}")
        source = self._path(name)
        if not os.path.isfile(source):
            raise LazyLibrarianError(
                f"lazylibrarian: LazyLibrarian wrote {made}, but {name} isn't in {self.data_dir} - "
                "mount the folder LazyLibrarian has at /config")
        if writable:
            try:
                details = self._file_details(name)
            except OSError:
                details = {}
            note_copy(self, "lazylibrarian", name, **details)
        else:
            logger.warning("lazylibrarian: %s stays in the data folder, as it's mounted read-only here - "
                           "mount it read-write so backups don't pile up there", name)
        dest = os.path.join(dest_dir, name)
        shutil.copyfile(source, dest)
        members = archive_members(dest)
        logger.info("lazylibrarian: backed up %s from LazyLibrarian %s", ", ".join(members), version or "?")
        return dest

    def _copy_path(self, name):
        if not _API_ARCHIVE.fullmatch(str(name)):
            raise LazyLibrarianError("lazylibrarian: unexpected backup file name")
        return self._path(name)

    def _file_details(self, name):
        """The archive's size and time in the data folder, or {} when it
        isn't a regular file there (a link is never followed)."""
        info = os.lstat(self._copy_path(name))
        if not stat.S_ISREG(info.st_mode):
            return {}
        return {"size": info.st_size, "time": int(info.st_mtime)}

    def copy_place(self):
        return [self.url, os.path.normpath(self.data_dir or "")]

    def copies_now(self):
        """The API's archives (api_<time>.tgz) in the data folder."""
        copies = []
        for name in sorted(os.listdir(self.data_dir)):
            if _API_ARCHIVE.fullmatch(name):
                try:
                    details = self._file_details(name)
                except FileNotFoundError:
                    continue  # deleted while it was listed
                if details:
                    copies.append({"name": name, **details})
        return copies

    def copy_present(self, copy):
        try:
            details = self._file_details(copy["name"])
        except FileNotFoundError:
            return False
        return bool(details) and all(details.get(k) == v for k, v in copy.items() if k != "name")

    def delete_copy(self, copy):
        os.remove(self._copy_path(copy["name"]))

    def _check_stopped(self):
        """Refuses a restore unless LazyLibrarian is stopped: a busy one that
        times out still runs. /api answers without the key too."""
        state = stopped(self.session, f"{self.url}/api", _STATUS_TRIES, _STATUS_TIMEOUT_S)
        if state is None:
            raise LazyLibrarianError(f"lazylibrarian: LazyLibrarian gave no clear answer in {_STATUS_TRIES} tries, so "
                                     "Backuparr can't tell it's stopped: stop it, then restore again")
        if not state:
            raise LazyLibrarianError("lazylibrarian: stop LazyLibrarian before restoring - it's still answering at " + where(self.url))
        sqlite_snapshot.claim_to_replace(self.data_dir, DATABASE, LazyLibrarianError, "lazylibrarian", "LazyLibrarian")

    def restore_from_file(self, local_path):
        """Writes the backup's files over LazyLibrarian's while it's stopped.
        Existing files are rewritten in place, so they keep their owner and
        permissions; new ones are made readable to LazyLibrarian."""
        names = archive_members(local_path)
        self._require_folder(match_key=False)
        mounted.refuse_links(self.data_dir, names, LazyLibrarianError, "lazylibrarian")
        targets = [self._path(n) for n in names]
        if not os.access(self.data_dir, os.W_OK) or not all(
                os.access(t, os.W_OK) for t in targets if os.path.exists(t)):
            raise LazyLibrarianError(
                f"lazylibrarian: LazyLibrarian's files in {self.data_dir} aren't writable - mount the data folder "
                "read-write to restore, and run Backuparr as LazyLibrarian's user (its PUID/PGID)")
        with tempfile.TemporaryDirectory(prefix="lazylibrarian-restore-") as work:
            with tarfile.open(local_path, "r:gz") as tar:
                tar.extractall(work, filter="data")
            try:
                db = sqlite_snapshot.open_ro(os.path.join(work, DATABASE))
                try:
                    problems = sqlite_snapshot.quick_check(db)
                finally:
                    db.close()
            except sqlite3.Error as exc:
                raise LazyLibrarianError(f"lazylibrarian: the backup's database can't be read ({exc})") from exc
            if problems:
                raise LazyLibrarianError(
                    f"lazylibrarian: the backup's database failed SQLite's check ({'; '.join(problems[:3])})")
            mounted.require_room([(self.data_dir, {name: os.path.getsize(os.path.join(work, name)) for name in names})],
                                 LazyLibrarianError, "lazylibrarian")
            self._check_stopped()
            with mounted.writing(LazyLibrarianError, "lazylibrarian", "LazyLibrarian"):
                for name in names:
                    mounted.copy_in_place(os.path.join(work, name), self.data_dir, name, LazyLibrarianError, "lazylibrarian")
                mounted.remove_journal_files(self.data_dir, DATABASE)
        logger.info("lazylibrarian: restored %s into %s - start LazyLibrarian to load them",
                    ", ".join(names), self.data_dir)
