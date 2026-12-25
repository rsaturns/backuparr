"""Backup/restore driver for AdGuard Home (#294).

AdGuard Home has no backup, export or import of its own (openapi/openapi.yaml
at v1.0.2, f22b1d1a1418; asked for since 2019 in AdGuardHome#1147), so it's
backed up one of two ways, the card's Backup method:

MOUNTED FOLDERS (the default): its settings file and data, read where they
are. The Docker image keeps them in two folders, /opt/adguardhome/conf
(AdGuardHome.yaml: users and their bcrypt hashes, every setting, a pasted-in
TLS key) and /opt/adguardhome/work (data/: leases.json, the downloaded
filter lists in filters/, sessions.db, stats.db and the query log; and
userfilters/, local filter files), each mounted here: Config folder and
Work folder, the same folder for an install that keeps both in one. Each
backup holds AdGuardHome.yaml, data/leases.json, data/filters/ and
userfilters/ (the last three when there), plus the query log
(querylog.json and querylog.json.1) and stats.db when Include query log and
statistics is on. The downloaded lists are always in it, so they block as
soon as AdGuard Home starts after a restore: without them, it downloads
them again only after about an hour when every download fails at first,
and never by itself with automatic updates off (#294's lab tests).
sessions.db is always left out, so a restore can't bring old sign-ins back.
AdGuard Home writes its settings and leases whole and renames them into
place, so a copy is never half-written; stats.db, written in place each
hour, is copied again when it changes while it's read (3 tries, then left
out with a warning), and the query log, only ever added to, is copied up to
its last full line. Backuparr must be able to read the files, so AdGuard
Home runs as Backuparr's user (v1.0 writes them 0600, folders 0700).

AdGuard Home keeps data/sessions.db, a bbolt database, open while it runs,
and bbolt holds a flock() lock on it (mounted.lock_held): Test connection
and backups refuse a Work folder whose sessions.db isn't locked while
AdGuard Home answers - an old copy, another install's, or the folder
mounted by another path than AdGuard Home's (on Unraid a lock is only seen
through the same one of /mnt/user, /mnt/diskN and /mnt/user0: Tim's call,
2026-12-16, is to refuse and say so). Its DHCP server is refused for now
(#294): it doesn't work when AdGuard Home runs as another user than root.

A folder backup is restored while AdGuard Home is stopped - it overwrites
its settings file when it next saves one - checked by its URL not answering
and the lock being free. The version check runs on the Restore tab while
it still runs (restore_version.STOPPED_FOR_RESTORE_FILES); that check also
refuses while its DHCP server is on, as the restored settings would turn
it off. Files are written at 0600, AdGuard Home's own mode, where Backuparr
can (an exception to the 0644 Backuparr gives other apps' files); files the
backup doesn't have are left alone; the web and DNS addresses in the
restored settings aren't changed, so on another server they may have to be.

API (SETTINGS ONLY): for AdGuard Home on another machine, only what its API
returns, from 15 routes (PARTS), as one JSON file. No users, TLS, local
filter files or settings only its file has (#294's lab test: 57 of 106
settings came across). Restored while it runs, replacing what it covers:
lists, rules, rewrites, clients and static leases not in the backup are
removed. A list AdGuard Home can't download or read is skipped and named at
the end; any other refused change stops the restore, which is then safe to
run again (#294's trial restore). DHCP is never turned on, and is left
alone when it's already on there; protection that was only paused when the
backup was made comes back on.

Either way the card takes an AdGuard Home login, sent with Basic auth to
its own host only and tried once: AdGuard Home has no API keys or roles, and
5 wrong logins block the address they came from for 15 minutes - a reverse
proxy's, with Basic auth - after which even the right one is refused.
Redirects aren't followed: its "redirect to HTTPS" would drop the login.
Its version, from GET /control/status (any user), is recorded with each
backup. Minimum v0.107.29 for folders (the first with data/leases.json) and
v0.107.68 for the API (its rewrite settings routes); both always encrypted
(users' hashes, a TLS key, a proxy login, tokens in upstream and list
addresses).
"""
import collections
import json
import logging
import os
import re
import shutil
import tempfile
import zipfile
from datetime import datetime, timezone
from urllib.parse import urlsplit

import requests

from apps import cert_pin, mounted
from apps.base import AppError
from apps.servarr import SameHostSession, stopped

logger = logging.getLogger(f"backuparr.{__name__}")

LABEL = "AdGuard Home"
CONFIG = "AdGuardHome.yaml"
MANIFEST = "backuparr-adguardhome.json"
SESSIONS = "data/sessions.db"
LEASES = "data/leases.json"
FILTERS = "data/filters"
USER_FILTERS = "userfilters"
QUERYLOG = ("data/querylog.json", "data/querylog.json.1")
STATS = "data/stats.db"
FOLDERS, API = "folders", "api"
MIN_VERSION = {FOLDERS: (0, 107, 29), API: (0, 107, 68)}
_MIN_TEXT = {FOLDERS: "v0.107.29", API: "v0.107.68"}
_METHOD_NAME = {FOLDERS: "Mounted folders", API: "API (settings only)"}
# The backups each method makes, by name (archive_suffix; .enc once encrypted).
FOLDER_FILES = r"\.zip(\.enc)?$"
API_FILES = r"\.json(\.enc)?$"
_RELEASE = re.compile(r"v?(\d+)\.(\d+)\.(\d+)")
_SCHEMA_LINE = re.compile(r"schema_version: *\d+")
# What a folder backup may hold: AdGuard Home names its downloaded lists
# <id>.txt; local lists are the user's own files, at any depth.
_FOLDER_MEMBER = re.compile(r"AdGuardHome\.yaml|backuparr-adguardhome\.json|data/leases\.json|"
                            r"data/querylog\.json(\.1)?|data/stats\.db|data/filters/[^/]+|userfilters/.+")
