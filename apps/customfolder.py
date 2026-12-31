"""Backup/restore driver for Custom folder (#338): one folder of an app
Backuparr doesn't know, mounted into this container.

There's no app to ask anything, so everything here is about the folder:

- A backup is Backuparr's zip of the whole folder, except what's in Leave out:
  every file and folder with its mode and time. SQLite databases, found by
  their header, are copied with SQLite's online backup while the app writes to
  them; where its locks can't be seen (a network share), only if nothing was
  written meanwhile. Any other file that changes while it's copied is copied again, and if
  it keeps changing its last copy stays and the log names it. Links, sockets,
  pipes, devices and names a zip can't hold are left out.
- PostgreSQL's, MySQL's, MariaDB's and MongoDB's folders are refused: they
  can't be copied while the server runs, and a copy can start and be wrong
  without a sign of it. Each has a file no other folder has (SERVERS). One
  listed in Leave out is skipped.
- A folder that is, holds or is inside Backuparr's own folder (its encryption
  key), the Local Storage folder (a backup of the backups) or a system folder
  is refused, for backups and restores. The same folder can be mounted here
  twice, so it's looked for by path and by device and inode, and where those
  can't tell (Unraid's /mnt/user beside a disk's path) by the files Backuparr
  keeps in it.
- An empty or missing folder fails the backup: a share that isn't mounted
  looks like one.

A restore writes the files back while the app is stopped. Backuparr can't ask
it whether it is, so the Restore tab asks for a tick, and a restore is refused
when a SQLite database in the folder is seen in use. Files the backup doesn't
have are left alone. Nothing is made writable by everyone that wasn't."""
import errno
import logging
import os
import stat
import tempfile
import time
import zipfile
import zlib
from shutil import rmtree
from types import SimpleNamespace

from apps import mounted, sqlite_snapshot
from apps.base import AppError
from core import auth_store, config_store, secrets_crypto, session_store

logger = logging.getLogger(f"backuparr.{__name__}")

NAME = "customfolder"
_MIB = 1024 * 1024
# A file in the folder of each database server, there from its first start
# (checked with PostgreSQL 18, MariaDB LTS, MySQL 8.4 and MongoDB 8, #338).
SERVERS = {"PG_VERSION": "PostgreSQL", "ibdata1": "MySQL or MariaDB", "WiredTiger": "MongoDB"}
# How far into a folder in Leave out it's looked for a server's, to say that
# isn't in the backup (PostgreSQL 18's image keeps its data in 18/docker), and
# for Backuparr's own.
_PEEK_DEPTH = 3
_SYSTEM = ("/app", "/bin", "/boot", "/dev", "/etc", "/lib", "/proc", "/run", "/sbin", "/sys", "/usr")
# The host's system folders, mounted here under another path.
_SYSTEM_TYPES = {"proc", "sysfs", "devtmpfs", "devpts", "cgroup", "cgroup2", "debugfs", "tracefs", "securityfs",
                 "configfs", "mqueue", "bpf", "pstore", "efivarfs", "fusectl", "hugetlbfs"}
# What Backuparr keeps in its own folder: a folder with three of these is one,
# if one of them has a name of Backuparr's own. Not all are always there: the
# keys can be kept in environment variables.
_OWN_NAMES = {"secrets.key", "secret_key", "rclone.pass", "run_logs.json"}
_OWN_FILES = {"config.json", "auth.json", "sessions.json", "rclone.conf", "manifest.json"} | _OWN_NAMES
_OWN_FILES_NEEDED = 3
# And in the Local Storage folder (destination_util.WAKE_FILE).
_LOCAL_FILE = ".backuparr-wake"
# Left free on the disk of the temporary files, for the other programs on it.
ROOM_KEPT = 50_000_000
_CHECK_ROOM_EVERY = 64  # reads of 1 MiB
# A sample from the start and one from the middle of a file say whether
# deflate would make it smaller.
_SAMPLE = 64 * 1024
_REPORT_EVERY_S = 30


class CustomFolderError(AppError):
    pass


