"""Consistent copies of a SQLite database another program keeps writing to,
for the drivers that read an app's mounted data folder (Emby, Plex, Seerr,
LazyLibrarian, Vaultwarden, Navidrome), and of a whole folder that can hold
such databases among other files (folder_files(): Dispatcharr's and
Navidrome's plugin data, and Custom folder's whole folder)."""
import contextlib
import errno
import logging
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import time
from urllib.parse import quote

from apps import mounted

# Under "backuparr", like every driver, so its lines reach backup.log and the run log.
logger = logging.getLogger(f"backuparr.{__name__}")

# For an ordinary (non-STRICT) table, quick_check also reports a number kept
# in a TEXT column ("NUMERIC value in t.c") or number-like text in a numeric
# one ("TEXT value in t.c"). That's how the app stored the value: it reads
# back fine and a restore puts back the same, so it isn't damage. Long-running
# Sonarr databases have them in SceneMappings.
_TYPE_NOTE = re.compile(r"(NUMERIC|TEXT) value in .+")
# quick_check stops after this many rows; type notes mustn't use up the
# rows before any real damage is reported.
_MAX_ROWS = 1_000_000


# Whether another process has a SQLite database open (#301), in a child
# process: closing any descriptor of a file drops every lock this process
# holds on it, its own SQLite connections' too (POSIX), so Backuparr never
# opens the database's files itself. Each connection to a database in WAL
# mode holds a shared lock on one byte of its -shm file while it's open
# (os_unix.c's UNIX_SHM_DMS: 120 + 8), asked with F_GETLK, which takes none.
# struct flock on 64-bit Linux: type, whence, start, length, pid. Bytes 18
# and 19 of SQLite's header are 2 and 2 in WAL mode.
# O_NONBLOCK: a FIFO in place of either file can't hold the check up; it
# isn't a regular file, so nothing can be told (#301's review).
_HELD_OPEN = """
import fcntl, os, stat, struct, sys
path = sys.argv[1]
def regular(name, follow):
    flags = os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC | (0 if follow else os.O_NOFOLLOW)
    fd = os.open(name, flags)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        sys.exit(print("none"))
    return fd
fd = regular(path, True)
header = os.read(fd, 20)
os.close(fd)
if header[18:20] != b"\\x02\\x02":
    sys.exit(print("none"))
try:
    fd = regular(path + "-shm", False)
except FileNotFoundError:
    sys.exit(print("free"))
query = struct.pack("hh4xqqi4x", fcntl.F_WRLCK, os.SEEK_SET, 128, 1, 0)
held = struct.unpack("hh4xqqi4x", fcntl.fcntl(fd, fcntl.F_GETLK, query))[0] != fcntl.F_UNLCK
print("held" if held else "free")
"""
# The first 20 bytes of a file in an open folder, read in a child process for
# the same reason: Test connection can run while a backup has the database
# open (#290's review).
_HEADER_OF = """
import os, stat, sys
try:
    fd = os.open(sys.argv[2], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=int(sys.argv[1]))
except PermissionError:
    sys.exit(print("denied"))
except OSError:
    sys.exit(print("none"))
print(stat.S_ISREG(os.fstat(fd).st_mode) and os.read(fd, 20).hex() or "none")
"""
# Local disk filesystems, where every process on this host sees a lock taken
# on the same file (#301's reviews). On any other type it can't be told: a
# lock taken through another path isn't seen through a FUSE share (Unraid's
# /mnt/user, mergerfs; checked on Unraid 7.4 and an rclone mount), nor
# another machine's through a network or VM shared folder (vboxsf, prl_fs).
_SHARES_LOCKS = {"ext2", "ext3", "ext4", "xfs", "btrfs", "zfs", "f2fs", "tmpfs", "bcachefs", "jfs", "reiserfs",
                 "nilfs2"}
# Several of this machine's own disks as one folder (Unraid's user shares,
# mergerfs), or Docker's layers.
_POOLS = {"fuse.shfs", "fuse.mergerfs", "overlay"}
_MOUNTINFO = "/proc/self/mountinfo"
_HELD_OPEN_TIMEOUT_S = 30
# How often nothing_holds() looks before saying so, and how long between.
_HELD_TRIES = 3
HELD_WAIT_S = 1


def _unescape(field):
    """A mountinfo path: spaces, tabs, newlines and backslashes as octal escapes."""
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), field)


