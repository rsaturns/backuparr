"""Backup/restore driver for Audiobookshelf (#284).

Audiobookshelf 2.26.0 or newer, the first with API keys, makes, lists,
downloads, deletes, takes and applies its own backups over its API, for an
admin's key sent as "Authorization: Bearer" (BackupController, BackupManager
and Backup, the same at v2.39.0 and v3.0.1, a77c777f7921; checked in the lab
on 2.26.0, 2.39.0 and 3.0.1). GET /status, public, gives the version. The
API answers with or without ROUTER_BASE_PATH (/audiobookshelf) in front.
Every request goes through SameHostSession and follows no redirect: one
would turn the POST that makes a backup into a GET.

BACKUP: POST /api/backups answers once the backup is made, with the list, or
with a bare 500: its log says why, often Maximum backup size. Its name is the
server's minute (2026-12-22T0300.audiobookshelf), and it replaces a backup of
the same minute, told by createdAt: that one was Audiobookshelf's own, so
Backuparr's isn't deleted then. The same call deletes Audiobookshelf's oldest
backup past "Number of backups to keep". Backuparr's archive is that file
unchanged: a zip of absdatabase.sqlite, metadata-items/, metadata-authors/
and details (id, key, createdAt and server version, a line each). The copy in
Audiobookshelf is deleted once Backuparr's own backup is confirmed good
(#304, backups.app_copies). Two backups started at once in one minute stop
2.x (its #4572), and one of them fails on 3.x.

RESTORE: POST /api/backups/upload (multipart file) keeps the backup under the
id in its details, over any listed one with that id, so another backup of the
same minute is refused first. GET /api/backups/<id>/apply then swaps the
database and the images in and answers 200 "OK". Its 500s are sent before the
database is replaced. Any other failure is an unhandled rejection that stops
Audiobookshelf without an answer, at whatever step it was (a request from
someone else while the database is closed does it too, #3156): then nobody
can say what was restored. Audiobookshelf reads the secret that signs its
keys only as it starts, so on another install the restored keys work after a
restart. Until then it also takes keys it has used since it started, whether
or not they are in the restored database (models/ApiKey.js keeps them in
memory), so the card's key is first looked for in the backup itself.
"""
import base64
import contextlib
import json
import logging
import os
import re
import shutil
import sqlite3
import tempfile
import zipfile
import zlib
from urllib.parse import quote

import requests

from apps import cert_pin
from apps.base import PROXY_GAVE_UP, AppError, listed, note_copy, note_late, reached_app, save_stream
from apps.multipart import MultipartFile
from apps.servarr import SameHostSession

logger = logging.getLogger(f"backuparr.{__name__}")

MIN_VERSION = (2, 26, 0)  # the first with API keys
_VERSION = re.compile(r"(\d{1,6})\.(\d{1,6})\.(\d{1,6})(?:[-+.][0-9A-Za-z.+-]{1,40})?")
# A backup's id, the server's minute, and createdAt in milliseconds.
_ID = re.compile(r"\d{4}-\d{2}-\d{2}T\d{4}")
_CREATED = re.compile(r"\d{1,16}")
_MAX_DETAILS = 1024 * 1024  # Audiobookshelf refuses a larger one too
# Each wait (#284): Audiobookshelf answers once its backup or restore is done.
_WAIT_S = 60 * 60
# What apply answers when it stopped before replacing the database.
_NOT_APPLIED = ("Invalid backup file", "Failed to extract sqlite db", "Failed to overwrite sqlite db")
_BACKUPS_PAGE = "Settings > Backups in Audiobookshelf"


class AudiobookshelfError(AppError):
    pass


def _refusal(message):
    """An error for an install or key a backup or restore can't use: it answered."""
    error = AudiobookshelfError(message)
    error.refusal = True
    return error


def _cut_off(exc=None, status=None):
    """What cut a request off while Audiobookshelf may still act on it, or
    None when it never got there."""
    if status in PROXY_GAVE_UP:
        return f"a proxy in front of Audiobookshelf gave up waiting (HTTP {status})"
    if isinstance(exc, requests.ReadTimeout):
        return f"Audiobookshelf didn't answer within {_WAIT_S // 60} minutes"
    if exc is not None and reached_app(exc):
        return "the connection to Audiobookshelf dropped"
    return None


