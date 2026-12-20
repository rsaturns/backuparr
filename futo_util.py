"""Backuparr's backups to FUTO Backups, one restic endpoint per app.

A FUTO Backups standalone container serves restic repositories on port
22677, one per restic endpoint (https://docs.futo.cloud/guides/restic-endpoints).
Backuparr creates those endpoints through the standalone container's API with
an API key (https://docs.futo.cloud/guides/api-keys), one per app. Each
endpoint is a restic repository in the user's FUTO account, reached with the
endpoint's name as the REST username and its secret as the password; the
restic repository password is separate and encrypts the data client-side.

Backuparr stores one archive per snapshot, under /backuparr/<app>/<name>, so
History, Restore, retention and deleting a backup map onto restic snapshots
and `restic dump`/`restic forget`. The repository is created with `restic
init` on the first backup if the endpoint's repository isn't initialised yet
(the endpoint's FUTO repository exists before that; the restic repo doesn't).
"""
import hashlib
import json
import logging
import os
import re
import subprocess
import tempfile
from datetime import datetime, timedelta
from urllib.parse import quote, urlsplit, urlunsplit

import futo_api
from futo_api import FutoAPIError
from rclone_util import RcloneError

log = logging.getLogger("backuparr.futo")

# Backuparr's folder inside every snapshot. Restic stores the name given to
# --stdin-filename, with a leading slash.
ROOT = "/backuparr"
# Endpoint names are restic usernames; keep them to characters that need no
# percent-encoding in a URL and can't be "." or "..".
NAME_RE = re.compile(r"[A-Za-z0-9._-]{1,64}\Z")


class FutoError(RcloneError):
    """A restic operation failed. .detail is the cause, as RcloneError's is,
    so the usual error handling shows the same line."""


