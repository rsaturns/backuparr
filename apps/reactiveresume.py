"""Backup driver for Reactive Resume (#270): one account per card, over its API.

Reactive Resume (https://github.com/reactive-resume/reactive-resume, read at
v6.1.2, tag commit eaef632040c2) has no backup API for the whole server: its
Docker guide backs up PostgreSQL with pg_dump, the uploads folder and the
.env. What its API offers is one account's export:

- GET /api/openapi/auth/account/export?includeUploads=true (exportAccountData,
  packages/api/src/features/auth/router.ts) returns the account's profile,
  resumes, cover letters, version histories, applications, Career data,
  feedback and AI content reports, plus the uploaded files those records
  point to, as base64: at most 500 files, 8 MiB each and 16 MiB in all
  (accountBackupLimits, packages/utils/src/account-zip.ts). Files it leaves
  out are listed with a reason. Password hashes, tokens and API keys are
  never in it. Uploads first came in 6.1.0 (#3861): Backuparr's minimum.
- The web UI's Export everything zip is built from that same response in the
  browser (buildAccountZip, account-zip.ts). Backuparr builds the same layout
  with the same limits (64 MiB before compression, 50,000 entries), so
  Reactive Resume's own restore steps apply: each resume or letter is
  imported from its JSON file as a new document. Backuparr adds
  backuparr-reactiveresume.json, which names the version.

The API key goes in x-api-key, only to the card's host (SameHostSession). A
Read only key is enough: every GET route needs only "read"
(requiredPermission, packages/api/src/context.ts). GET
/api/openapi/auth/api-keys lists the account's keys with their first six
characters, access and expiry, never the secret: Test connection finds the
card's key there to show its expiry and to note one with more access than
Backuparr needs, and each backup warns in the key's last 7 days. An expired
key gets the same 401 as a deleted or mistyped one, so the expiry seen last
is remembered while Backuparr runs, to name it then.

The version comes from GET /api/health, which needs no key (and answers 503,
still with the version, when its database or storage isn't working).
Requests are limited to 60 a minute per account (accountRateLimit) for the
profile, the key list and the export, and 1000 an hour per key.
"""
import base64
import binascii
import hashlib
import json
import logging
import os
import re
import threading
import unicodedata
import zipfile
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

import requests

from apps import cert_pin
from apps.base import AppError
from apps.servarr import SameHostSession

logger = logging.getLogger(f"backuparr.{__name__}")

MIN_VERSION = (6, 1, 0)
MANIFEST = "backuparr-reactiveresume.json"
VERSION_FIELD = "reactiveresume_version"

_MIB = 1024 * 1024
# Export everything's limits (accountBackupLimits in account-zip.ts).
FILE_BYTES = 8 * _MIB
UPLOAD_BYTES = 16 * _MIB
MAX_FILES = 500
ARCHIVE_BYTES = 64 * _MIB
ARCHIVE_ENTRIES = 50_000
LIMITS = {"fileBytes": FILE_BYTES, "uploadBytes": UPLOAD_BYTES, "files": MAX_FILES,
          "archiveBytes": ARCHIVE_BYTES, "archiveEntries": ARCHIVE_ENTRIES}
_MAX_BASE64 = -(-FILE_BYTES // 3) * 4
# The largest export whose zip can be within the limits: every record is in
# the zip at least once, indented (so larger), and the uploads' base64 is 4/3
# of their bytes. A larger export is refused before it's parsed, which keeps
# the memory a run takes to about four to six times this (a real 54 MB
# export peaked at 227 MiB; small records take more than uploads' base64).
MAX_RESPONSE = ARCHIVE_BYTES + UPLOAD_BYTES // 3 + 2 * _MIB
# Building the export reads every uploaded file from Reactive Resume's
# storage before it answers: padded for a Pi with a slow disk or bucket.
EXPORT_TIMEOUT = 30 * 60
WARN_DAYS = 7

_VERSION = re.compile(r"(\d+)\.(\d+)\.(\d+)[0-9A-Za-z.+-]{0,40}", re.ASCII)
_USER_ID = re.compile(r"[A-Za-z0-9_-]+", re.ASCII)
_KEY_PART = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9._-]*", re.ASCII)
# A field of the export this Backuparr doesn't know yet: saved as its own file.
_EXTRA_FIELD = re.compile(r"[a-z][A-Za-z0-9]{0,63}", re.ASCII)
# Top-level files of the zip: an unknown field named like one goes in extra/.
_FIXED_FILES = {"account.json", "applications.json", "application-stages.json", "career.json",
                "application-profile.json", "document-versions.json", "feedback.json", "ai-content-reports.json",
                "upload-manifest.json"}