def _said(res):
    """Audiobookshelf's own short text for a refusal: " (...)", or ""."""
    text = " ".join(res.text.split())
    return f" ({text[:200]})" if text and "<" not in text else ""


def read_details(path):
    """A backup's details entry: {"id", "created" (ms), "version"}. Raises
    AudiobookshelfError when path isn't an Audiobookshelf backup."""
    try:
        with zipfile.ZipFile(path) as archive:
            info = archive.getinfo("details")
            text = archive.read(info).decode("utf-8", "replace") if info.file_size <= _MAX_DETAILS else ""
    except KeyError:
        raise AudiobookshelfError("audiobookshelf: details is missing from the backup") from None
    except (OSError, zipfile.BadZipFile, EOFError, zlib.error, NotImplementedError) as exc:
        raise AudiobookshelfError(f"audiobookshelf: the backup is damaged or not a zip ({type(exc).__name__})") from None
    lines = [line.strip() for line in text.split("\n")]
    if (len(lines) < 4 or not _ID.fullmatch(lines[0]) or not _CREATED.fullmatch(lines[2])
            or not _VERSION.fullmatch(lines[3])):
        raise AudiobookshelfError("audiobookshelf: details in the backup isn't what Audiobookshelf writes")
    return {"id": lines[0], "created": int(lines[2]), "version": lines[3]}


def holds_key(path, key):
    """Whether an admin's API key works with a backup's data: its id is in the
    backup's database, switched on, for an active admin. None when that can't
    be read. The key is a signed token that names its own id."""
    try:
        payload = key.split(".")[1]
        key_id = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))["keyId"]
        with tempfile.TemporaryDirectory(prefix="database-", dir=os.path.dirname(path)) as tmp:
            database = os.path.join(tmp, "absdatabase.sqlite")
            with zipfile.ZipFile(path) as archive, archive.open("absdatabase.sqlite") as source, open(database, "wb") as f:
                shutil.copyfileobj(source, f)
            with contextlib.closing(sqlite3.connect(f"file:{quote(database)}?mode=ro&immutable=1", uri=True)) as db:
                return db.execute("SELECT 1 FROM apiKeys k JOIN users u ON u.id = k.userId WHERE k.id = ? AND k.isActive "
                                  "AND u.isActive AND u.type IN ('root', 'admin')", (key_id,)).fetchone() is not None
    except (IndexError, KeyError, TypeError, ValueError, OSError, EOFError, NotImplementedError, zlib.error,
            zipfile.BadZipFile, sqlite3.Error) as exc:
        logger.warning("audiobookshelf: couldn't look for the saved API key in the backup (%s)", type(exc).__name__)
        return None


