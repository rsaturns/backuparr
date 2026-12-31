"""Helpers for the drivers that work on an app's folder mounted into this
container (Jellyfin, Emby, Plex, Seerr, LazyLibrarian, Vaultwarden,
Navidrome, SilverBullet, Custom folder, and Bazarr's backup folder).

A restore writes into that folder, which the app controls: it never writes
through a symbolic link there, or into a linked folder. Such a link could
point anywhere Backuparr's user can write, Backuparr's own files included
(GHSA-r2gf-f7v8-j7g2). refuse_links() checks before anything is written;
write_in_place() opens each folder on the way, and the file, without
following a link, so one swapped in after that check is refused too, and
what a restore deletes there goes the same way (remove_in_place(),
remove_others()). The mounted folder itself is the admin's setting, so it may
be a link."""
import contextlib
import errno
import fcntl
import logging
import mmap
import os
import shutil
import sqlite3
import stat
import struct
import time
import zipfile

from apps.base import UNREADABLE_ARCHIVE

# Under "backuparr", like every driver, so its lines reach backup.log and the run log.
logger = logging.getLogger(f"backuparr.{__name__}")

_MIB = 1024 * 1024


def require_dir(path, error, app, kind, folder, mount_hint):
    """Raises error unless path is set and exists. kind is "data folder" or
    "backups folder"; folder says which of the app's folders it is, and
    mount_hint where to mount it."""
    if not path:
        raise error(f"{app}: set the {kind} - {folder}, mounted into this container")
    if not os.path.isdir(path):
        raise error(f"{app}: {kind} {path} doesn't exist in this container - {mount_hint}")


def is_backup_zip(path, required):
    """Whether path is a sound zip holding every name in required."""
    try:
        with zipfile.ZipFile(path) as zf:
            return set(required) <= set(zf.namelist()) and zf.testzip() is None
    except zipfile.BadZipFile:
        return False


def refusal(error, app, root, parts, kind):
    """The error for a path the restore won't write: kind is "file" or
    "folder", what it should have been."""
    rel = "/".join(parts)
    try:
        link = os.path.islink(os.path.join(os.path.realpath(root), *parts))
    except OSError:
        link = False
    if link:
        return error(f"{app}: {rel} in {root} is a link - Backuparr won't write through it")
    return error(f"{app}: {rel} in {root} isn't a {kind} - Backuparr won't write over it")


def refuse_links(root, names, error, app):
    """Raises error, before anything is written, when the path at any of
    names ("/"-separated, relative to the mounted folder at root) or a
    folder on its way is a link, or a folder on its way isn't one. A path
    that doesn't exist yet is fine: the restore makes it. Nor does a missing
    root: require_dir() says what to mount."""
    if not root or not os.path.isdir(root):
        return
    real_root = os.path.realpath(root)
    for name in names:
        parts = name.split("/")
        path = real_root
        for depth, part in enumerate(parts, 1):
            path = os.path.join(path, part)
            try:
                mode = os.lstat(path).st_mode
            except FileNotFoundError:
                break
            if stat.S_ISLNK(mode) or (depth < len(parts) and not stat.S_ISDIR(mode)):
                raise refusal(error, app, root, parts[:depth], "folder")


def refuse_not_files(root, names, error, app):
    """Raises error, before anything is written, when something that isn't a
    file (a folder, say) is where a restore would write one of names, so it
    doesn't stop there with only some of its files written (#290's
    review)."""
    real_root = os.path.realpath(root)
    for name in names:
        parts = name.split("/")
        try:
            mode = os.lstat(os.path.join(real_root, *parts)).st_mode
        except (FileNotFoundError, NotADirectoryError):
            continue
        if not stat.S_ISREG(mode):
            raise refusal(error, app, root, parts, "file")


_FOLDER = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


def _give(fd, owner, name, app):
    """Gives the open file or folder Backuparr just made to owner (uid, gid),
    if any: only root can, and a refusal (a dropped capability, say) is
    logged rather than stopping the restore halfway."""
    if owner is None:
        return
    try:
        os.fchown(fd, *owner)
    except OSError as exc:
        logger.warning("%s: couldn't give %s to user %d (%s) - change its owner before starting the app", app, name,
                       owner[0], exc.strerror)