_KNOWN_FIELDS = {"exportedAt", "user", "applications", "applicationPipeline", "career", "applicationProfile",
                 "documentVersions", "feedback", "aiContentReports", "resumes", "coverLetters", "uploads"}
_SKIP_REASONS = {
    "unavailable": "missing or unreadable in Reactive Resume's storage",
    "file-limit": "over 8 MiB",
    "total-limit": "past the 16 MiB of uploads an export holds",
    "count-limit": "past the 500 files an export holds",
    "outside-account": "outside the account",
    "external-reference": "on another website",
    "not-live-attachment": "from deleted Career conversations",
}
# Skipped references that aren't files of this account.
_NOT_HELD = {"outside-account", "external-reference", "not-live-attachment"}
_COVERAGE = ("Files referenced by exported records. External URLs and unreferenced/deleted files are not "
             "fetched.")
_KEY_FIX = ("make a new Read only key in Reactive Resume (Settings > Developer > API keys) and save it in Backuparr's "
            "Settings")
_TOO_LARGE = ("reactiveresume: the account is larger than Reactive Resume's own Export everything allows (64 MiB "
              "before compression, or 50,000 files), so it can't be backed up this way - see the docs")
# Reactive Resume never sends more: a newer one with higher limits would.
_UPLOADS_PAST_LIMITS = ("reactiveresume: Reactive Resume's export has uploaded files past the limits this Backuparr "
                        "knows (8 MiB a file, 16 MiB and 500 files in all) - update Backuparr")

# The expiry date of each key seen, by URL and key (a hash): the date an
# expired key's 401 is named with. Kept while Backuparr runs.
_EXPIRY = {}
_EXPIRY_LOCK = threading.Lock()


class ReactiveResumeError(AppError):
    pass


def version_tuple(text):
    match = _VERSION.fullmatch(text or "")
    return tuple(int(part) for part in match.groups()) if match else None


def is_upload_key(key, user_id):
    """isAccountUploadKey: a storage path of this account only, whose parts
    can't leave the zip's root."""
    return (isinstance(key, str) and isinstance(user_id, str) and bool(_USER_ID.fullmatch(user_id))
            and key.startswith(f"uploads/{user_id}/")
            and all(_KEY_PART.fullmatch(part) for part in key.split("/")))


def _component(value):
    """encodeURIComponent, with dots encoded too: one path part, never . or .."""
    return quote(value, safe="-_.!~*'()").replace(".", "%2E")


# Letters slugify spells out rather than dropping their marks: German's, and
# those with no ASCII decomposition.
_SPELLED = str.maketrans({"ä": "ae", "Ä": "Ae", "ö": "oe", "Ö": "Oe", "ü": "ue", "Ü": "Ue", "ß": "ss", "æ": "ae", "Æ": "AE", "ø": "o", "Ø": "O", "œ": "oe", "Œ": "OE", "đ": "d",
                          "Đ": "D", "ł": "l", "Ł": "L", "þ": "th", "Þ": "TH", "&": " and "})


def _slug(name):
    """Close to Reactive Resume's slugify: lowercase ASCII words joined by
    dashes. Names in other scripts get "document" where it picks random
    words; either way the id after it keeps the file apart."""
    text = unicodedata.normalize("NFKD", name.translate(_SPELLED)).encode("ascii", "ignore").decode("ascii")
    slug = re.sub(r"[^A-Za-z0-9]+", "-", text).strip("-").lower()[:100].strip("-")
    return slug or ("document" if name.strip() else "")


def _file_name(name, ident):
    return f"{_slug(name)}-{_component(ident)}.json"


def _extra_file(field):
    """Where a field of the export this Backuparr doesn't know is kept: its
    name in kebab case, or under extra/ when that's a name the zip already
    uses or one starting with backuparr (Backuparr's own files)."""
    name = re.sub(r"[A-Z]", lambda m: "-" + m.group(0).lower(), field) + ".json"
    return f"extra/{name}" if name in _FIXED_FILES or name.startswith("backuparr") else name