def filesystem_type(path):
    """The type of the filesystem path is on, as this process sees it
    (/proc/self/mountinfo: the longest mount point holding it), or None."""
    real = os.path.realpath(path)
    found, found_type = "", None
    try:
        with open(_MOUNTINFO, encoding="utf-8", errors="replace") as f:
            lines = f.read().splitlines()
    except OSError:
        return None
    for line in lines:
        fields = line.split(" ")
        if "-" not in fields[6:] or len(fields) < 5:
            continue
        point = _unescape(fields[4])
        kind = fields[fields.index("-", 6) + 1] if len(fields) > fields.index("-", 6) + 1 else None
        inside = real == point or real.startswith(point.rstrip("/") + "/")
        if inside and len(point) >= len(found):
            found, found_type = point, kind
    return found_type


def shares_locks(path):
    """Whether a lock on a file at path, taken through another path to it,
    would be seen here: only on a local disk filesystem (_SHARES_LOCKS)."""
    return filesystem_type(path) in _SHARES_LOCKS


def may_be_shared(path):
    """Whether another computer may write to a file at path with no sign of it
    here but the file itself: on a network share, or a type of filesystem
    that isn't known. What this machine remembers of such a file can be old
    (mounted.as_it_is(), mounted.forget_cached())."""
    kind = filesystem_type(path)
    return kind not in _SHARES_LOCKS and kind not in _POOLS


def held_open(path):
    """Whether a process has the SQLite database at path open, from the lock
    each connection to a database in WAL mode holds on its -shm file: True
    wherever that lock is seen, as a seen lock proves it; False only on a
    local disk filesystem (shares_locks()), as elsewhere the app's lock may
    be taken through another path (#301's reviews); None otherwise, for a
    database in another mode, which leaves no such sign, or when it can't be
    told (an -shm that's a link or not a regular file, a file it can't
    read). Asked in a child process (_HELD_OPEN). A moved app keeps its old
    database, which nothing holds open (#301)."""
    try:
        result = subprocess.run([sys.executable, "-I", "-c", _HELD_OPEN, path], capture_output=True, text=True,
                                timeout=_HELD_OPEN_TIMEOUT_S, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired):
        return None
    answer = result.stdout.strip()
    if answer == "held":
        return True
    if answer == "free" and shares_locks(path):
        return False
    return None


def nothing_holds(path):
    """Whether nothing has the database at path open, though its app answers
    (#301): a running Vaultwarden or Navidrome always does, so it's
    probably not the database the app uses. Looked for _HELD_TRIES times;
    False when it's held or can't be told (held_open()). Never proof: an
    app reaching the folder through a share (Unraid's /mnt/user) while
    Backuparr reads the disk under it looks the same, and backs up fine."""
    for attempt in range(_HELD_TRIES):
        if attempt:
            time.sleep(HELD_WAIT_S)
        if held_open(path) is not False:
            return False
    return True


def in_wal_mode(root, relative):
    """Whether the database at relative in the app's folder at root is in WAL
    mode, from its header; None when it isn't a SQLite database, or is a
    link or gone. Asked in a child process (_HEADER_OF). Raises OSError when
    it can't be read."""
    parts = relative.split("/")
    folder = _open_folder(root, parts[:-1])
    if folder is None:
        return None
    try:
        result = subprocess.run([sys.executable, "-I", "-c", _HEADER_OF, str(folder), parts[-1]], capture_output=True,
                                text=True, timeout=_HELD_OPEN_TIMEOUT_S, stdin=subprocess.DEVNULL, pass_fds=(folder,))
    except subprocess.TimeoutExpired:
        raise TimeoutError(errno.ETIMEDOUT, f"{relative} took too long to read") from None
    finally:
        os.close(folder)
    answer = result.stdout.strip()
    if answer == "denied":
        raise PermissionError(errno.EACCES, os.strerror(errno.EACCES), relative)
    if result.returncode or not answer:
        raise OSError(errno.EIO, f"{relative} couldn't be read")
    header = b"" if answer == "none" else bytes.fromhex(answer)
    return header[18:20] == b"\x02\x02" if header.startswith(HEADER) else None


def open_ro(src):
    """A running app in WAL mode keeps a -wal file next to its database,
    and a read-only connection reads it consistently through the shared
    -shm index. Without a -wal the file can't change under us, so it's
    opened immutable - which a read-only mount needs, since SQLite can't
    create the -shm file there. The path is quoted: in a URI, "?" and "#"
    end it and "%" starts an escape."""
    uri = f"file:{quote(str(src))}?mode=ro"
    if not os.path.exists(f"{src}-wal"):
        uri += "&immutable=1"
    return sqlite3.connect(uri, uri=True, timeout=30)


