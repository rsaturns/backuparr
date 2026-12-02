"""What the app drivers share."""
import logging
import time

logger = logging.getLogger(f"backuparr.{__name__}")

_PROGRESS_EVERY = 10  # seconds between "still waiting" log lines
_MIB = 1024 * 1024


class AppError(RuntimeError):
    """A driver failure whose message was written for the user: it starts
    with "<app>: " and holds no URL or credential."""


def note_copy(driver, label, name, **details):
    """Called by a driver as soon as it knows the copy of the backup it made
    in the app, before the download, so the copy is known even if that
    fails (#304). The backup run deletes it once Backuparr's own backup is
    confirmed good (backups.app_copies). details are what the app lists
    with it (an id, its size or time): a kept copy is deleted later only if
    the app still lists it with the same ones. None values are left out."""
    driver.made_copy = {"name": name, **{key: value for key, value in details.items() if value is not None}}
    logger.info("%s: the app saved this backup as %s", label, name)


def note_late(driver, label, before):
    """Called by a driver that stops waiting while the app may still be
    making its backup (#304): before is the names of the copies the app
    listed before this run (copies_now()). The next run looks for exactly
    one new one, and treats it as a copy this run left."""
    driver.late_copy = sorted(str(name) for name in before)
    logger.info("%s: the app may still finish this backup - the next run looks for it and deletes it once a "
                "backup works", label)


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