def _json_bytes(value):
    """JSON.stringify(value, null, 2) plus a newline, as Export everything
    writes each file."""
    text = json.dumps(value, indent=2, ensure_ascii=False) + "\n"
    try:
        return text.encode("utf-8")
    except UnicodeEncodeError:
        # A lone surrogate, which JSON.stringify writes as an escape.
        return (json.dumps(value, indent=2) + "\n").encode("ascii")


def _no_constants(name):
    raise ValueError(f"{name} isn't JSON")


def _present(value):
    """JavaScript's truthiness, which Export everything tests optional parts
    with: an empty object or list still counts."""
    return isinstance(value, (dict, list)) or bool(value)


def _now():
    return datetime.now(timezone.utc)


def _local_date(moment):
    return moment.astimezone().strftime("%Y-%m-%d")


def _parse_time(value):
    if not isinstance(value, str):
        return None
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


class _Archive:
    """The zip being written, counted as Export everything counts it."""

    def __init__(self, zf):
        self.zf = zf
        self.total = 0
        self.entries = 0
        # Backuparr's manifest, written last and not counted, is taken too.
        self.names = {MANIFEST}

    def add(self, path, data):
        if path in self.names:
            raise ReactiveResumeError(f"reactiveresume: Reactive Resume's export names {path} twice, so it isn't "
                                      "backed up")
        self.entries += 1
        if self.total + len(data) > ARCHIVE_BYTES or self.entries > ARCHIVE_ENTRIES:
            raise ReactiveResumeError(_TOO_LARGE)
        self.total += len(data)
        self.names.add(path)
        self.zf.writestr(path, data, compress_type=zipfile.ZIP_DEFLATED)

    def add_json(self, path, value):
        self.add(path, _json_bytes(value))


def _documents(data, field, what):
    items = data.get(field)
    if not isinstance(items, list) or not all(
            isinstance(item, dict) and isinstance(item.get("id"), str) and isinstance(item.get("name"), str)
            for item in items):
        raise ReactiveResumeError(f"reactiveresume: Reactive Resume's export has no list of {what} Backuparr can "
                                  "read, so it isn't backed up")
    return items


def _versions(data):
    versions = data.get("documentVersions")
    if versions is None:
        return None
    ok = isinstance(versions, dict)
    for field, owner in (("resumes", "resumeId"), ("letters", "coverLetterId")):
        items = versions.get(field) if ok else None
        ok = ok and isinstance(items, list) and all(
            isinstance(item, dict) and isinstance(item.get("id"), str) and isinstance(item.get(owner), str)
            for item in items)
    if not ok:
        raise ReactiveResumeError("reactiveresume: Reactive Resume's export has version histories Backuparr can't "
                                  "read, so it isn't backed up")
    return versions


def _uploads(data):
    uploads = data.get("uploads")
    if uploads is None:
        raise ReactiveResumeError("reactiveresume: Reactive Resume's export has no uploaded files - update Reactive "
                                  "Resume to 6.1.0 or newer")
    files = uploads.get("files") if isinstance(uploads, dict) else None
    skipped = uploads.get("skipped") if isinstance(uploads, dict) else None
    if not (isinstance(files, list) and isinstance(skipped, list)
            and all(isinstance(f, dict) and isinstance(f.get("key"), str) and isinstance(f.get("base64"), str)
                    for f in files)
            and all(isinstance(s, dict) and isinstance(s.get("key"), str) and isinstance(s.get("reason"), str)
                    for s in skipped)):
        raise ReactiveResumeError("reactiveresume: Reactive Resume's export has uploaded files Backuparr can't "
                                  "read, so it isn't backed up")
    return files, skipped