def claim_to_replace(root, name, error, app, label):
    """Sole use of the database at name in the app's folder at root, which a
    restore is about to replace: refused while something has it open. A
    damaged one can't be claimed (mounted.claim_database()), and is what a
    restore is for, one that stopped partway included."""
    path = os.path.join(root, *name.split("/"))
    try:
        mounted.claim_database(path, error, app, label)
    except sqlite3.DatabaseError as exc:
        if held_open(path):
            raise error(f"{app}: stop {label} before restoring - {name} is in use") from None
        logger.warning("%s: %s is damaged (%s) - replacing it with the backup's", app, name, exc)


def unless_damaged(read, path):
    """read(path) for a database a restore is about to replace, or None when
    it's damaged or empty, as one that stopped partway leaves it. Any other
    error is raised: the database can be another app's, or in use."""
    try:
        return read(path)
    except sqlite3.OperationalError:
        if _holds_tables(path):
            raise
    except sqlite3.DatabaseError:
        pass
    return None


def _holds_tables(path):
    db = open_ro(path)
    try:
        return db.execute("SELECT count(*) FROM sqlite_master").fetchone()[0] > 0
    finally:
        db.close()


def _problems(db, check):
    rows = [row[0] for row in db.execute(f"PRAGMA {check}({_MAX_ROWS})")]
    notes = [row for row in rows if _TYPE_NOTE.fullmatch(row)]
    if notes:
        logger.debug("%s type notes, not damage: %s", check, "; ".join(notes[:3]))
    problems = [row for row in rows if row != "ok" and not _TYPE_NOTE.fullmatch(row)]
    if not problems and len(rows) >= _MAX_ROWS:
        problems = [f"over {_MAX_ROWS} type notes, so the rest wasn't checked"]
    return problems


def quick_check(db):
    """SQLite's quick_check on an open connection: the problems it finds,
    an empty list when the database is sound. Type notes aren't problems."""
    return _problems(db, "quick_check")


def integrity_check(db):
    """quick_check(), and each index against its table: slower, for a
    database whose rows are read back through its indexes (#291)."""
    return _problems(db, "integrity_check")


def snapshot(src, dest):
    """Copies src to dest with SQLite's online backup API, which takes a
    consistent snapshot while the app keeps writing. Returns the copy's
    quick_check problems: an empty list when it's sound."""
    source = open_ro(src)
    try:
        target = sqlite3.connect(dest)
        try:
            source.backup(target)
            return quick_check(target)
        finally:
            target.close()
    finally:
        source.close()


# A folder copy (#292) ---------------------------------------------------------

HEADER = b"SQLite format 3\x00"
# A database's own files beside it, which its copy already holds: its WAL
# and the WAL's index, or a rollback journal.
JOURNALS = ("-wal", "-shm", "-journal")
_FOLDER_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
# Copies of a database read without locks that the app changed meanwhile,
# before giving up.
_COPY_TRIES = 3
# The same for an app Backuparr doesn't know, with a wait before each.
_ANY_APP_TRIES = 5
BUSY_WAIT_S = 1


class _Changed(Exception):
    """The database changed while it was read without SQLite's locks."""