# The API's routes for each part of an API backup, and what each answer must
# have (a list for rewrites). Checked at v0.107.68 and v1.0.2.
PARTS = collections.OrderedDict([
    ("status", ("/status", ("version",))),
    ("profile", ("/profile", ("language", "theme"))),
    ("dns", ("/dns_info", ("upstream_dns", "protection_enabled"))),
    ("access", ("/access/list", ("allowed_clients", "disallowed_clients", "blocked_hosts"))),
    ("filtering", ("/filtering/status", ("enabled", "interval", "filters", "whitelist_filters", "user_rules"))),
    ("safebrowsing", ("/safebrowsing/status", ("enabled",))),
    ("parental", ("/parental/status", ("enabled",))),
    ("safesearch", ("/safesearch/status", ("enabled",))),
    ("blocked_services", ("/blocked_services/get", ("ids",))),
    ("rewrites", ("/rewrite/list", None)),
    ("rewrite_settings", ("/rewrite/settings", ("enabled",))),
    ("clients", ("/clients", ("clients",))),
    ("querylog", ("/querylog/config", ("enabled", "interval"))),
    ("stats", ("/stats/config", ("enabled", "interval"))),
    ("dhcp", ("/dhcp/status", ("enabled", "v4", "static_leases"))),
])
# Settings /dns_config won't take back: one it works out itself, and when a
# pause of protection ends.
_DNS_NOT_SENT = ("default_local_ptr_upstreams", "protection_disabled_until")
_TIMEOUT_S = 30
# Adding or changing a list makes AdGuard Home download it before it answers.
_LIST_TIMEOUT_S = 10 * 60
# A restore asks AdGuard Home's login page this often before saying it can't
# tell it has stopped (servarr.stopped()).
_STATUS_TRIES = 3
_STATUS_TIMEOUT_S = 5
_STATS_TRIES = 3
# The most of an API backup or settings file read in one piece.
_JSON_MAX = 128 * 1024 * 1024
_MIB = 1024 * 1024
_ZIP64_FROM = 0x7FFFFFFF
_AGAIN = "some settings may already have changed: run the restore again"
# What /dhcp/status stands for on a system without a DHCP server (Windows:
# every DHCP route answers 501, internal/dhcpd/http_windows.go at v1.0.2).
NO_DHCP = {"enabled": False, "v4": {}, "v6": {}, "static_leases": [], "unsupported": True}
# An address in AdGuard Home's refusal text, which repeats what it refused:
# a DNS server's or list's can hold a private token (#294's review).
_ADDRESS = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://\S+")
_ADDRESSES = ("on another server, AdGuard Home may not start until the web and DNS addresses in AdGuardHome.yaml "
              "are ones that server has - see the docs")


class AdGuardHomeError(AppError):
    pass


def _refusal(message):
    """An error for an install a backup or restore can't use: it answered."""
    error = AdGuardHomeError(message)
    error.refusal = True
    return error


def version_tuple(text):
    match = _RELEASE.match(text or "")
    return tuple(int(part) for part in match.groups()) if match else None


def backup_kind(name):
    """FOLDERS or API for a backup's name, or None."""
    if re.search(FOLDER_FILES, name or ""):
        return FOLDERS
    if re.search(API_FILES, name or ""):
        return API
    return None


def _wrong_method(made):
    """The refusal for a backup made the other way than the card's."""
    how = "from AdGuard Home's folders" if made == FOLDERS else "over AdGuard Home's API"
    return _refusal(f"adguardhome: this backup was made {how}, so it's only restored that way - choose "
                    f"{_METHOD_NAME[made]} as the Backup method in Settings to restore it")


def _safe_member(name):
    """Whether a folder backup's member name is one AdGuard Home's backups
    hold, with no part that could leave the folder it's written to."""
    parts = name.split("/")
    return (bool(_FOLDER_MEMBER.fullmatch(name)) and "\\" not in name and "\0" not in name
            and all(part not in ("", ".", "..") for part in parts))


def _users_and_schema(lines):
    """(whether a top-level users: setting is there, the last non-blank
    line) of AdGuardHome.yaml, read line by line: no YAML library needed."""
    users, last = False, ""
    for raw in lines:
        line = raw.decode("utf-8", "replace").rstrip("\r\n") if isinstance(raw, bytes) else raw.rstrip("\r\n")
        if line.startswith("users:"):
            users = True
        if line.strip():
            last = line
    return users, last


def check_settings_file(lines):
    """Raises AdGuardHomeError unless the lines read like AdGuardHome.yaml
    as AdGuard Home writes it: a top-level users: setting, and
    schema_version: N as its last line (#294's lab: v0.107.29's file, 20,
    and v1.0.2's, 35, also after an update)."""
    users, last = _users_and_schema(lines)
    if not _SCHEMA_LINE.fullmatch(last.strip()):
        raise AdGuardHomeError(f"adguardhome: {CONFIG} in it doesn't end with its schema_version, so it may be cut short")
    if not users:
        raise AdGuardHomeError(f"adguardhome: {CONFIG} in it has no users setting")