def build_zip(data, path, version):
    """Writes the export (the API's parsed answer) to path as Export
    everything's zip - its files, order and limits - plus Backuparr's
    manifest. Returns (included, skipped) uploads."""
    if not isinstance(data, dict) or not isinstance(data.get("user"), dict):
        raise ReactiveResumeError("reactiveresume: Reactive Resume's export has no account in it, so it isn't "
                                  "backed up")
    user_id = data["user"].get("id")
    resumes = _documents(data, "resumes", "resumes")
    letters = _documents(data, "coverLetters", "cover letters")
    versions = _versions(data)
    files, skipped = _uploads(data)
    extra = sorted(field for field in data if field not in _KNOWN_FIELDS)
    unusable = [field for field in extra if not _EXTRA_FIELD.fullmatch(field)]
    if unusable:
        raise ReactiveResumeError("reactiveresume: Reactive Resume's export has a part Backuparr can't name a file "
                                  "for, so it isn't backed up")
    included = []
    try:
        with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            archive = _Archive(zf)
            archive.add_json("account.json", {"exportedAt": data.get("exportedAt"), "user": data["user"]})
            archive.add_json("applications.json", data.get("applications"))
            if _present(data.get("applicationPipeline")):
                archive.add_json("application-stages.json", data["applicationPipeline"])
            archive.add_json("career.json", data.get("career"))
            if _present(data.get("applicationProfile")):
                archive.add_json("application-profile.json", data["applicationProfile"])
            if versions:
                archive.add_json("document-versions.json", versions)
            if _present(data.get("feedback")):
                archive.add_json("feedback.json", data["feedback"])
            archive.add_json("ai-content-reports.json", data.get("aiContentReports"))
            for resume in resumes:
                archive.add_json(f"resumes/{_file_name(resume['name'], resume['id'])}", resume)
            for letter in letters:
                archive.add_json(f"letters/{_file_name(letter['name'], letter['id'])}",
                                 {**letter, "format": "reactive-resume-cover-letter", "version": 1})
            for version_ in (versions or {}).get("resumes", []):
                archive.add_json(f"versions/resumes/{_component(version_['resumeId'])}/"
                                 f"{_component(version_['id'])}.json", version_)
            for version_ in (versions or {}).get("letters", []):
                archive.add_json(f"versions/letters/{_component(version_['coverLetterId'])}/"
                                 f"{_component(version_['id'])}.json", version_)
            total = 0
            for upload in files:
                key = upload["key"]
                if not is_upload_key(key, user_id) or key in archive.names:
                    raise ReactiveResumeError("reactiveresume: Reactive Resume's export has an uploaded file from "
                                              "outside the account, so it isn't backed up")
                if len(upload["base64"]) > _MAX_BASE64:
                    raise ReactiveResumeError(_UPLOADS_PAST_LIMITS)
                try:
                    content = base64.b64decode(upload["base64"], validate=True)
                except (binascii.Error, ValueError):
                    raise ReactiveResumeError("reactiveresume: an uploaded file in Reactive Resume's export isn't "
                                              "readable, so it isn't backed up") from None
                total += len(content)
                if len(content) > FILE_BYTES or total > UPLOAD_BYTES or len(included) >= MAX_FILES:
                    raise ReactiveResumeError(_UPLOADS_PAST_LIMITS)
                archive.add(key, content)
                included.append({"key": key, "path": key, "bytes": len(content)})
            archive.add_json("upload-manifest.json", {
                "format": 1, "exportedAt": data.get("exportedAt"), "limits": LIMITS, "included": included,
                "skipped": skipped, "coverage": _COVERAGE})
            for field in extra:
                archive.add_json(_extra_file(field), data[field])
            # Backuparr's own file, outside Export everything's count.
            zf.writestr(MANIFEST, json.dumps({VERSION_FIELD: version, "exported_at": data.get("exportedAt")},
                                             indent=1) + "\n")
    except UnicodeEncodeError:
        # A document id that isn't text encodeURIComponent takes.
        raise ReactiveResumeError("reactiveresume: Reactive Resume's export has a document id Backuparr can't name "
                                  "a file for, so it isn't backed up") from None
    if extra:
        logger.info("reactiveresume: the export also has %s, saved as %s", ", ".join(extra),
                    ", ".join(_extra_file(field) for field in extra))
    return included, skipped


def _skipped_line(items, one, many):
    counts = {}
    for item in items:
        reason = _SKIP_REASONS.get(item.get("reason"), "for another reason")
        counts[reason] = counts.get(reason, 0) + 1
    parts = "; ".join(f"{count} {reason}" for reason, count in counts.items())
    noun = f"{one} isn't" if len(items) == 1 else f"{many} aren't"
    return f"reactiveresume: {len(items)} {noun} in this backup ({parts}): upload-manifest.json in it lists them"


