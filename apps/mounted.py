"""Helpers for the drivers that work on an app's folder mounted into this
container (Jellyfin, Emby, Plex, Seerr, LazyLibrarian, Vaultwarden, and
Bazarr's backup folder).

A restore writes into that folder, which the app controls: it never writes
through a symbolic link there, or into a linked folder. Such a link could
point anywhere Backuparr's user can write, Backuparr's own files included
(GHSA-r2gf-f7v8-j7g2). refuse_links() checks before anything is written;
write_in_place() opens each folder on the way, and the file, without
following a link, so one swapped in after that check is refused too. The
mounted folder itself is the admin's setting, so it may be a link."""
import errno
import fcntl
import logging
import os
import shutil
import sqlite3
import stat
import time
import zipfile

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


_FOLDER = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


def _open_folder(root, parts, error, app):
    """A descriptor of the folder at root/parts, opened one folder at a time
    without following a link; missing folders are made, readable to the
    app (Backuparr's private umask would hide them)."""
    fd = os.open(os.path.realpath(root), os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        for depth, part in enumerate(parts, 1):
            try:
                try:
                    child = os.open(part, _FOLDER, dir_fd=fd)
                except FileNotFoundError:
                    try:
                        os.mkdir(part, 0o755, dir_fd=fd)
                        made = True
                    except FileExistsError:
                        made = False
                    child = os.open(part, _FOLDER, dir_fd=fd)
                    if made:
                        os.fchmod(child, 0o755)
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


def _open_file(folder, name):
    """(descriptor, whether it was made) for writing the file name in the
    open folder, never through a link (ELOOP). O_NONBLOCK: a FIFO there
    can't hold the restore up; it's refused as not a file."""
    flags = os.O_WRONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
    try:
        return os.open(name, flags, dir_fd=folder), False
    except FileNotFoundError:
        return os.open(name, flags | os.O_CREAT | os.O_EXCL, 0o644, dir_fd=folder), True


def write_in_place(src, root, name, error, app, mode=None):
    """Copies the file object src to name ("/"-separated) in the app's
    folder at root, never through a link (see the module docstring). An
    existing file is truncated in place, so it keeps the app's owner and
    mode; a new file is made readable (0644), as are new folders, since
    Backuparr's private umask would hide them from an app running as
    another user. mode, if given, is set on the file either way: before
    the file is truncated, so an existing file Backuparr may write but not
    change the mode of (it isn't its owner) keeps its mode and its contents
    are still replaced, logged, rather than left empty. Returns whether the
    file has the mode asked for (True when none was)."""
    parts = name.split("/")
    folder = _open_folder(root, parts[:-1], error, app)
    try:
        try:
            fd, made = _open_file(folder, parts[-1])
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
        wanted = 0o644 if mode is None and made else mode
        moded = _set_mode(fd, wanted, name, app)
        os.ftruncate(fd, 0)
        shutil.copyfileobj(src, dst, _MIB)
    return moded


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
    link; None when one of them is a link, the file isn't a regular one, or
    it's gone. A file listed for a backup and swapped for a link before it's
    read can't take Backuparr's own files into the backup (#301's review)."""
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
        if exc.errno in (errno.ELOOP, errno.ENOTDIR, errno.ENOENT):
            return None
        raise
    finally:
        os.close(folder)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        return None
    os.set_blocking(fd, True)
    return os.fdopen(fd, "rb")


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


def remove_journal_files(path):
    """Removes a database's -wal and -shm, stale once it has been replaced
    while the app was stopped."""
    for leftover in (f"{path}-wal", f"{path}-shm"):
        if os.path.exists(leftover):
            os.remove(leftover)