def _check_parts(data):
    """Raises AdGuardHomeError unless data holds every part of an API
    backup, each with what a restore needs."""
    if not isinstance(data, dict):
        raise AdGuardHomeError("adguardhome: it isn't an AdGuard Home API backup")
    for part, (_path, keys) in PARTS.items():
        value = data.get(part)
        if keys is None:
            if value is not None and not isinstance(value, list):
                raise AdGuardHomeError(f"adguardhome: its {part} aren't a list")
            continue
        if not isinstance(value, dict):
            raise AdGuardHomeError(f"adguardhome: it has no {part} settings")
        missing = [key for key in keys if key not in value]
        if missing:
            raise AdGuardHomeError(f"adguardhome: its {part} settings have no {missing[0]}")


def read_api_backup(path):
    """An API backup's settings, checked (_check_parts)."""
    if os.path.getsize(path) > _JSON_MAX:
        raise AdGuardHomeError(f"adguardhome: it's over {_JSON_MAX // _MIB} MiB, more than an API backup holds")
    try:
        with open(path, "rb") as f:
            data = json.loads(f.read())
    except (ValueError, UnicodeDecodeError):
        raise AdGuardHomeError("adguardhome: it isn't valid JSON") from None
    _check_parts(data)
    meta = data.get("backuparr")
    if not isinstance(meta, dict) or meta.get("method") != API or not isinstance(meta.get("adguardhome_version"), str):
        raise AdGuardHomeError("adguardhome: it has no record of the AdGuard Home that made it")
    return data


def check_backup(path):
    """The archive check (archive_check._SINGLE_FILE): a folder backup's zip
    reads back intact, holds only what AdGuard Home's backups do, and its
    AdGuardHome.yaml is whole; an API backup parses and has every part."""
    if not zipfile.is_zipfile(path):
        read_api_backup(path)
        return
    try:
        with zipfile.ZipFile(path) as archive:
            bad = archive.testzip()
            if bad:
                raise AdGuardHomeError(f"adguardhome: {bad} in it is damaged")
            names = [info.filename for info in archive.infolist() if not info.is_dir()]
            strange = next((name for name in names if not _safe_member(name)), None)
            if strange:
                raise AdGuardHomeError(f"adguardhome: it holds {strange[:120]}, which AdGuard Home's backups don't")
            for needed in (CONFIG, MANIFEST):
                if needed not in names:
                    raise AdGuardHomeError(f"adguardhome: {needed} is missing from it")
            try:
                meta = json.loads(archive.read(MANIFEST))
            except ValueError:
                raise AdGuardHomeError(f"adguardhome: {MANIFEST} in it isn't valid JSON") from None
            if not isinstance(meta, dict) or meta.get("method") != FOLDERS:
                raise AdGuardHomeError(f"adguardhome: {MANIFEST} in it isn't a folder backup's")
            with archive.open(CONFIG) as f:
                check_settings_file(f)
    except (OSError, zipfile.BadZipFile, EOFError) as exc:
        raise AdGuardHomeError(f"adguardhome: it can't be read ({type(exc).__name__})") from None


def read_version(path):
    """The AdGuard Home version recorded inside a backup, or None."""
    if zipfile.is_zipfile(path):
        with zipfile.ZipFile(path) as archive:
            try:
                info = archive.getinfo(MANIFEST)
            except KeyError:
                return None
            if info.file_size > _MIB:
                return None
            meta = json.loads(archive.read(info))
    else:
        meta = read_api_backup(path).get("backuparr")
    version = meta.get("adguardhome_version") if isinstance(meta, dict) else None
    return version if isinstance(version, str) else None


# ---------------------------------------------------- reading the files --

def _zip_info(arcname, st):
    """A zip entry for a file of AdGuard Home's, from its stat result."""
    info = zipfile.ZipInfo(arcname, date_time=mounted.zip_time(st.st_mtime))
    info.compress_type = zipfile.ZIP_DEFLATED
    info.external_attr = 0o600 << 16
    return info


def _last_full_line(f, size):
    """Where the last full line of the open file ends (just after its last
    newline) within its first size bytes: 0 when it has none."""
    end = size
    while end > 0:
        start = max(0, end - _MIB)
        f.seek(start)
        chunk = f.read(end - start)
        newline = chunk.rfind(b"\n")
        if newline >= 0:
            return start + newline + 1
        end = start
    return 0


class _Unreadable(Exception):
    pass