def describe_skipped(skipped):
    """(warning, note) for the uploaded files the export left out, each a
    run-log line or None. A file Reactive Resume holds but left out (over the
    limits, or missing from its storage) is a warning; a reference that isn't
    one of this account's files (on another website or account, or a deleted
    conversation's attachment) only a note, as no run could include it."""
    held = [item for item in skipped if item.get("reason") not in _NOT_HELD]
    referenced = [item for item in skipped if item.get("reason") in _NOT_HELD]
    return (_skipped_line(held, "uploaded file", "uploaded files") if held else None,
            _skipped_line(referenced, "file the records point to", "files the records point to") if referenced
            else None)


def check_backup(path):
    """The pre-upload check of Backuparr's zip (archive_check): whole, with
    the account, Backuparr's manifest naming a version, every resume and
    letter readable JSON, and every upload the manifest lists, at its size."""
    try:
        with zipfile.ZipFile(path) as zf:
            bad = zf.testzip()
            if bad:
                raise ReactiveResumeError(f"reactiveresume: {bad} in it is damaged")
            listed = [info.filename for info in zf.infolist()]
            if len(listed) != len(set(listed)):
                raise ReactiveResumeError("reactiveresume: it has a file named twice")
            infos = {info.filename: info for info in zf.infolist() if not info.is_dir()}
            for name in infos:
                if name.startswith("/") or "\\" in name or any(part in ("", ".", "..") for part in name.split("/")):
                    raise ReactiveResumeError(f"reactiveresume: it has a file named {name[:80]!r}")
            counted = [info for name, info in infos.items() if name != MANIFEST]
            if len(counted) > ARCHIVE_ENTRIES or sum(info.file_size for info in counted) > ARCHIVE_BYTES:
                raise ReactiveResumeError("reactiveresume: it's larger than Export everything allows")

            def read_json(name):
                if name not in infos:
                    raise ReactiveResumeError(f"reactiveresume: {name} is missing from it")
                try:
                    return json.loads(zf.read(name), parse_constant=_no_constants)
                except ValueError:
                    raise ReactiveResumeError(f"reactiveresume: {name} in it isn't valid JSON") from None

            manifest = read_json(MANIFEST)
            if not isinstance(manifest, dict) or not version_tuple(manifest.get(VERSION_FIELD)):
                raise ReactiveResumeError(f"reactiveresume: {MANIFEST} in it names no version")
            account = read_json("account.json")
            user = account.get("user") if isinstance(account, dict) else None
            if not isinstance(user, dict) or not isinstance(user.get("id"), str):
                raise ReactiveResumeError("reactiveresume: account.json in it names no account")
            for name in infos:
                if name.startswith(("resumes/", "letters/")):
                    if not name.endswith(".json") or not isinstance(read_json(name), dict):
                        raise ReactiveResumeError(f"reactiveresume: {name} in it isn't a document")
            uploads = read_json("upload-manifest.json")
            included = uploads.get("included") if isinstance(uploads, dict) else None
            if not isinstance(included, list):
                raise ReactiveResumeError("reactiveresume: upload-manifest.json in it lists no files")
            for item in included:
                key = item.get("path") if isinstance(item, dict) else None
                if not is_upload_key(key, user["id"]) or key not in infos:
                    raise ReactiveResumeError("reactiveresume: an uploaded file upload-manifest.json lists is "
                                              "missing from it")
                if infos[key].file_size != item.get("bytes"):
                    raise ReactiveResumeError(f"reactiveresume: {key} in it isn't the size upload-manifest.json "
                                              "says")
    except zipfile.BadZipFile:
        raise ReactiveResumeError("reactiveresume: it isn't a whole zip") from None


