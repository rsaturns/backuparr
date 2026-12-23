"""Backup/restore driver for Jellystat 2 (#291).

Jellystat 2.0.0 or newer (v1 is archived) makes, lists, downloads, deletes,
takes and restores its own backups over its API, for an API key with full
admin access sent as x-api-token (TasksController, ApiController, BackupTask,
RestoreTask and TaskSchedulerService in JellyStat-API-Core, the same at v2.0.0
and v2.0.3, 2f9cb00e54c1; checked in the lab on both). GET /System/Info,
public, gives the version and whether Jellystat is set up: the key is only
sent once it is. Every request goes through SameHostSession and follows no
redirect.

TASKS: Jellystat runs one task at a time, in the order they were asked for:
syncs, backups and restores. A media server that's offline can hold that
queue for minutes. Asking for one answers 200 at once, without an id, so it's
followed through its log (GET /Api/Logs), made as the task starts:
- "success" is empty while it runs, but that alone doesn't mean it runs: a
  backup holds its own log as it was then, so restoring it empties that log's
  "success" until Jellystat restarts. Only a log that's new since the request
  counts.
- Jellystat marks every open log as failed when it starts, and when a media
  server is added or its schedule saved - a restore that adds one marks its
  own, then goes on and ends as a success. So a failure counts once the log
  says why, or once nothing has changed in it for _MARKED_S.

BACKUP: StartTask needs a ServerId, though it isn't used for a backup. The
log names the file, a SQLite export of Jellystat's PostgreSQL data
(jellystat-backup-<UTC time>.bac), which is Backuparr's archive unchanged. If
Jellystat's own scheduled backup was already queued, that's the one this run
takes, and the one it asked for stays in Jellystat in its place (Tim, #291).
Jellystat keeps its newest 5. The copy is deleted once Backuparr's own backup
is confirmed good (#304, backups.app_copies).

RESTORE: UploadBackup (multipart, 500 MB at most) replaces a file of the same
name, so the name is Backuparr's own, and one Jellystat's cleanup leaves
alone. RestoreTask adds the backup's rows and overwrites the ones with the
same id, in one transaction. Accounts go by id, not name, so an account of
the same name made on a new install would end up beside the backup's, and only
one of the two can sign in: that's refused first (Tim, #291). API keys aren't
in the backup, so the card's stays as it was. The upload is deleted
afterwards, and before giving up on a restore that hasn't started, so it
can't run later.
"""
import contextlib
import logging
import os
import re
import secrets
import sqlite3
import time
from datetime import datetime, timezone
from urllib.parse import quote

import requests

from apps import cert_pin
from apps.base import PROXY_GAVE_UP, AppError, listed, note_copy, note_late, poll_until, reached_app, save_stream
from apps.multipart import MultipartFile
from apps.servarr import SameHostSession
from apps.sqlite_snapshot import HEADER, integrity_check

logger = logging.getLogger(f"backuparr.{__name__}")

MIN_VERSION = (2, 0, 0)
_VERSION = re.compile(r"(\d{1,6})\.(\d{1,6})\.(\d{1,6})(?:\.(\d{1,6}))?")
# Every table Jellystat 2.0.0 to 2.0.3 writes in a backup.
TABLES = ("Activity", "ExcludedLibraries", "ExcludedUsers", "Libraries", "LibrarySizeHistory", "LocalUsers", "Logs",
          "Permissions", "Servers", "UserData", "UserPermissions", "Users")