def _open_folder(root, parts, error, app, new_folder_mode=0o755, new_owner=None):
    """A descriptor of the folder at root/parts, opened one folder at a time
    without following a link; missing folders are made with
    new_folder_mode, by default readable to the app (Backuparr's private
    umask would hide them)."""
    fd = os.open(os.path.realpath(root), os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        for depth, part in enumerate(parts, 1):
            try:
                try:
                    child = os.open(part, _FOLDER, dir_fd=fd)
                except FileNotFoundError:
                    try:
                        os.mkdir(part, new_folder_mode, dir_fd=fd)
                        made = True
                    except FileExistsError:
                        made = False
                    child = os.open(part, _FOLDER, dir_fd=fd)
                    if made:
                        os.fchmod(child, new_folder_mode)
                        _give(child, new_owner, "/".join(parts[:depth]), app)
            except OSError as exc:
                if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                    raise refusal(error, app, root, parts[:depth], "folder") from None
                raise
            os.close(fd)
            fd = child
        return fd
    except BaseException:
        os.close(fd)
        raise


def _open_file(folder, name, read_only=False):
    """(descriptor, whether it was made) for writing the file name in the
    open folder, never through a link (ELOOP). O_NONBLOCK: a FIFO there
    can't hold the restore up; it's refused as not a file. read_only: a
    read-only file of Backuparr's own user is made writable first."""
    flags = os.O_WRONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
    try:
        return os.open(name, flags, dir_fd=folder), False
    except FileNotFoundError:
        return os.open(name, flags | os.O_CREAT | os.O_EXCL, 0o644, dir_fd=folder), True
    except PermissionError:
        if not read_only:
            raise
    _open_up(name, folder, stat.S_ISREG, stat.S_IWUSR)
    return os.open(name, flags, dir_fd=folder), False


def _open_up(name, folder, kind, needed):
    """Gives name in the open folder the permissions needed, if it lacks them
    and is Backuparr's own user's. Never through a link, and without having to
    read it (O_PATH), as its mode can keep even its owner out. Returns whether
    it's what kind (stat.S_ISREG or stat.S_ISDIR) says."""
    fd = os.open(name, os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=folder)
    try:
        info = os.fstat(fd)
        if kind(info.st_mode) and info.st_uid == os.geteuid() and info.st_mode & needed != needed:
            os.chmod(f"/proc/self/fd/{fd}", stat.S_IMODE(info.st_mode) | needed)
        return kind(info.st_mode)
    finally:
        os.close(fd)


def write_in_place(src, root, name, error, app, mode=None, new_mode=0o644, new_folder_mode=0o755,
                   new_owner=None, mtime=None, read_only=False):
    """Copies the file object src to name ("/"-separated) in the app's
    folder at root, never through a link (see the module docstring). An
    existing file is truncated in place, so it keeps the app's owner and
    mode; a new file is made readable (0644), as are new folders, since
    Backuparr's private umask would hide them from an app running as
    another user. mode, if given, is set on the file either way: before
    the file is truncated, so an existing file Backuparr may write but not
    change the mode of (it isn't its owner) keeps its mode and its contents
    are still replaced, logged, rather than left empty. new_mode and
    new_folder_mode, without mode, are for a file and folders that aren't
    there yet (Navidrome's, #290), as is new_owner, the (uid, gid) they're
    given to when Backuparr runs as root. mtime, if given, is the file's time
    once it's written, which only its owner may set. read_only: write over a
    read-only file of Backuparr's own user too. Returns whether the file has
    the mode and time asked for (True when none was)."""
    parts = name.split("/")
    folder = _open_folder(root, parts[:-1], error, app, new_folder_mode, new_owner)
    try:
        try:
            fd, made = _open_file(folder, parts[-1], read_only)
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.EISDIR, errno.ENXIO):
                raise refusal(error, app, root, parts, "file") from None
            raise
    finally:
        os.close(folder)
    with os.fdopen(fd, "wb") as dst:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise refusal(error, app, root, parts, "file")
        os.set_blocking(fd, True)
        wanted = new_mode if mode is None and made else mode
        moded = _set_mode(fd, wanted, name, app)
        if made:
            _give(fd, new_owner, name, app)
        os.ftruncate(fd, 0)
        shutil.copyfileobj(src, dst, _MIB)
        dst.flush()  # or the last of it, written as the file closes, would set the time again
        timed = _set_time(fd, mtime)
    return moded and timed


