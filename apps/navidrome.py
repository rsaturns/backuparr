"""Backup/restore driver for Navidrome's data folder (#290).

Checked against Navidrome's source at v0.65.0 (b2debbb31c4c) and v0.66.0
(759695ae53a3), and in containers of both and of 0.44.0. Navidrome has no
backup API: its own backups hold only the database, and stay off until a
path, a schedule and a count are set (conf/configuration.go). So its data
folder (/data in the official image) is mounted into Backuparr as data_dir.
Each backup is Backuparr's zip of:

- navidrome.db: users, playlists, play counts, ratings, the secret that
  signs logins, and the plugins' settings. Copied with SQLite's online
  backup, which takes a consistent snapshot while Navidrome keeps writing.
  That needs WAL mode, Navidrome's default (consts.DefaultDbPath). DbPath in
  its settings file can turn it off, or name another file: both are refused.
  (An ND_DBPATH variable does nothing: 0.66.0 has no default for it, so its
  settings library never reads it.)
- artwork/: the images people uploaded, whose names only are in the
  database (model/image.go). Not artwork/hashed/, Navidrome's own store,
  which it fills again.
- plugins/: the plugin files (.ndp), and each plugin's own folder but its
  task queue. A plugin's databases outside storage/ (kvstore.db; sqlite.db
  since 0.66.0) are copied like navidrome.db, storage/ as it is: a plugin
  may keep a database there that can't be copied cleanly, which mustn't stop
  the backup. taskqueue.db is left out: a restored one could repeat work done
  since the backup, and plugins make their queues again at each start
  (plugins/host_taskqueue.go).
- navidrome.toml, where the official image looks for its settings, and
  resources/, which replace Navidrome's built-in files (resources/embed.go).
- backuparr-navidrome.json: Navidrome's version, and the plugins whose file
  isn't in the folder (ND_PLUGINS_FOLDER moves only those files). At its
  next start Navidrome deletes the settings of a plugin whose file is
  missing (plugins/manager_sync.go), so the restore names them.

Backups are always encrypted: they hold users' passwords, encrypted with a
key that's in Navidrome's public code unless PasswordEncryptionKey is set
(and navidrome.toml can hold that one), and other services' keys.

The URL is only asked for the version, which the web UI's page has without
a login (server/serve_index.go; 0.44.0 and newer), and before a restore
whether Navidrome is still running (GET /ping, then that page). Only the
release number is kept: what follows it depends on who built it.

plugins/ is made by Navidrome as 0700, so with Navidrome running as root
(the official image's default) Backuparr can't read it. With no plugins
installed, by the database, that doesn't matter; with any, the backup is
refused, as restoring one without them would lose their settings. So it is
on 0.58 and 0.59, whose database doesn't list them: there Navidrome only
makes the folder once plugins are turned on.

A restore writes the backup's files back while Navidrome is stopped. Before
it writes anything, it asks SQLite for sole use of navidrome.db and of each
plugin database it replaces, which is refused while something has it open
and folds a leftover -wal into it. Files the backup doesn't have are left
alone, waiting tasks included. The user starts Navidrome afterwards."""
import json
import logging
import os
import re
import shutil
import sqlite3
import tempfile
import zipfile
from urllib.parse import quote

from apps import mounted, sqlite_snapshot
from apps.base import AppError
from apps.servarr import SameHostSession, stopped

logger = logging.getLogger(f"backuparr.{__name__}")