def _optional(message):
    """An error about one file or folder, which the backup can go without,
    unless it's the whole one that went away."""
    if message.endswith(sqlite_snapshot.WENT_AWAY):
        return CustomFolderError(message)
    return CustomFolderError(f"{message}. If you don't need it, add it to Leave out")


def _count(number, what):
    return f"{number:,} {what}{'' if number == 1 else 's'}"


def _size(number):
    for unit, limit in (("GB", 1e9), ("MB", 1e6)):
        if number >= limit:
            return f"{number / limit:,.1f} {unit}"
    return f"{-(-number // 1000):,} kB"


def leave_out_paths(text):
    """The paths Leave out lists, from the top of the folder: names or paths
    separated by commas, taken as they are (no wildcards)."""
    paths = []
    for entry in (text or "").split(","):
        entry = entry.strip()
        parts = [part for part in entry.split("/") if part not in ("", ".")]
        if entry and not mounted.safe_parts(parts):
            raise CustomFolderError(f"{NAME}: {entry} in Leave out isn't a name or path in the folder, such as cache or "
                                    "data/logs")
        if parts:
            paths.append("/".join(parts))
    return list(dict.fromkeys(paths))


# What's never backed up or restored to ----------------------------------------

def _own_folders():
    """(what it is, its path) for each folder this one may not be, hold or be
    inside. The temporary files are where the backup itself is made."""
    stored = config_store.stored_setting("destinations")
    local = stored.get("local") if isinstance(stored, dict) else None
    local = local.get("path") if isinstance(local, dict) else None
    local = local.strip() if isinstance(local, str) else ""
    return [("Backuparr's own folder", os.path.dirname(config_store.CONFIG_PATH)),
            ("the Local Storage folder", local or config_store.DEFAULT_LOCAL_DIR),
            ("Backuparr's temporary files", tempfile.gettempdir()),
            *(("a system folder", path) for path in _SYSTEM)]


def _own_files():
    """Backuparr's keys and logins, wherever they're kept."""
    return [secrets_crypto.KEY_PATH, auth_store.AUTH_PATH, session_store.SESSIONS_PATH,
            *(os.environ.get(name) or f"/config/backuparr/{file}" for name, file in (
                ("BACKUPARR_SECRET_KEY_PATH", "secret_key"), ("RCLONE_CONFIG", "rclone.conf"),
                ("RCLONE_CONFIG_PASS_FILE", "rclone.pass")))]


def _identity(path):
    """The device and inode of path, the same by every path that leads to it;
    None when there's nothing there."""
    try:
        info = os.stat(path)
    except OSError:
        return None
    return info.st_dev, info.st_ino


def _inside(path, folder):
    return path.startswith(folder.rstrip("/") + "/")


# The backup -------------------------------------------------------------------

class _Reader:
    """An open file as zip_steady_file() copies it: up to the size it had when
    the copy began, so one that keeps growing doesn't hold the backup up.
    check() is called at the start and every 64 MiB."""

    def __init__(self, src, check):
        self.src, self.check, self.left, self.reads = src, check, None, 0
        src.seek(0)

    def fileno(self):
        return self.src.fileno()

    def size(self):
        return os.fstat(self.src.fileno()).st_size

    def seek(self, position):
        self.left = None
        return self.src.seek(position)

    def read(self, size):
        if self.left is None:
            self.left, self.reads = self.size(), 0
        if self.reads % _CHECK_ROOM_EVERY == 0:
            self.check()
        self.reads += 1
        data = self.src.read(min(size, self.left))
        self.left -= len(data)
        return data


