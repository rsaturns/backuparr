"""What the app drivers share."""
import errno
import logging
import lzma
import tarfile
import time
import zipfile
import zlib
from compression import zstd
from urllib.parse import urlparse

import requests
from urllib3.exceptions import NewConnectionError

logger = logging.getLogger(f"backuparr.{__name__}")

_PROGRESS_EVERY = 10  # seconds between "still waiting" log lines
_MIB = 1024 * 1024

# What a proxy in front of an app answers when it stopped waiting for it, or
# the app's connection dropped: the app may go on with what it was asked.
# 520 and 524 are Cloudflare's own (it waits about 100 seconds).
PROXY_GAVE_UP = (502, 503, 504, 520, 524)


# What reading a damaged or cut short archive raises, beside OSError: which
# one depends on the byte that's wrong.
DAMAGED_ARCHIVE = (zipfile.BadZipFile, tarfile.TarError, EOFError, zlib.error, lzma.LZMAError, zstd.ZstdError)
# A name or a method in a damaged zip can be one Python can't read either. Only
# for code that reads an archive: elsewhere these two say something else.
UNREADABLE_ARCHIVE = (*DAMAGED_ARCHIVE, UnicodeDecodeError, NotImplementedError)

# The errors of a disk that can't take a file, in words.
_PERMISSION_DENIED = "permission denied - Backuparr runs as PUID:PGID, so that folder must be writable by it"
DISK_ERRORS = {
    errno.ENOSPC: "no space left on the device",
    errno.EDQUOT: "disk quota exceeded",
    errno.EROFS: "the filesystem is read-only",
    errno.EACCES: _PERMISSION_DENIED,
    errno.EPERM: _PERMISSION_DENIED,
}


class AppError(RuntimeError):
    """A driver failure whose message was written for the user: it starts
    with "<app>: " and holds no URL or credential."""


def url_host(url):
    """The host in url, or None, also for one that can't be read as a URL,
    such as an IPv6 address without its "]": naming an address must never
    fail, as it's what an error message does."""
    try:
        return urlparse(url or "").hostname or None
    except ValueError:
        return None


def where(url):
    """host[:port], for an error or the log. Never the URL itself: it can hold
    a login (http://user:password@host), and some apps take their API key in
    the query string."""
    host = url_host(url)
    if not host:
        return "the app"
    try:
        port = urlparse(url).port
    except ValueError:
        port = None
    return f"{host}:{port}" if port else host


def note_copy(driver, label, name, **details):
    """Called by a driver as soon as it knows the copy of the backup it made
    in the app, before the download, so the copy is known even if that
    fails (#304). The backup run deletes it once Backuparr's own backup is
    confirmed good (backups.app_copies). details are what the app lists
    with it (an id, its size or time): a kept copy is deleted later only if
    the app still lists it with the same ones. None values are left out."""
    driver.made_copy = {"name": name, **{key: value for key, value in details.items() if value is not None}}
    logger.info("%s: the app saved this backup as %s", label, name)


def note_late(driver, label, before=None, name=None):
    """Called by a driver that stops waiting while the app may still be
    making its backup (#304). name: the exact name Backuparr gave that
    backup (Home Assistant), so the next run can find it and delete it.
    Otherwise before: the names of the copies the app listed before this run
    (copies_now()), so the next run can name any new ones in the log - it
    never deletes those, as one could be the user's. app_copies logs what
    happens next."""
    driver.late_copy = {"name": str(name)} if name is not None else {"before": sorted(str(n) for n in before or ())}
    logger.info("%s: the app may still finish this backup", label)


def reached_app(exc):
    """Whether a failed request got to the app, which may then still act on
    it: a read timeout, a connection dropped mid-answer, or an answer that broke
    off or couldn't be decoded while it was read (the app had answered), not
    one that never connected (refused, timed out, a name that didn't resolve,
    TLS)."""
    if isinstance(exc, (requests.ConnectTimeout, requests.exceptions.SSLError, requests.exceptions.ProxyError)):
        return False
    if isinstance(exc, (requests.ReadTimeout, requests.exceptions.ChunkedEncodingError,
                        requests.exceptions.ContentDecodingError)):
        return True
    if isinstance(exc, requests.ConnectionError):
        cause = exc.args[0] if exc.args else None
        return not isinstance(getattr(cause, "reason", cause), NewConnectionError)
    return False


def listed(copy, entries):
    """Whether one of entries (the app's list, each in note_copy()'s form)
    has every detail saved with copy."""
    return any(isinstance(entry, dict) and all(entry.get(key) == value for key, value in copy.items())
               for entry in entries)


def save_stream(response, path):
    """Writes a streamed (stream=True) response's body to path in chunks, so
    a large download never sits in memory."""
    with open(path, "wb") as f:
        for chunk in response.iter_content(chunk_size=_MIB):
            f.write(chunk)


def poll_until(check, timeout_s, interval, on_wait=None):
    """Calls check() until it returns something other than None and returns
    that, or None once timeout_s has passed. check() always runs at least
    once. on_wait(seconds), if given, is called about every 10 s of waiting,
    for a progress log line."""
    start = time.monotonic()
    next_report = _PROGRESS_EVERY
    while True:
        result = check()
        if result is not None:
            return result
        waited = time.monotonic() - start
        if waited >= timeout_s:
            return None
        time.sleep(interval)
        waited = time.monotonic() - start
        if on_wait and waited >= next_report:
            on_wait(int(waited))
            next_report += _PROGRESS_EVERY