def _set_time(fd, mtime):
    """Sets the open file or folder's time, if one is given; whether it has
    it. Only its owner (or root) may: refused, it keeps the time it has."""
    if mtime is None:
        return True
    try:
        os.utime(fd, (mtime, mtime))
    except PermissionError:
        return False
    return True


def make_folder(root, name, error, app):
    """Makes the folder name ("/"-separated) in the app's folder at root if
    it isn't there, never through a link, and one of Backuparr's own user's
    that it couldn't write in is opened up for the restore. A new one is
    private until finish_folder() gives it its mode, once what's in it is
    written. Its parents have to be there already."""
    parts = name.split("/")
    parent = _open_folder(root, parts[:-1], error, app)
    try:
        with contextlib.suppress(FileExistsError):
            os.mkdir(parts[-1], 0o700, dir_fd=parent)
        if not _open_up(parts[-1], parent, stat.S_ISDIR, stat.S_IRWXU):
            raise refusal(error, app, root, parts, "folder")
    finally:
        os.close(parent)


def finish_folder(root, name, mode, mtime, app):
    """Gives the folder name in the app's folder at root its mode and time,
    once what a restore writes in it is written. Returns whether it has
    both."""
    folder = _existing_folder(root, name.split("/"))
    try:
        moded = _set_mode(folder, mode, name, app)
        return _set_time(folder, mtime) and moded
    finally:
        os.close(folder)


def _set_mode(fd, mode, name, app):
    """Sets the open file's mode, if one is asked for and it isn't that
    already. Only its owner (or root) may: for an existing file of the
    app's, a refusal is logged and the file keeps its mode. Returns whether
    it has the mode asked for."""
    if mode is None:
        return True
    current = stat.S_IMODE(os.fstat(fd).st_mode)
    if current == mode:
        return True
    try:
        os.fchmod(fd, mode)
    except PermissionError:
        logger.warning("%s: couldn't set %s to mode %o, as Backuparr's user doesn't own it - it keeps mode %o",
                       app, name, mode, current)
        return False
    return True


def open_in_place(root, name):
    """The file name ("/"-separated) in the app's folder at root, open for
    reading, each folder on its way and the file opened without following a
    link; None when one of them is a link, the file isn't a regular one (ENXIO:
    a socket), or it's gone, or can't be there (ENAMETOOLONG). A file listed
    for a backup and swapped for a link before it's read can't take
    Backuparr's own files into the backup (#301's review)."""
    parts = name.split("/")
    folder = os.open(os.path.realpath(root), os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        for part in parts[:-1]:
            child = os.open(part, _FOLDER, dir_fd=folder)
            os.close(folder)
            folder = child
        # O_NONBLOCK: a FIFO there can't hold the backup up; it isn't a regular file.
        fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=folder)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR, errno.ENOENT, errno.ENXIO, errno.ENAMETOOLONG):
            return None
        raise
    finally:
        os.close(folder)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        return None
    os.set_blocking(fd, True)
    return os.fdopen(fd, "rb")


def gone(path):
    """Whether nothing is at path. False when it can't be told, as in a folder
    Backuparr can list but not enter (os.path.lexists() says it's gone). Asked
    again after another error: a share can give one for a file deleted since
    it was listed."""
    try:
        os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return True
    except OSError:
        pass
    return False