def _compression(src):
    """Stored for a file deflate wouldn't make smaller (an image, a video, an
    archive), so a folder of those zips at the disk's speed."""
    size = os.fstat(src.fileno()).st_size
    if size < _SAMPLE:
        return zipfile.ZIP_DEFLATED
    for at in (0, size // 2):
        src.seek(at)
        sample = src.read(_SAMPLE)
        if len(zlib.compress(sample, 1)) < 0.95 * len(sample):
            return zipfile.ZIP_DEFLATED
    return zipfile.ZIP_STORED


def _members(archive):
    """(files, folders) in the backup, folders with their parents first. Refuses
    anything Backuparr doesn't put there: a path out of the folder, a link, or
    the same name twice."""
    files, folders, names = [], [], set()
    for info in archive.infolist():
        name = info.filename.removesuffix("/")
        kind = stat.S_IFMT(info.external_attr >> 16)
        if (not mounted.safe_parts(name.split("/")) or name in names
                or kind != (stat.S_IFDIR if info.is_dir() else stat.S_IFREG)):
            raise CustomFolderError(f"{NAME}: {name} in it isn't a file Backuparr backs up")
        names.add(name)
        (folders if info.is_dir() else files).append(info)
    folders.sort(key=lambda info: info.filename.count("/"))
    return files, folders


def check_backup(path, check_database):
    """The archive check (archive_check's _SINGLE_FILE): the zip holds at least
    one file and only what Backuparr puts there, each file reads back whole,
    and each SQLite database passes check_database(open file), which returns
    what's wrong with it, or None."""
    with zipfile.ZipFile(path) as archive:
        files, _folders = _members(archive)
        if not files:
            raise CustomFolderError(f"{NAME}: it holds no files")
        for info in files:
            with archive.open(info) as src:
                database = src.read(len(sqlite_snapshot.HEADER)) == sqlite_snapshot.HEADER
                while not database and src.read(_MIB):
                    pass  # to its end, where its checksum is compared
            if database:
                with archive.open(info) as src:
                    problem = check_database(src)
                if problem:
                    raise CustomFolderError(f"{NAME}: {info.filename} in it failed SQLite's quick check ({problem})")


class CustomFolderApp:
    name = NAME

    def __init__(self, data_dir=None, leave_out=None, encrypted=True):
        data_dir = (data_dir or "").strip()
        self.data_dir = os.path.normpath(data_dir) if data_dir else None
        self.leave_out = leave_out
        # An encrypted copy is made beside the zip, which then needs its size again.
        self.encrypted = encrypted
        self._skip = set()
        self._largest = 0  # the size of the largest database in the backup so far

    def _path(self, relative):
        return os.path.join(self.data_dir, *relative.split("/"))

    # The folder -------------------------------------------------------------

    def _require_folder(self):
        if self.data_dir and not self.data_dir.startswith("/"):
            raise CustomFolderError(f"{NAME}: enter the folder's full path in this container, such as /mnt/myapp")
        mounted.require_dir(self.data_dir, CustomFolderError, NAME, "folder", "the app's folder",
                            "mount the app's folder there")
        self._skip = set(leave_out_paths(self.leave_out))
        real = os.path.realpath(self.data_dir)
        for what, path in _own_folders():
            own = os.path.realpath(path)
            if real == own or _inside(real, own):
                raise self._refused("is" if real == own else "is inside", what, path)
            if _inside(own, real):
                raise self._refused("holds", what, path)
        for path in _own_files():
            if _inside(os.path.realpath(path), real):
                raise self._refused("holds", "Backuparr's own files", path)

    def _refused(self, how, what, where):
        return CustomFolderError(f"{NAME}: {self.data_dir} {how} {what} ({where}) - mount only the app's own folder, such "
                                 "as at /mnt/myapp, and enter that")

    def _refuse_own(self, relative, here, files, own):
        """Refuses the folder at here, relative in this one, when it's one of
        Backuparr's by its device and inode (own) or by what's in it."""
        where, how = relative or self.data_dir, "holds" if relative else "is"
        found = own.get(_identity(here))
        if (found is None and len(_OWN_FILES.intersection(files)) >= _OWN_FILES_NEEDED
                and not _OWN_NAMES.isdisjoint(files)):
            found = "a Backuparr folder"
        if found is None and _LOCAL_FILE in files:
            found = "a Local Storage folder"
        if found:
            raise self._refused(how, found, mounted.shown(where))

    def _cant_read(self, relative, exc):
        reason = exc.strerror or type(exc).__name__
        if not relative:
            return CustomFolderError(f"{NAME}: can't read {self.data_dir} ({reason}) - run Backuparr with the app's "
                                     "PUID:PGID, or give it read access to the app's files")
        return _optional(f"{NAME}: can't read {mounted.shown(relative)} in {self.data_dir} ({reason}) - run Backuparr with "
                         "the app's PUID:PGID, or give it read access to the app's files")

    def _file_left_out(self, relative):
        """Whether the file relative is in Leave out, or is the journal of a
        database that is: alone, it would be replayed over another."""
        return relative in self._skip or any(
            relative.endswith(suffix) and relative.removesuffix(suffix) in self._skip
            for suffix in sqlite_snapshot.JOURNALS)

    def _look(self, restoring=False):
        """Goes through the folder without opening a file, and refuses one that
        can't be backed up, or restored to. Leave out is for backups: what's in
        it can be in an older one, so a restore looks for a database in use
        there too, but refuses nothing there the backup didn't. Returns what's there: files, their
        size, links and names a backup can't keep, servers (the database
        servers' folders in Leave out), missing (what's in Leave out and isn't
        there), and in_use, the databases with a -shm, which one in WAL mode
        has while it's open."""
        seen = SimpleNamespace(files=0, size=0, links=0, names=0, servers=[], missing=[], in_use=[])
        own = {_identity(path): what for what, path in _own_folders()}
        own_files = {_identity(path) for path in _own_files()} - {None}
        own.pop(None, None)
        devices = set()

        def failed(exc):
            # What's gone since it was listed is left out; a restore only
            # needs to read what it replaces.
            went = isinstance(exc, FileNotFoundError) and exc.filename != self.data_dir  # it may be back by now
            if went or mounted.gone(exc.filename) or (restoring and exc.filename != self.data_dir):
                return
            relative = os.path.relpath(exc.filename, self.data_dir)
            raise self._cant_read("" if relative == "." else relative, exc)

        for here, dirs, files in os.walk(self.data_dir, onerror=failed):
            relative = os.path.relpath(here, self.data_dir)
            relative = "" if relative == "." else relative
            deep = self._depth_left_out(relative)
            if deep is None:
                self._refuse_system(relative, here, devices)
            if deep is None or deep <= _PEEK_DEPTH:
                self._refuse_own(relative, here, files, own)
            server = next((kind for marker, kind in SERVERS.items() if marker in files), None)
            if server and not restoring:
                raise self._a_servers(relative, server)
            dirs[:] = [name for name in sorted(dirs)
                       if self._enters(sqlite_snapshot.under(relative, name), seen, own, restoring)]
            for name in files:
                if deep is None:
                    self._see(sqlite_snapshot.under(relative, name), seen, own_files, restoring)
                if name.endswith("-shm") and name.removesuffix("-shm") in files:
                    seen.in_use.append(sqlite_snapshot.under(relative, name.removesuffix("-shm")))
        seen.missing = sorted(path for path in self._skip if not os.path.lexists(self._path(path)))
        return seen

    def _a_servers(self, relative, server):
        """The refusal of a database server's folder."""
        where = mounted.shown(relative)
        folder, skip = (f"{where} in {self.data_dir}", f", and add {where} to Leave out") if relative else (self.data_dir, "")
        return CustomFolderError(f"{NAME}: {folder} is a {server} database's folder, which can't be copied safely while it "
                                 f"runs - back the database up another way{skip}")

    def _refuse_system(self, relative, here, devices):
        """Refuses a folder of the host's system mounted here (its /proc, say):
        looked at once for each disk the folder reaches."""
        try:
            device = os.stat(here).st_dev
        except OSError:
            return
        if device not in devices:
            devices.add(device)
            if sqlite_snapshot.filesystem_type(here) in _SYSTEM_TYPES:
                raise self._refused("holds" if relative else "is", "a system folder", mounted.shown(relative or self.data_dir))

    def _depth_left_out(self, relative):
        """How deep relative is in a folder in Leave out, 0 for that folder
        itself; None when it isn't in one."""
        return next((relative[len(path):].count("/") for path in self._skip
                     if relative == path or relative.startswith(f"{path}/")), None)

    def _enters(self, relative, seen, own, restoring):
        """Whether the folder at relative is backed up, or for a restore looked
        through. One of Backuparr's is refused even in Leave out."""
        path = self._path(relative)
        if os.path.islink(path):
            seen.links += relative not in self._skip
            return False
        if restoring:
            return True
        if relative in self._skip:
            for here, dirs, files in os.walk(path):
                inner = os.path.relpath(here, self.data_dir)
                depth = self._depth_left_out(inner)
                self._refuse_own(inner, here, files, own)
                server = next((kind for marker, kind in SERVERS.items() if marker in files), None)
                if server:
                    seen.servers.append(f"{inner} ({server})")
                if server or depth >= _PEEK_DEPTH:
                    dirs.clear()
            return False
        if mounted.name_problem(relative):
            seen.names += 1
            return False
        return True

    def _see(self, relative, seen, own_files, restoring):
        """Counts one file, and refuses one a backup needs and can't read."""
        path = self._path(relative)
        try:
            info = os.lstat(path)
        except OSError as exc:
            if restoring or isinstance(exc, FileNotFoundError) or mounted.gone(path):
                return  # one that comes and goes, as a journal does, may be back by now
            raise self._cant_read(relative, exc) from None
        if (info.st_dev, info.st_ino) in own_files:
            raise self._refused("holds", "Backuparr's own files", mounted.shown(relative))
        if restoring or self._file_left_out(relative):
            return
        if stat.S_ISLNK(info.st_mode):
            seen.links += 1
        elif mounted.name_problem(relative):
            seen.names += 1
        elif stat.S_ISREG(info.st_mode):
            if not os.access(path, os.R_OK) and os.path.lexists(path):
                raise self._cant_read(relative, PermissionError(errno.EACCES, os.strerror(errno.EACCES)))
            seen.files += 1
            seen.size += info.st_size

    def _look_to_back_up(self):
        self._require_folder()
        seen = self._look()
        if not seen.files:
            leave_out = ", and that Leave out doesn't list everything in it" if self._skip else ""
            raise CustomFolderError(f"{NAME}: there are no files to back up in {self.data_dir} - check that the app's folder "
                                    f"is mounted there{leave_out}")
        return seen

    def test_connection(self):
        seen = self._look_to_back_up()
        said = [f"{NAME}: {_count(seen.files, 'file')}, {_size(seen.size)}"]
        if seen.missing:
            said.append(f"Leave out lists {', '.join(seen.missing)}, which {'is' if len(seen.missing) == 1 else 'are'}n't in "
                        "the folder")
        if seen.servers:
            said.append(f"Not in the backup, as Leave out lists it: {mounted.shown(', '.join(seen.servers))}")
        if seen.links:
            said.append(f"{_count(seen.links, 'link')} left out, as Backuparr doesn't follow links")
        if seen.names:
            said.append(f"{_count(seen.names, 'file or folder name')} a backup can't hold: rename them to back them up")
        if not os.access(self.data_dir, os.W_OK):
            said.append("Backuparr can't write here, so backups work but restores won't")
        return ". ".join(said)

    def app_version(self):
        """There's no app to ask (APP_META's no_version)."""
        return None

    # Backup -----------------------------------------------------------------

    def _check_room(self, zf, folder, copied=0, needed=0):
        """Stops the backup before it fills the disk it's made on, once it's
        certain it can't be finished there: an encrypted copy needs the size
        of the zip so far again, and the check before that its largest
        database's, which it copies out of the zip. copied: the size of the
        copy of a database that's there now and goes before then. needed:
        what the next one takes."""
        disk = os.statvfs(folder)
        free, written = disk.f_bavail * disk.f_frsize, zf.fp.tell()
        after = max(written if self.encrypted else 0, self._largest)
        if disk.f_blocks and (free < needed + ROOM_KEPT or free + copied < after + ROOM_KEPT):
            raise CustomFolderError(f"{NAME}: there isn't room to make this backup: {_size(free)} is left in Backuparr's "
                                    f"temporary folder ({tempfile.gettempdir()}) after {_size(written)} of it - free some "
                                    "space, or add what you don't need to Leave out")

    def backup(self, dest_dir):
        seen = self._look_to_back_up()
        logger.info("%s: copying %s, %s, from %s...", NAME, _count(seen.files, "file"), _size(seen.size), self.data_dir)
        for path in seen.missing:
            logger.info("%s: Leave out lists %s, which isn't in the folder", NAME, path)
        for server in seen.servers:
            logger.warning("%s: %s isn't in the backup, as Leave out lists it", NAME, mounted.shown(server))
        os.makedirs(dest_dir, exist_ok=True)
        work = tempfile.mkdtemp(prefix=f"{NAME}-", dir=dest_dir)
        path = os.path.join(dest_dir, f"{NAME}.zip")
        try:
            with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED, strict_timestamps=False) as zf:
                files, size = self._add_files(zf, work, dest_dir, seen.files)
        finally:
            rmtree(work, ignore_errors=True)
        if not files:
            raise CustomFolderError(f"{NAME}: the files in {self.data_dir} went away while they were copied")
        logger.info("%s: backed up %s, %s", NAME, _count(files, "file"), _size(size))
        return path

    def _add_files(self, zf, work, dest_dir, expected):
        """Writes the folder into the open zip. Returns (files, their size)."""
        files = size = 0
        reported = time.monotonic()
        self._largest = 0
        database = None  # the last one copied

        def add_folder(relative):
            try:
                info = os.lstat(self._path(relative))
            except FileNotFoundError:
                return  # gone since it was listed, with its files
            mounted.zip_folder(zf, relative, info)

        def skips(relative):
            return self._file_left_out(relative) or mounted.cant_keep(relative, NAME)

        def skips_folder(relative):
            return relative in self._skip or mounted.cant_keep(relative, NAME)

        def add_database(relative):
            nonlocal database
            database, needed = relative, 0
            for name in (relative, *(relative + suffix for suffix in sqlite_snapshot.JOURNALS)):
                try:
                    needed += os.lstat(self._path(name)).st_size
                except OSError:
                    pass  # no such journal
            self._check_room(zf, dest_dir, needed=needed)

        for relative, src, mode in sqlite_snapshot.folder_files(
                self.data_dir, "", work, NAME, "the app", _optional, leave_out=skips, leave_out_folder=skips_folder,
                on_folder=add_folder, on_database=add_database, any_app=True):
            # Never from Python's own buffer: that could give a changed file's
            # old bytes again when it's copied a second time.
            src = getattr(src, "raw", src)
            there = os.fstat(src.fileno()).st_size if relative == database else 0
            self._largest = max(self._largest, there)
            start, held = zf.start_dir, len(zf.filelist)
            try:
                kind, reader = _compression(src), _Reader(src, lambda there=there: self._check_room(zf, dest_dir, there))
                copied, steady = mounted.zip_steady_file(zf, relative, reader, mode, kind)
            except OSError as exc:
                if exc.errno not in (errno.ESTALE, errno.ENOENT) or not mounted.gone(self._path(relative)):
                    raise
                if len(zf.filelist) > held:
                    mounted.take_back(zf, start)
                logger.warning("%s: left out %s - it went away while it was copied", NAME, relative)
                continue
            if not steady:
                logger.warning("%s: %s kept changing while it was copied, so its copy may not be whole", NAME, relative)
            files, size = files + 1, size + copied
            if time.monotonic() - reported >= _REPORT_EVERY_S:
                reported = time.monotonic()
                logger.info("%s: copied %s of %s so far, %s...", NAME, f"{files:,}", _count(expected, "file"), _size(size))
        self._check_room(zf, dest_dir)
        return files, size

    # Restore ----------------------------------------------------------------

    def check_restore_target(self):
        """The Restore tab's check: this is a folder a restore may write to."""
        self._require_folder()
        self._look(restoring=True)
        self._require_writable()

    def _require_writable(self):
        if not os.access(self.data_dir, os.W_OK | os.X_OK):
            raise CustomFolderError(f"{NAME}: Backuparr can't write in {self.data_dir} - mount it read-write, and run "
                                    "Backuparr with the app's PUID:PGID")

    def _check_writable(self, names, cleared):
        """Refuses, before anything is written, a restore that would stop
        halfway: at a link, at a folder where it has a file (or the other way),
        or at what it can't write. What's only read-only and Backuparr's own
        can be written: it's made writable for the restore. cleared: the names
        it removes, if they're there."""
        mounted.refuse_links(self.data_dir, names, CustomFolderError, NAME)
        mounted.refuse_not_files(self.data_dir, [name for name in names if not name.endswith("/.")], CustomFolderError,
                                 NAME)
        for name in names:
            if name.endswith("/.") and os.path.isdir(self._path(name)):
                # Nothing to make there: the files in it say whether they can
                # be written, once it can be opened.
                folder = os.path.dirname(self._path(name))
                if os.lstat(folder).st_uid != os.geteuid() and not os.access(folder, os.R_OK | os.X_OK):
                    raise CustomFolderError(f"{NAME}: can't open {folder} - run Backuparr with the app's PUID:PGID, or give it "
                                            "read access to the app's files")
                continue
            blocked = mounted.unwritable(self.data_dir, [name])
            if name in cleared and os.path.lexists(self._path(name)):
                folder = os.path.dirname(self._path(name))  # removing a file takes write access to its folder
                blocked = None if os.access(folder, os.W_OK | os.X_OK) else folder
            if not blocked:
                continue
            if os.statvfs(blocked).f_flag & os.ST_RDONLY:
                raise CustomFolderError(f"{NAME}: {os.path.normpath(blocked)} is mounted read-only - mount it read-write")
            if os.lstat(blocked).st_uid != os.geteuid():
                raise CustomFolderError(f"{NAME}: can't write {os.path.normpath(blocked)} - run Backuparr with the app's "
                                        "PUID:PGID, or give it write access to the app's files")

    def _claim(self, seen, databases):
        """Refuses while a SQLite database in the folder is in use: one seen
        open, then each one the restore replaces, which has to be free. SQLite
        opens one for that only where it can't disturb an app that still has
        it open: not beside a -shm, whose lock was just looked at, nor on a
        share another computer can write to, whose locks it can't rely on."""
        for name in seen.in_use:
            if sqlite_snapshot.held_open(self._path(name)):
                raise CustomFolderError(f"{NAME}: stop the app before restoring - {mounted.shown(name)} is in use")
        for name in databases:
            path = self._path(name)
            # Nor a read-only one: SQLite would have to write to it.
            if (os.access(path, os.W_OK) and not os.path.lexists(f"{path}-shm") and not sqlite_snapshot.may_be_shared(path)
                    and sqlite_snapshot.in_wal_mode(self.data_dir, name) is not None):
                sqlite_snapshot.claim_to_replace(self.data_dir, name, CustomFolderError, NAME, "the app")

    def _mode(self, info, name):
        """The mode a file or folder had when it was backed up, never writable
        by everyone (nor with setuid) unless what's there already is."""
        mode = (info.external_attr >> 16) & (0o3777 if info.is_dir() else 0o777)
        if mode & stat.S_IWOTH:
            try:
                open_to_all = os.lstat(self._path(name)).st_mode & stat.S_IWOTH
            except FileNotFoundError:
                open_to_all = False
            if not open_to_all:
                mode &= ~stat.S_IWOTH
        return mode

    def restore_from_file(self, local_zip_path):
        """Writes the backup's files and folders into the folder. Returns
        {"files", "kept": how many of them kept their own mode or time, as
        another user owns them, "new_owner": the user the new ones belong to
        when it isn't the folder's, else None}."""
        self._require_folder()
        seen = self._look(restoring=True)
        self._require_writable()
        with zipfile.ZipFile(local_zip_path) as archive:
            files, folders = _members(archive)
            databases = []
            for info in files:
                with archive.open(info) as src:
                    if src.read(len(sqlite_snapshot.HEADER)) == sqlite_snapshot.HEADER:
                        databases.append(info.filename)
            journals = set(self._journals(files, folders, set(databases)))
            # "/.": a folder's own path has to be a folder too.
            self._check_writable([*(f"{info.filename}." for info in folders), *(info.filename for info in files), *journals],
                                 journals)
            mounted.require_room([(self.data_dir, {info.filename: info.file_size for info in files})], CustomFolderError, NAME)
            self._claim(seen, databases)
            with mounted.writing(CustomFolderError, NAME, "the app"):
                result = self._write(archive, files, folders, journals)
        logger.info("%s: restored %s into %s", NAME, _count(len(files), "file"), self.data_dir)
        return result

    def _journals(self, files, folders, databases):
        """The journals a restore removes: replayed over the database it puts
        back, they'd damage it. Those of each database, and what's a SQLite
        journal by its first bytes beside any other file: one its app encrypts
        doesn't look like a database. Never one the backup holds."""
        names = {info.filename for info in files}
        held = names | {info.filename.removesuffix("/") for info in folders}
        journals = []
        for name in sorted(names):
            beside = [f"{name}{suffix}" for suffix in sqlite_snapshot.JOURNALS]
            if name in databases or any(self._is_journal(journal) for journal in beside):
                journals += [journal for journal in beside if journal not in held and self._can_be_journal(journal)]
        return journals

    def _can_be_journal(self, name):
        """False for a folder, which SQLite never makes, and for a name too
        long for the disk: a restore has nothing to remove there."""
        try:
            return not stat.S_ISDIR(os.lstat(self._path(name)).st_mode)
        except OSError as exc:
            return exc.errno != errno.ENAMETOOLONG

    def _is_journal(self, name):
        try:
            return sqlite_snapshot.is_journal(self.data_dir, name)
        except PermissionError:
            raise CustomFolderError(f"{NAME}: can't read {name} in {self.data_dir}, so Backuparr can't tell whether it would "
                                    "damage the restored files - give Backuparr read access to it") from None

    def _other_owner(self, name, owner):
        """The user a new file or folder belongs to, None when it's owner."""
        user = os.lstat(self._path(name)).st_uid
        return user if user != owner else None

    def _write(self, archive, files, folders, journals):
        owner = os.stat(self.data_dir).st_uid
        kept, new_owner, reported = 0, None, time.monotonic()
        folders = [(info, info.filename.removesuffix("/")) for info in folders]
        folder_modes = {name: self._mode(info, name) for info, name in folders}
        for _info, name in folders:
            new = not os.path.lexists(self._path(name))
            mounted.make_folder(self.data_dir, name, CustomFolderError, NAME)
            if new and new_owner is None:
                new_owner = self._other_owner(name, owner)
        for number, info in enumerate(files, 1):
            name = info.filename
            new = not os.path.lexists(self._path(name))
            with archive.open(info) as src:
                as_asked = mounted.write_in_place(src, self.data_dir, name, CustomFolderError, NAME, mode=self._mode(info, name),
                                                  mtime=mounted.zipped_time(info), read_only=True)
            kept += not as_asked
            for suffix in sqlite_snapshot.JOURNALS:
                if f"{name}{suffix}" in journals:
                    mounted.remove_in_place(self.data_dir, f"{name}{suffix}")
            if new and new_owner is None:
                new_owner = self._other_owner(name, owner)
            if time.monotonic() - reported >= _REPORT_EVERY_S:
                reported = time.monotonic()
                logger.info("%s: wrote %s of %s so far...", NAME, f"{number:,}", _count(len(files), "file"))
        for info, name in reversed(folders):  # what's in a folder first: its time changes with it
            mounted.finish_folder(self.data_dir, name, folder_modes[name], mounted.zipped_time(info), NAME)
        if kept:
            logger.warning("%s: %s kept their own mode or time, as another user than Backuparr's owns them", NAME,
                           _count(kept, "file"))
        if new_owner is not None:
            logger.warning("%s: new files belong to user %d and the folder to user %d: if the app runs as another user than "
                           "%d, change their owner before starting it", NAME, new_owner, owner, new_owner)
        return {"files": len(files), "kept": kept, "new_owner": new_owner}