class AudiobookshelfApp:
    def __init__(self, url, api_key, trusted_cert=None, timeout=60):
        self.url = url.rstrip("/")
        self.api_key = api_key
        self.timeout = timeout
        self.session = SameHostSession(self.url)
        self.session.headers.update({"Accept": "application/json"})
        cert_pin.pin(self.session, "audiobookshelf", trusted_cert)
        self._made_version = None

    # ----------------------------------------------------------------- API --
    def _request(self, method, path, key=None, **kwargs):
        headers = {"Authorization": f"Bearer {key or self.api_key}", **kwargs.pop("headers", {})}
        kwargs.setdefault("timeout", self.timeout)
        return self.session.request(method, f"{self.url}/api/backups{path}", headers=headers, allow_redirects=False,
                                    **kwargs)

    @staticmethod
    def _refused(res):
        """The error for an answer that isn't about the request itself (a
        redirect, or the key refused), or None."""
        if res.is_redirect:
            return AudiobookshelfError("audiobookshelf: this URL redirects to another address - enter Audiobookshelf's "
                                       "own (e.g. http://audiobookshelf), with https:// if that's where it leads")
        if res.status_code == 401:
            return AudiobookshelfError("audiobookshelf: the API key was refused - check that it's enabled and hasn't "
                                       "expired, or make a new one (Settings > API Keys in Audiobookshelf)")
        if res.status_code == 403:
            return _refusal("audiobookshelf: the API key's user isn't an admin - use the key of a dedicated admin user")
        return None

    def _call(self, method, path, **kwargs):
        res = self._request(method, path, **kwargs)
        refused = self._refused(res)
        if refused:
            raise refused
        res.raise_for_status()
        return res

    @staticmethod
    def _entries(res):
        """Each backup in an answer's list, in note_copy()'s form: {"name",
        "id", "created", "size"}."""
        try:
            body = res.json()
        except ValueError:
            body = None
        backups = body.get("backups") if isinstance(body, dict) else None
        if not isinstance(backups, list):
            raise AudiobookshelfError("audiobookshelf: the list of backups didn't come back as expected - check the URL")
        return [{"name": b["filename"], "id": b["id"], "created": b.get("createdAt"), "size": b.get("fileSize")}
                for b in backups if isinstance(b, dict) and isinstance(b.get("filename"), str)
                and isinstance(b.get("id"), str) and _ID.fullmatch(b["id"])]

    def _backups(self):
        return self._entries(self._call("GET", ""))

    def _version(self):
        """Audiobookshelf's version from GET /status, which is public (the
        key isn't sent). Checks it's 2.26.0 or newer."""
        res = self.session.get(f"{self.url}/status", timeout=self.timeout, allow_redirects=False)
        if res.is_redirect:
            raise self._refused(res)
        try:
            status = res.json() if res.ok else None
        except ValueError:
            status = None
        ours = isinstance(status, dict) and status.get("app") == "audiobookshelf"
        version = status.get("serverVersion") if ours else None
        match = _VERSION.fullmatch(version) if isinstance(version, str) else None
        if match is None:
            raise AudiobookshelfError("audiobookshelf: no Audiobookshelf at this URL - check it "
                                      "(e.g. http://audiobookshelf)")
        if tuple(int(part) for part in match.groups()) < MIN_VERSION:
            raise _refusal(f"audiobookshelf: Audiobookshelf {version} is too old - update it to 2.26.0 or newer")
        return version

    def app_version(self):
        """The version in the backup this run made, else Audiobookshelf's own."""
        return self._made_version or self._version()

    def test_connection(self):
        version = self._version()
        count = len(self._backups())
        return (f"audiobookshelf {version} reachable, the API key is an admin's, {count} backup"
                f"{'' if count == 1 else 's'} in Audiobookshelf")

    def check_restore_target(self):
        """The Restore tab's check, after the version check: the key this
        restore uses is an admin's. A new install doesn't know the card's."""
        if self._request("GET", "").status_code == 401:
            raise AudiobookshelfError("audiobookshelf: Audiobookshelf refused the API key - for a new install, make an "
                                      "admin user's key on it and enter that under Restore to a different target")
        self._backups()

    # --------------------------------------------------------- app copies --
    def copy_place(self):
        return self.url

    def copy_present(self, copy):
        return listed(copy, self._backups())

    def copies_now(self):
        return self._backups()

    def delete_copy(self, copy):
        # One of its own made in the same minute since took the file's place.
        if not listed(copy, self._backups()):
            raise AudiobookshelfError(f"audiobookshelf: Audiobookshelf no longer lists {copy['name']} as Backuparr's "
                                      "backup, so it's left as it is")
        # It answers 200 with the list, also when it couldn't delete the file.
        if listed(copy, self._entries(self._call("DELETE", f"/{copy['id']}"))):
            raise AudiobookshelfError("audiobookshelf: Audiobookshelf couldn't delete it: see its log")

    # ------------------------------------------------------------- backup --
    def _make_backup(self, before):
        """Has Audiobookshelf make a backup. Returns it as listed, and
        whether it replaced one listed in before, which is never Backuparr's
        to delete."""
        def cut_off(cause):
            note_late(self, "audiobookshelf", before=[entry["name"] for entry in before.values()])
            return AudiobookshelfError(f"audiobookshelf: {cause}, so it may still be making the backup: check that "
                                       "Audiobookshelf is running, and its log")
        logger.info("audiobookshelf: asking Audiobookshelf to make a backup...")
        try:
            res = self._request("POST", "", timeout=(self.timeout, _WAIT_S))
        except requests.RequestException as exc:
            cause = _cut_off(exc)
            if cause:
                raise cut_off(cause) from None
            raise
        if res.status_code in PROXY_GAVE_UP:
            raise cut_off(_cut_off(status=res.status_code))
        refused = self._refused(res)
        if refused:
            raise refused
        if res.status_code == 500:
            raise AudiobookshelfError("audiobookshelf: Audiobookshelf couldn't make a backup: see its log, or raise "
                                      "Maximum backup size in Settings > Backups.")
        res.raise_for_status()
        after = self._entries(res)
        gone = sorted(entry["name"] for entry in before.values() if entry["id"] not in {e["id"] for e in after})
        if gone:
            logger.warning("audiobookshelf: Audiobookshelf deleted %s to make room for this backup - raise its Number of "
                           "backups to keep by one (%s)", ", ".join(gone), _BACKUPS_PAGE)
        made = [entry for entry in after
                if entry["id"] not in before or entry["created"] != before[entry["id"]]["created"]]
        if not made:
            raise AudiobookshelfError("audiobookshelf: Audiobookshelf didn't list a new backup: see its log")
        if len(made) > 1:
            raise AudiobookshelfError("audiobookshelf: Audiobookshelf made another backup during this run, and Backuparr "
                                      f"can't tell which is its own ({', '.join(sorted(e['name'] for e in made))}): "
                                      "run it again")
        return made[0], made[0]["id"] in before

    def _download(self, entry, path):
        with self._request("GET", f"/{entry['id']}/download", stream=True,
                           headers={"Accept": "*/*", "Accept-Encoding": "identity"},
                           timeout=(self.timeout, _WAIT_S)) as res:
            refused = self._refused(res)
            if refused:
                raise refused
            if res.status_code == 204:
                raise AudiobookshelfError("audiobookshelf: Audiobookshelf hands its downloads to a proxy (USE_X_ACCEL): "
                                          "use the proxy's URL.")
            if res.status_code != 200:
                raise AudiobookshelfError(f"audiobookshelf: Audiobookshelf didn't send {entry['name']} "
                                          f"(HTTP {res.status_code}): see its log")
            save_stream(res, path)

    def backup(self, dest_dir):
        os.makedirs(dest_dir, exist_ok=True)
        self._made_version = None
        self._version()
        entry, replaced = self._make_backup({entry["id"]: entry for entry in self._backups()})
        if replaced:
            logger.warning("audiobookshelf: this backup replaced %s, already there from the same minute, so Backuparr "
                           "leaves it in Audiobookshelf", entry["name"])
        else:
            note_copy(self, "audiobookshelf", entry["name"], id=entry["id"], created=entry["created"],
                      size=entry["size"])
        path = os.path.join(dest_dir, "audiobookshelf.zip")
        self._download(entry, path)
        self._made_version = read_details(path)["version"]
        logger.info("audiobookshelf: downloaded %s (%d bytes)", entry["name"], os.path.getsize(path))
        return path

    # ------------------------------------------------------------ restore --
    @staticmethod
    def restore_notices(_details):
        """What the Restore tab says before a restore: a request from anyone
        else while the database is closed stops Audiobookshelf (#3156)."""
        return ["Close Audiobookshelf's web pages and apps first: using it during the restore can stop it partway."]

    def _upload(self, path, details):
        """Puts the backup in Audiobookshelf's own list. Nothing is restored
        yet, so every failure says so."""
        def unchanged(reason):
            return AudiobookshelfError(f"audiobookshelf: {reason}, so nothing was restored")
        body = MultipartFile(path, "file", f"{details['id']}.audiobookshelf", "application/octet-stream")
        try:
            res = self._request("POST", "/upload", data=body, headers={"Content-Type": body.content_type},
                                timeout=(self.timeout, _WAIT_S))
        except requests.RequestException as exc:
            raise unchanged(f"couldn't send the backup to Audiobookshelf ({type(exc).__name__})") from None
        finally:
            body.close()
        refused = self._refused(res)
        if refused:
            raise unchanged(str(refused).removeprefix("audiobookshelf: "))
        if res.status_code == 413:
            raise AudiobookshelfError("audiobookshelf: the backup is too large for a proxy in front of Audiobookshelf, so "
                                      "nothing was restored: raise the proxy's limit, or use Audiobookshelf's own "
                                      "address")
        if not res.ok:
            raise unchanged(f"Audiobookshelf refused the backup with HTTP {res.status_code}{_said(res)}")
        if not any(entry["id"] == details["id"] and entry["created"] == details["created"]
                   for entry in self._entries(res)):
            raise unchanged("Audiobookshelf didn't list the backup it was sent")

    def _apply(self, backup_id):
        """Has Audiobookshelf restore a backup it lists. Raises
        AudiobookshelfError, saying what state it may be in."""
        def unsure(reason):
            return AudiobookshelfError(
                f"audiobookshelf: {reason}, so it may have its old data, the backup's or only part of it: check that "
                "it's running, and its log, then restore again while nobody uses it")
        try:
            res = self._request("GET", f"/{backup_id}/apply", timeout=(self.timeout, _WAIT_S))
        except requests.RequestException as exc:
            cause = _cut_off(exc)
            if cause:
                raise unsure(f"{cause} during the restore") from None
            raise AudiobookshelfError(f"audiobookshelf: couldn't reach Audiobookshelf ({type(exc).__name__}), so "
                                      "nothing was restored") from None
        if res.status_code == 200 and res.text.strip() == "OK":
            return
        if res.status_code in PROXY_GAVE_UP:
            raise unsure(_cut_off(status=res.status_code))
        refused = self._refused(res)
        if refused:
            raise AudiobookshelfError(f"{refused}. Nothing was restored")
        if res.status_code == 404 or res.text.startswith(_NOT_APPLIED):
            raise AudiobookshelfError("audiobookshelf: Audiobookshelf couldn't restore the backup"
                                      f"{_said(res)}, so its data wasn't changed: see its log")
        raise unsure(f"Audiobookshelf didn't say it restored the backup (HTTP {res.status_code})")

    def restore_from_file(self, local_path, card_key=None):
        """Restores Audiobookshelf's own backup. card_key: the card's own
        key, when the restore goes to the card's URL. Returns {"uploaded":
        the name it has in Audiobookshelf's list, where it stays, "key_ok":
        the card's key works afterwards (None when it wasn't checked: another
        URL), "key_lost": it won't once Audiobookshelf restarts, as the
        restored data doesn't have it}."""
        details = read_details(local_path)
        name = f"{details['id']}.audiobookshelf"
        # Its upload takes the place of a file with that name, and of a listed
        # backup with that id: they differ when someone renamed a file.
        if any(name == entry["name"] or details["id"] == entry["id"] for entry in self._backups()
               if (entry["id"], entry["created"]) != (details["id"], details["created"])):
            raise _refusal(f"audiobookshelf: Audiobookshelf has another backup named {name}, which this one would "
                           f"replace, so nothing was restored: delete it in {_BACKUPS_PAGE}, then restore again")
        logger.info("audiobookshelf: sending the backup to Audiobookshelf, which keeps it in its own backups as %s...",
                    name)
        self._upload(local_path, details)
        logger.info("audiobookshelf: restoring it - Audiobookshelf replaces its database with the backup's...")
        self._apply(details["id"])
        logger.info("audiobookshelf: Audiobookshelf restored the backup")
        key_ok, key_lost = None, False
        if card_key:
            # The backup is restored by now: nothing here may say it failed.
            try:
                key_lost = holds_key(local_path, card_key) is False
                key_ok = not key_lost and self._request("GET", "", key=card_key).status_code == 200
            except Exception as exc:  # noqa: BLE001
                logger.warning("audiobookshelf: couldn't check the saved API key (%s)", type(exc).__name__)
                key_ok = False
        return {"uploaded": name, "key_ok": key_ok, "key_lost": key_lost}