# What the logs say: the file a backup makes (a Linux or Windows path), the
# file a restore reads, why a task failed, and the media servers left without
# their API key.
_MADE = re.compile(r"Creating Backup: .*(jellystat-backup-\d{17}\.bac)")
_FILE = "File: "
_WHY = re.compile(r"(?:Error during (?:backup|restore)[^:]*: |(?=\S+ task has been cancelled|Unsupported file))(.+)", re.DOTALL)
_KEYS_NEEDED = re.compile(r"Backups don't include API keys\..* for: (.+)", re.DOTALL)
_UPLOAD_LIMIT = 500_000_000  # Jellystat's, for the whole request
# Each wait is padded for a Pi or a hard disk (20,000 plays on an NVMe: a
# backup 2 s, a restore 8 s).
_QUEUE_WAIT_S = 60 * 60  # for the task to start
_RUN_WAIT_S = 60 * 60  # then for it to end
_UNSURE_WAIT_S = 5 * 60  # to start, when the request's answer was lost
_TRANSFER_S = 60 * 60
_DELETE_S = 2 * 60  # to delete an upload: Windows won't while Jellystat has it open
_POLL_S = 2
_GRACE_S = 60  # no answer for this long
_MARKED_S = 15 * 60  # marked failed without a reason, its log unchanged for this long
# How a task that was followed ended.
_OK, _FAILED, _CUT_OFF, _SILENT, _STILL_RUNNING, _NOT_STARTED = range(6)

_TASKS_PAGE = "Settings > Background Tasks in Jellystat"
_BACKUPS_PAGE = "Settings > Backups in Jellystat"
_STUCK = ("it runs one task at a time, so look for one that's stuck, such as a sync with a media server that's offline "
          f"({_TASKS_PAGE})")


class JellystatError(AppError):
    pass


def _refusal(message):
    """An error for an install or key a backup or restore can't use: it answered."""
    error = JellystatError(message)
    error.refusal = True
    return error


def _short(text):
    """Jellystat's own words, on one line and not too long for a message."""
    return " ".join(str(text).split())[:200].rstrip(".")


def _said(res):
    """Jellystat's own short text for a refusal: " (...)", or ""."""
    text = _short(res.text)
    return f" ({text})" if text and text[0] not in "<{" else ""


@contextlib.contextmanager
def _open(path):
    """A backup's database, read-only."""
    with contextlib.closing(sqlite3.connect(f"file:{quote(str(path))}?mode=ro&immutable=1", uri=True)) as db:
        yield db


