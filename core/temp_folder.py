"""Where Backuparr's temporary files go: an app's backup before it's
encrypted, a backup being restored after it's decrypted.

Each is deleted when the work that made it ends, but a run cut off by a
restart or a power failure can't do that. So they all go in one folder of
this process's own, inside the temporary folder, and the next start deletes
the ones no process uses any more.

A folder in use is locked. The temporary folder can be the host's, mounted
into two Backuparrs: neither touches the other's files while it runs, and
systemd-tmpfiles, which empties the host's by age, skips a locked folder
(tmpfiles.d(5)). Other tools may not, so it's made again if it's gone."""
import errno
import fcntl
import logging
import os
import shutil
import tempfile
import threading

log = logging.getLogger("backuparr.temp_folder")

PREFIX = "backuparr-tmp-"
_NO_ROOM = (errno.ENOSPC, errno.EDQUOT)
_making = threading.Lock()
_base = None  # where the folder goes; None before start(), or when none can be made there
_held = None  # this process's folder, open and locked: closing it would unlock it
_told = False  # whether the log says that it couldn't be made


def start():
    """Deletes what earlier runs left, then has tempfile make everything in
    a folder of this process's own. Called once, at startup, before anything
    makes a temporary file. Never raises: with a full disk, Backuparr has to
    start for old backups to be deleted."""
    global _base
    places = _places()
    for place in places:  # first: what was left can be what fills the disk
        _remove_left(place)
    try:
        _base = tempfile.gettempdir()
    except FileNotFoundError:  # none takes the file it writes there to see
        _base = places[0] if places else "/tmp"
    _make()


def _places():
    """The folders tempfile would take, in its order, as far as they exist."""
    if tempfile.tempdir:
        return [tempfile.tempdir]
    named = [os.environ.get(name) for name in ("TMPDIR", "TEMP", "TMP")]
    return [os.path.abspath(place) for place in [*named, "/tmp", "/var/tmp", "/usr/tmp"] if place and os.path.isdir(place)]


def keep():
    """Makes the folder again if something deleted it, or for the first time
    once a full disk has room. Called before every request and every look at
    the schedule, so before anything that makes a temporary file."""
    with _making:
        if _base is not None and not (_held is not None and _still_there()):
            _make()


def _still_there():
    """Whether the folder at its name is the one this process made: any user
    of the host could put another there once it's gone."""
    try:
        return os.path.samestat(os.fstat(_held), os.lstat(tempfile.tempdir))
    except OSError:
        return False


def _make():
    global _base, _held, _told
    if _held is not None:
        os.close(_held)
    base = tempfile.tempdir = _base
    _held = folder = handle = None
    try:
        folder = tempfile.mkdtemp(prefix=f"new-{PREFIX}", dir=base)  # 0700
        handle = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        # Named once it's locked, so no other start takes it for one that was left.
        named = os.path.join(base, os.path.basename(folder).removeprefix("new-"))
        os.rename(folder, named)
    except OSError as exc:
        if handle is not None:
            os.close(handle)
        if folder is not None:
            shutil.rmtree(folder, ignore_errors=True)
        if not _told:
            log.warning("couldn't make a folder for temporary files in %s (%s): they go straight in it, and a restart "
                        "during a run leaves them there", base, exc.strerror or type(exc).__name__)
        _told = True
        if exc.errno not in _NO_ROOM:
            _base = None  # it won't go any better the next time
        return
    _held, _told, tempfile.tempdir = handle, False, named


def _remove_left(base):
    for folder in _folders(base):
        try:
            handle = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except OSError:
            continue  # another user's
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            size = _size(folder)
            shutil.rmtree(folder, ignore_errors=True)
        except OSError:
            continue  # in use
        finally:
            os.close(handle)
        if size and not os.path.exists(folder):
            log.info("removed %.1f MB of temporary files left by a run or restore that was cut off", size / 1e6)


def _folders(base):
    try:
        with os.scandir(base) as entries:
            return [e.path for e in entries if e.name.startswith(PREFIX) and e.is_dir(follow_symlinks=False)]
    except OSError:
        return []


def _size(folder):
    total = 0
    for here, _dirs, files in os.walk(folder):
        for name in files:
            try:
                total += os.lstat(os.path.join(here, name)).st_size
            except OSError:
                pass
    return total