def _open_folder(root, parts):
    """A descriptor of the folder root/parts, opened one folder at a time
    without following a link (root itself, the admin's setting, may be
    one); None when a part is a link, isn't a folder or is gone."""
    fd = os.open(os.path.realpath(root), os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        for part in parts:
            child = os.open(part, _FOLDER_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child
    except OSError as exc:
        os.close(fd)
        if exc.errno in (errno.ELOOP, errno.ENOTDIR, errno.ENOENT):
            return None
        raise
    return fd


def _holds(file_stat):
    """Whether this process has the file of file_stat open: the database
    SQLite opened for a connection."""
    wanted = (file_stat.st_dev, file_stat.st_ino)
    for name in os.listdir("/proc/self/fd"):
        try:
            found = os.fstat(int(name))
        except (OSError, ValueError):
            continue
        if (found.st_dev, found.st_ino) == wanted:
            return True
    return False


def _locks_seen(path, wal):
    """Whether the locks of an app Backuparr doesn't know can be relied on
    while its database at path is copied (#338). In WAL mode only when one it
    holds is seen; in rollback-journal mode, which has no such sign, wherever
    this machine alone writes to the file. Never on a share another computer
    can write to."""
    return not may_be_shared(path) and (held_open(path) is True if wal else True)


def _as_it_is(name, folder):
    """mounted.as_it_is() of name in the open folder, or None when it's gone."""
    try:
        return mounted.as_it_is(name, folder)
    except FileNotFoundError:
        return None
    except OSError as exc:
        if exc.errno == errno.ENAMETOOLONG:  # a journal of such a name can't be there
            return None
        raise


# Between two looks at a file, so a write after the second has another time
# than one before it: a kernel's clock for these moves on every 10 ms at most.
_TICK_S = 0.02
# How far this machine's clock and a server's may be apart. A database last
# written to longer ago than that isn't given a longer wait, as it needs where
# times are in whole seconds.
_CLOCKS_APART_S = 86_400


def _tick(states):
    """How long to wait between two looks at the files of states."""
    now = time.time()
    if any(mounted.whole_seconds(state) and abs(now - state[2] / 1e9) < _CLOCKS_APART_S for state in states if state):
        return mounted.COARSE_MOMENT_S
    return _TICK_S


def _copy_at_rest(name, folder, dest, shared):
    """Copies the database name in the open folder, and the journal beside it,
    to dest as plain files while nothing writes to them, then has SQLite take
    what the journal holds into the copy, as it does after a crash. SQLite
    itself never opens the app's files: with the app's lock out of sight it
    would take the database for one nobody has open, and empty the -shm the
    app is using, which stops the app (#338's tests). shared: it's where
    may_be_shared() says. Returns the copy's quick_check problems, or None
    when name is a link, isn't a file or is gone. Raises _Changed when
    something was written meanwhile. Known limit: once a folder on an SMB share
    was listed, this machine can go on saying a file made on the server since
    isn't there, whatever it's asked, so a journal can be missed (kernel 7.4,
    Samba 4.23)."""
    # The database last: an app deletes its journal once a change is whole, so
    # with no journal there, and the database as it was, no change was halfway.
    names = [*(name + suffix for suffix in ("-wal", "-journal")), name]

    def now():
        return [_as_it_is(each, folder) for each in names]
    before = now()
    time.sleep(_tick(before))
    if now() != before:
        raise _Changed()
    if before[-1] is None:
        return None
    for each, state in zip(names, before):
        if state is None:
            continue
        try:
            fd = os.open(each, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=folder)
        except FileNotFoundError:
            raise _Changed() from None
        except OSError as exc:
            if exc.errno not in (errno.ELOOP, errno.ENXIO):
                raise
            if each != name and exc.errno == errno.ELOOP:
                raise sqlite3.DatabaseError(f"{each} beside it is a link, which Backuparr doesn't follow") from None
            fd = None
        if fd is not None and not stat.S_ISREG(os.fstat(fd).st_mode):
            os.close(fd)
            fd = None
        if fd is None:
            if each == name:
                return None
            continue  # a folder, say, only named as a journal is
        with os.fdopen(fd, "rb") as src:
            mounted.forget_cached(fd)
            reader = mounted.FromServer(src) if shared else src
            try:
                with open(dest + each.removeprefix(name), "wb") as copy:
                    shutil.copyfileobj(reader, copy, 1024 * 1024)
            finally:
                if shared:
                    reader.close()
    if now() != before or _of_several(f"{dest}-journal"):
        raise _Changed()
    db = sqlite3.connect(dest, isolation_level=None)
    try:
        db.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchall()  # the first read takes a journal in
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
        return _checked(db, True)
    finally:
        db.close()  # which deletes the copy's -wal


def _of_several(journal):
    """Whether the copied -journal is of a change to several databases at once,
    which ends with the path of another file: only that tells whether the
    change was finished, and it's a path of the app's, not one of ours."""
    try:
        with open(journal, "rb") as f:
            f.seek(-8, os.SEEK_END)
            return f.read() == _JOURNAL_HEADERS[-1]
    except OSError:  # none, or shorter than that
        return False


def _checked(db, any_app):
    """quick_check() of a copy. any_app: what only its app can check is left
    to the archive check (copy_database())."""
    try:
        return quick_check(db)
    except sqlite3.OperationalError:
        if not any_app:
            raise
        return []


def _snapshot_in_place(root, relative, dest, any_app=False, at_rest=False):
    """snapshot() of the database at relative ("/"-separated) in the app's
    folder at root, never through a link: its folders are opened without
    following one and the database is read through that open folder, so
    its -wal is found beside it; then SQLite must hold the very file that
    was checked not to be a link. The copy gets the database's time. Returns
    (the copy's quick_check problems, the database's mode), or None when it's
    a link, isn't a file or is gone. any_app: as for copy_database(). at_rest:
    copy it with _copy_at_rest(). Raises _Changed when it was written to while
    it was read without locks."""
    parts = relative.split("/")
    folder = _open_folder(root, parts[:-1])
    if folder is None:
        return None
    try:
        try:
            before = os.stat(parts[-1], dir_fd=folder, follow_symlinks=False)
        except FileNotFoundError:
            return None
        if not stat.S_ISREG(before.st_mode):
            return None
        path = f"/proc/self/fd/{folder}/{parts[-1]}"
        try:
            fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=folder)
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.ENOENT):
                return None
            raise
        try:
            opened = os.fstat(fd)
            if (opened.st_dev, opened.st_ino) != (before.st_dev, before.st_ino) or not stat.S_ISREG(opened.st_mode):
                return None
            header = os.pread(fd, 20, 0)
        finally:
            os.close(fd)
        # A database in rollback-journal mode, or in WAL mode with its -wal,
        # is read with SQLite's locks, which keep the copy consistent while
        # the app writes. In WAL mode with no -wal, nothing has it open, and
        # it's read as immutable, as SQLite can't make the -shm it'd need on
        # a read-only mount; then the app could open it and write meanwhile,
        # so the copy only counts if the database, and its -wal, are as they
        # were afterwards (#292's review).
        wal = header[18:20] == b"\x02\x02"
        unlocked = wal and not os.path.exists(f"{path}-wal")
        uri = f"file:{quote(path)}?mode=ro" + ("&immutable=1" if unlocked else "")
        for leftover in (dest, *(dest + suffix for suffix in JOURNALS)):
            if os.path.exists(leftover):
                os.remove(leftover)
        real = os.path.join(os.readlink(f"/proc/self/fd/{folder}"), parts[-1])
        if at_rest or any_app and not _locks_seen(real, wal):
            problems = _copy_at_rest(parts[-1], folder, dest, may_be_shared(real))
            if problems is None:
                return None
            os.utime(dest, ns=(before.st_atime_ns, before.st_mtime_ns))
            return problems, stat.S_IMODE(before.st_mode)
        pinned = _as_it_is(parts[-1], folder)
        source = sqlite3.connect(uri, uri=True, timeout=30, isolation_level=None)
        try:
            if not _holds(before):
                return None  # swapped for a link or another file since
            if not wal:
                # Its SHARED lock, taken now and held to the end of the copy,
                # stops every write: the database as it is under the lock is
                # what the copy must match.
                source.execute("BEGIN")
                source.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchall()
                pinned = _as_it_is(parts[-1], folder)
            target = sqlite3.connect(dest)
            try:
                source.backup(target)
                problems = _checked(target, any_app)
            finally:
                target.close()
            os.utime(dest, ns=(before.st_atime_ns, before.st_mtime_ns))
            # Read without locks, or with the SHARED lock that stops every
            # write in rollback-journal mode: either way the database must be
            # as it was. A change in rollback-journal mode shows the app's
            # locks aren't seen from here (an Unraid path mix, #292's review).
            # In WAL mode with its -wal, a checkpoint may legitimately write
            # the database meanwhile, so there's no such check (known limit).
            if unlocked or not wal:
                after = _as_it_is(parts[-1], folder)
                if after is None:
                    return None
                if after != pinned or os.path.exists(f"{path}-wal"):
                    raise _Changed()
        finally:
            source.close()
        return problems, stat.S_IMODE(before.st_mode)
    finally:
        os.close(folder)