def check_backup(path):
    """Raises JellystatError unless path is a sound Jellystat backup: SQLite's
    integrity check passes, and every table Jellystat writes can be read."""
    try:
        with open(path, "rb") as f:
            if f.read(len(HEADER)) != HEADER:
                raise JellystatError("jellystat: it isn't the SQLite file Jellystat makes")
        with _open(path) as db:
            problems = integrity_check(db)
            if problems:
                raise JellystatError(f"jellystat: it failed SQLite's integrity check ({'; '.join(problems[:3])})")
            present = {name for (name,) in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
            missing = [table for table in TABLES if table not in present]
            if missing:
                raise JellystatError(f"jellystat: {', '.join(missing)} missing from it")
            for table in TABLES:
                db.execute(f'SELECT count(*) FROM "{table}"').fetchone()
    except (OSError, sqlite3.Error) as exc:
        raise JellystatError(f"jellystat: it can't be read as SQLite ({_short(exc)})") from None


def _accounts(path):
    """{id: username} of the Jellystat accounts in a backup."""
    try:
        with _open(path) as db:
            return dict(db.execute('SELECT "Id", "Username" FROM "LocalUsers"'))
    except sqlite3.Error as exc:
        raise JellystatError(f"jellystat: the backup's accounts couldn't be read ({_short(exc)}), so nothing was "
                             "restored") from None


class JellystatApp:
    def __init__(self, url, api_key, trusted_cert=None, timeout=60):
        self.url = url.rstrip("/")
        self.api_key = api_key
        self.timeout = timeout
        self.session = SameHostSession(self.url)
        self.session.headers.update({"Accept": "application/json"})
        cert_pin.pin(self.session, "jellystat", trusted_cert)
        self._made_version = None

    # ----------------------------------------------------------------- API --
    def _request(self, method, path, key=None, **kwargs):
        headers = {"x-api-token": key or self.api_key, **kwargs.pop("headers", {})}
        kwargs.setdefault("timeout", self.timeout)
        return self.session.request(method, f"{self.url}{path}", headers=headers, allow_redirects=False, **kwargs)

    @staticmethod
    def _refused(res):
        """The error for an answer that isn't about the request itself (a
        redirect, or the key refused), or None."""
        if res.is_redirect:
            return JellystatError("jellystat: this URL redirects to another address - enter Jellystat's own (e.g. "
                                  "http://jellystat:8080), with https:// if that's where it leads")
        if res.status_code == 401:
            return JellystatError("jellystat: the API key was refused - check it, or make a new one with Full admin "
                                  "access (Settings > Integrations in Jellystat)")
        if res.status_code == 403:
            return _refusal("jellystat: the API key is read-only - make one with Full admin access (Settings > "
                            "Integrations in Jellystat)")
        return None

    def _call(self, method, path, **kwargs):
        res = self._request(method, path, **kwargs)
        refused = self._refused(res)
        if refused:
            raise refused
        res.raise_for_status()
        return res

    def _rows(self, path, what, **params):
        """The list of objects at path: a bare list, or a page's "data"."""
        try:
            body = self._call("GET", path, params=params).json()
        except requests.exceptions.JSONDecodeError:
            body = None
        rows = body.get("data") if isinstance(body, dict) else body
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise JellystatError(f"jellystat: {what} didn't come back as expected - check the URL")
        return rows

    def _backups(self):
        """Jellystat's backup files, in note_copy()'s form: {"name", "size"}."""
        return [{"name": row["fileName"], "size": row.get("size")}
                for row in self._rows("/Api/Backups", "the list of backups") if isinstance(row.get("fileName"), str)]

    def _logs(self, task):
        """Jellystat's newest logs of a task, oldest first: {"id", "started",
        "messages", "success"}."""
        logs = []
        for row in self._rows("/Api/Logs", "the task logs", pageSize=50, filter=f"task={task}"):
            try:
                started = datetime.fromisoformat(row["dateCreated"])
                logs.append({"id": row["id"], "success": row["success"], "messages": [str(m) for m in row["messages"] or []],
                             "started": started if started.tzinfo else started.replace(tzinfo=timezone.utc)})
            except (KeyError, TypeError, ValueError):
                raise JellystatError("jellystat: the task logs didn't come back as expected") from None
        return sorted(logs, key=lambda log: log["started"])

    def _info(self):
        """(version, whether it's set up) from GET /System/Info, which is
        public: the key isn't sent. Checks it's Jellystat 2."""
        res = self.session.get(f"{self.url}/System/Info", timeout=self.timeout, allow_redirects=False)
        if res.is_redirect:
            raise self._refused(res)
        if res.status_code >= 500:
            res.raise_for_status()
        try:
            info = res.json() if res.ok else None
        except ValueError:
            info = None
        version = info.get("version") if isinstance(info, dict) else None
        match = _VERSION.fullmatch(version) if isinstance(version, str) else None
        if match is None or "state" not in info:
            self._raise_if_v1()
            raise JellystatError("jellystat: no Jellystat at this URL - check it (e.g. http://jellystat:8080)")
        if tuple(int(part) for part in match.groups()[:3]) < MIN_VERSION:
            raise _refusal(f"jellystat: Jellystat {version} is too old - update it to 2.0.0 or newer")
        # 2.0.3.0 is release and Docker tag 2.0.3.
        return (version.removesuffix(".0") if match.group(4) else version), info["state"] == "Configured"

    def _raise_if_v1(self):
        """Jellystat 1 answers /System/Info with its web page, and says its
        version at /auth/isConfigured, also public."""
        try:
            body = self.session.get(f"{self.url}/auth/isConfigured", timeout=self.timeout, allow_redirects=False).json()
        except (requests.RequestException, ValueError):
            return
        version = body.get("version") if isinstance(body, dict) else None
        if isinstance(version, str) and version.startswith("1."):
            raise _refusal(f"jellystat: this is Jellystat {_short(version)}, and Backuparr needs Jellystat 2 - move to it "
                           "with Jellystat's own migration steps")

    def _ready(self):
        """The version of a Jellystat that's set up."""
        version, configured = self._info()
        if not configured:
            raise _refusal("jellystat: Jellystat isn't set up yet - finish its setup first (an account and a media server)")
        return version

    def app_version(self):
        """The version this run's backup was made with, else the one now."""
        return self._made_version or self._info()[0]

    def test_connection(self):
        version = self._ready()
        count = len(self._backups())
        return (f"jellystat {version} reachable, the API key has full admin access, {count} backup"
                f"{'' if count == 1 else 's'} in Jellystat")

    def check_restore_target(self):
        """The Restore tab's check, after the version check: Jellystat is set
        up and takes this restore's key. A new install doesn't know the card's."""
        self._ready()
        if self._request("GET", "/Api/Backups").status_code == 401:
            raise JellystatError("jellystat: Jellystat refused the API key - for a new install, make a key with Full admin "
                                 "access on it and enter that under Restore to a different target")
        self._backups()

    # --------------------------------------------------------------- tasks --
    def _queue(self, path, **params):
        """Asks for a task, once. True when Jellystat said it's queued, False
        when the answer was lost, so it may be. Raises when it can't be."""
        try:
            res = self._request("GET", path, params=params)
        except requests.RequestException as exc:
            if reached_app(exc):
                return False
            raise
        if res.status_code in PROXY_GAVE_UP:
            return False
        refused = self._refused(res)
        if refused:
            raise refused
        if res.status_code != 200:
            raise JellystatError(f"jellystat: Jellystat refused to start it (HTTP {res.status_code}{_said(res)})")
        return True

    def _follow(self, task, pick, start_wait_s):
        """Waits for a task that was asked for to start, then to end.
        pick(logs) is its log, or None before it starts. Returns (how it
        ended, its log as last seen, or None when it was never seen to
        start): see _OK to _NOT_STARTED."""
        odd, last = None, None  # (what may still pass, when it was first seen); its log

        def lasting(what, limit_s):
            nonlocal odd
            if odd is None or odd[0] != what:
                odd = (what, time.monotonic())
            return time.monotonic() - odd[1] >= limit_s

        def look():
            """(state, log), its state None while the task runs, or None
            while it hasn't started."""
            nonlocal odd, last
            try:
                log = pick(self._logs(task))
            except (requests.RequestException, JellystatError) as exc:
                if lasting("silent", _GRACE_S):
                    logger.warning("jellystat: Jellystat stopped answering (%s)", type(exc).__name__)
                    return _SILENT, last
                return None
            if log is None:
                odd = None
                return None
            last = log
            if log["success"]:
                return _OK, log
            if log["success"] is False:
                if self._reason(log):
                    return _FAILED, log
                if lasting((log["id"], len(log["messages"])), _MARKED_S):
                    return _CUT_OFF, log
            else:
                odd = None
            return None, log

        started = poll_until(look, start_wait_s, _POLL_S, on_wait=lambda seconds: logger.info(
            "jellystat: still waiting for Jellystat to start the %s (%d s)...", task.lower(), seconds))
        if started is None:
            return _NOT_STARTED, None

        def ended():
            found = look()
            return found if found and found[0] is not None else None
        return (started if started[0] is not None else None) or poll_until(
            ended, _RUN_WAIT_S, _POLL_S, on_wait=lambda seconds: logger.info(
                "jellystat: Jellystat's %s is still running (%d s)...", task.lower(), seconds)) or (_STILL_RUNNING, last)

    @staticmethod
    def _reason(log):
        """Why a task failed, in Jellystat's own words, or None."""
        return next((_short(match.group(1)) for match in map(_WHY.match, log["messages"]) if match), None)

    @staticmethod
    def _made(log):
        """The file a Backup log says it made, or None."""
        return next((match.group(1) for match in map(_MADE.fullmatch, log["messages"]) if match), None)

    # --------------------------------------------------------- app copies --
    def copy_place(self):
        return self.url

    def copy_present(self, copy):
        return listed(copy, self._backups())

    def copies_now(self):
        return self._backups()

    def delete_copy(self, copy):
        if not listed(copy, self._backups()):
            raise JellystatError(f"jellystat: Jellystat no longer lists {copy['name']} as Backuparr's backup, so it's left "
                                 "as it is")
        self._call("DELETE", "/Api/Backups", params={"FileName": copy["name"]})
        if listed(copy, self._backups()):
            raise JellystatError("jellystat: Jellystat still lists it after the delete: see its log")

    # ------------------------------------------------------------- backup --
    def _make_backup(self, before):
        """Has Jellystat make a backup and returns it as listed. before: the
        names of the backups it already lists."""
        def may_come(reason):
            note_late(self, "jellystat", before=before)
            return JellystatError(f"jellystat: {reason}")
        known = {log["id"] for log in self._logs("Backup")}

        def pick(now):
            """The first new backup that worked, else the newest new log. Not
            by its time: a log can be dated in the future, from when a clock
            was wrong. One that names a file already listed came with a
            restore made meanwhile."""
            new = [log for log in now if log["id"] not in known and self._made(log) not in before]
            return next((log for log in new if log["success"]), new[-1] if new else None)
        logger.info("jellystat: asking Jellystat to make a backup...")
        queued = self._queue("/Tasks/StartTask", ServerId="backuparr", Task="Backup")
        state, log = self._follow("Backup", pick, _QUEUE_WAIT_S if queued else _UNSURE_WAIT_S)
        if state == _NOT_STARTED and not queued:
            raise may_come("the connection to Jellystat dropped while Backuparr asked for a backup, and Jellystat didn't "
                           "start one: check that it's running, and any proxy in front of it")
        if state == _NOT_STARTED:
            raise may_come(f"Jellystat didn't start the backup within {_QUEUE_WAIT_S // 60} minutes: {_STUCK}")
        if state == _STILL_RUNNING:
            raise may_come(f"Jellystat's backup was still running after {_RUN_WAIT_S // 60} minutes: see its task log "
                           f"({_TASKS_PAGE})")
        if state == _SILENT:
            raise may_come("Jellystat stopped answering while Backuparr waited for its backup: check that it's running")
        if state == _CUT_OFF:
            raise may_come("Jellystat's backup was cut off, as when Jellystat restarts: run it again")
        if state == _FAILED:
            raise JellystatError(f"jellystat: Jellystat couldn't make a backup ({self._reason(log)}): see its task log "
                                 f"({_TASKS_PAGE})")
        name = self._made(log)
        if name is None:
            raise may_come("Jellystat's task log doesn't name the backup it made, so Backuparr can't tell which one it is")
        try:
            after = self._backups()
        except Exception:
            note_copy(self, "jellystat", name)  # it's there, so a later run deletes it
            raise
        gone = sorted(set(before) - {entry["name"] for entry in after})
        if gone:
            logger.info("jellystat: Jellystat keeps its newest 5 backups, so it deleted %s to make room", ", ".join(gone))
        made = next((entry for entry in after if entry["name"] == name), None)
        if made is None:
            raise may_come(f"Jellystat doesn't list {name}, the backup its task log names: see that log ({_TASKS_PAGE})")
        return made

    def _download(self, entry, path):
        with self._request("GET", "/Tasks/DownloadBackup", params={"FileName": entry["name"]}, stream=True,
                           headers={"Accept": "*/*", "Accept-Encoding": "identity"},
                           timeout=(self.timeout, _TRANSFER_S)) as res:
            refused = self._refused(res)
            if refused:
                raise refused
            if res.status_code != 200:
                raise JellystatError(f"jellystat: Jellystat didn't send {entry['name']} (HTTP {res.status_code}"
                                     f"{_said(res)})")
            save_stream(res, path)
        size = os.path.getsize(path)
        if entry["size"] is not None and size != entry["size"]:
            raise JellystatError(f"jellystat: Jellystat sent {size} of {entry['name']}'s {entry['size']} bytes")

    def backup(self, dest_dir):
        os.makedirs(dest_dir, exist_ok=True)
        self._made_version = None
        version = self._ready()
        entry = self._make_backup([entry["name"] for entry in self._backups()])
        note_copy(self, "jellystat", entry["name"], size=entry["size"])
        path = os.path.join(dest_dir, "jellystat.bac")
        self._download(entry, path)
        self._made_version = version
        logger.info("jellystat: downloaded %s (%d bytes)", entry["name"], os.path.getsize(path))
        return path

    # ------------------------------------------------------------ restore --
    def _check_accounts(self, path):
        """Refuses a restore that would leave two accounts with one name."""
        in_backup = _accounts(path)
        names = set(in_backup.values())
        clashes = sorted({row["username"] for row in self._rows("/Api/LocalUsers", "the accounts", pageSize=10000)
                          if row.get("username") in names and row.get("id") not in in_backup})
        if clashes:
            raise _refusal(f"jellystat: Jellystat has its own account named {_short(', '.join(clashes))}, and so does the "
                           "backup. Only one of the two could sign in, so nothing was restored: rename it in Jellystat "
                           "(Settings > Servers & Users), then restore again")

    def _upload(self, path, name):
        """Puts the backup in Jellystat's list. Nothing is restored yet, so
        every failure says so."""
        def unchanged(reason):
            return JellystatError(f"jellystat: {reason}, so nothing was restored")
        body = MultipartFile(path, "file", name, "application/octet-stream")
        over = len(body) > _UPLOAD_LIMIT
        too_large = unchanged("the backup is over the 500 MB Jellystat takes" if over
                              else "the backup is too large for a proxy in front of Jellystat")
        try:
            res = self._request("POST", "/Tasks/UploadBackup", data=body, headers={"Content-Type": body.content_type},
                                timeout=(self.timeout, _TRANSFER_S))
        except requests.RequestException as exc:
            # A refusal over the limit can close the connection mid-upload.
            raise too_large if over and reached_app(exc) else unchanged(
                f"couldn't send the backup to Jellystat ({type(exc).__name__})") from None
        finally:
            body.close()
        refused = self._refused(res)
        if refused:
            raise unchanged(str(refused).removeprefix("jellystat: "))
        if res.status_code == 413:
            raise too_large
        if not res.ok:
            raise unchanged(f"Jellystat refused the backup with HTTP {res.status_code}{_said(res)}")
        if not listed({"name": name, "size": os.path.getsize(path)}, self._backups()):
            raise unchanged("Jellystat didn't list the backup it was sent")

    def _delete_upload(self, name, wait_s):
        """Deletes Backuparr's upload, trying for wait_s. Returns whether
        it's gone from Jellystat's list: a proxy can answer the delete in
        Jellystat's place. False is logged."""
        problem = "still listed"

        def gone():
            nonlocal problem
            try:
                self._request("DELETE", "/Api/Backups", params={"FileName": name})
                return True if all(entry["name"] != name for entry in self._backups()) else None
            except Exception as exc:  # noqa: BLE001 - the restore's own result matters more
                problem = type(exc).__name__
                return None
        if poll_until(gone, wait_s, _POLL_S):
            return True
        logger.warning("jellystat: couldn't delete %s from Jellystat (%s) - delete it there (%s)", name, problem, _BACKUPS_PAGE)
        return False

    def _run_restore(self, name):
        """Has Jellystat restore the uploaded backup. Returns its log. Raises
        JellystatError, saying what state its data is in."""
        def unsure(reason):
            return JellystatError(f"jellystat: {reason}, so Backuparr can't tell whether the backup was restored: check its "
                                  f"task log ({_TASKS_PAGE}), then restore again if it wasn't")
        known = {log["id"] for log in self._logs("Restore")}

        def pick(now):
            """The log that names this file. Its messages are saved a little
            after the log itself, so before that the newest one without a
            file: the restore also brings in the backup's own old logs."""
            named = [log for log in now if _FILE + name in log["messages"]]
            return next(iter(named), None) or next(
                (log for log in reversed(now) if log["id"] not in known and not log["success"]
                 and not any(message.startswith(_FILE) for message in log["messages"])), None)
        try:
            queued = self._queue("/Tasks/RestoreTask", FileName=name)
        except requests.RequestException as exc:
            raise JellystatError(f"jellystat: couldn't reach Jellystat ({type(exc).__name__}), so nothing was "
                                 "restored") from None
        except JellystatError as exc:
            raise JellystatError(f"{exc}, so nothing was restored") from None
        state, log = self._follow("Restore", pick, _QUEUE_WAIT_S if queued else _UNSURE_WAIT_S)
        if log is None:
            # Without its file, a restore still in the queue does nothing. One
            # that started meanwhile is followed to its end.
            if not self._delete_upload(name, _UNSURE_WAIT_S):
                raise JellystatError(f"jellystat: Jellystat hasn't started the restore, and may still do so later: delete "
                                     f"{name} there to stop it ({_BACKUPS_PAGE})")
            state, log = self._follow("Restore", pick, _GRACE_S + 2 * _POLL_S)
        if state == _NOT_STARTED:
            raise JellystatError("jellystat: Jellystat didn't start the restore, so nothing was restored: "
                                 + (_STUCK if queued else "check that it's running, and any proxy in front of it"))
        if state == _STILL_RUNNING:
            raise unsure(f"Jellystat's restore was still running after {_RUN_WAIT_S // 60} minutes")
        if state == _SILENT:
            raise unsure("Jellystat stopped answering during the restore")
        if state == _CUT_OFF:
            raise unsure("Jellystat's restore was cut off, as when Jellystat restarts")
        if state == _FAILED:
            raise JellystatError(f"jellystat: Jellystat couldn't restore the backup ({self._reason(log)}) and undid it, so "
                                 f"its data wasn't changed: see its task log ({_TASKS_PAGE})")
        return log

    def restore_from_file(self, local_path, card_key=None):
        """Restores Jellystat's own backup. card_key: the card's own key, when
        the restore goes to the card's URL. Returns {"key_ok": the card's key
        works afterwards (None when it wasn't checked: another URL),
        "keys_needed": the media servers whose API key has to be entered in
        Jellystat again, as one text, or None}."""
        self._ready()
        self._check_accounts(local_path)
        name = f"backuparr-restore-{datetime.now(timezone.utc):%Y%m%d%H%M%S}-{secrets.token_hex(3)}.bac"
        logger.info("jellystat: sending the backup to Jellystat as %s...", name)
        try:
            self._upload(local_path, name)
            logger.info("jellystat: restoring it - Jellystat adds the backup's data to its own...")
            log = self._run_restore(name)
        finally:
            self._delete_upload(name, _DELETE_S)
        logger.info("jellystat: Jellystat restored the backup")
        keys_needed = next((_short(match.group(1)) for match in map(_KEYS_NEEDED.fullmatch, log["messages"]) if match), None)
        key_ok = None
        if card_key:
            # The backup is restored by now: nothing here may say it failed.
            try:
                key_ok = self._request("GET", "/Api/Backups", key=card_key).status_code == 200
            except Exception as exc:  # noqa: BLE001
                logger.warning("jellystat: couldn't check the saved API key (%s)", type(exc).__name__)
                key_ok = False
        return {"key_ok": key_ok, "keys_needed": keys_needed}