def as_it_is(path, folder=None):
    """(inode, size, time in nanoseconds) of a file as it is now, to tell
    whether something wrote to it. A network share answers for its server:
    what this machine remembers of the file can be seconds old, and hide a
    write (#338). AT_NO_AUTOMOUNT, or an SMB share says for a second that a
    file made on the server isn't there. path: an open file, or a name in the
    open folder, not followed if it's a link."""
    where = {} if folder is None else {"dir_fd": folder, "follow_symlinks": False}
    if hasattr(os, "statx"):  # Python 3.15
        try:
            info = os.statx(path, os.STATX_BASIC_STATS, flags=os.AT_STATX_FORCE_SYNC | os.AT_NO_AUTOMOUNT, **where)
            return info.stx_ino, info.stx_size, info.stx_mtime_ns
        except FileNotFoundError:
            raise
        except OSError:
            pass  # an old kernel, or Docker's filter, doesn't have it
    info = os.stat(path, **where)
    return info.st_ino, info.st_size, info.st_mtime_ns


class FromServer:
    """An open file on a share another computer can write to, read as its
    server has it now. Linux keeps what it read of one, and where the file
    grew on the server since, an ordinary read can give zeros without asking
    (its SMB client, kernel 7.4: every time in #338's tests). So it's read past
    that (O_DIRECT), or where a share doesn't take that, as usual once what's
    kept is dropped."""

    def __init__(self, src):
        self._src, self._at, self._direct = src, 0, None
        with contextlib.suppress(OSError):
            self._direct = os.open(f"/proc/self/fd/{src.fileno()}", os.O_RDONLY | os.O_DIRECT | os.O_CLOEXEC)
        # Memory at the start of a page, as some shares ask for.
        self._buffer = mmap.mmap(-1, _MIB) if self._direct is not None else None

    def fileno(self):
        return self._src.fileno()

    def seek(self, position):
        self._at = position
        return position

    def read(self, size):
        data = None
        if self._direct is not None:
            try:
                data = self._buffer[:min(os.preadv(self._direct, [self._buffer], self._at), size)]
            except OSError as exc:
                if exc.errno != errno.EINVAL:
                    raise
                self.close()
        if data is None:
            forget_cached(self._src.fileno())
            data = os.pread(self._src.fileno(), size, self._at)
        self._at += len(data)
        return data

    def close(self):
        """Closes what this opened, not the file it was given."""
        if self._direct is not None:
            os.close(self._direct)
            self._buffer.close()
            self._direct = self._buffer = None


def forget_cached(fd):
    """Has what's read next from an open file on a network share come from its
    server, not from what this machine kept of it."""
    try:
        os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
    except OSError:
        pass  # it's advice


