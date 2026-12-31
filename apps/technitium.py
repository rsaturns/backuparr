"""Backup/restore driver for Technitium DNS Server (#288).

Read at v15.6.2 (tag commit 0dd592aad21e, 2026-10-17) and checked in the lab
on 15.0.0 and 15.6.2. 15.0 is the oldest supported: it's the first to take
an API token as "Authorization: Bearer", so the token never goes in a URL.
Technitium writes its version without a final ".0" (15.0 is Docker tag
15.0.0); the manifest keeps it as Technitium writes it.

TEST CONNECTION: GET /api/user/session/get (no permission needed) gives the
version, whether the server is in a cluster and the token's permissions:
the card's token is a dedicated user's with Settings: Delete, which the
backup needs. Technitium answers every API error with HTTP 200 and a JSON
"status" of "error" or "invalid-token". Every request goes through
SameHostSession; a self-signed certificate is trusted on the card and pinned.

BACKUP: GET /api/settings/backup with every item but "logs" (the server's
own log files: the card's Include log files switch adds them). Technitium
writes the zip to a temporary file, sends it and deletes it: there's no copy
in Technitium to list or delete. check_backup() reads every member back
(the zip's CRCs) and needs auth.config, dns.config and webservice.config:
an empty zip restored with deleteExistingFiles deletes the server's zones.
Databases under apps/ (the Query Logs (Sqlite) app's) are copied while in
use, so they aren't checked as SQLite. The version recorded is the API's at
backup time: the zip doesn't hold one.

RESTORE: POST /api/settings/restore, multipart, with the items the backup
holds and deleteExistingFiles. "logs" only goes when the backup has log
files, so the server's own aren't deleted otherwise. Restoring auth.config
adds the user running the restore, and its session, to the restored users,
in Administrators: so the restore never uses the card's token. It takes an
administrator's one-off token from Restore to a different target, even at
the card's URL (restore_needs_own_key), checked with /api/user/profile/get,
and logs it out afterwards, which deletes it. A cluster restore (the target
is in one, or the backup holds cluster.config) needs the Restore tab's tick
(confirm_cluster). Technitium answers before its web service restarts with
the restored settings; the restore then waits up to 5 minutes for it at the
same address and checks the card's token there.
"""
import logging
import os
import re
import time
import zipfile
import zlib

import requests

from apps import cert_pin
from apps.base import AppError, poll_until, reached_app
from apps.http_headers import with_headers
from apps.multipart import MultipartFile
from apps.servarr import SameHostSession, UnsendableError

logger = logging.getLogger(f"backuparr.{__name__}")

MIN_VERSION = (15, 0)
_VERSION = re.compile(r"(\d+)\.(\d+)(?:\.(\d+))?(?:\.\d+)?")
# Each wait (#288): Technitium makes its backup and applies a restore while
# the request waits, then restarts its web service.
_BACKUP_TIMEOUT_S = 60 * 60
_RESTORE_TIMEOUT_S = 60 * 60
BACK_UP_S = 5 * 60
_POLL_S = 3
# Technitium restarts its web service 2 s after answering the restore
# (DnsWebService.RestartService): until then the old one still answers, so
# the wait for it starts later, padded for slow hardware.
RESTART_PAUSE_S = 15
_MIB = 1024 * 1024
_ADMINISTRATORS = "Administrators"
# Technitium refuses a larger upload, in its own web console too
# (DnsWebService: MaxRequestBodySize = int.MaxValue); 4 KiB for the form
# around the zip.
MAX_RESTORE = 2 ** 31 - 1 - 4096
_TOO_BIG = ("over 2 GiB, more than Technitium takes back in a restore: unzip it into a new Technitium's config folder by "
            "hand (see its page in the docs)")
_PARTLY = ("Technitium may be only partly restored - check its log, and delete the one-off token there "
           "(Administration > Sessions)")