MIN_VERSION = (0, 44, 0)
MANIFEST = "backuparr-navidrome.json"
DATABASE = "navidrome.db"
CONFIG = "navidrome.toml"
PLUGINS = "plugins"
# The folders backed up beside plugins/, and the one in artwork/ that isn't.
_FOLDERS = ("artwork", "resources")
_HASHED = "artwork/hashed"
_PLUGIN_FILE = ".ndp"
_QUEUE = "taskqueue.db"
_QUEUE_FILES = (_QUEUE, *(_QUEUE + suffix for suffix in sqlite_snapshot.JOURNALS))
# window.__APP_CONFIG__ in the web UI's page: a JSON text, written as a
# JavaScript string.
_PAGE_CONFIG = re.compile(r'__APP_CONFIG__\s*=\s*("(?:[^"\\]|\\.)*")')
# "0.66.0 (759695ae)": the release, then a build value that depends on who
# built it (consts/version.go). "0.66.0-SNAPSHOT (...)", "dev" and
# "master (...)" aren't releases: two with the same version can differ.
_RELEASE = re.compile(r"v?(\d+)\.(\d+)\.(\d+)(?:\s+\(.*\))?")
_MIB = 1024 * 1024
# A restore asks this often before saying it can't tell Navidrome is stopped.
_STATUS_TRIES = 3
_STATUS_TIMEOUT_S = 5
# New folders in plugins/ get the mode Navidrome gives them.
_PLUGIN_FOLDER_MODE = 0o700


class NavidromeError(AppError):
    pass


def _refusal(message):
    """An error for an install a backup or restore can't use: it answered."""
    error = NavidromeError(message)
    error.refusal = True
    return error


# What a backup holds --------------------------------------------------------

def _in_storage(relative):
    """Whether relative is in a plugin's storage folder."""
    parts = relative.split("/")
    return len(parts) > 3 and parts[0] == PLUGINS and parts[2] == "storage"


def _is_queue(relative):
    """Whether relative is a plugin's task queue, or one of its journals."""
    parts = relative.split("/")
    return len(parts) == 3 and parts[0] == PLUGINS and parts[2] in _QUEUE_FILES


def _is_member(name):
    """Whether name is a file Backuparr backs up, so one a restore writes."""
    if name in (DATABASE, CONFIG):
        return True
    parts = name.split("/")
    if len(parts) < 2 or not mounted.safe_parts(parts):
        return False
    if parts[0] == PLUGINS:
        # In plugins/ itself only the plugin files, in a plugin's folder all but its queue.
        return name.endswith(_PLUGIN_FILE) if len(parts) == 2 else not _is_queue(name)
    return parts[0] in _FOLDERS and not name.startswith(f"{_HASHED}/")


def _left_out(relative):
    """Whether a file in one of the folders isn't backed up. Only a name a
    backup can't keep is logged: the rest never are."""
    if relative.startswith(f"{PLUGINS}/"):
        in_plugins = relative.count("/") == 1
        if _is_queue(relative) or (in_plugins and not relative.endswith(_PLUGIN_FILE)):
            return True
    return mounted.cant_keep(relative, "navidrome")


def _open_database(path):
    """A read-only connection to a database nothing else writes to."""
    return sqlite3.connect(f"file:{quote(path)}?mode=ro&immutable=1", uri=True)


def _plugins(db):
    """The ids of the plugins installed, by the open database: a plugin's
    file is <id>.ndp (plugins/package.go). None when it can't say: 0.60 was
    the first with this table."""
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'plugin'").fetchone():
        return None
    return [str(row[0]) for row in db.execute("SELECT id FROM plugin ORDER BY id")]


def _gone(path):
    """Whether nothing is at path; False when it can't be told, as in a folder
    Backuparr can list but not enter (os.path.lexists() says it's gone)."""
    try:
        os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return True
    except OSError:
        pass
    return False


def _is_database_member(archive, name):
    with archive.open(name) as src:
        return src.read(len(sqlite_snapshot.HEADER)) == sqlite_snapshot.HEADER


def _check_database(archive, name, work_dir):
    """quick_check on one database in the backup, copied out of it."""
    copy = os.path.join(work_dir, "check.db")
    try:
        with archive.open(name) as src, open(copy, "wb") as dst:
            shutil.copyfileobj(src, dst, _MIB)
        db = _open_database(copy)
        try:
            problems = sqlite_snapshot.quick_check(db)
        finally:
            db.close()
    except sqlite3.Error as exc:
        raise NavidromeError(f"navidrome: {name} in it can't be read ({exc})") from None
    finally:
        if os.path.exists(copy):
            os.remove(copy)
    if problems:
        raise NavidromeError(f"navidrome: {name} in it failed SQLite's quick check ({'; '.join(problems[:3])})")