# What SQLite starts a -wal with (either byte order) and a -journal.
_JOURNAL_HEADERS = (b"\x37\x7f\x06\x82", b"\x37\x7f\x06\x83", b"\xd9\xd5\x05\xf9\x20\xa1\x63\xd7")


def is_journal(root, relative):
    """Whether the file at relative in the app's folder at root is a journal
    SQLite made, by its first bytes. False for a link, or when it's gone.
    Raises PermissionError for one that's there and can't be read. On a share
    it's read as its server has it (_reader())."""
    try:
        src = mounted.open_in_place(root, relative)
    except PermissionError:
        if not mounted.gone(os.path.join(root, *relative.split("/"))):
            raise
        src = None
    if src is None:
        return False
    with src, _reader(src, _on_share) as reader:
        return reader.read(8).startswith(_JOURNAL_HEADERS)


def _is_database(root, relative, shared=None):
    """Whether the file at relative in the app's folder at root starts with
    SQLite's header, read without following a link (False for one). shared:
    as in folder_files()."""
    src = mounted.open_in_place(root, relative)
    if src is None:
        return False
    with src, _reader(src, shared) as reader:
        return reader.read(len(HEADER)) == HEADER


def _on_share(src):
    """may_be_shared() of an open file."""
    return may_be_shared(os.readlink(f"/proc/self/fd/{src.fileno()}"))


@contextlib.contextmanager
def _reader(src, shared):
    """The open file src, to read as its server has it when shared(src) says
    another computer can write to it (mounted.FromServer)."""
    if not (shared and shared(src)):
        yield src
        return
    reader = mounted.FromServer(src)
    try:
        yield reader
    finally:
        reader.close()


