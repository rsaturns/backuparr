"""Consistent copies of a SQLite database another program keeps writing to,
for the drivers that read an app's mounted data folder (Emby, Plex, Seerr,
LazyLibrarian, Vaultwarden)."""
import logging
import os
import re
import sqlite3
import subprocess
import sys
from urllib.parse import quote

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
# Local disk filesystems, where every process on this host sees a lock taken
# on the same file (#301's reviews). On any other type it can't be told: a
# lock taken through another path isn't seen through a FUSE share (Unraid's
# /mnt/user, mergerfs; checked on Unraid 7.4 and an rclone mount), nor
# another machine's through a network or VM shared folder (vboxsf, prl_fs).
_SHARES_LOCKS = {"ext2", "ext3", "ext4", "xfs", "btrfs", "zfs", "f2fs", "tmpfs", "bcachefs", "jfs", "reiserfs",
                 "nilfs2"}
_MOUNTINFO = "/proc/self/mountinfo"
_HELD_OPEN_TIMEOUT_S = 30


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


def quick_check(db):
    """SQLite's quick_check on an open connection: the problems it finds,
    an empty list when the database is sound. Type notes aren't problems."""
    rows = [row[0] for row in db.execute(f"PRAGMA quick_check({_MAX_ROWS})")]
    notes = [row for row in rows if _TYPE_NOTE.fullmatch(row)]
    if notes:
        logger.debug("quick_check type notes, not damage: %s", "; ".join(notes[:3]))
    problems = [row for row in rows if row != "ok" and not _TYPE_NOTE.fullmatch(row)]
    if not problems and len(rows) >= _MAX_ROWS:
        problems = [f"over {_MAX_ROWS} type notes, so the rest wasn't checked"]
    return problems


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