def lock_held(root, name):
    """Whether another process holds a flock() lock on the file name
    ("/"-separated) in the app's folder at root, as bbolt does on its
    database while the app has it open (AdGuard Home's data/sessions.db,
    #294): True while it's held, False when it's free, None when it can't
    be told (no regular file there, a link on the way, or a filesystem that
    refuses flock).

    The lock is asked for shared and let go at once, never held: bbolt
    waits only a second for its own when the app starts, and AdGuard Home
    1.0 exits after that (#294's lab test). A lock is only seen through the
    path the app uses: one taken through Unraid's /mnt/user isn't seen
    through /mnt/diskN or /mnt/user0, nor the other way (the same test, on
    Unraid 7.4)."""
    try:
        f = open_in_place(root, name)
    except OSError:
        return None
    if f is None:
        return None
    with f:
        try:
            fcntl.flock(f.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        except OSError:
            return None
        fcntl.flock(f.fileno(), fcntl.LOCK_UN)
        return False


def copy_in_place(src_path, root, name, error, app, mode=None):
    """write_in_place() from the file at src_path."""
    with open(src_path, "rb") as src:
        return write_in_place(src, root, name, error, app, mode)


def safe_parts(parts):
    """Whether the parts of a "/"-separated path are plain names, which stay
    inside the folder they're joined to."""
    return bool(parts) and not any(part in ("", ".", "..") or "\x00" in part or "\\" in part for part in parts)


def shown(name):
    """A file's name as a log line or a message can hold it: one that isn't
    UTF-8 has its other bytes escaped."""
    return name.encode("utf-8", "backslashreplace").decode("utf-8")


def name_problem(relative):
    """Why a backup can't keep a file of this name, or None: it isn't UTF-8,
    which a zip can't hold, or a restore wouldn't write it back
    (safe_parts(): a backslash, say)."""
    try:
        relative.encode("utf-8")
    except UnicodeEncodeError:
        return "its name isn't UTF-8, which a backup can't hold"
    return None if safe_parts(relative.split("/")) else "a restore couldn't write that name back"


def cant_keep(relative, app):
    """Whether a file of the app's folder has a name a backup can't keep
    (name_problem()): it's left out, and named in the log, as it would
    otherwise fail every backup (#292's review)."""
    problem = name_problem(relative)
    if problem:
        logger.warning("%s: left out %s - %s: rename it to back it up", app, shown(relative), problem)
    return problem is not None


def restored_mode(info):
    """The mode a zip member's file had when it was backed up, so a script
    stays executable and a private file private, but never group- or
    world-writable (Tim, #292's review). 0644 when the backup holds none."""
    mode = (info.external_attr >> 16) & 0o777
    return mode & ~0o022 if mode else 0o644


def zip_open_file(zf, arcname, src, mode, compress_type=zipfile.ZIP_DEFLATED):
    """Adds the open file src (sqlite_snapshot.folder_files()) to the open
    zip zf as arcname, with its time and mode. Returns its size."""
    info = os.fstat(src.fileno())
    entry = zipfile.ZipInfo(arcname, zip_time(info.st_mtime))
    entry.extra = _time_field(info.st_mtime)
    entry.external_attr = (stat.S_IFREG | mode) << 16
    entry.compress_type = compress_type
    # Its size up front: zip64 for a file over 2 GiB.
    entry.file_size = info.st_size
    with zf.open(entry, "w") as dst:
        shutil.copyfileobj(src, dst, _MIB)
    return info.st_size


# Times a file is copied again when it changes meanwhile, and the wait before.
_COPY_TRIES = 3
SETTLE_S = 1
# A file written to less than this long ago may be half-written, or written to
# again within the same tick of the kernel's clock, which its time wouldn't
# show: it's given a moment first.
_JUST_WRITTEN_S = 1
_MOMENT_S = 0.1
# The same on a disk that keeps times in whole seconds, or in FAT's two.
COARSE_MOMENT_S = 2.1


def whole_seconds(state):
    """Whether the time in as_it_is()'s answer is one of a disk that keeps
    them in whole seconds: two writes within one have the same."""
    return state[2] % 1_000_000_000 == 0


def _moment(state):
    """How long to wait before a file is copied, so a write after that has
    another time than the last one."""
    age = abs(time.time() - state[2] / 1e9)
    if whole_seconds(state) and age < _JUST_WRITTEN_S + COARSE_MOMENT_S:
        return COARSE_MOMENT_S
    return _MOMENT_S if age < _JUST_WRITTEN_S else 0


def zip_steady_file(zf, arcname, src, mode, compress_type=zipfile.ZIP_DEFLATED):
    """zip_open_file(), again when the file changed while it was copied, so
    the zip doesn't hold half of a change (#338). Returns (its size, whether
    the copy is of a file that kept still): after _COPY_TRIES the last copy
    stays."""
    for left in reversed(range(_COPY_TRIES)):
        before, start = as_it_is(src.fileno()), zf.start_dir
        if moment := _moment(before):
            time.sleep(moment)
            before = as_it_is(src.fileno())
        size = zip_open_file(zf, arcname, src, mode, compress_type)
        if as_it_is(src.fileno()) == before:
            return size, True
        if left:
            take_back(zf, start)
            time.sleep(SETTLE_S)
            src.seek(0)
    return size, False


def take_back(zf, start):
    """Drops the last entry written to the open zip, which began at start:
    the next one takes its place."""
    gone = zf.filelist.pop()
    del zf.NameToInfo[gone.filename]
    zf.start_dir = start
    zf.fp.seek(start)
    zf.fp.truncate()


def zip_folder(zf, arcname, info):
    """Adds the folder arcname to the open zip, with the time and mode in
    info (its os.stat_result), so an empty one is kept too."""
    entry = zipfile.ZipInfo(f"{arcname}/", zip_time(info.st_mtime))
    entry.extra = _time_field(info.st_mtime)
    entry.external_attr = (stat.S_IFDIR | stat.S_IMODE(info.st_mode)) << 16 | 0x10  # MS-DOS's folder flag
    zf.writestr(entry, b"")


# The extended timestamp (Info-ZIP's extra field 0x5455): the file's time in
# UTC, to the second. Zip's own is local time, without its zone, in steps of 2 s.
_TIME_FIELD = struct.Struct("<HHBi")
_TIME_ID = 0x5455


def _time_field(seconds):
    try:
        return _TIME_FIELD.pack(_TIME_ID, 5, 1, int(seconds))
    except (struct.error, OverflowError, ValueError):  # past 2038
        return b""


def zipped_time(info):
    """The time a zip member's file had when it was backed up, or None when
    the member doesn't hold it (_time_field())."""
    extra = info.extra
    while len(extra) >= 4:
        kind, size = struct.unpack_from("<HH", extra)
        if kind == _TIME_ID and size >= 5 and len(extra) >= 9 and extra[4] & 1:
            return struct.unpack_from("<i", extra, 5)[0]
        extra = extra[4 + size:]
    return None


def zip_time(seconds):
    """A file's time as zip holds it: 1980 to 2107 only."""
    try:
        when = time.localtime(seconds)[:6]
    except (OverflowError, OSError, ValueError):
        return (2107, 12, 31, 23, 59, 59) if seconds > 0 else (1980, 1, 1, 0, 0, 0)
    return min(max(when, (1980, 1, 1, 0, 0, 0)), (2107, 12, 31, 23, 59, 59))


# JPEG, PNG, GIF and WebP are compressed already: stored as they are, a
# metadata folder of images zips at disk speed instead of zlib's.
_COMPRESSED_IMAGES = (b"\xff\xd8\xff", b"\x89PNG\r\n\x1a\n", b"GIF8")


def _already_compressed(path):
    with open(path, "rb") as f:
        head = f.read(12)
    return head.startswith(_COMPRESSED_IMAGES) or (head[:4] == b"RIFF" and head[8:12] == b"WEBP")


def _inside(path, root):
    return path == root or path.startswith(root.rstrip(os.sep) + os.sep)


def _add_file(zf, path, arcname, real_root):
    """Adds one file of the app's folder; False when it's skipped. A symlink
    is followed only to a file inside the mounted folder: one pointing out
    of it could take Backuparr's own files into the archive. A file that
    went away since the folder was listed (the app removed it) is skipped."""
    real = os.path.realpath(path)
    if not _inside(real, real_root) or not os.path.isfile(real):
        return False
    try:
        compression = zipfile.ZIP_STORED if _already_compressed(real) else zipfile.ZIP_DEFLATED
        zf.write(real, arcname, compress_type=compression)
    except FileNotFoundError:
        return False
    return True


def write_archive(zip_path, staged_dir, sources, mounted_root, error, app, label):
    """Writes a backup zip: the files Backuparr made in staged_dir (database
    snapshots, its manifest), then each (path, arcname) in sources - a file
    or a whole folder of the app's mounted folder, read where it is. Nothing
    is copied first, so a large folder such as the app's metadata needs its
    size in free space once, not twice. A source that doesn't exist is left
    out; an unreadable file stops the backup. Returns how many files came
    from sources."""
    real_root = os.path.realpath(mounted_root)
    added = 0

    def unreadable(path, exc):
        rel = os.path.relpath(path, mounted_root)
        raise error(f"{app}: can't read {rel} in {mounted_root} ({exc.strerror or type(exc).__name__}) - "
                    f"run Backuparr with {label}'s PUID:PGID, or give it read access to {label}'s files") from None

    def walk_error(exc):
        # os.walk skips a folder it can't list unless told to raise; one
        # the app removed meanwhile is left out.
        if not isinstance(exc, FileNotFoundError):
            unreadable(exc.filename, exc)

    # Timestamps before 1980, which zip can't hold, are clamped rather than refused.
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED, strict_timestamps=False) as zf:
        for root, _dirs, files in os.walk(staged_dir):
            for name in sorted(files):
                full = os.path.join(root, name)
                zf.write(full, os.path.relpath(full, staged_dir).replace(os.sep, "/"))
        for path, arcname in sources:
            if not os.path.exists(path):
                continue
            if os.path.isfile(path):
                try:
                    added += _add_file(zf, path, arcname, real_root)
                except PermissionError as exc:
                    unreadable(path, exc)
                continue
            for root, dirs, files in os.walk(path, onerror=walk_error):
                dirs.sort()
                for name in sorted(files):
                    full = os.path.join(root, name)
                    target = arcname + "/" + os.path.relpath(full, path).replace(os.sep, "/")
                    try:
                        added += _add_file(zf, full, target, real_root)
                    except PermissionError as exc:
                        unreadable(full, exc)
    return added