# What a version before 15.0 answers: it takes the token only in the URL or a
# form (14.3.0 in the lab; 15.x says "invalid-token" when there's none).
_NO_HEADER = "Parameter 'token' missing"

# The backup's items, in the API's names, and the zip members that belong
# to each (DnsWebService.BackupConfigAsync). A certificate file kept in the
# config folder goes with dnsSettings or webServiceSettings.
_FILES = {"authConfig": "auth.config", "clusterConfig": "cluster.config", "webServiceSettings": "webservice.config",
          "dnsSettings": "dns.config", "logSettings": "log.config", "allowedZones": "allowed.config",
          "blockedZones": "blocked.config", "blockLists": "blocklist.config"}
_FOLDERS = {"zones": "zones/", "blockLists": "blocklists/", "apps": "apps/", "scopes": "scopes/", "stats": "stats/",
            "logs": "logs/"}
ITEMS = ("authConfig", "clusterConfig", "webServiceSettings", "dnsSettings", "logSettings", "zones", "allowedZones",
         "blockedZones", "blockLists", "apps", "scopes", "stats", "logs")
REQUIRED = ("auth.config", "dns.config", "webservice.config")
# The items as the log names them.
_WORDS = {"authConfig": "users, groups and API tokens", "clusterConfig": "cluster settings",
          "webServiceSettings": "web service settings", "dnsSettings": "DNS settings", "logSettings": "log settings",
          "zones": "zones", "allowedZones": "allowed zones", "blockedZones": "blocked zones",
          "blockLists": "block lists", "apps": "DNS apps", "scopes": "DHCP scopes", "stats": "dashboard stats",
          "logs": "log files"}


class TechnitiumError(AppError):
    pass


def _refusal(message):
    """An error for an install or token a backup or restore can't use: it answered."""
    error = TechnitiumError(message)
    error.refusal = True
    return error


def version_tuple(text):
    """(15, 6, 2) for "15.6.2" and (15, 0, 0) for "15.0"; None otherwise."""
    match = _VERSION.fullmatch(text or "")
    return tuple(int(part or 0) for part in match.groups()) if match else None


# The backup file -----------------------------------------------------------

def _safe_name(name):
    parts = name.split("/")
    return bool(name) and not name.startswith("/") and "\\" not in name and ".." not in parts and ":" not in parts[0]


def check_backup(path):
    """The archive check (archive_check's _SINGLE_FILE), and again before a
    restore sends anything. Returns {"items": the API's names of the items
    it holds, "logs": it holds log files, "cluster": it holds
    cluster.config}. Raises TechnitiumError saying what's wrong."""
    try:
        with zipfile.ZipFile(path) as archive:
            names = [info.filename for info in archive.infolist() if not info.is_dir()]
            outside = next((name for name in names if not _safe_name(name)), None)
            bad = None if outside else archive.testzip()
    except (OSError, zipfile.BadZipFile, EOFError, zlib.error, NotImplementedError) as exc:
        raise TechnitiumError(f"technitium: it's damaged or not a zip ({type(exc).__name__})") from None
    if outside:
        raise TechnitiumError(f"technitium: {outside[:80]} in it points outside the backup")
    if bad:
        raise TechnitiumError(f"technitium: {bad[:80]} in it is damaged")
    for name in REQUIRED:
        if name not in names:
            raise TechnitiumError(f"technitium: {name} is missing from it")
    present = set(names)
    items = [item for item in ITEMS
             if _FILES.get(item) in present or (item in _FOLDERS and any(n.startswith(_FOLDERS[item]) for n in names))]
    return {"items": items, "logs": "logs" in items, "cluster": "clusterConfig" in items}


# The app ---------------------------------------------------------------------