def check_backup(path):
    """The archive check (archive_check's _SINGLE_FILE), for a backup and
    again before a restore: Backuparr's zip reads back intact, holds
    backuparr-navidrome.json with Navidrome's version, navidrome.db and only
    files Backuparr backs up, and each database outside a plugin's storage/
    passes SQLite's quick check. Returns the manifest."""
    try:
        archive = zipfile.ZipFile(path)
    except (OSError, zipfile.BadZipFile) as exc:
        raise NavidromeError(f"navidrome: it can't be opened ({type(exc).__name__})") from None
    work_dir = tempfile.mkdtemp(prefix="backuparr-check-", dir=os.path.dirname(path) or None)
    try:
        with archive:
            bad = archive.testzip()
            if bad:
                raise NavidromeError(f"navidrome: {bad} in it is damaged")
            names = [info.filename for info in archive.infolist() if not info.is_dir()]
            for needed in (MANIFEST, DATABASE):
                if needed not in names:
                    raise NavidromeError(f"navidrome: {needed} is missing from it")
            try:
                manifest = json.loads(archive.read(MANIFEST))
            except ValueError:
                raise NavidromeError(f"navidrome: {MANIFEST} in it isn't valid JSON") from None
            if not isinstance(manifest, dict) or not isinstance(manifest.get("navidrome_version"), str):
                raise NavidromeError(f"navidrome: {MANIFEST} in it doesn't say Navidrome's version")
            stray = next((name for name in names if name != MANIFEST and not _is_member(name)), None)
            if stray is None and len(names) != len(set(names)):
                stray = next(name for name in names if names.count(name) > 1)
            if stray is not None:
                raise NavidromeError(f"navidrome: {stray} in it isn't a file Backuparr backs up")
            for name in names:
                if name == DATABASE or (not _in_storage(name) and _is_database_member(archive, name)):
                    _check_database(archive, name, work_dir)
            return manifest
    except zipfile.BadZipFile as exc:
        raise NavidromeError(f"navidrome: it's damaged ({exc})") from None
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


def _no_file(plugins):
    """E.g. "the plugin files of a, b aren't", for the log."""
    if len(plugins) == 1:
        return f"the plugin file of {plugins[0]} isn't"
    return f"the plugin files of {', '.join(plugins)} aren't"


def files_elsewhere(manifest):
    """The plugins whose file wasn't in the data folder, from a backup's manifest."""
    names = manifest.get("plugin_files_elsewhere")
    return [name for name in names if isinstance(name, str)] if isinstance(names, list) else []


