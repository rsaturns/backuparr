"""The browsers signed in to the web UI, kept on the server.

Flask's session is a signed cookie, so on its own a copy of the cookie -
read off plain HTTP, say - would keep working until it expired. Each
sign-in gets a random id, carried in the session and listed here, and a
session whose id isn't listed is signed out. Signing out takes this
browser's id off the list; a password change, a restore of Backuparr and a
reset end every session.

The file holds a SHA-256 of each id, never the id itself, with when it was
last used (updated at most once a day, so a request doesn't write a file).
An entry unused for longer than a session lasts is dropped."""
import hashlib
import json
import logging
import os
import secrets
import threading
import time

from core import atomic_file

log = logging.getLogger("backuparr.session_store")

SESSIONS_PATH = os.environ.get("BACKUPARR_SESSIONS", "/config/backuparr/sessions.json")
LIFETIME = 30 * 24 * 3600  # the session cookie's own (webui/app.py PERMANENT_SESSION_LIFETIME)
TOUCH_EVERY = 24 * 3600

_lock = threading.Lock()
_sessions = None  # sha256 of an id -> when it was last used (time.time())
_behind = False  # whether the file can still list a session that has ended


def _key(sid):
    return hashlib.sha256(sid.encode("utf-8")).hexdigest()


def _load():
    global _sessions, _behind
    if _sessions is None:
        try:
            with open(SESSIONS_PATH, encoding="utf-8") as f:
                data = json.load(f)
            stored = data.get("sessions") if isinstance(data, dict) else None
            _sessions = {k: v for k, v in (stored or {}).items()
                         if isinstance(k, str) and isinstance(v, (int, float))}
        except (OSError, ValueError) as exc:
            _sessions = {}  # none readable: everyone signs in again
            _behind = isinstance(exc, OSError) and not isinstance(exc, FileNotFoundError)  # it can be, the next time
    return _sessions


def _save(ended=False):
    """Writes the list. When it can't, as on a full disk, it's kept in memory
    only: signing in has to work then, as that's where old backups are
    deleted. ended: a session came off the list, and the file as it is would
    bring it back at the next start, so it's removed (every browser then
    signs in again); if that fails too, so does ending the session, each time
    it's tried (_behind)."""
    global _behind
    _behind = _behind or ended
    try:
        atomic_file.write_private(SESSIONS_PATH, json.dumps({"sessions": _sessions}))
        _behind = False
    except OSError as exc:
        if ended:
            try:
                os.remove(SESSIONS_PATH)
            except FileNotFoundError:
                pass
            _behind = False
        log.warning("couldn't save who is signed in (%s): they may have to sign in again after a restart",
                    exc.strerror or type(exc).__name__)


def _prune(now):
    for key in [k for k, seen in _sessions.items() if now - seen > LIFETIME + TOUCH_EVERY]:
        del _sessions[key]


def start():
    """A new session's id, listed."""
    sid = secrets.token_urlsafe(32)
    now = time.time()
    with _lock:
        _load()
        _prune(now)
        _sessions[_key(sid)] = now
        _save()
    return sid


def valid(sid):
    """Whether a session's id is listed - noting that it was used."""
    if not isinstance(sid, str) or not sid:
        return False
    now = time.time()
    with _lock:
        sessions = _load()
        key = _key(sid)
        seen = sessions.get(key)
        if seen is None or now - seen > LIFETIME + TOUCH_EVERY:
            return False
        if now - seen > TOUCH_EVERY:
            sessions[key] = now
            _save()
    return True


def end(sid):
    """Signs one session out on the server."""
    if not isinstance(sid, str) or not sid:
        return
    with _lock:
        if _load().pop(_key(sid), None) is not None or _behind:
            _save(ended=True)


def end_all():
    """Signs every session out on the server."""
    with _lock:
        _load().clear()
        _save(ended=True)


def clear():
    """Reset: the list goes with the rest of Backuparr's config. Everyone is
    signed out, also when the file can't be deleted."""
    global _sessions, _behind
    with _lock:
        _sessions, _behind = {}, True
        try:
            os.remove(SESSIONS_PATH)
        except FileNotFoundError:
            pass
        _behind = False