class AdGuardHomeApp:
    def __init__(self, url, username=None, password=None, method=FOLDERS, config_dir=None, work_dir=None,
                 querylog=False, trusted_cert=None, timeout=_TIMEOUT_S):
        self.url = url.rstrip("/")
        self.username = username or ""
        self.password = password or ""
        self.method = method if method in (FOLDERS, API) else FOLDERS
        # The folders are only the card's for its Mounted folders method.
        self.config_dir = (config_dir or None) if self.method == FOLDERS else None
        self.work_dir = (work_dir or None) if self.method == FOLDERS else None
        self.querylog = bool(querylog) and self.method == FOLDERS
        self.timeout = timeout
        # No login on the session itself: each request to AdGuard Home's API
        # adds it, so the login page, asked before a restore, never gets it.
        self.session = SameHostSession(self.url)
        self.session.headers.update({"Accept": "application/json"})
        cert_pin.pin(self.session, "adguardhome", trusted_cert)
        self._login_refused = None
        self._made_version = None
        self.made_details = None

    # ----------------------------------------------------------------- API --
    def _request(self, method, path, timeout=None, **kwargs):
        """A request to AdGuard Home's API with the card's login. A refused
        login isn't sent again by this driver: AdGuard Home blocks an address
        after 5 wrong ones."""
        if self._login_refused is not None:
            raise self._login_refused
        res = self.session.request(method, f"{self.url}/control{path}", auth=(self.username, self.password),
                                   allow_redirects=False, timeout=timeout or self.timeout, **kwargs)
        if res.is_redirect:
            target = res.headers.get("Location", "")
            if target.lower().startswith("https://") and self.url.lower().startswith("http://"):
                raise _refusal("adguardhome: AdGuard Home redirects to HTTPS - use its https:// address as the URL")
            raise _refusal("adguardhome: AdGuard Home's URL redirects elsewhere - use the address it redirects to")
        if res.status_code in (401, 403):
            self._login_refused = _refusal(
                "adguardhome: AdGuard Home refused the login - check the username and password; too many wrong ones "
                "block Backuparr's address for a while, even for the right login (see the docs)")
            raise self._login_refused
        return res

    def _json(self, path):
        return self._parsed(self._request("GET", path), path)

    @staticmethod
    def _parsed(res, path):
        if res.status_code == 404:
            error = AdGuardHomeError(f"adguardhome: AdGuard Home has no {path} route - check the URL is AdGuard Home's")
            error.status = 404
            raise error
        res.raise_for_status()
        try:
            return res.json()
        except ValueError:
            raise AdGuardHomeError(f"adguardhome: AdGuard Home's answer to {path} wasn't JSON - check the URL is "
                                   "AdGuard Home's") from None

    def _status(self):
        status = self._json("/status")
        version = status.get("version") if isinstance(status, dict) else None
        if not isinstance(version, str) or not version.strip():
            raise AdGuardHomeError("adguardhome: no AdGuard Home at this URL - check it (e.g. http://adguardhome)")
        return status

    def app_version(self):
        """The version read when this run made its backup, else AdGuard
        Home's own, e.g. "v1.0.2"."""
        return self._made_version or self._status()["version"].strip()

    def _checked_version(self):
        """AdGuard Home's version, once it's checked to be new enough for the
        card's method."""
        version = self.app_version()
        found = version_tuple(version)
        if found is None or found < MIN_VERSION[self.method]:
            how = "folder" if self.method == FOLDERS else "API"
            raise _refusal(f"adguardhome: AdGuard Home {version[:40]} is too old for {how} backups. Update AdGuard "
                           f"Home to {_MIN_TEXT[self.method]} or newer.")
        return version

    def _dhcp_on(self):
        res = self._request("GET", "/dhcp/status")
        if res.status_code == 501:  # no DHCP server on this system at all
            return False
        res.raise_for_status()
        try:
            status = res.json()
        except ValueError:
            status = None
        if not isinstance(status, dict):
            raise AdGuardHomeError("adguardhome: AdGuard Home's DHCP status didn't come back as expected")
        return status.get("enabled") is True

    # ------------------------------------------------------------- folders --
    def _path(self, folder, name):
        return os.path.join(folder, *name.split("/"))

    def _unreadable(self):
        return _refusal(f"adguardhome: Backuparr can't read AdGuard Home's files: run AdGuard Home as user "
                        f"{os.getuid()}:{os.getgid()}")

    def _require_folders(self):
        mounted.require_dir(self.config_dir, AdGuardHomeError, "adguardhome", "config folder",
                            "AdGuard Home's /opt/adguardhome/conf folder",
                            "mount the folder AdGuard Home has at /opt/adguardhome/conf there")
        mounted.require_dir(self.work_dir, AdGuardHomeError, "adguardhome", "work folder",
                            "AdGuard Home's /opt/adguardhome/work folder",
                            "mount the folder AdGuard Home has at /opt/adguardhome/work there")
        if not all(os.access(folder, os.R_OK | os.X_OK) for folder in (self.config_dir, self.work_dir)):
            raise self._unreadable()
        if not os.path.isfile(self._path(self.config_dir, CONFIG)):
            raise _refusal(f"adguardhome: {self.config_dir} has no {CONFIG} - mount the folder AdGuard Home has at "
                           "/opt/adguardhome/conf there")
        data = self._path(self.work_dir, "data")
        if not os.path.isdir(data):
            raise _refusal(f"adguardhome: {self.work_dir} has no data folder - mount the folder AdGuard Home has at "
                           "/opt/adguardhome/work there")
        if not (os.access(self._path(self.config_dir, CONFIG), os.R_OK) and os.access(data, os.R_OK | os.X_OK)):
            raise self._unreadable()

    def _require_in_use(self):
        """Refuses a Work folder AdGuard Home, which answers, isn't using:
        its sessions.db isn't locked (Tim's call for the Unraid paths)."""
        held = mounted.lock_held(self.work_dir, SESSIONS)
        if held:
            return
        if not os.path.isfile(self._path(self.work_dir, SESSIONS)) or held is False:
            raise _refusal(
                f"adguardhome: the AdGuard Home at this URL isn't using the Work folder {self.work_dir} - mount the "
                "folders it uses, by the same host path its container has (on Unraid, the same /mnt/user or "
                "/mnt/cache path), not an old copy or another install's")
        raise _refusal(f"adguardhome: Backuparr can't tell whether AdGuard Home uses the Work folder "
                       f"{self.work_dir}, as its filesystem doesn't take locks - mount it from a local disk")

    def _check_folders(self):
        """AdGuard Home's version, once the card's folders are checked to be
        the ones the AdGuard Home at its URL uses, without its DHCP server."""
        version = self._checked_version()
        if self._dhcp_on():
            raise _refusal("adguardhome: AdGuard Home's DHCP server is on, which folder backups don't support yet "
                           "(see the docs)")
        self._require_folders()
        self._require_in_use()
        return version

    def _writable(self):
        """Whether a restore could write AdGuard Home's files: its folders and
        whatever's already there."""
        paths = [self.config_dir, self._path(self.config_dir, CONFIG), self.work_dir, self._path(self.work_dir, "data")]
        for name in (LEASES, STATS, *QUERYLOG, FILTERS, USER_FILTERS):
            if os.path.lexists(self._path(self.work_dir, name)):
                paths.append(self._path(self.work_dir, name))
        return all(os.access(path, os.W_OK) for path in paths)

    def _add(self, zf, folder, name, arcname=None):
        """Adds one file of AdGuard Home's, read without following a link;
        False when it isn't there (or isn't a regular file)."""
        try:
            f = mounted.open_in_place(folder, name)
        except PermissionError:
            raise _Unreadable from None
        if f is None:
            return False
        with f:
            fd = f.fileno()
            size = os.fstat(fd).st_size
            with zf.open(_zip_info(arcname or name, os.fstat(fd)), "w", force_zip64=size > _ZIP64_FROM) as dst:
                shutil.copyfileobj(f, dst, _MIB)
        return True

    def _add_full_lines(self, zf, name):
        """Adds the query log up to its last full line: AdGuard Home only
        ever adds to its end, and rotates it by renaming."""
        try:
            f = mounted.open_in_place(self.work_dir, name)
        except PermissionError:
            raise _Unreadable from None
        if f is None:
            return False
        with f:
            fd = f.fileno()
            end = _last_full_line(f, os.fstat(fd).st_size)
            if not end:
                return False
            f.seek(0)
            with zf.open(_zip_info(name, os.fstat(fd)), "w", force_zip64=end > _ZIP64_FROM) as dst:
                left = end
                while left:
                    chunk = f.read(min(_MIB, left))
                    if not chunk:
                        break
                    dst.write(chunk)
                    left -= len(chunk)
        return True

    def _add_settled(self, zf, name, work):
        """Adds stats.db, copied again while it changes as it's read (AdGuard
        Home writes it in place when the hour changes): up to _STATS_TRIES
        times in all, then left out with a warning."""
        copy = os.path.join(work, "stats.db")
        for _attempt in range(_STATS_TRIES):
            try:
                f = mounted.open_in_place(self.work_dir, name)
            except PermissionError:
                raise _Unreadable from None
            if f is None:
                return False
            with f:
                fd = f.fileno()
                before = os.fstat(fd)
                with open(copy, "wb") as dst:
                    shutil.copyfileobj(f, dst, _MIB)
                after = os.fstat(fd)
                try:
                    now = os.stat(self._path(self.work_dir, name), follow_symlinks=False)
                except OSError:
                    now = None
            same = (before.st_size, before.st_mtime_ns) == (after.st_size, after.st_mtime_ns)
            if same and now is not None and (now.st_ino, now.st_size, now.st_mtime_ns) == \
                    (after.st_ino, after.st_size, after.st_mtime_ns):
                with open(copy, "rb") as src, zf.open(_zip_info(name, before), "w",
                                                      force_zip64=before.st_size > _ZIP64_FROM) as dst:
                    shutil.copyfileobj(src, dst, _MIB)
                os.remove(copy)
                return True
        os.remove(copy)
        logger.warning("adguardhome: %s kept changing while it was copied, so this backup leaves out the statistics",
                       name)
        return False

    def _add_folder(self, zf, folder, top):
        """Adds every regular file under top in the folder, links left out."""
        base = self._path(folder, top)
        if not os.path.isdir(base) or os.path.islink(base):
            return 0
        added = 0
        # os.walk doesn't go into a linked folder; a linked file isn't opened (open_in_place).
        for root, dirs, files in os.walk(base, onerror=self._walk_error):
            dirs.sort()
            for name in sorted(files):
                relative = os.path.relpath(os.path.join(root, name), folder).replace(os.sep, "/")
                if not _safe_member(relative):
                    logger.warning("adguardhome: left %s out of the backup: AdGuard Home's backups don't hold it",
                                   relative)
                    continue
                added += self._add(zf, folder, relative)
        return added

    @staticmethod
    def _walk_error(exc):
        if not isinstance(exc, FileNotFoundError):
            raise _Unreadable from None

    def _folder_backup(self, dest_dir):
        version = self._check_folders()
        path = os.path.join(dest_dir, "adguardhome.zip")
        work = tempfile.mkdtemp(prefix="adguardhome-", dir=dest_dir)
        try:
            with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED, strict_timestamps=False) as zf:
                zf.writestr(MANIFEST, json.dumps({"adguardhome_version": version, "method": FOLDERS,
                                                  "querylog": self.querylog, "made": _now()}, indent=2))
                if not self._add(zf, self.config_dir, CONFIG):
                    raise AdGuardHomeError(f"adguardhome: {CONFIG} in {self.config_dir} went away while it was read")
                self._add(zf, self.work_dir, LEASES)
                lists = self._add_folder(zf, self.work_dir, FILTERS)
                local = self._add_folder(zf, self.work_dir, USER_FILTERS)
                stats = False
                if self.querylog:
                    for name in QUERYLOG:
                        self._add_full_lines(zf, name)
                    stats = self._add_settled(zf, STATS, work)
        except _Unreadable:
            raise self._unreadable() from None
        finally:
            shutil.rmtree(work, ignore_errors=True)
        logger.info("adguardhome: backed up %s, %d downloaded filter list(s) and %d local filter file(s)%s", CONFIG,
                    lists, local, ", with the query log and statistics" if stats else
                    ", with the query log" if self.querylog else "")
        self._made_version = version
        self.made_details = {"method": FOLDERS, "querylog": self.querylog}
        return path

    # ----------------------------------------------------------------- API --
    def _api_parts(self):
        """Each part's answer, checked (_check_parts). With no DHCP server
        on AdGuard Home's system, its DHCP part is NO_DHCP."""
        data = {}
        for part, (path, _keys) in PARTS.items():
            res = self._request("GET", path)
            data[part] = dict(NO_DHCP) if part == "dhcp" and res.status_code == 501 else self._parsed(res, path)
        _check_parts(data)
        return data

    def _api_backup(self, dest_dir):
        version = self._checked_version()
        data = self._api_parts()
        data = {"backuparr": {"adguardhome_version": version, "method": API, "made": _now()}, **data}
        text = json.dumps(data, indent=2, ensure_ascii=False)
        if len(text.encode()) > _JSON_MAX:
            raise AdGuardHomeError(f"adguardhome: AdGuard Home's settings are over {_JSON_MAX // _MIB} MiB, more than "
                                   "an API backup holds")
        path = os.path.join(dest_dir, "adguardhome.json")
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        self._made_version = version
        self.made_details = {"method": API}
        return path

    # ------------------------------------------------------------ backups --
    def test_connection(self):
        if self.method == API:
            version = self._checked_version()
            return f"adguardhome {version} reachable; backups use its API (settings only)"
        version = self._check_folders()
        if not self._writable():
            return (f"adguardhome {version} reachable, folders OK; Backuparr can't write its files, so backups work but "
                    "restores won't (mount both folders read-write to restore)")
        return f"adguardhome {version} reachable, folders OK"

    def backup(self, dest_dir):
        return self._api_backup(dest_dir) if self.method == API else self._folder_backup(dest_dir)

    def restore_notices(self, details):
        if details.get("method") == FOLDERS and details.get("querylog"):
            return ["This backup includes the query log and statistics."]
        return []

    # ----------------------------------------------------------- restores --
    def check_restore_backup(self, file, details):
        """The Restore tab's check, while AdGuard Home still runs: a backup is
        restored only the way it was made, and a folder backup only onto the
        folders of the AdGuard Home at the URL, with its DHCP server off -
        the restored settings would turn it off."""
        made = details.get("method") or backup_kind(file)
        if made not in (FOLDERS, API):
            raise _refusal("adguardhome: this isn't one of Backuparr's AdGuard Home backups")
        if made != self.method:
            raise _wrong_method(made)
        if made == FOLDERS:
            if self._dhcp_on():
                raise _refusal("adguardhome: AdGuard Home's DHCP server is on here. Set up DHCP somewhere else and "
                               "turn it off before restoring.")
            self._require_folders()
            self._require_in_use()

    def restore_from_file(self, local_path):
        made = FOLDERS if zipfile.is_zipfile(local_path) else API
        if made != self.method:
            raise _wrong_method(made)
        return self._restore_folders(local_path) if made == FOLDERS else self._restore_api(local_path)

    # -- folders

    def _require_stopped(self):
        """Refuses unless AdGuard Home is stopped: its login page doesn't
        answer, and nothing holds data/sessions.db."""
        state = stopped(self.session, f"{self.url}/login.html", _STATUS_TRIES, _STATUS_TIMEOUT_S)
        if state is False:
            raise _refusal("adguardhome: stop AdGuard Home before restoring - it still answers at its URL")
        if state is None:
            raise _refusal("adguardhome: Backuparr can't tell whether AdGuard Home has stopped - its URL answered, "
                           "but not clearly: stop it, then restore")
        if not os.path.isfile(self._path(self.work_dir, SESSIONS)):
            raise _refusal(f"adguardhome: {self.work_dir} has no {SESSIONS} - set AdGuard Home up there and run it "
                           "once, then stop it and restore")
        held = mounted.lock_held(self.work_dir, SESSIONS)
        if held:
            raise _refusal(f"adguardhome: stop AdGuard Home before restoring - {SESSIONS} in {self.work_dir} is in "
                           "use (is it still running somewhere?)")
        if held is None:
            raise _refusal(f"adguardhome: Backuparr can't tell whether AdGuard Home has stopped, as the filesystem of "
                           f"{self.work_dir} doesn't take locks")

    def _restore_folders(self, local_path):
        mounted.require_dir(self.config_dir, AdGuardHomeError, "adguardhome", "config folder",
                            "AdGuard Home's /opt/adguardhome/conf folder",
                            "mount the folder AdGuard Home has at /opt/adguardhome/conf there, read-write")
        mounted.require_dir(self.work_dir, AdGuardHomeError, "adguardhome", "work folder",
                            "AdGuard Home's /opt/adguardhome/work folder",
                            "mount the folder AdGuard Home has at /opt/adguardhome/work there, read-write")
        self._require_stopped()
        with zipfile.ZipFile(local_path) as zf:
            members = [info for info in zf.infolist() if not info.is_dir() and info.filename != MANIFEST]
            strange = next((info.filename for info in members if not _safe_member(info.filename)), None)
            if strange:
                raise AdGuardHomeError(f"adguardhome: the backup holds {strange[:120]}, which AdGuard Home's backups "
                                       "don't, so nothing was restored")
            config = [info for info in members if info.filename == CONFIG]
            work = [info for info in members if info.filename != CONFIG]
            if not config:
                raise AdGuardHomeError(f"adguardhome: the backup has no {CONFIG}, so nothing was restored")
            mounted.check_writable(config, self.config_dir, AdGuardHomeError, "adguardhome", LABEL)
            mounted.check_writable(work, self.work_dir, AdGuardHomeError, "adguardhome", LABEL)
            kept, folders = [], ((self.work_dir, work), (self.config_dir, config))
            mounted.require_room([(folder, {info.filename: info.file_size for info in infos}) for folder, infos in folders],
                                 AdGuardHomeError, "adguardhome")
            with mounted.writing(AdGuardHomeError, "adguardhome", LABEL):
                for folder, infos in folders:
                    for info in infos:
                        with zf.open(info) as src:
                            if not mounted.write_in_place(src, folder, info.filename, AdGuardHomeError, "adguardhome",
                                                          mode=0o600):
                                kept.append(info.filename)
        logger.info("adguardhome: wrote %d file(s) from the backup; %s", len(members), _ADDRESSES)
        return {"method": FOLDERS, "files": len(members), "modes_kept": kept}

    # -- API

    def _restore_api(self, local_path):
        backup = read_api_backup(local_path)
        restore = _ApiRestore(self, backup)
        try:
            return restore.run()
        except requests.RequestException as exc:
            after = _AGAIN if restore.calls else "nothing was changed"
            if isinstance(exc, requests.HTTPError) and exc.response is not None:
                path = urlsplit(exc.response.url or "").path.removeprefix("/control")
                raise AdGuardHomeError(f"adguardhome: AdGuard Home answered HTTP {exc.response.status_code} to "
                                       f"{path} (see its log) - {after}") from None
            raise AdGuardHomeError(f"adguardhome: the connection to AdGuard Home was lost ({type(exc).__name__}) - "
                                   f"{after}") from None