def unwritable(root, names):
    """The first path a restore of these names ("/"-separated, in the app's
    folder at root) would need to write and can't: the file if it's there,
    else the nearest folder that is. None when it can write them all."""
    for name in names:
        path = os.path.join(root, *name.split("/"))
        while not os.path.lexists(path):
            path = os.path.dirname(path)
        # Nothing can be made in a folder that can't be entered (#290's review).
        if not os.access(path, os.W_OK) or (os.path.isdir(path) and not os.access(path, os.X_OK)):
            return path
    return None


def check_writable(members, root, error, app, label):
    """Refuses before anything is written when a member of a backup zip
    couldn't be written into the app's folder at root - a permission
    problem, or a link on its way (refuse_links) - so it doesn't leave half
    a restore behind."""
    refuse_links(root, [info.filename for info in members], error, app)
    for info in members:
        target = os.path.join(root, *info.filename.split("/"))
        while not os.path.exists(target):
            target = os.path.dirname(target)
        if not os.access(target, os.W_OK):
            raise error(
                f"{app}: can't write {info.filename} in {root} - run Backuparr with "
                f"{label}'s PUID:PGID, or give it write access to {label}'s files"
            )


# Filesystems on which a file takes its size. Others can compress it (ZFS,
# Btrfs), or don't say (a network share, Unraid's /mnt/user).
_FULL_SIZE = {"ext2", "ext3", "ext4", "xfs", "jfs", "reiserfs", "nilfs2", "tmpfs", "vfat", "exfat"}