class ReactiveResumeApp:
    def __init__(self, url, api_key, trusted_cert=None, timeout=30):
        self.url = url.rstrip("/")
        self.api_key = api_key
        self.timeout = timeout
        self.session = SameHostSession(self.url)
        cert_pin.pin(self.session, "reactiveresume", trusted_cert)
        self._version = None

    # ----------------------------------------------------------------- API --
    def _api(self, path, timeout=None, **kwargs):
        return self.session.get(f"{self.url}/api/openapi{path}", headers={"x-api-key": self.api_key},
                                timeout=timeout or self.timeout, **kwargs)

    def _remembered(self):
        return hashlib.sha256(f"{self.url}\0{self.api_key}".encode("utf-8", "surrogatepass")).hexdigest()

    def _refused(self, res):
        """The ReactiveResumeError for an answer that isn't the data, or None.
        Reactive Resume's own text is never shown: only what it means."""
        if res.status_code in (401, 403) and "database" in self._unhealthy():
            # Reactive Resume answers 401 when it can't look the key up.
            return ReactiveResumeError("reactiveresume: Reactive Resume says its database isn't working, so it can't "
                                       "check the API key - check its log")
        if res.status_code == 401:
            with _EXPIRY_LOCK:
                expires = _EXPIRY.get(self._remembered())
            if expires and expires <= _now():
                return ReactiveResumeError(f"reactiveresume: the API key expired on {_local_date(expires)} - "
                                           f"{_KEY_FIX}")
            return ReactiveResumeError("reactiveresume: the API key was refused - it expired, was deleted or was "
                                       f"mistyped: {_KEY_FIX}")
        if res.status_code == 403:
            return ReactiveResumeError(f"reactiveresume: the API key was refused access - {_KEY_FIX}")
        if res.status_code == 429:
            return ReactiveResumeError("reactiveresume: Reactive Resume is limiting Backuparr's requests - try again "
                                       "in a minute")
        if res.status_code == 404:
            return ReactiveResumeError("reactiveresume: no Reactive Resume API at this URL - check it, and that "
                                       "Reactive Resume is 6.1.0 or newer")
        if not res.ok:
            return ReactiveResumeError(f"reactiveresume: Reactive Resume answered HTTP {res.status_code} - check its "
                                       "log")
        return None

    def _health(self):
        res = self.session.get(f"{self.url}/api/health", timeout=self.timeout)
        try:
            data = res.json()
        except ValueError:
            data = None
        if not isinstance(data, dict) or data.get("service") != "reactive-resume":
            if isinstance(data, dict) and "status" in data:
                raise ReactiveResumeError("reactiveresume: no Reactive Resume 6.1.0 or newer at this URL - check it, "
                                          "and update Reactive Resume if it's older")
            raise ReactiveResumeError("reactiveresume: no Reactive Resume at this URL - check it (e.g. "
                                      "http://reactive-resume:3000)")
        version = data.get("version")
        parsed = version_tuple(version) if isinstance(version, str) else None
        if not parsed:
            raise ReactiveResumeError("reactiveresume: Reactive Resume doesn't say its version - update it to 6.1.0 "
                                      "or newer")
        if parsed < MIN_VERSION:
            raise ReactiveResumeError(f"reactiveresume: Reactive Resume {version} is too old - update it to 6.1.0 or "
                                      "newer")
        return version, data

    def installed_version(self):
        return self._health()[0]

    def _unhealthy(self):
        """The parts /api/health says aren't working (database, storage,
        redis); none when it can't be read. Asked only once something has gone
        wrong, as its own checks give the database 1.5 s."""
        try:
            data = self.session.get(f"{self.url}/api/health", timeout=self.timeout).json()
        except (requests.RequestException, ValueError):
            return []
        if not isinstance(data, dict):
            return []
        return [part for part in ("database", "storage", "redis")
                if isinstance(data.get(part), dict) and data[part].get("status") == "unhealthy"]

    def app_version(self):
        """The version of the export just made, read before it; before a
        backup, Reactive Resume's own."""
        return self._version or self.installed_version()

    def _key(self):
        """(expires, more_access) of the card's key in the account's key
        list: expires a datetime, or None for never or when it can't tell;
        more_access True when the key can also write or delete. Matched by
        its first six characters; keys that match but differ say nothing."""
        try:
            res = self._api("/auth/api-keys")
            keys = res.json().get("apiKeys") if res.ok else None
        except (requests.RequestException, ValueError, AttributeError):
            return None, False
        start = self.api_key[:6]
        if not isinstance(keys, list) or len(start) != 6:
            return None, False
        matches = [key for key in keys if isinstance(key, dict) and key.get("start") == start]
        if not matches:
            return None, False
        expiries = {str(key.get("expiresAt")) if key.get("expiresAt") is not None else None for key in matches}
        expires = _parse_time(next(iter(expiries))) if len(expiries) == 1 else None
        if len(expiries) == 1:
            with _EXPIRY_LOCK:
                if expires:
                    _EXPIRY[self._remembered()] = expires
                else:
                    _EXPIRY.pop(self._remembered(), None)
        access = set()
        for key in matches:
            permissions = key.get("permissions")
            if permissions is None:
                # A key made before Reactive Resume 6 has none, which it
                # reads as full access (context.ts).
                access.add(True)
                continue
            api = permissions.get("api") if isinstance(permissions, dict) else None
            access.add(any(scope != "read" for scope in api) if isinstance(api, list) else None)
        return expires, access == {True}

    def test_connection(self):
        version, health = self._health()
        res = self._api("/auth/profile")
        refused = self._refused(res)
        if refused:
            raise refused
        try:
            profile = res.json()
        except ValueError:
            profile = None
        if not isinstance(profile, dict) or not isinstance(profile.get("id"), str):
            raise ReactiveResumeError("reactiveresume: no Reactive Resume API at this URL - check it")
        name = profile.get("name") or profile.get("username") or "?"
        name = str(name)[:80]
        if health.get("status") != "healthy":
            broken = [part for part in ("database", "storage", "redis")
                      if isinstance(health.get(part), dict) and health[part].get("status") == "unhealthy"]
            raise ReactiveResumeError(f"reactiveresume: Reactive Resume says its {' and '.join(broken) or 'server'} "
                                      "isn't working - check its log")
        message = f"reactiveresume {version} reachable, account {name}"
        expires, more_access = self._key()
        notes = []
        if expires:
            notes.append(f"the key expires on {_local_date(expires)}")
        if more_access:
            notes.append("the key works, but has more access than Backuparr needs: see the docs for the key to make")
        return message + ("; " + "; ".join(notes) if notes else "")

    # ----------------------------------------------------------- backup --
    def _export(self):
        """The export, parsed. Read whole, so a larger one than any zip
        within the limits is refused before it's parsed."""
        try:
            res = self._api("/auth/account/export", params={"includeUploads": "true"}, stream=True,
                            timeout=(self.timeout, EXPORT_TIMEOUT))
        except requests.exceptions.ReadTimeout:
            raise ReactiveResumeError(f"reactiveresume: Reactive Resume didn't finish the export within "
                                      f"{EXPORT_TIMEOUT // 60} minutes - check its log") from None
        with res:
            refused = self._refused(res)
            if refused:
                raise refused
            length = res.headers.get("Content-Length")
            if length and length.isdigit() and int(length) > MAX_RESPONSE:
                raise ReactiveResumeError(_TOO_LARGE)
            body = bytearray()
            for chunk in res.iter_content(chunk_size=_MIB):
                body += chunk
                if len(body) > MAX_RESPONSE:
                    raise ReactiveResumeError(_TOO_LARGE)
        try:
            return json.loads(body, parse_constant=_no_constants)
        except ValueError:
            raise ReactiveResumeError("reactiveresume: Reactive Resume's export isn't valid JSON - check its "
                                      "log") from None
        finally:
            del body

    def backup(self, dest_dir):
        self._version = None
        version = self.installed_version()
        expires, _more = self._key()
        if expires and expires - _now() <= timedelta(days=WARN_DAYS):
            logger.warning("reactiveresume: the API key expires on %s - %s before then", _local_date(expires),
                           _KEY_FIX)
        logger.info("reactiveresume: exporting the account from Reactive Resume %s...", version)
        data = self._export()
        os.makedirs(dest_dir, exist_ok=True)
        path = os.path.join(dest_dir, "reactive-resume.zip")
        included, skipped = build_zip(data, path, version)
        resumes, letters = len(data["resumes"]), len(data["coverLetters"])
        del data
        unreadable = sum(1 for item in skipped if item.get("reason") == "unavailable")
        if unreadable and "storage" in self._unhealthy():
            raise ReactiveResumeError(f"reactiveresume: Reactive Resume says its storage isn't working, so {unreadable} "
                                      f"uploaded file{'' if unreadable == 1 else 's'} couldn't be read and this "
                                      "backup isn't kept - check its log")
        warning, note = describe_skipped(skipped)
        if warning:
            logger.warning("%s", warning)
        if note:
            logger.info("%s", note)
        self._version = version
        logger.info("reactiveresume: backed up %d resume%s, %d cover letter%s and %d uploaded file%s",
                    resumes, "" if resumes == 1 else "s", letters, "" if letters == 1 else "s",
                    len(included), "" if len(included) == 1 else "s")
        return path