def _repo(dest_cfg):
    """The restic repository URL for an endpoint: rest:http://name:secret@
    host:port/path/. The endpoint's name/secret are the REST credentials; the
    restic repository password is separate and is not in the URL."""
    url = (dest_cfg.get("url") or "").strip()
    if url.startswith("rest:"):
        url = url[5:]
    parsed = urlsplit(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise FutoError("FUTO Backups: the server URL must start with http:// or https:// and include a host")
    host = parsed.hostname
    if parsed.port:
        host += f":{parsed.port}"
    name = (dest_cfg.get("name") or "").strip()
    secret = dest_cfg.get("secret") or ""
    if name and secret:
        netloc = f"{quote(name, safe='')}:{quote(secret, safe='')}@{host}"
    elif parsed.username is not None or parsed.password is not None:
        # A full rest: URL can carry the endpoint credentials; use them when
        # the card's name/secret fields are empty.
        name, secret = parsed.username or "", parsed.password or ""
        if not name or not secret:
            raise FutoError("FUTO Backups: the endpoint URL's username or password is empty")
        netloc = f"{quote(name, safe='')}:{quote(secret, safe='')}@{host}"
    else:
        raise FutoError("FUTO Backups: the endpoint name and secret are required "
                        "(or include them in the URL as name:secret@host)")
    path = parsed.path or "/"
    if not path.endswith("/"):
        path += "/"
    base = urlunsplit((parsed.scheme, netloc, path, "", ""))
    return f"rest:{base}"


def validate(dest_cfg):
    """Why this destination's settings can't be used, or None. Runs on save
    and Test, without touching the network."""
    url = (dest_cfg.get("url") or "").strip()
    if url.startswith("rest:"):
        url = url[5:]
    parsed = urlsplit(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return "FUTO Backups: the server URL must start with http:// or https:// and include a host"
    name = (dest_cfg.get("name") or "").strip()
    secret = dest_cfg.get("secret") or ""
    if not name or not secret:
        if not (parsed.username and parsed.password):
            return ("FUTO Backups: the endpoint name and secret are required, or put them in the server URL "
                    "as name:secret@host")
    if name and not NAME_RE.fullmatch(name):
        return "FUTO Backups: the endpoint name may contain letters, digits, dots, dashes and underscores (max 64)"
    if dest_cfg.get("enabled") and not (dest_cfg.get("repo_password") or ""):
        return "FUTO Backups: the restic repository password is required"
    return None


def _password_file(dest_cfg, directory):
    """A 0600 file holding the restic repository password; restic reads it
    instead of the password appearing in the process list."""
    path = os.path.join(directory, "repo-password")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(dest_cfg["repo_password"])
    return path


def _clean_error(dest_cfg, stderr):
    """The most useful line of restic's stderr, with the endpoint secret and
    repository URL (which carries them) replaced."""
    secret = dest_cfg.get("secret") or ""
    repo = _repo(dest_cfg)
    text = stderr or ""
    # On failure restic can print a JSON exit_error object instead of, or
    # after, the human-readable line; its message is the one to show.
    if "{" in text:
        try:
            data, _end = json.JSONDecoder().raw_decode(text[text.index("{"):])
            if isinstance(data, dict) and data.get("message"):
                text = data["message"]
        except ValueError:
            pass
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        return "(no output)"
    # restic puts the fatal error first and a "is there a repository at"
    # suggestion after it; the last line is often just the location.
    last = next((line for line in lines if line.startswith("Fatal:")), lines[0])
    last = re.sub(r"^Fatal:\s*", "", last)
    last = last.replace(secret, "***") if secret else last
    last = last.replace(repo, "<redacted>")
    return last


def _hint(cleaned):
    """A next step for the common restic failures, appended to the message."""
    lower = cleaned.lower()
    if "wrong password" in lower or "no key found" in lower or "invalid password" in lower:
        return " (the restic repository password is wrong, or the endpoint serves a different repository)"
    if "append-only" in lower or "append only" in lower:
        return " (this endpoint is append-only, so it can't delete or prune snapshots)"
    if "unauthorized" in lower or "401" in lower or "forbidden" in lower:
        return " (the endpoint name or secret was rejected - check them in FUTO Backups)"
    if "no space left" in lower or "quota" in lower or "out of memory" in lower:
        return " (the FUTO Backups repository is out of space)"
    if "does not exist" in lower or "unable to open config file" in lower:
        return " (check the endpoint's repository - it may not be initialised yet)"
    if "connection refused" in lower or "couldn't connect" in lower or "no such host" in lower:
        return " (check the server URL and that port 22677 is published)"
    return ""


def _run(dest_cfg, args, stdin_path=None, stdout_path=None, timeout=300, lock=True):
    """Run restic with this destination's repo and password. Raises
    FutoError with a one-line, secret-free message."""
    with tempfile.TemporaryDirectory(prefix="backuparr-restic-") as tmp:
        password = _password_file(dest_cfg, tmp)
        cmd = ["restic", "--no-cache"]
        if not lock:
            cmd.append("--no-lock")
        cmd += ["--repo", _repo(dest_cfg), "--password-file", password, *args]
        stdin = stdout = None
        try:
            if stdin_path:
                stdin = open(stdin_path, "rb")
            if stdout_path:
                stdout = open(stdout_path, "wb")
            proc = subprocess.run(cmd, stdin=stdin, stdout=stdout if stdout is not None else subprocess.PIPE,
                                  stderr=subprocess.PIPE, timeout=timeout)
        except FileNotFoundError:
            raise FutoError("restic isn't installed - the Backuparr image needs it to back up to FUTO Backups") from None
        except subprocess.TimeoutExpired:
            raise FutoError(f"restic {' '.join(args)} didn't finish within {timeout // 60} minutes - "
                            f"check the FUTO Backups connection and try again") from None
        finally:
            if stdin is not None:
                stdin.close()
            if stdout is not None:
                stdout.close()
        if proc.returncode != 0:
            stderr = proc.stderr.decode("utf-8", "replace") if isinstance(proc.stderr, bytes) else (proc.stderr or "")
            cleaned = _clean_error(dest_cfg, stderr)
            message = f"restic {' '.join(args)} failed: {_hint(cleaned)}{cleaned}"
            raise FutoError(message, message, proc.returncode)
        if stdout_path:
            return ""
        return proc.stdout.decode("utf-8", "replace") if isinstance(proc.stdout, bytes) else (proc.stdout or "")


def _missing_repo(exc):
    """Whether a failure means the restic repository isn't initialised, as
    opposed to a wrong password or a broken connection."""
    detail = (getattr(exc, "detail", None) or str(exc)).lower()
    if "password" in detail or "unauthorized" in detail or "forbidden" in detail:
        return False
    return "repository does not exist" in detail or "unable to open config file" in detail


def ensure_repo(dest_cfg):
    """Create the restic repository on first use if the endpoint's repository
    exists but hasn't been initialised with restic. An existing repo, or a
    failure that isn't a missing repo, is left alone."""
    try:
        _run(dest_cfg, ["cat", "config"], timeout=60)
    except FutoError as exc:
        if not _missing_repo(exc):
            raise
        _run(dest_cfg, ["init"], timeout=120)


def _snapshots(dest_cfg):
    """Every snapshot as restic reports it, newest first."""
    out = _run(dest_cfg, ["snapshots", "--json", "--no-lock"], timeout=300, lock=False)
    if not out.strip():
        return []
    try:
        data = json.loads(out)
    except ValueError:
        raise FutoError("restic couldn't list the snapshots in this FUTO Backups repository") from None
    return [s for s in data if isinstance(s, dict) and s.get("id")]


def _paths(snapshot):
    """The /backuparr/... paths in a snapshot, without the leading slash."""
    paths = []
    for path in snapshot.get("paths") or []:
        if not isinstance(path, str):
            continue
        path = path[1:] if path.startswith("/") else path
        if path.startswith("backuparr/"):
            paths.append(path)
    return paths


def _is_backup(app, name):
    from destination_util import is_backup_folder, is_backup_name
    return bool(is_backup_folder(app)) and bool(is_backup_name(app, name))


def _find_hits(dest_cfg):
    """One `restic find` over /backuparr: every file in every snapshot, with
    its snapshot id, size and mtime. One listing instead of one per snapshot."""
    out = _run(dest_cfg, ["find", "--json", ROOT, "--no-lock"], timeout=300, lock=False)
    if not out.strip():
        return []
    try:
        data = json.loads(out)
    except ValueError:
        raise FutoError("restic couldn't list the backups in this FUTO Backups repository") from None
    return data if isinstance(data, list) else []


def _matches(hit, app=None, name=None):
    """The file matches in one hit that are Backuparr archives, optionally
    one app's."""
    found = []
    for match in hit.get("matches") or []:
        if match.get("type") != "file":
            continue
        path = (match.get("path") or "").lstrip("/")
        if not path.startswith("backuparr/"):
            continue
        match_app, sep, match_name = path[len("backuparr/"):].partition("/")
        if not sep or not _is_backup(match_app, match_name):
            continue
        if app is not None and match_app != app:
            continue
        if name is not None and match_name != name:
            continue
        found.append((f"{match_app}/{match_name}", match))
    return found


def list_entries(dest_cfg):
    """Backuparr's archives in the repository as rclone-style listing entries:
    Path "<app>/<name>", Name, Size, ModTime, IsDir False. One entry per
    archive, the newest snapshot if it was backed up more than once."""
    hits = _find_hits(dest_cfg)
    snapshots = {s["id"]: s.get("time") or "" for s in _snapshots(dest_cfg)}
    newest = {}
    for hit in hits:
        snap_time = snapshots.get(hit.get("snapshot"), "")
        for key, match in _matches(hit):
            if key not in newest or snap_time > newest[key][0]:
                newest[key] = (snap_time, {"Path": key, "Name": key.split("/", 1)[1],
                                          "Size": match.get("size"), "ModTime": match.get("mtime") or snap_time,
                                          "IsDir": False})
    return sorted((entry for _time, entry in newest.values()),
                  key=lambda e: e.get("ModTime") or "", reverse=True)


def snapshot_ids(dest_cfg, app=None, name=None):
    """Every snapshot holding the given archive (or any archive if app/name
    are None), oldest first."""
    times = {s["id"]: s.get("time") or "" for s in _snapshots(dest_cfg)}
    ids = set()
    for hit in _find_hits(dest_cfg):
        if _matches(hit, app, name):
            ids.add(hit.get("snapshot"))
    return sorted((id for id in ids if id), key=lambda id: times.get(id, ""))


def _latest_snapshots(dest_cfg):
    """The newest snapshot holding each app's archive, and every snapshot."""
    snapshots = _snapshots(dest_cfg)
    latest = {}
    for snapshot in snapshots:
        for path in _paths(snapshot):
            app, sep, name = path.partition("/")
            if not sep or not _is_backup(app, name):
                continue
            if app not in latest or (snapshot.get("time") or "") > (latest[app].get("time") or ""):
                latest[app] = snapshot
    return snapshots, latest


def retention_ids(dest_cfg, retention_days, now=None, only=None):
    """Snapshot ids retention should delete: every snapshot older than
    retention_days except each app's newest (which stays even if it's old,
    as the rclone destinations do). `only` limits it to one app."""
    cutoff = (now or datetime.now()) - timedelta(days=int(retention_days))
    snapshots, latest = _latest_snapshots(dest_cfg)
    keep = {s["id"] for s in latest.values()}
    ids = []
    for snapshot in snapshots:
        if snapshot["id"] in keep:
            continue
        if (snapshot.get("time") or "") >= cutoff.isoformat():
            continue
        if only is not None and not any(p.startswith(f"backuparr/{only}/") for p in _paths(snapshot)):
            continue
        ids.append(snapshot["id"])
    return sorted(ids)


def upload(dest_cfg, local_path, app, name):
    """Snapshot one archive into the repository at /backuparr/<app>/<name>."""
    ensure_repo(dest_cfg)
    _run(dest_cfg, ["backup", "--stdin", "--stdin-filename", f"{ROOT.lstrip('/')}/{app}/{name}"],
         stdin_path=local_path, timeout=None)


def fetch(dest_cfg, app, name, local_path):
    """Download one archive from its newest snapshot."""
    ids = snapshot_ids(dest_cfg, app, name)
    if not ids:
        raise FutoError(f"FUTO Backups has no backup of {app} named {name}")
    _run(dest_cfg, ["dump", ids[-1], f"{ROOT.lstrip('/')}/{app}/{name}"], stdout_path=local_path,
         timeout=None, lock=False)


def delete(dest_cfg, app, name):
    """Forget every snapshot holding one archive, so deleting a backup in
    History removes it from FUTO Backups too."""
    ids = snapshot_ids(dest_cfg, app, name)
    if ids:
        _run(dest_cfg, ["forget", "--prune", *ids], timeout=None)


def test(dest_cfg):
    """Check the endpoint and repository, creating the restic repository if
    the endpoint's repository isn't initialised yet."""
    ensure_repo(dest_cfg)
    _run(dest_cfg, ["snapshots", "--json", "--no-lock"], timeout=300, lock=False)


def space(dest_cfg):
    """restic doesn't report free space; the Overview shows none for it."""
    return {"total": None, "free": None}


def delete_snapshots(dest_cfg, ids):
    """Forget the given snapshots and prune unreferenced data."""
    ids = [i for i in ids if i]
    if ids:
        _run(dest_cfg, ["forget", "--prune", *ids], timeout=None)


def _endpoint_name(app, endpoints):
    """A FUTO endpoint name for an app: lowercase/digits/dashes/underscores,
    starting alphanumeric, max 63 chars, unique among this install's
    endpoints. FUTO requires /^[a-z0-9][a-z0-9_-]{0,62}$/."""
    base = re.sub(r"[^a-z0-9_-]", "-", (app or "").lower()).strip("-_") or "backuparr"
    base = base[:63]
    if not base[0].isalnum():
        base = "b" + base
    used = {ep.get("name") for ep in endpoints.values() if isinstance(ep, dict) and ep.get("name")}
    if base in used:
        # Another app (or a stale entry) owns the plain name; keep it
        # deterministic and short.
        digest = hashlib.sha256(app.encode("utf-8")).hexdigest()[:8]
        base = f"{base[:-1] if len(base) > 1 else base}-{digest}"[:63]
    return base


class FutoDestination:
    """One FUTO Backups destination with one restic endpoint per app.

    The destination config holds the API URL/key, the restic repository
    password, per-app append-only/retention settings, and the endpoints this
    install created (id, name, secret, repository). The secret is shown once
    by FUTO and stored here encrypted at rest; deleting the endpoint entry
    and creating again is how a lost secret is recovered.
    """

    def __init__(self, dest_cfg, persist=None):
        self.cfg = dest_cfg
        self.persist = persist
        self._port = None
        self._synced = False

    # -- settings ---------------------------------------------------------
    def _app_setting(self, app, key, default=None):
        entry = (self.cfg.get("apps") or {}).get(app) or {}
        value = entry.get(key)
        return default if value is None else value

    def append_only(self, app):
        return bool(self._app_setting(app, "append_only", bool(self.cfg.get("append_only", False))))

    def retention_days(self, app, fallback=None):
        value = self._app_setting(app, "retention_days", None)
        if isinstance(value, int) and not isinstance(value, bool) and value >= 1:
            return value
        own = self.cfg.get("retention_days")
        if isinstance(own, int) and not isinstance(own, bool) and own >= 1:
            return own
        return fallback

    def _endpoints(self):
        return self.cfg.setdefault("endpoints", {})

    def _endpoint(self, app):
        return (self.cfg.get("endpoints") or {}).get(app)

    def _sync_endpoints(self):
        """Drop endpoint entries FUTO no longer has (deleted in the web app),
        so the next ensure creates a fresh credential. Requires the API key."""
        try:
            data = futo_api.list_endpoints(self.cfg["api_url"], self.cfg["api_key"])
        except futo_api.FutoAPIError as exc:
            raise FutoError(str(exc)) from None
        alive = {e.get("id") for e in data.get("endpoints") or [] if isinstance(e, dict)}
        self._synced = True
        if data.get("port"):
            self._port = int(data["port"])
        endpoints = self._endpoints()
        for app, ep in list(endpoints.items()):
            if isinstance(ep, dict) and ep.get("id") and ep["id"] not in alive:
                log.warning("FUTO endpoint for %s is gone; it will be recreated", app)
                endpoints.pop(app, None)
        return data

    def _restic_base(self):
        """The base URL of the endpoint listener. The card can set one
        explicitly (for a reverse proxy or a different published port);
        otherwise it's the FUTO API's host with the endpoint port from the
        API (22677 by default)."""
        explicit = (self.cfg.get("restic_url") or "").strip()
        if explicit:
            return explicit.rstrip("/") + "/"
        if self._port is None:
            try:
                data = futo_api.list_endpoints(self.cfg["api_url"], self.cfg["api_key"])
                self._port = int(data.get("port") or 22677)
            except futo_api.FutoAPIError as exc:
                # The API is for managing endpoints; a saved endpoint can
                # still be used with the documented default port.
                log.warning("couldn't read the FUTO API for its endpoint port (%s); using 22677", exc)
                self._port = 22677
        api = urlsplit(self.cfg["api_url"])
        if not api.hostname:
            raise FutoAPIError("FUTO Backups: the API URL must include a host")
        return f"{api.scheme or 'http'}://{api.hostname}:{self._port}/"

    def _sync_if_needed(self):
        if not self._synced:
            self._sync_endpoints()

    def _repo(self, app, create=True):
        # A write syncs first so a deleted endpoint is recreated instead of
        # failing with a stale credential. If the API is unreachable, a saved
        # endpoint still works; the next run with the API up can recreate it.
        if create:
            try:
                self._sync_if_needed()
            except FutoError as exc:
                ep = self._endpoint(app)
                if not (ep and ep.get("id") and ep.get("secret")):
                    raise
                log.warning("couldn't check the FUTO API; using the saved endpoint for %s: %s", app, exc)
        ep = self._endpoint(app)
        if create and (not ep or not ep.get("id") or not ep.get("secret")):
            ep = self.ensure_endpoint(app)
        if not ep or not ep.get("id") or not ep.get("secret"):
            raise FutoError(f"FUTO Backups has no endpoint for {app}")
        try:
            restic_base = self._restic_base()
        except FutoAPIError as exc:
            raise FutoError(str(exc)) from None
        return {"url": restic_base, "name": ep["name"], "secret": ep["secret"],
                "repo_password": self.cfg["repo_password"]}

    def ensure_endpoint(self, app):
        """Create the app's endpoint if this install doesn't have one. The
        endpoint's secret is stored in config (encrypted at rest) immediately."""
        self._sync_if_needed()
        ep = self._endpoint(app)
        if ep and ep.get("id") and ep.get("secret"):
            return ep
        try:
            name = _endpoint_name(app, self._endpoints())
            endpoint, secret = futo_api.create_endpoint(self.cfg["api_url"], self.cfg["api_key"], name,
                                                        self.append_only(app))
        except futo_api.FutoAPIError as exc:
            raise FutoError(str(exc)) from None
        ep = {"id": endpoint["id"], "name": endpoint["name"], "secret": secret,
              "append_only": bool(endpoint.get("appendOnly", self.append_only(app))),
              "repository_id": endpoint.get("repositoryId")}
        self._endpoints()[app] = ep
        if self.persist:
            self.persist(self.cfg)
        log.info("created FUTO restic endpoint %s for %s", ep["name"], app)
        return ep

    # -- operations -------------------------------------------------------
    def upload(self, app, local_path, name):
        upload(self._repo(app), local_path, app, name)

    def fetch(self, app, name, local_path):
        fetch(self._repo(app, create=False), app, name, local_path)

    def delete(self, app, name):
        delete(self._repo(app, create=False), app, name)

    def list_entries(self, app=None):
        if app is not None:
            ep = self._endpoint(app)
            if not ep or not ep.get("id") or not ep.get("secret"):
                return []
            try:
                return list_entries(self._repo(app, create=False))
            except FutoError as exc:
                # A brand-new endpoint's repository isn't initialised yet;
                # that's an empty history, not a failure.
                if "repository does not exist" in str(exc).lower():
                    return []
                raise
        entries = []
        for app_id in self._endpoints():
            try:
                entries.extend(self.list_entries(app_id))
            except FutoError as exc:
                if "repository does not exist" not in str(exc).lower():
                    raise
        return entries

    def retain(self, apps, now, retention_for):
        """Apply each app's retention to its own endpoint and return every
        archive key still present (for manifest reconciliation). Returns None
        when FUTO can't be listed at all, so the caller doesn't rewrite the
        manifest as if every backup had disappeared."""
        try:
            self._sync_if_needed()
            present = {e["Path"] for e in self.list_entries()}
        except FutoError as exc:
            log.warning("couldn't list FUTO endpoints for retention: %s", exc)
            return None
        for app in apps:
            ep = self._endpoint(app)
            if not ep or not ep.get("id") or not ep.get("secret"):
                continue
            try:
                repo = self._repo(app, create=False)
                ids = retention_ids(repo, retention_for(app), now=now)
                if ids:
                    delete_snapshots(repo, ids)
            except FutoError as exc:
                # A deleted endpoint or a repo FUTO won't serve: skip this
                # app's retention this run; the next upload recreates/retries.
                log.warning("retention for %s skipped: %s", app, exc)
        return present

    def test(self):
        """Check the API key and every existing endpoint's repository,
        initialising a repository that isn't initialised yet."""
        self._sync_endpoints()
        for app, ep in list(self._endpoints().items()):
            if not (ep.get("id") and ep.get("secret")):
                continue
            repo = self._repo(app, create=False)
            ensure_repo(repo)
            _run(repo, ["snapshots", "--json", "--no-lock"], timeout=300, lock=False)

    def space(self):
        return {"total": None, "free": None}