def _now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class _ApiRestore:
    """An API backup's settings, put back over the API in the order #294's
    trial restore used: what it covers is replaced, lists, rules, rewrites,
    clients and static leases it doesn't have are removed. A list AdGuard
    Home can't add or update is skipped and named at the end; any other
    refusal stops it (_AGAIN). Run again, it changes only what's left."""

    def __init__(self, app, backup):
        self.app, self.backup = app, backup
        self.lists_failed = []
        self.calls = 0

    def call(self, what, method, path, body, soft=False, timeout=None):
        res = self.app._request(method, path, json=body, timeout=timeout)
        self.calls += 1
        if res.status_code == 200:
            return True
        if soft:
            return False
        text = (res.text or "").strip()
        reason = _ADDRESS.sub("<address>", text.splitlines()[0])[:120] if text else ""
        raise AdGuardHomeError(f"adguardhome: AdGuard Home refused the {what} (HTTP {res.status_code}"
                               f"{': ' + reason if reason else ' - see its log'}) - {_AGAIN}")

    def run(self):
        b, now = self.backup, self.app._api_parts()
        self._profile(now)
        dns = {key: value for key, value in b["dns"].items() if key not in _DNS_NOT_SENT}
        if b["status"].get("protection_disabled_duration"):
            dns["protection_enabled"] = True  # only paused when the backup was made
        self.call("DNS settings", "POST", "/dns_config", dns)
        self.call("access settings", "POST", "/access/set", {key: b["access"][key] for key in PARTS["access"][1]})
        self._lists(now)
        self.call("custom filtering rules", "POST", "/filtering/set_rules", {"rules": b["filtering"]["user_rules"] or []})
        self.call("filtering settings", "POST", "/filtering/config",
                  {"enabled": b["filtering"]["enabled"], "interval": b["filtering"]["interval"]})
        for part, what in (("safebrowsing", "safe browsing setting"), ("parental", "parental control setting")):
            self.call(what, "POST", f"/{part}/{'enable' if b[part]['enabled'] else 'disable'}", None)
        self.call("safe search settings", "PUT", "/safesearch/settings", b["safesearch"])
        self.call("blocked services", "PUT", "/blocked_services/update", b["blocked_services"])
        self._rewrites(now)
        self.call("rewrite settings", "PUT", "/rewrite/settings/update", b["rewrite_settings"])
        self._clients(now)
        self.call("query log settings", "PUT", "/querylog/config/update", b["querylog"])
        self.call("statistics settings", "PUT", "/stats/config/update", b["stats"])
        dhcp_skipped = self._dhcp(now)
        if self.lists_failed:
            logger.warning("adguardhome: these filter lists couldn't be restored, as AdGuard Home couldn't download or "
                           "read them: %s", ", ".join(self.lists_failed))
        return {"method": API, "lists_failed": self.lists_failed, "dhcp_skipped": dhcp_skipped, "calls": self.calls}

    def _profile(self, now):
        """The web interface's language and theme. An empty language follows
        the browser's, and /profile/update refuses one (validateLang at
        v1.0.2, the same on v0.107.68 in the lab), so it can't be set back
        over the API: the install's own language stays, and with none set the
        theme can't be sent either."""
        wanted, theme = self.backup["profile"]["language"], self.backup["profile"]["theme"]
        language = wanted or now["profile"].get("language")
        if language:
            self.call("language and theme", "PUT", "/profile/update",
                      {"name": now["profile"].get("name") or "", "language": language, "theme": theme})
            if not wanted:
                logger.info("adguardhome: the web interface keeps its own language, %s: the backup's follows the "
                            "browser, which AdGuard Home's API can't set", language)
        elif theme != now["profile"].get("theme"):
            logger.warning("adguardhome: the web interface's theme wasn't restored: AdGuard Home's API takes it only "
                           "with a language, and neither the backup nor this install has one set")

    def _lists(self, now):
        for key, allow in (("filters", False), ("whitelist_filters", True)):
            want = {f["url"]: f for f in self.backup["filtering"].get(key) or []}
            have = {f["url"]: f for f in now["filtering"].get(key) or []}
            for url in have.keys() - want.keys():
                self.call("removal of a filter list", "POST", "/filtering/remove_url", {"url": url, "whitelist": allow})
            for url, wanted in want.items():
                # Named by its name, never its address, which can hold a token.
                name = wanted.get("name") or f"an unnamed list at {urlsplit(url).hostname or 'a local file'}"
                current = have.get(url)
                if current is None:
                    if not self.call("filter list", "POST", "/filtering/add_url",
                                     {"name": wanted.get("name") or "", "url": url, "whitelist": allow}, soft=True,
                                     timeout=_LIST_TIMEOUT_S):
                        self.lists_failed.append(name)
                        continue
                    current = {"enabled": True, "name": wanted.get("name") or ""}
                if (current.get("enabled"), current.get("name")) != (wanted.get("enabled"), wanted.get("name")):
                    data = {"name": wanted.get("name") or "", "url": url, "enabled": bool(wanted.get("enabled"))}
                    if not self.call("filter list", "POST", "/filtering/set_url",
                                     {"url": url, "whitelist": allow, "data": data}, soft=True,
                                     timeout=_LIST_TIMEOUT_S):
                        self.lists_failed.append(name)

    def _rewrites(self, now):
        def key(rewrite):
            return rewrite.get("domain"), rewrite.get("answer")
        want = {key(r): r for r in self.backup["rewrites"] or []}
        have = {key(r): r for r in now["rewrites"] or []}
        for gone in have.keys() - want.keys():
            self.call("removal of a DNS rewrite", "POST", "/rewrite/delete", have[gone])
        for k, rewrite in want.items():
            if k not in have:
                self.call("DNS rewrite", "POST", "/rewrite/add", rewrite)
            elif have[k] != rewrite:
                self.call("DNS rewrite", "PUT", "/rewrite/update", {"target": have[k], "update": rewrite})

    def _clients(self, now):
        # Every client is removed first: one of the backup's can hold another's address.
        for client in now["clients"].get("clients") or []:
            self.call("removal of a client", "POST", "/clients/delete", {"name": client.get("name")})
        for client in self.backup["clients"].get("clients") or []:
            self.call(f"client {client.get('name')!r}", "POST", "/clients/add", client)

    def _dhcp(self, now):
        """The backup's DHCP settings, left off, and its static leases; none
        of it when DHCP is on here, so a restore never adds a second DHCP
        server. Returns why it was skipped ("on", or "none" for a system
        without a DHCP server), or False. A backup from such a system holds
        no DHCP settings, so this install's are left as they are."""
        dhcp = self.backup["dhcp"]
        if dhcp.get("unsupported"):
            logger.info("adguardhome: the backup has no DHCP settings (AdGuard Home had no DHCP server there), so "
                        "this one's were left as they are")
            return False
        if now["dhcp"].get("unsupported"):
            if (dhcp.get("v4") or {}).get("gateway_ip") or dhcp.get("static_leases"):
                logger.warning("adguardhome: AdGuard Home has no DHCP server on this system, so the backup's DHCP "
                               "settings and static leases were left out")
                return "none"
            return False
        if now["dhcp"].get("enabled"):
            logger.warning("adguardhome: AdGuard Home's DHCP server is on here, so the backup's DHCP settings and "
                           "static leases were left out")
            return "on"
        if (dhcp.get("v4") or {}).get("gateway_ip"):
            self.call("DHCP settings", "POST", "/dhcp/set_config",
                      {"enabled": False, "interface_name": now["dhcp"].get("interface_name") or "",
                       "v4": dhcp["v4"], "v6": dhcp.get("v6") or {}})
        want = dhcp.get("static_leases") or []
        have = now["dhcp"].get("static_leases") or []
        for lease in have:
            if lease not in want:
                self.call("removal of a static lease", "POST", "/dhcp/remove_static_lease", lease)
        for lease in want:
            if lease not in have:
                self.call(f"static lease for {lease.get('ip')}", "POST", "/dhcp/add_static_lease", lease)
        return False