def _kind(path):
    """What path is, by stat's S_IFMT, never through a link; None when it's gone."""
    try:
        return stat.S_IFMT(os.lstat(path).st_mode)
    except OSError:
        if mounted.gone(path):
            return None
        raise


def _listed(root, folder, app, leave_out_folder=None):
    """(folder relative to root, "" for root itself, its file names) for
    folder and each one under it, links left out and logged: a link is never
    followed (each file is opened with mounted.open_in_place() anyway, which
    refuses one swapped in). So are sockets, pipes and devices, which hold
    nothing to copy. A folder leave_out_folder(relative) is True for isn't
    opened."""
    top = os.path.join(root, *folder.split("/"))
    if os.path.islink(top) or not os.path.isdir(top):
        return

    def unreadable(exc):
        # os.walk skips a folder it can't list unless told; one the app
        # removed meanwhile is left out.
        if not isinstance(exc, FileNotFoundError) and not mounted.gone(exc.filename):
            raise exc
        _gone(app, mounted.shown(os.path.relpath(exc.filename, root)))

    for here, dirs, files in os.walk(top, onerror=unreadable):
        relative = os.path.relpath(here, root).replace(os.sep, "/")
        relative = "" if relative == "." else relative
        kept = []
        for name in sorted(dirs):
            if leave_out_folder and leave_out_folder(under(relative, name)):
                continue
            if os.path.islink(os.path.join(here, name)):
                logger.warning("%s: left out %s - it's a link, which Backuparr doesn't follow", app,
                               mounted.shown(under(relative, name)))
            else:
                kept.append(name)
        dirs[:] = kept
        names = []
        for name in sorted(files):
            kind = _kind(os.path.join(here, name))
            if kind == stat.S_IFLNK:
                logger.warning("%s: left out %s - it's a link, which Backuparr doesn't follow", app,
                               mounted.shown(under(relative, name)))
            elif kind not in (None, stat.S_IFREG):
                logger.info("%s: skipped %s - it's a socket, pipe or device, which holds no data", app,
                            mounted.shown(under(relative, name)))
            else:
                names.append(name)
        yield relative, names


def under(folder, name):
    """name in folder, relative to the app's folder ("" for that itself)."""
    return f"{folder}/{name}" if folder else name


def _gone(app, relative):
    logger.warning("%s: left out %s - it became a link or went away while backing up", app, relative)


def _unreadable(error, app, label, root, relative, exc):
    return error(f"{app}: can't read {relative} in {root} ({exc.strerror or type(exc).__name__}) - run Backuparr with "
                 f"{label}'s PUID:PGID, or give it read access to {label}'s files")


# How the error ends when the app's whole folder isn't there any more.
WENT_AWAY = "went away, or was emptied, while it was copied - check that it's still mounted"