def require_room(places, error, app):
    """Raises error, before anything is written, when a disk hasn't room for
    the files a restore writes there. places: [(the app's folder, {name:
    bytes})], folders and files in the order they're written, as a file
    that's there already is emptied first and makes room for its new version.
    Each file counts on the disk it's written to: two folders can be on one,
    and another can be mounted inside a folder. A disk that can't say what it
    has free, or that can compress the files (_FULL_SIZE), is left to the
    writes themselves (writing())."""
    from apps import sqlite_snapshot  # here: it imports this module
    disks, known = {}, {}  # {device: [a folder on it, what its files need so far, and at most]}
    for root, sizes in places:
        root = os.path.normpath(root)
        for name, size in sizes.items():
            path = os.path.join(root, *name.split("/"))
            device, folder = _disk_of(os.path.dirname(path), root, known)
            try:
                old = os.lstat(path)
            except OSError:
                pass  # a new file
            else:
                size -= old.st_size
                if old.st_dev != device:
                    device, folder = old.st_dev, path  # mounted on its own
            disk = disks.setdefault(device, [folder, 0, 0])
            disk[1] += size
            disk[2] = max(disk[2], disk[1])
    for folder, _now, most in disks.values():
        try:
            disk = os.statvfs(folder)
        except OSError:
            continue
        # Some of a disk can be kept for root, as 5% of an ext4 one is.
        free = (disk.f_bavail if os.geteuid() else disk.f_bfree) * disk.f_frsize
        if disk.f_blocks and most > free:
            short = f"{app}: the restore needs {-(-most // 1_000_000)} MB of free space in {folder}, which has {free // 1_000_000} MB"
            if sqlite_snapshot.filesystem_type(folder) in _FULL_SIZE:
                raise error(f"{short}, so nothing was restored - free some space first")
            logger.warning("%s: it's tried all the same, as that disk may compress the files", short)