class TechnitiumApp:
    def __init__(self, url, api_key, include_logs=False, trusted_cert=None, timeout=60):
        self.url = url.rstrip("/")
        self.api_key = api_key
        self.include_logs = bool(include_logs)
        self.trusted_cert = trusted_cert
        self.timeout = timeout
        self.request_headers = {}  # configure_app_headers' rows, for the sessions after a restore too
        self.session = self._session(trusted_cert)
        self._made_version = None
        self.made_details = None

    def set_request_headers(self, headers):
        """The global request headers (apps/http_headers): the sessions made
        after a restore's restart need them through a proxy too."""
        self.request_headers = dict(headers)

    # ----------------------------------------------------------------- API --
    def _session(self, trusted_cert):
        session = SameHostSession(self.url)
        session.headers.update({"Accept": "application/json"})
        cert_pin.pin(session, "technitium", trusted_cert)
        with_headers(session, self.url, self.request_headers)
        if hasattr(self, "session"):
            session.hooks["response"].extend(self.session.hooks["response"])  # note_refusals
        return session

    def _request(self, method, path, token=None, session=None, **kwargs):
        headers = kwargs.pop("headers", {})
        headers["Authorization"] = f"Bearer {token or self.api_key}"
        kwargs.setdefault("timeout", self.timeout)
        return (session or self.session).request(method, f"{self.url}{path}", headers=headers,
                                                 allow_redirects=False, **kwargs)

    @staticmethod
    def _message(body, token):
        """Technitium's own error text, without the token, or ""."""
        text = body.get("errorMessage") if isinstance(body.get("errorMessage"), str) else ""
        for secret in filter(None, (token,)):
            text = text.replace(secret, "[token]")
        return " ".join(text.split())[:200]

    def _answer(self, res, token=None, doing="answer"):
        """The JSON object of a successful API call. Raises TechnitiumError:
        Technitium's own message when it refused."""
        if res.status_code != 200:
            raise TechnitiumError(f"technitium: Technitium didn't {doing} (HTTP {res.status_code}) - check the URL "
                                  "(e.g. http://technitium:5380)")
        try:
            body = res.json()
        except ValueError:
            body = None
        if not isinstance(body, dict) or not isinstance(body.get("status"), str):
            raise TechnitiumError("technitium: no Technitium DNS Server at this URL - check it "
                                  "(e.g. http://technitium:5380)")
        if body["status"] == "invalid-token":
            raise TechnitiumError("technitium: the API token was refused - check it, or make a new one in "
                                  "Administration > Sessions in Technitium")
        if body["status"] != "ok":
            message = self._message(body, token or self.api_key)
            if message.startswith(_NO_HEADER):
                raise _refusal("technitium: this Technitium is too old to take the API token safely - update it to "
                               "15.0 or newer")
            raise _refusal(f"technitium: Technitium refused it{': ' + message if message else ''}")
        return body

    def _session_info(self, token=None, session=None):
        """/api/user/session/get's "info" for token (the card's by default):
        version, clusterInitialized, permissions. Checks it's 15.0 or newer."""
        body = self._answer(self._request("GET", "/api/user/session/get", token=token, session=session), token)
        info = body.get("info")
        version = info.get("version") if isinstance(info, dict) else None
        if not isinstance(version, str) or not version.strip():
            raise TechnitiumError("technitium: Technitium didn't say its version")
        version = version.strip()
        found = version_tuple(version)
        if found is None:
            raise _refusal(f"technitium: Technitium {version[:40]} isn't a release Backuparr knows - use 15.0 or newer")
        if found[:2] < MIN_VERSION:
            raise _refusal(f"technitium: Technitium {version} is too old - update it to 15.0 or newer")
        return {**info, "version": version}

    def _check(self):
        """The card token's session info, once it's checked the token has
        Settings: Delete. Changes nothing."""
        info = self._session_info()
        settings = (info.get("permissions") or {}).get("Settings") if isinstance(info.get("permissions"), dict) else None
        if not (isinstance(settings, dict) and settings.get("canDelete") is True):
            raise _refusal("technitium: the API token's user doesn't have Settings: Delete, which the backup needs - "
                           "give it that permission in Administration > Permissions")
        return info

    def app_version(self):
        """The version this run's backup records, else Technitium's own (the
        Restore tab asks it with the one-off token)."""
        return self._made_version or self._session_info()["version"]

    def test_connection(self):
        info = self._check()
        cluster = ", in a cluster: this card backs up the node at this URL" if info.get("clusterInitialized") else ""
        return f"technitium {info['version']} reachable, the API token has Settings: Delete{cluster}"

    # ----------------------------------------------------------- backup --
    def backup(self, dest_dir):
        os.makedirs(dest_dir, exist_ok=True)
        self._made_version = None
        self.made_details = None
        version = self._check()["version"]
        params = {item: "true" for item in ITEMS if item != "logs"}
        params["logs"] = "true" if self.include_logs else "false"
        path = os.path.join(dest_dir, "technitium-backup.zip")
        logger.info("technitium: asking Technitium for a backup%s...",
                    " with its log files" if self.include_logs else "")
        try:
            with self._request("GET", "/api/settings/backup", params=params, stream=True,
                               headers={"Accept": "application/zip, application/json", "Accept-Encoding": "identity"},
                               timeout=(self.timeout, _BACKUP_TIMEOUT_S)) as res:
                kind = (res.headers.get("Content-Type") or "").split(";")[0].strip().lower()
                if res.status_code != 200 or kind != "application/zip":
                    self._answer(res, doing="make a backup")
                    raise TechnitiumError("technitium: Technitium didn't send a backup - see its log")
                expected = res.headers.get("Content-Length")
                with open(path, "wb") as f:
                    for chunk in res.iter_content(chunk_size=_MIB):
                        f.write(chunk)
        except requests.RequestException as exc:
            raise TechnitiumError(f"technitium: the backup's download failed ({type(exc).__name__})") from None
        if expected and expected.isdigit() and os.path.getsize(path) != int(expected):
            raise TechnitiumError("technitium: the backup's download was cut short - back up again")
        logger.info("technitium: downloaded the backup (%d bytes), checking it...", os.path.getsize(path))
        info = check_backup(path)
        self._made_version = version
        self.made_details = {"cluster": info["cluster"], "logs": info["logs"]}
        if os.path.getsize(path) > MAX_RESTORE:
            self.made_details["too_big"] = True
            logger.warning("technitium: this backup is %s. To make it smaller, lower maxLogDays or maxLogRecords in "
                           "the Query Logs (Sqlite) app's config%s", _TOO_BIG,
                           ", or turn off Include log files" if self.include_logs else "")
        return path

    # ---------------------------------------------------------- restore --
    @staticmethod
    def restore_notices(details):
        """What the Restore tab says about a backup before its restore, from
        what was recorded when it was made."""
        if (details or {}).get("logs"):
            return ["This backup holds Technitium's log files, which replace the server's own."]
        return []

    def _admin_check(self):
        """Checks the token given for this restore is an administrator's.
        Returns its session info."""
        body = self._answer(self._request("GET", "/api/user/profile/get"))
        profile = body.get("response") if isinstance(body.get("response"), dict) else {}
        groups = profile.get("memberOfGroups")
        if not (isinstance(groups, list) and _ADMINISTRATORS in groups):
            raise _refusal("technitium: the token given for this restore isn't an administrator's - make one for a "
                           "user in Administrators on this Technitium, and enter it under Restore to a different target")
        return self._session_info()

    @staticmethod
    def check_restore_backup(_file, details):
        """The Restore tab's check of the backup picked, from what was
        recorded when it was made."""
        if details.get("too_big"):
            raise _refusal(f"technitium: this backup is {_TOO_BIG}")

    def check_restore_target(self):
        """The Restore tab's check, after the version check: the token given
        for this restore is an administrator's."""
        self._admin_check()

    def restore_asks(self, details):
        """The restore_fields the Restore tab asks for before this backup's
        restore: the cluster tick when the backup holds cluster.config or
        the target is in a cluster."""
        if (details or {}).get("cluster") or self._session_info().get("clusterInitialized"):
            return ["confirm_cluster"]
        return []

    def _send(self, path, items):
        """POST /api/settings/restore. Raises TechnitiumError, saying whether
        anything may have changed."""
        params = {item: "true" for item in items}
        params["deleteExistingFiles"] = "true"
        body = MultipartFile(path, "file", "backup.zip", "application/zip")
        try:
            res = self._request("POST", "/api/settings/restore", params=params, data=body,
                                headers={"Content-Type": body.content_type},
                                timeout=(self.timeout, _RESTORE_TIMEOUT_S))
        except requests.RequestException as exc:
            if reached_app(exc):
                raise TechnitiumError(f"technitium: the restore's answer didn't arrive ({type(exc).__name__}): "
                                      f"{_PARTLY}") from None
            raise TechnitiumError(f"technitium: couldn't reach Technitium ({type(exc).__name__}), so nothing was "
                                  "restored") from None
        finally:
            body.close()
        try:
            self._answer(res, doing="restore the backup")
        except TechnitiumError as exc:
            raise TechnitiumError(f"{exc}: {_PARTLY}") from None

    def _log_out(self, session, before):
        """Deletes the one-off token. In a cluster the primary node holds the
        API tokens: logging out on another node leaves it there (seen in the
        lab), so it's deleted on the primary too, through this node, which
        needs the token for that. before: the session info from before the
        restore, as the token was made in that cluster; the restored one can
        name another primary (a backup from before a node was promoted), or
        be a cluster this server was never in. This node is always logged
        out, as only the primary can delete it otherwise. Returns None once
        it's gone, else where it's left: "primary" or "here"."""
        nodes = before.get("clusterNodes") if before.get("clusterInitialized") else None
        nodes = [n for n in nodes if isinstance(n, dict)] if isinstance(nodes, list) else []
        primary = next((n for n in nodes if n.get("type") == "Primary"), {})
        left = None
        if primary.get("name") and primary.get("state") != "Self":
            try:
                self._answer(self._request("GET", "/api/admin/sessions/delete", session=session, params={
                    "node": primary["name"], "partialToken": self.api_key[:16]}))
            except (AppError, requests.RequestException):
                left = "primary"
                logger.warning("technitium: couldn't delete the one-off token on the cluster's primary node (%s) - "
                               "delete it there (Administration > Sessions)", primary["name"])
        try:
            self._answer(self._request("GET", "/api/user/logout", session=session))
        except (AppError, requests.RequestException):
            logger.warning("technitium: couldn't log out the one-off token - delete it in Technitium "
                           "(Administration > Sessions)")
            return left or "here"
        if left is None:
            logger.info("technitium: logged out the one-off token, which deletes it%s", ": the cluster's other nodes "
                        "stop taking it at their next sync, within 15 minutes by default" if len(nodes) > 1 else "")
        return left

    def _answers(self, session, token):
        """Technitium's session info once token works on session, else None."""
        try:
            return self._session_info(token, session)
        except cert_pin.CertificateUntrusted:
            raise
        except (TechnitiumError, UnsendableError, requests.RequestException):
            return None

    def restore_from_file(self, local_path, card_key=None, card_cert=None, confirm_cluster=False):
        """Restores the backup with the token given for this restore (an
        administrator's). card_key: the card's own token, when the restore
        goes to the card's URL, checked afterwards; card_cert: the
        certificate the card trusts. Returns {"back": Technitium answered
        again at this address, "version", "key_ok": the card's token works
        (None when not checked), "logged_out": the one-off token was
        deleted, "token_left": None, or where it still is ("primary" or
        "here"), "certificate": "untrusted" when it came back with one
        Backuparr doesn't trust, "restore" when, at the card's URL, it has the
        one trusted for this restore only and the card's token wasn't sent}."""
        logger.info("technitium: checking the backup...")
        if os.path.getsize(local_path) > MAX_RESTORE:
            raise _refusal(f"technitium: nothing was changed, as this backup is {_TOO_BIG}")
        info = check_backup(local_path)
        if card_key and card_key == self.api_key:
            raise _refusal("technitium: Backuparr doesn't restore with the card's API token - enter an "
                           "administrator's one-off token under Restore to a different target")
        target = self._admin_check()
        if (info["cluster"] or target.get("clusterInitialized")) and not confirm_cluster:
            raise _refusal("technitium: this is a cluster restore, so nothing was restored - read the cluster "
                           "warning on the Restore tab and tick it to go ahead")
        logger.info("technitium: sending the backup to Technitium - it replaces %s with the backup's...",
                    ", ".join(_WORDS[item] for item in info["items"]))
        self._send(local_path, info["items"])
        logger.info("technitium: Technitium restored the backup and restarts its web service")
        time.sleep(RESTART_PAUSE_S)
        # New sessions: the web service restarts with the restored settings,
        # which can bring back the card's certificate.
        sessions = [self._session(self.trusted_cert)]
        if card_cert and card_cert != self.trusted_cert:
            sessions.append(self._session(card_cert))

        def back():
            """(its session info, the session that reached it), or None."""
            for session in sessions:
                try:
                    info = self._answers(session, self.api_key)
                    return (info, session) if info else None
                except cert_pin.CertificateUntrusted:
                    continue
            return "untrusted", None

        answered = poll_until(back, BACK_UP_S, _POLL_S, on_wait=lambda seconds: logger.info(
            "technitium: still waiting for Technitium to come back at the same address (%ds)...", seconds))
        now, session = answered or (None, None)
        result = {"back": isinstance(now, dict), "version": None, "key_ok": None, "logged_out": False,
                  "token_left": "here", "certificate": "untrusted" if now == "untrusted" else None, "items": info["items"]}
        if not result["back"]:
            if now == "untrusted":
                logger.warning("technitium: Technitium came back with a certificate Backuparr doesn't trust - trust it "
                               "in Settings, then delete the one-off token in Technitium (Administration > Sessions)")
            else:
                logger.warning("technitium: Technitium didn't answer at the same address within %d minutes: its "
                               "address, port or certificate may have changed - update Settings, then delete the "
                               "one-off token in Technitium (Administration > Sessions)", BACK_UP_S // 60)
            logger.info("technitium: check Technitium's log for any files it couldn't restore")
            return result
        result["version"] = now["version"]
        logger.info("technitium: Technitium %s is back", now["version"])
        if card_key and session is sessions[0] and self.trusted_cert and self.trusted_cert != card_cert:
            # The card trusts another certificate: never its token over this
            # one (as Portainer's, #283's review).
            result["certificate"] = "restore"
            logger.warning("technitium: Technitium has the certificate trusted for this restore, which isn't the one "
                           "Settings trusts - trust it in Settings, then run Test connection")
        elif card_key:
            try:
                result["key_ok"] = self._answers(session, card_key) is not None
            except cert_pin.CertificateUntrusted:
                # Its web service restarted only now, with another certificate:
                # the restore is done all the same.
                result["certificate"] = "untrusted"
                logger.warning("technitium: Technitium came back with a certificate Backuparr doesn't trust - trust it "
                               "in Settings, then run Test connection")
            if result["key_ok"] is False:
                logger.warning("technitium: the API token in Settings doesn't work with the restored data: make a new "
                               "one and run Test connection")
        result["token_left"] = self._log_out(session, target)
        result["logged_out"] = result["token_left"] is None
        logger.info("technitium: check Technitium's log for any files it couldn't restore")
        return result