class NavidromeApp:
    name = "navidrome"

    def __init__(self, url, data_dir=None, timeout=30):
        self.url = url.rstrip("/")
        self.data_dir = data_dir or None
        self.timeout = timeout
        # The version of the backup just made: what its record needs, even if
        # Navidrome is updated or stopped meanwhile (#290's review).
        self._made_version = None
        self.session = SameHostSession(self.url)

    # Navidrome itself -------------------------------------------------------

    def _page(self):
        """The web UI's page: with a base URL set, Navidrome redirects there."""
        return f"{self.url}/app/"

    def app_version(self):
        """Navidrome's version; right after a backup, that backup's."""
        return self._made_version or self._version()

    def _version(self):
        """Navidrome's release number, e.g. "0.66.0", from the web UI's page.
        Refuses one older than MIN_VERSION, or a build that isn't a
        release."""
        res = self.session.get(self._page(), timeout=10)
        if res.status_code != 404:
            res.raise_for_status()
        found = _PAGE_CONFIG.search(res.text)
        try:
            config = json.loads(json.loads(found.group(1))) if found and res.ok else None
        except ValueError:
            config = None
        if not isinstance(config, dict):
            # Never the URL itself: it can hold a login (#290's review).
            raise NavidromeError("navidrome: the URL doesn't look like Navidrome's - check it")
        text = config.get("version")
        if not isinstance(text, str) or not text:
            raise _refusal("navidrome: this Navidrome doesn't give its version - update it to 0.44.0 or newer")
        match = _RELEASE.fullmatch(text.strip())
        if not match:
            raise _refusal(f"navidrome: Navidrome {' '.join(text.split())[:60]} isn't a release, so its backups "
                           "couldn't be matched to a version - install a release")
        version = tuple(int(part) for part in match.groups())
        if version < MIN_VERSION:
            raise _refusal(f"navidrome: Navidrome {'.'.join(match.groups())} is too old - update it to 0.44.0 or newer")
        return ".".join(match.groups())

    def _require_stopped(self):
        """Refuses a restore unless Navidrome is stopped: a busy one that
        times out still runs. /ping can be missing behind a proxy that only
        passes some paths on, so the page the version came from is asked
        too."""
        for address in (f"{self.url}/ping", self._page()):
            state = stopped(self.session, address, _STATUS_TRIES, _STATUS_TIMEOUT_S)
            if state is None:
                raise NavidromeError(f"navidrome: Navidrome gave no clear answer in {_STATUS_TRIES} tries, so "
                                     "Backuparr can't tell it's stopped: stop it, then restore again")
            if not state:
                raise NavidromeError("navidrome: stop Navidrome before restoring - it's still answering at its URL")

    # Its data folder --------------------------------------------------------

    def _path(self, *parts):
        return os.path.join(self.data_dir, *parts)

    def _require_folder(self):
        mounted.require_dir(self.data_dir, NavidromeError, "navidrome", "data folder", "Navidrome's /data folder",
                            "mount the folder Navidrome has at /data there")
        if os.path.islink(self._path(DATABASE)):
            raise NavidromeError(f"navidrome: {DATABASE} in {self.data_dir} is a link, which Backuparr doesn't follow - "
                                 "mount the folder the database is in")
        if not os.path.isfile(self._path(DATABASE)):
            raise NavidromeError(f"navidrome: {self.data_dir} has no {DATABASE} - mount the folder Navidrome has at "
                                 "/data (DbPath in its settings can move the database out of it)")

    def _require_live_database(self):
        """While Navidrome answers: its database is one Backuparr can copy
        while it's in use. Returns a warning when nothing has it open, or
        None: a copy of the folder made while Navidrome ran has a -wal too."""
        try:
            wal = sqlite_snapshot.in_wal_mode(self.data_dir, DATABASE)
        except PermissionError:
            raise self._cant_read(DATABASE) from None
        if wal is None:
            raise NavidromeError(f"navidrome: {DATABASE} in {self.data_dir} isn't a SQLite database - mount the folder "
                                 "Navidrome has at /data")
        if not wal:
            raise NavidromeError(f"navidrome: {DATABASE} isn't in WAL mode, which Backuparr needs to copy it safely - "
                                 "turn it back on (DbPath in Navidrome's settings can turn it off)")
        if not os.path.exists(self._path(f"{DATABASE}-wal")):
            raise NavidromeError(f"navidrome: Navidrome is running but isn't using {DATABASE} in {self.data_dir} - mount "
                                 "the folder Navidrome has at /data")
        if sqlite_snapshot.nothing_holds(self._path(DATABASE)):
            return (f"Navidrome may not be using {DATABASE} in {self.data_dir} - mount the folder Navidrome has at "
                    "/data, by the same path")
        return None

    def _cant_read(self, relative):
        return NavidromeError(f"navidrome: Backuparr can't read {relative} in {self.data_dir} - run Navidrome and "
                              "Backuparr as the same user")

    def _installed_plugins(self):
        """The plugins installed, by the live database."""
        try:
            db = sqlite_snapshot.open_ro(self._path(DATABASE))
            try:
                return _plugins(db)
            finally:
                db.close()
        except sqlite3.Error as exc:
            raise NavidromeError(f"navidrome: can't read {DATABASE} in {self.data_dir} ({exc}) - check its "
                                 "permissions") from None

    def _unreadable(self, folder):
        """The first path in folder that a backup needs and Backuparr can't
        read, or None. Links and what's left out don't count."""
        top = self._path(folder)
        if os.path.islink(top) or not os.path.isdir(top):
            return None
        failed = []
        for here, dirs, files in os.walk(top, onerror=failed.append):
            relative = os.path.relpath(here, self.data_dir).replace(os.sep, "/")
            dirs[:] = sorted(name for name in dirs if f"{relative}/{name}" != _HASHED
                             and not os.path.islink(os.path.join(here, name)))
            for name in sorted(files):
                path = os.path.join(here, name)
                # One deleted since it was listed isn't unreadable (#290's review).
                if not os.path.islink(path) and _is_member(f"{relative}/{name}") and not os.access(path, os.R_OK) \
                        and not _gone(path):
                    return f"{relative}/{name}"
        unlisted = next((exc for exc in failed if not isinstance(exc, FileNotFoundError)), None)
        return os.path.relpath(unlisted.filename, self.data_dir).replace(os.sep, "/") if unlisted else None

    def _folders(self, installed):
        """The folders a backup takes, all of which Backuparr can read, as it
        must navidrome.toml. plugins/ is made by Navidrome as 0700, so as
        another user Backuparr can't even list it: that's refused when plugins
        are installed (or the database can't say, None), so none is ever left
        out unnoticed; with none, there's nothing in it to back up."""
        if os.path.isfile(self._path(CONFIG)) and not os.path.islink(self._path(CONFIG)) \
                and not os.access(self._path(CONFIG), os.R_OK):
            raise self._cant_read(CONFIG)
        for folder in _FOLDERS:
            unreadable = self._unreadable(folder)
            if unreadable:
                raise self._cant_read(unreadable)
        top = self._path(PLUGINS)
        problem = None
        if os.path.islink(top):
            problem = NavidromeError(f"navidrome: {PLUGINS} in {self.data_dir} is a link, which Backuparr doesn't "
                                     "follow - give Navidrome a real folder there")
        else:
            unreadable = self._unreadable(PLUGINS)
            if unreadable:
                problem = self._cant_read(unreadable)
        if problem and installed != []:
            raise problem
        return list(_FOLDERS) if problem else [*_FOLDERS, PLUGINS]

    def _writable(self):
        """Whether a restore could write here: the folder, and what it would
        replace."""
        names = [DATABASE, CONFIG, PLUGINS, *_FOLDERS]
        return os.access(self.data_dir, os.W_OK) and mounted.unwritable(
            self.data_dir, [name for name in names if os.path.lexists(self._path(name))]) is None

    def _checked(self):
        """What Test connection and the Restore tab check, which changes
        nothing. Returns (Navidrome's version, a warning or None)."""
        version = self._version()
        self._require_folder()
        warning = self._require_live_database()
        self._folders(self._installed_plugins())
        return version, warning

    def test_connection(self):
        version, warning = self._checked()
        note = f"; {warning}" if warning else ""
        if not self._writable():
            return (f"navidrome {version} reachable; Backuparr can't write its files, so backups work but restores "
                    f"won't (mount the folder read-write, with Navidrome run as Backuparr's user, to restore here){note}")
        return f"navidrome {version} reachable, data folder OK{note}"

    def check_restore_target(self):
        """The Restore tab's check, while Navidrome still runs: the database a
        restore will replace is this Navidrome's. What's a warning for a
        backup refuses a restore, as for Vaultwarden (#301)."""
        _version, warning = self._checked()
        if warning:
            raise NavidromeError(f"navidrome: restore refused: {warning}")

    # Backup -----------------------------------------------------------------

    def backup(self, dest_dir):
        self._made_version = None
        version = self._version()
        self._require_folder()
        warning = self._require_live_database()
        if warning:
            logger.warning("navidrome: %s - backing it up anyway", warning)
        logger.info("navidrome: copying the database, uploaded images, plugins and settings...")
        os.makedirs(dest_dir, exist_ok=True)
        work = tempfile.mkdtemp(prefix="navidrome-", dir=dest_dir)
        try:
            database = os.path.join(work, DATABASE)
            mode = sqlite_snapshot.copy_database(self.data_dir, DATABASE, database, "navidrome", NavidromeError)
            if mode is None:
                raise NavidromeError(f"navidrome: {DATABASE} went away while it was copied - back up again")
            db = _open_database(database)
            try:
                installed = _plugins(db)
            finally:
                db.close()
            path = self._archive(dest_dir, work, database, mode, self._folders(installed), installed, version)
            self._made_version = version
            return path
        finally:
            shutil.rmtree(work, ignore_errors=True)

    def _files(self, folders, work):
        """(name, open file, mode) for navidrome.toml and each file in folders."""
        config = mounted.open_in_place(self.data_dir, CONFIG)
        if config is not None:
            with config:
                yield CONFIG, config, os.fstat(config.fileno()).st_mode & 0o777
        elif os.path.lexists(self._path(CONFIG)):
            logger.warning("navidrome: left out %s - it's a link, which Backuparr doesn't follow", CONFIG)
        for folder in folders:
            if os.path.islink(self._path(folder)):
                logger.warning("navidrome: left out %s - it's a link, which Backuparr doesn't follow", folder)
                continue
            yield from sqlite_snapshot.folder_files(
                self.data_dir, folder, os.path.join(work, "sqlite"), "navidrome", "Navidrome", NavidromeError,
                leave_out=_left_out, leave_out_folder=lambda relative: relative == _HASHED, as_is=_in_storage)

    def _archive(self, dest_dir, work, database, mode, folders, installed, version):
        """Backuparr's zip of the database's copy and the folder's files."""
        path = os.path.join(dest_dir, "navidrome.zip")
        names, size = set(), 0
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED, strict_timestamps=False) as zf:
            with open(database, "rb") as src:
                mounted.zip_open_file(zf, DATABASE, src, mode)
            for name, src, file_mode in self._files(folders, work):
                # Images and plugin files are compressed already.
                stored = name.startswith("artwork/") or name.endswith(_PLUGIN_FILE)
                size += mounted.zip_open_file(zf, name, src, file_mode,
                                              zipfile.ZIP_STORED if stored else zipfile.ZIP_DEFLATED)
                names.add(name)
            elsewhere = [plugin for plugin in installed or () if f"{PLUGINS}/{plugin}{_PLUGIN_FILE}" not in names]
            zf.writestr(MANIFEST, json.dumps({"navidrome_version": version, "plugins": installed or [],
                                              "plugin_files_elsewhere": elsewhere}, indent=2))
        if elsewhere:
            logger.warning("navidrome: %s in %s/%s, so not in the backup (ND_PLUGINS_FOLDER can move plugin files): keep "
                           "a copy", _no_file(elsewhere), self.data_dir, PLUGINS)
        logger.info("navidrome: backed up the database and %d other files (%.1f MB) from Navidrome %s", len(names),
                    size / 1e6, version)
        return path

    # Restore ----------------------------------------------------------------

    def _claim(self, name):
        """Sole use of the database at name, about to be replaced: refused
        while something has it open. A damaged one can't be claimed, and is
        what a restore is for."""
        path = self._path(*name.split("/"))
        try:
            mounted.claim_database(path, NavidromeError, "navidrome", "Navidrome")
        except sqlite3.DatabaseError as exc:
            if sqlite_snapshot.held_open(path):
                raise NavidromeError(f"navidrome: stop Navidrome before restoring - {name} is in use") from None
            logger.warning("navidrome: %s is damaged (%s) - replacing it with the backup's", name, exc)

    def _remove_journals(self, name):
        """Removes the journals of a database just replaced, which would be
        replayed over it. A database copied as it is from a plugin's storage/
        brings its own, which are written after this: they sort after it."""
        for suffix in sqlite_snapshot.JOURNALS:
            path = self._path(*f"{name}{suffix}".split("/"))
            if os.path.lexists(path):
                os.remove(path)

    def restore_from_file(self, local_zip_path):
        """Writes the backup's files over Navidrome's while it's stopped.
        Returns {"files_elsewhere"}: the plugins whose file wasn't in the
        backup."""
        try:
            manifest = check_backup(local_zip_path)
        except NavidromeError as exc:
            raise NavidromeError(f"navidrome: this backup can't be restored: {str(exc).partition(': ')[2]}") from None
        self._require_folder()
        with zipfile.ZipFile(local_zip_path) as archive:
            # The database first: the rest is no use without it.
            members = sorted((info for info in archive.infolist() if not info.is_dir() and info.filename != MANIFEST),
                             key=lambda info: (info.filename != DATABASE, info.filename))
            names = {info.filename for info in members}
            databases = {name for name in names if _is_database_member(archive, name)}
            journals = [f"{name}{suffix}" for name in databases for suffix in sqlite_snapshot.JOURNALS]
            # Checked before anything is written, so a restore never stops halfway for these.
            blocked = mounted.unwritable(self.data_dir, [
                *sorted(names), *(name.rpartition("/")[0] or "." for name in sorted(databases))])
            if blocked:
                info = os.stat(blocked)
                if info.st_uid == os.geteuid() and not info.st_mode & 0o200:
                    raise NavidromeError(f"navidrome: {os.path.normpath(blocked)} is read-only - make it writable, then "
                                         "restore again")
                raise NavidromeError(f"navidrome: Backuparr can't write {os.path.normpath(blocked)} - mount the data folder read-write to "
                                     "restore, and run Navidrome as Backuparr's user (it runs as root by default)")
            replaced = [*sorted(names), *sorted(journals)]
            mounted.refuse_links(self.data_dir, replaced, NavidromeError, "navidrome")
            mounted.refuse_not_files(self.data_dir, replaced, NavidromeError, "navidrome")
            self._require_stopped()
            for name in sorted(databases, key=lambda name: (name != DATABASE, name)):
                if not _in_storage(name) and sqlite_snapshot.in_wal_mode(self.data_dir, name) is not None:
                    self._claim(name)
            # Navidrome's user, as it made navidrome.db.
            owner = os.stat(self._path(DATABASE))
            try:
                for info in members:
                    self._write(archive, info, owner)
                    if info.filename in databases:
                        self._remove_journals(info.filename)
            except (OSError, NavidromeError) as exc:
                reason = str(exc).partition(": ")[2] if isinstance(exc, NavidromeError) else \
                    exc.strerror or type(exc).__name__
                raise NavidromeError(f"navidrome: the restore stopped partway ({reason}) - restore again before starting "
                                     "Navidrome") from exc
        elsewhere = [plugin for plugin in files_elsewhere(manifest)
                     if not os.path.isfile(self._path(PLUGINS, f"{os.path.basename(plugin)}{_PLUGIN_FILE}"))]
        logger.info("navidrome: restored the database and %d other files into %s", len(members) - 1, self.data_dir)
        if elsewhere:
            logger.warning("navidrome: put back the plugin files of %s before starting Navidrome, or it deletes their "
                           "settings", ", ".join(elsewhere))
        logger.info("navidrome: make sure its music is there before starting Navidrome - with Scanner.PurgeMissing on, it "
                    "deletes the data of songs it can't find")
        return {"files_elsewhere": elsewhere}

    def _write(self, archive, info, owner):
        """Writes one file in place: one already there keeps Navidrome's owner
        and mode, a new one gets the mode it was backed up with, never group-
        or world-writable (Tim, #290) but always writable by its owner, so a
        second restore can replace it. A new plugin folder is private, as
        Navidrome makes them.

        owner: navidrome.db's, whose user Navidrome runs as. As root, new
        files and folders are given to it. As another user, which can't, new
        folders stay open to it, and a private file it can't read is named
        (#290's second review)."""
        name, us = info.filename, os.geteuid()
        mode = mounted.restored_mode(info) | 0o200
        apart = us not in (0, owner.st_uid) and owner.st_uid != 0
        if apart and not mode & 0o004 and _gone(self._path(*name.split("/"))):
            logger.warning("navidrome: %s is private, and Backuparr's user made it - give it to Navidrome's user before "
                           "starting Navidrome", name)
        with archive.open(info) as src:
            mounted.write_in_place(src, self.data_dir, name, NavidromeError, "navidrome", new_mode=mode,
                                   new_folder_mode=_PLUGIN_FOLDER_MODE if name.startswith(f"{PLUGINS}/") and not apart
                                   else 0o755,
                                   new_owner=(owner.st_uid, owner.st_gid) if us == 0 != owner.st_uid else None)