def _disk_of(folder, root, known):
    """(its device, the highest folder on that disk from root down) for
    folder, or for the nearest one above it that's there: a restore makes the
    others in it. known keeps them, as metadata is many small files."""
    if folder not in known:
        above = None if folder in (root, os.path.dirname(folder)) else _disk_of(os.path.dirname(folder), root, known)
        try:
            device = os.stat(folder).st_dev
        except OSError:
            known[folder] = above or (None, folder)
        else:
            known[folder] = above if above and above[0] == device else (device, folder)
    return known[folder]


@contextlib.contextmanager
def writing(error, app, label):
    """Around a restore's writes into the stopped app's folder. A file is
    emptied before it's filled, and one follows another, so an error among
    them leaves the app with part of the backup: it says so, and what to
    do."""
    try:
        yield
    except (error, OSError, *UNREADABLE_ARCHIVE) as exc:
        reason = "the backup is damaged"
        if isinstance(exc, error):
            reason = str(exc).removeprefix(f"{app}: ")
        elif isinstance(exc, OSError):
            reason = exc.strerror or type(exc).__name__
        raise error(f"{app}: the restore stopped partway ({reason}) - restore again before starting {label}") from exc


def write_files(zf, members, root, error, app):
    """Writes members of the open zip into the app's folder at root, each at
    its name (which the caller has checked), with write_in_place()."""
    for info in members:
        with zf.open(info) as src:
            write_in_place(src, root, info.filename, error, app)


def claim_database(path, error, app, label):
    """Leaving WAL mode needs sole use of the database: refused while the
    app has it open, and when granted it folds the -wal into the database
    and deletes it. The app turns WAL back on when it starts."""
    db = sqlite3.connect(path, timeout=0, isolation_level=None)
    try:
        db.execute("PRAGMA journal_mode=DELETE").fetchone()
    except sqlite3.OperationalError as exc:
        raise error(
            f"{app}: stop {label} before restoring - its database is in use"
            + (" (is it still running somewhere?)" if "locked" in str(exc) else f" ({exc})")
        ) from exc
    finally:
        db.close()


def _existing_folder(root, parts):
    """A descriptor of the folder at root/parts, opened one folder at a time
    without following a link; one that's missing isn't made."""
    fd = os.open(os.path.realpath(root), os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    for part in parts:
        try:
            child = os.open(part, _FOLDER, dir_fd=fd)
        finally:
            os.close(fd)
        fd = child
    return fd


def remove_in_place(root, name):
    """Deletes name ("/"-separated) in the app's folder at root, if it's
    there: a link itself, not the file it leads to. Raises OSError when a
    folder on its way is a link."""
    *parts, last = name.split("/")
    try:
        folder = _existing_folder(root, parts)
    except FileNotFoundError:
        return
    try:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(last, dir_fd=folder)
    finally:
        os.close(folder)


def remove_others(root, folder, names):
    """Deletes the files in folder ("/"-separated, in the app's folder at
    root) that aren't among names, given from root, then the folders left
    empty. It goes from one open folder to the next without following a link
    (os.fwalk), so one swapped in meanwhile leads nowhere. Raises OSError when
    folder, or one on its way, is a link."""
    try:
        top = _existing_folder(root, folder.split("/"))
    except FileNotFoundError:
        return
    try:
        empty = set()
        for path, folders, files, fd in os.fwalk(".", topdown=False, dir_fd=top):
            for file in files:
                if os.path.normpath(f"{folder}/{path}/{file}") not in names:
                    os.unlink(file, dir_fd=fd)
            for inner in folders:
                if f"{path}/{inner}" in empty:  # the others stay, links included
                    os.rmdir(inner, dir_fd=fd)
            if not os.listdir(fd):
                empty.add(path)
    finally:
        os.close(top)


def remove_journal_files(root, database):
    """Removes a database's -wal and -shm in the app's folder at root, stale
    once it has been replaced while the app was stopped."""
    for suffix in ("-wal", "-shm"):
        remove_in_place(root, f"{database}{suffix}")