class _Root:
    """The app's whole folder, held open while it's copied, so a share that's
    mounted when it's needed stays mounted."""

    def __init__(self, path):
        self.path, self.fd = path, None
        try:
            self.fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        except (FileNotFoundError, NotADirectoryError, PermissionError):
            return  # nothing to copy, or it can be entered and not listed
        self.disk = os.fstat(self.fd).st_dev
        self.held = self._holds()

    def _holds(self):
        """Whether there's anything in it: a listing can be an old one."""
        try:
            with os.scandir(self.path) as entries:
                return any(os.path.lexists(entry.path) for entry in entries)
        except OSError:
            return False

    def went_away(self):
        """Whether it's gone, on another disk than it was (the folder a share
        was mounted on), or empty now, as when the server lost its own disk.
        Not by its inode: a pooled share can give a folder another one."""
        if self.fd is None:
            return False
        try:
            now = os.open(self.path, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        except OSError:
            return True
        try:
            if os.fstat(now).st_dev != self.disk:
                return True
        except OSError:
            return True
        finally:
            os.close(now)
        if not self.held or self._holds():
            return False
        time.sleep(BUSY_WAIT_S)  # its app may be replacing what was in it
        return not self._holds()

    def close(self):
        if self.fd is not None:
            os.close(self.fd)


def _unless_gone(error, app, label, root, relative, exc):
    """Raises exc, or what to do about it when Backuparr has no access, unless
    what's at relative went away: a share can say something else than that."""
    if mounted.gone(os.path.join(root, *relative.split("/"))):
        return
    if isinstance(exc, PermissionError):
        raise _unreadable(error, app, label, root, relative, exc) from None
    raise exc


def _state(root, relative):
    """mounted.as_it_is() of the file at relative, None when it can't be told."""
    try:
        return mounted.as_it_is(os.path.join(root, *relative.split("/")))
    except OSError:
        return None


def copy_database(root, relative, dest, app, error, any_app=False):
    """Copies the SQLite database at relative ("/"-separated) in the app's
    folder at root to dest with SQLite's online backup, while the app keeps
    writing to it, never through a link (_snapshot_in_place()). Returns the
    database's mode, or None when it's a link, isn't a file or is gone.
    Raises error, naming the database, when it can't be copied or its copy
    fails quick_check. any_app: it's an app's Backuparr doesn't know (#338).
    It can need a collation or a tokenizer only that app has, so SQLite can
    copy it but not check it: that's left to the archive check, which stands
    in for them. And where the app's locks can't be seen from here, the copy
    only counts if nothing was written to it meanwhile."""
    tries, at_rest = _ANY_APP_TRIES if any_app else _COPY_TRIES, False
    try:
        for attempt in range(tries):
            if attempt and any_app:
                time.sleep(BUSY_WAIT_S)
            try:
                found = _snapshot_in_place(root, relative, dest, any_app, at_rest)
                break
            except _Changed:
                logger.info("%s: %s changed while it was copied - copying it again", app, relative)
            except sqlite3.OperationalError as exc:
                # A journal nobody seems to hold, which SQLite would roll back
                # into the app's file: a crash left it, or its app's lock
                # isn't seen from here. Either way the copy can take it in.
                if not any_app or at_rest or exc.sqlite_errorcode & 0xff != sqlite3.SQLITE_READONLY:
                    raise
                at_rest = True
        else:
            raise error(f"{app}: {relative} kept changing while it was copied, {tries} times - back up again")
    except sqlite3.Error as exc:
        raise error(f"{app}: couldn't copy the SQLite database {relative} ({exc})") from None
    if found is None:
        return None
    problems, mode = found
    if problems:
        raise error(f"{app}: the copy of {relative} failed SQLite's integrity check ({'; '.join(problems[:3])})")
    return mode


def folder_files(root, folder, work_dir, app, label, error, leave_out=None, leave_out_folder=None, as_is=None,
                 on_folder=None, on_database=None, any_app=False):
    """Each file under folder ("/"-separated, relative to the app's mounted
    folder at root, "" for all of it) for a backup, as (relative path, open
    file, mode). Each
    is opened where it is without following a link (mounted.open_in_place):
    links are left out, and logged. A SQLite database, found by its header
    whatever its name, is given as a copy made with SQLite's online backup
    (in work_dir) and checked with quick_check, while the app keeps writing
    to it; its -wal, -shm or -journal file isn't given, as the copy holds
    what's in them. A copy that fails the check raises error, naming the
    database, as does a file or folder Backuparr can't read (label: the
    app's name, for the fix). leave_out(relative) is True for a file not to
    give, leave_out_folder(relative) for a folder not to open. as_is(relative)
    is True for a file given as it is even if it's a database, its journals
    too (a Navidrome plugin's storage folder, #290). on_folder(relative) is
    called for each folder before its files, but not for root, and
    on_database(relative) for each database before it's copied. any_app: as
    for copy_database(), and a file on a share another computer can write to
    is read as its server has it (mounted.FromServer). A database its app
    encrypts has no header, so it's given as a file, and its journal as
    another: the log says when it changed between the two. A file that goes
    away is left out, but when root itself does (a share that's unmounted, say)
    that raises error: what's copied by then isn't a backup. Each file is closed
    (and a copy deleted) once the caller asks for the next, so one is open at
    a time."""
    os.makedirs(work_dir, exist_ok=True)
    disks = {}  # by device: whether another computer may write there
    whole = _Root(root)

    def check_root():
        if whole.went_away():
            raise error(f"{app}: {root} {WENT_AWAY}")

    def left_out(relative):
        check_root()
        _gone(app, relative)

    def shared(src):
        device = os.fstat(src.fileno()).st_dev
        if device not in disks:
            disks[device] = _on_share(src)
        return disks[device]
    shared = shared if any_app else None
    copy = os.path.join(work_dir, "sqlite-copy")
    listing = _listed(root, folder, app, leave_out_folder)
    try:
        while True:
            try:
                here, names = next(listing)
            except StopIteration:
                check_root()
                return
            except PermissionError as exc:
                relative = os.path.relpath(exc.filename, root).replace(os.sep, "/") if exc.filename else folder
                raise _unreadable(error, app, label, root, relative, exc) from None
            if on_folder and here:
                on_folder(here)
            names = [name for name in names if not (leave_out and leave_out(under(here, name)))]
            databases = set()
            for name in names:
                if as_is and as_is(under(here, name)):
                    continue
                try:
                    if _is_database(root, under(here, name), shared):
                        databases.add(name)
                except OSError as exc:
                    _unless_gone(error, app, label, root, under(here, name), exc)
            journals = {base + suffix for base in databases for suffix in JOURNALS}
            # Each -wal or -journal of what isn't a database by its header: that file.
            encrypted = {base + suffix: base for base in names if any_app and base not in databases | journals
                         for suffix in ("-wal", "-journal") if base + suffix in names}
            states = {}
            for name in names:
                relative = under(here, name)
                if name in journals and name not in databases:
                    continue
                if name not in databases:
                    if name in encrypted.values():
                        states[name] = _state(root, relative)
                    src = mode = None
                    try:
                        src = mounted.open_in_place(root, relative)
                        mode = src and stat.S_IMODE(os.fstat(src.fileno()).st_mode)
                    except OSError as exc:
                        if src is not None:
                            src.close()
                            src = None
                        _unless_gone(error, app, label, root, relative, exc)
                    if src is None:
                        left_out(relative)
                    else:
                        with src, _reader(src, shared) as reader:
                            yield relative, reader, mode
                    base = encrypted.get(name)
                    if base and _state(root, under(here, base)) != states[base]:
                        logger.warning("%s: %s changed before %s was copied, so its copy may not be whole", app,
                                       under(here, base), relative)
                    continue
                if on_database:
                    on_database(relative)
                try:
                    mode = None
                    try:
                        mode = copy_database(root, relative, copy, app, error, any_app)
                    except OSError as exc:
                        _unless_gone(error, app, label, root, relative, exc)
                    if mode is None:
                        left_out(relative)
                        continue
                    with open(copy, "rb") as copied:
                        yield relative, copied, mode
                finally:
                    for leftover in (copy, *(copy + suffix for suffix in JOURNALS)):
                        if os.path.exists(leftover):
                            os.remove(leftover)
    finally:
        whole.close()


def restore_in_place(src, root, relative, error, app):
    """Replaces the SQLite database at relative ("/"-separated) in the app's
    folder at root with the database file src, through SQLite's online
    backup into it: SQLite takes its locks and writes through the
    database's own journal or WAL, so an app holding it open sees one clean
    change. Written as a plain file instead, the -wal it has open would be
    replayed over it. Never through a link: its folders are opened without
    following one, and SQLite must hold the very file checked. Returns
    False when there's no SQLite database there to restore into (none, or
    another kind of file), for the caller to write the file itself. Raises
    error for a link, and sqlite3.Error (busy past 30 s, say) when it
    can't.

    SQLite's locks keep it safe only if Backuparr sees the app's: when the
    database has a -wal (something may have it open), its lock must be seen
    from here (held_open() True), else it's refused, named by error. On a
    local disk, False can't tell a -wal a crash left from an app that holds
    it through another kind of path: Unraid's user shares don't pass locks
    between a /mnt/user path and a disk or pool path, either way round
    (#292's reviews). Known limit: a database in rollback-journal mode, or
    one the app opens meanwhile, leaves no such sign."""
    parts = relative.split("/")
    folder = _open_folder(root, parts[:-1])
    if folder is None:
        return False
    try:
        try:
            before = os.stat(parts[-1], dir_fd=folder, follow_symlinks=False)
        except FileNotFoundError:
            return False
        if stat.S_ISLNK(before.st_mode) or not stat.S_ISREG(before.st_mode):
            raise mounted.refusal(error, app, root, parts, "file")
        fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=folder)
        try:
            header = os.pread(fd, len(HEADER), 0)
        finally:
            os.close(fd)
        if header != HEADER:
            return False
        try:
            os.stat(f"{parts[-1]}-wal", dir_fd=folder, follow_symlinks=False)
            in_use = True
        except FileNotFoundError:
            in_use = False
        if in_use and held_open(os.path.join(os.readlink(f"/proc/self/fd/{folder}"), parts[-1])) is not True:
            raise error(f"{app}: {relative} may be open in the app (it has a -wal), and Backuparr can't see a lock "
                        "on it from here (as when the two reach the folder by different kinds of path), so it isn't "
                        "written back: copy it from the backup by hand with the app stopped")
        target = sqlite3.connect(f"/proc/self/fd/{folder}/{parts[-1]}", timeout=30)
        try:
            if not _holds(before):
                raise mounted.refusal(error, app, root, parts, "file")  # swapped since it was checked
            source = sqlite3.connect(f"file:{quote(str(src))}?mode=ro", uri=True)
            try:
                source.backup(target)
            finally:
                source.close()
            problems = quick_check(target)
        finally:
            target.close()
        if problems:
            raise error(f"{app}: {relative} failed SQLite's integrity check after the restore ({'; '.join(problems[:3])})")
        return True
    finally:
        os.close(folder)
