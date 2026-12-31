"""Backup/restore driver for TrueNAS (#293): its configuration, not the data
in its pools.

Read at 25.10.9 (tag commit 7fa2943ff6de, 2026-12-10) and 27.0.1 (4075b6d5811f,
2026-12-09), and checked in the lab on 25.10.0, 25.10.9 and 27.0.1.
Community Edition and Enterprise from 25.10.0, the first release with
everything used here; CORE and Enterprise HA pairs aren't supported.

THE API: JSON-RPC 2.0 over a WebSocket, pinned to /api/v25.10.0 (API_VERSION)
so a TrueNAS update can't change a call under Backuparr: each release serves
its own API version and the older ones it still carries. GET /api/versions
lists them without a sign-in, so a TrueNAS too old (25.04: no v25.10.0 yet)
or one that dropped it is told apart before anything else.
tests/test_truenas_api.py and the weekly security scan check the newest
TrueNAS releases still carry API_VERSION and haven't scheduled any of
API_METHODS for removal.

SIGNING IN: auth.login_ex with API_KEY_PLAIN (the card's username and the
account's API key; user-linked keys skip 2FA). TrueNAS revokes a key sent
over anything it doesn't count as secure, so the driver refuses an http://
address before anything is sent, and the docs warn about a reverse proxy
that talks HTTP to TrueNAS. A refused (AUTH_ERR) or expired key is never
retried. Each step signs in once on a fresh connection: TrueNAS closes one
left idle for 60 seconds. auth.me says whether the account has the
FULL_ADMIN role, which config.save and config.upload need.

BACKUP: core.download("config.save", [{"secretseed": true,
"root_authorized_keys": true}], ...) runs the export and answers a job id
and a single-use /_download/<id>?auth_token=... URL, valid from this
address for 300 s; unbuffered, the job waits until it's fetched (at most 60
s). The file is an uncompressed tar of freenas-v1.db (the configuration
database), pwenc_secret (the seed its encrypted fields need) and the
authorized_keys of root, admin and truenas_admin where they exist; 27 also
adds snmp_engine_id. It's kept as TrueNAS makes it. Nothing stays on the
NAS. The database records no TrueNAS version, so the backup's version is
system.version's, read in the same session.

RESTORE: config.upload (FULL_ADMIN) through POST /_upload: a "data" part
naming the method, then the file, signed in with a single-use token from
auth.generate_token (never the API key, never saved). TrueNAS checks the
file with its migrate tool, stages it and reboots 10 s after the job ends;
GET /api/boot_id (no sign-in) answers a new id once it's back. The restored
database brings back the keys it had when it was saved, so the card's key
works afterwards only if it was there. The restored configuration also
brings back the backed-up web UI certificate, so a new install's own
certificate is trusted for one restore (restore_trusts_certificate).
"""
import json
import logging
import os
import re
import socket
import ssl
import tarfile
import threading
import time
from urllib.parse import urlsplit

import requests
import websocket

from apps import cert_pin
from apps.http_headers import with_headers
from apps.base import AppError, poll_until, reached_app
from apps.multipart import MultipartFile
from apps.servarr import SameHostSession

logger = logging.getLogger(f"backuparr.{__name__}")

# The API version every call goes to, and every method called: the API
# check (scripts/truenas_api_check.py) reads both from here.
API_VERSION = "v25.10.0"
API_METHODS = ("auth.login_ex", "auth.me", "auth.generate_token", "system.version", "core.download",
               "core.get_jobs", "config.save", "config.upload")
MIN_RELEASE = "25.10"

BACKUP_FILE = "truenas-config.tar"
DATABASE = "freenas-v1.db"
SECRET_SEED = "pwenc_secret"
# The tar's members, as config.save names them: the database and secret
# seed always (Backuparr asks for the seed), the rest where they exist.
REQUIRED_MEMBERS = (DATABASE, SECRET_SEED)
OPTIONAL_MEMBERS = ("root_authorized_keys", "admin_authorized_keys", "truenas_admin_authorized_keys",
                    "snmp_engine_id")
# _open's certificate when none is given: the driver's own.
_OWN_CERT = object()
# config.upload refuses anything larger (plugins/config.py's max_size).
MAX_UPLOAD = 10 * 1024 * 1024
_SQLITE_MAGIC = b"SQLite format 3\x00"
_FULL_ADMIN = "FULL_ADMIN"
_TOKEN_TTL_S = 300
_CONNECT_S = 30
_CALL_S = 120
_HTTP_S = 60
# Padded for a slow NAS, each at most 1 h (#293): the export took a second
# in the lab, the restore's job ~50 s, the reboot 50-75 s more.
_EXPORT_S = 30 * 60
_JOB_S = 30 * 60
BACK_UP_S = 60 * 60
# After a restore's reboot, TrueNAS takes sign-ins but doesn't answer them
# until it has finished starting (~40 s after its new boot id in the lab);
# then its answer is final: a key the restored configuration lacks gets
# AUTH_ERR at once.
_STARTING_LOGIN_S = 30
_KEEPALIVE_S = 20
_POLL_S = 5
_JOB_POLL_S = 2
_ABOUT_KEY = ("make a new one in TrueNAS (Credentials > Users, the account's API keys) for an account with the Full "
              "Admin role, and enter it with that account's username")
_LOG = "TrueNAS's middleware log (/var/log/middlewared.log)"
_VERSION_NAME = re.compile(r"v(\d+)\.(\d+)\.(\d+)")


class TrueNASError(AppError):
    pass


def _refusal(message):
    """An error for a TrueNAS a backup or restore can't use: it answered."""
    error = TrueNASError(message)
    error.refusal = True
    return error


class _KeyRefused(TrueNASError):
    """TrueNAS answered the sign-in, refusing the key (never retried)."""

    def __init__(self, message, kind):
        super().__init__(message)
        self.kind = kind  # "AUTH_ERR" or "EXPIRED"


class _RpcError(TrueNASError):
    """A JSON-RPC error answer: errname is TrueNAS's (EACCES, ...)."""

    def __init__(self, message, errname="", reason="", code=None):
        super().__init__(message)
        self.errname, self.reason, self.code = errname, reason, code


class _Closed(Exception):
    """The WebSocket closed."""


# The backup file -----------------------------------------------------------

def check_backup(path, check_db=None):
    """archive_check's check: the tar config.save makes, whole. check_db
    (fileobj), if given, runs SQLite's quick check on the database and
    returns its problems or None. Returns the members' names. Raises
    TrueNASError saying what's wrong."""
    size = os.path.getsize(path)
    if size > MAX_UPLOAD:
        raise TrueNASError(f"truenas: it's {size // (1024 * 1024)} MB, over the 10 MB TrueNAS takes back")
    names = []
    try:
        with tarfile.open(path, "r:") as tar:
            for member in tar:
                if member.name in names:
                    raise TrueNASError(f"truenas: it holds {member.name} twice")
                shown = "".join(c if c.isprintable() else "?" for c in member.name)[:100]
                if not member.isfile():
                    raise TrueNASError(f"truenas: {shown} in it isn't a file")
                if member.name not in REQUIRED_MEMBERS + OPTIONAL_MEMBERS:
                    # config.upload restores the first .db it finds in place
                    # of freenas-v1.db, so another one is never let through.
                    if member.name.lower().endswith(".db") or member.name.startswith("/") or ".." in member.name:
                        raise TrueNASError(f"truenas: it holds {shown}, which a TrueNAS configuration backup never "
                                           "does")
                    # A file a newer TrueNAS adds (27 added snmp_engine_id):
                    # kept, as TrueNAS made it (#293's review).
                    logger.info("truenas: the backup also holds %s, which this Backuparr doesn't know - kept as "
                                "TrueNAS made it", shown)
                names.append(member.name)
                with tar.extractfile(member) as f:
                    if member.name == DATABASE:
                        if f.read(len(_SQLITE_MAGIC)) != _SQLITE_MAGIC:
                            raise TrueNASError(f"truenas: {DATABASE} in it isn't a TrueNAS database")
                        f.seek(0)
                        problem = check_db(f) if check_db is not None else None
                        if problem:
                            raise TrueNASError(f"truenas: {DATABASE} in it failed SQLite's quick check ({problem})")
                    elif member.name == SECRET_SEED and member.size == 0:
                        raise TrueNASError(f"truenas: {SECRET_SEED} in it is empty")
                    while f.read(1024 * 1024):
                        pass
            end = tar.offset
    except (OSError, tarfile.TarError, EOFError) as exc:
        raise TrueNASError(f"truenas: it's damaged ({type(exc).__name__})") from None
    for name in REQUIRED_MEMBERS:
        if name not in names:
            raise TrueNASError(f"truenas: {name} is missing from it")
    # A tar cut at a member's edge still reads as whole: its end marker
    # (two zero blocks) and the zeros after it must be there too.
    with open(path, "rb") as f:
        f.seek(end)
        tail = f.read()
    if len(tail) < 1024 or tail.strip(b"\x00"):
        raise TrueNASError("truenas: it's cut short")
    return names


def _short_version(name):
    """system.version's "TrueNAS-25.10.9" as "25.10.9"."""
    text = str(name or "").strip()
    if text.lower().startswith("truenas-"):
        text = text[len("truenas-"):]
    return text[:60] or None


def _api_version_key(name):
    match = _VERSION_NAME.fullmatch(name) if isinstance(name, str) else None
    return tuple(int(part) for part in match.groups()) if match else None


# The WebSocket -------------------------------------------------------------

class _Rpc:
    """One JSON-RPC connection to TrueNAS's pinned API version."""

    def __init__(self, ws):
        self.ws = ws
        self._next = 0
        self._lock = threading.Lock()

    def call(self, method, *params, timeout=_CALL_S):
        self._next += 1
        msg_id = self._next
        try:
            with self._lock:
                self.ws.send(json.dumps({"jsonrpc": "2.0", "id": msg_id, "method": method, "params": list(params)}))
        except (websocket.WebSocketException, OSError):
            raise _Closed() from None
        deadline = time.monotonic() + timeout
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                raise TrueNASError(f"truenas: TrueNAS didn't answer {method} in time")
            self.ws.settimeout(left)
            try:
                text = self.ws.recv()
            except websocket.WebSocketTimeoutException:
                continue
            except (websocket.WebSocketException, ConnectionError, ssl.SSLError, OSError):
                raise _Closed() from None
            if not text:
                raise _Closed()
            try:
                message = json.loads(text)
            except ValueError:
                raise TrueNASError("truenas: TrueNAS answered with something other than JSON") from None
            if not isinstance(message, dict) or message.get("id") != msg_id:
                continue  # a notification, or an answer to something else
            if "error" in message:
                error = message["error"] if isinstance(message["error"], dict) else {}
                data = error.get("data") if isinstance(error.get("data"), dict) else {}
                raise _RpcError(f"truenas: TrueNAS couldn't run {method}", str(data.get("errname") or ""),
                                str(data.get("reason") or error.get("message") or ""), error.get("code"))
            return message.get("result")

    def ping(self):
        try:
            with self._lock:
                self.ws.ping()
        except (websocket.WebSocketException, OSError):
            pass

    def close(self):
        try:
            self.ws.close(timeout=1)
        except (websocket.WebSocketException, OSError):
            pass


class _KeepAlive:
    """Pings the connection while the thread that owns it waits on
    something else (the restore's upload), so TrueNAS doesn't close it as
    idle."""

    def __init__(self, rpc):
        self._rpc = rpc
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="truenas-keepalive", daemon=True)

    def _run(self):
        while not self._stop.wait(_KEEPALIVE_S):
            self._rpc.ping()

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self._stop.set()
        self._thread.join(timeout=5)


# The app ---------------------------------------------------------------------

class TrueNASApp:
    def __init__(self, url, api_key, username=None, trusted_cert=None, timeout=_HTTP_S):
        self.url = url.rstrip("/")
        self.api_key = api_key or ""
        self.username = (username or "").strip()
        self.trusted_cert = trusted_cert or None
        self.timeout = timeout
        self.request_headers = {}  # configure_app_headers' rows, for the WebSocket and later sessions too
        self.session = self._session(self.trusted_cert)
        self._made_version = None

    def set_request_headers(self, headers):
        """The global request headers the session sends (apps/http_headers);
        the WebSocket's upgrade request gets them too."""
        self.request_headers = dict(headers)

    def _session(self, trusted_cert):
        """A session to TrueNAS accepting trusted_cert, with the request
        headers configure_app_headers gave this driver (the sessions after a
        restore's reboot need them through a proxy too, #293's review)."""
        session = SameHostSession(self.url, strict=True)
        session.headers.update({"Accept": "application/json"})
        cert_pin.pin(session, "truenas", trusted_cert)
        with_headers(session, self.url, self.request_headers)
        if hasattr(self, "session"):
            session.hooks["response"].extend(self.session.hooks["response"])  # note_refusals
        return session

    # ------------------------------------------------------------ checks --
    def _require_https(self):
        parts = urlsplit(self.url)
        if parts.scheme == "http":
            raise _refusal("truenas: use TrueNAS's https:// address - TrueNAS revokes an API key sent over plain "
                           "HTTP, so Backuparr never sends one there")
        if parts.scheme != "https" or not parts.hostname:
            raise TrueNASError("truenas: that doesn't look like a valid URL - it should start with https://")

    def _where(self):
        parts = urlsplit(self.url)
        return f"{parts.hostname}:{parts.port}" if parts.port else str(parts.hostname)

    def _get(self, path, session=None, **kwargs):
        kwargs.setdefault("timeout", self.timeout)
        return (session or self.session).get(f"{self.url}{path}", allow_redirects=False, **kwargs)

    def _check_api(self):
        """Checks this TrueNAS still offers API_VERSION (GET /api/versions,
        no sign-in), saying plainly when it's too old or too new."""
        try:
            res = self._get("/api/versions")
        except cert_pin.CertificateUntrusted:
            raise
        except requests.RequestException as exc:
            raise self._unreachable(exc) from None
        if res.status_code in (401, 403):
            raise TrueNASError(f"truenas: {self._where()} refused the request (HTTP {res.status_code}) - check any "
                               "proxy login in front of TrueNAS")
        try:
            versions = res.json() if res.status_code == 200 else None
        except ValueError:
            versions = None
        if not isinstance(versions, list) or not all(isinstance(v, str) for v in versions):
            raise _refusal("truenas: no TrueNAS 25.10 or newer at this URL - check it (e.g. https://truenas.local); "
                           "TrueNAS 24.10 and older, and TrueNAS CORE, aren't supported")
        if API_VERSION in versions:
            return
        known = [key for key in map(_api_version_key, versions) if key]
        if known and max(known) < _api_version_key(API_VERSION):
            raise _refusal(f"truenas: this TrueNAS is too old - update it to {MIN_RELEASE} or newer")
        raise _refusal(f"truenas: this TrueNAS no longer offers the API Backuparr uses ({API_VERSION}) - update "
                       "Backuparr")

    def _unreachable(self, exc):
        text = str(exc)  # only searched, never shown: requests' text holds the URL
        if isinstance(exc, socket.gaierror) or "NameResolutionError" in text or "Failed to resolve" in text:
            return TrueNASError(f"truenas: couldn't resolve hostname '{urlsplit(self.url).hostname}' - check the URL "
                                "and that this container can look it up")
        if isinstance(exc, (requests.exceptions.SSLError, ssl.SSLError)):
            return TrueNASError(f"truenas: TLS/SSL error talking to {self._where()} - check the address is TrueNAS's "
                                "https:// one")
        if isinstance(exc, (requests.Timeout, socket.timeout, TimeoutError, websocket.WebSocketTimeoutException)):
            return TrueNASError(f"truenas: couldn't connect - timed out waiting for {self._where()}")
        if isinstance(exc, ConnectionRefusedError) or "Connection refused" in text:
            return TrueNASError(f"truenas: couldn't connect - connection refused by {self._where()}; is TrueNAS "
                                "running, and is the port right?")
        return TrueNASError("truenas: couldn't connect - check the URL and that it's reachable from this container")

    # --------------------------------------------------------- websocket --
    def _ws_url(self):
        parts = urlsplit(self.url)
        return f"wss://{parts.netloc}{parts.path.rstrip('/')}/api/{API_VERSION}"

    def _open(self, trusted_cert=_OWN_CERT):
        """A connected JSON-RPC session, not signed in yet. trusted_cert:
        the certificate to accept, if not this driver's; None accepts only
        one a CA vouches for (the card's key after a restore, #293's
        review)."""
        trusted = self.trusted_cert if trusted_cert is _OWN_CERT else trusted_cert
        try:
            sock = cert_pin.connect_socket(self.url, "truenas", trusted, _CONNECT_S)
        except cert_pin.CertificateUntrusted:
            raise
        except (OSError, ssl.SSLError) as exc:
            raise self._unreachable(exc) from None
        try:
            ws = websocket.create_connection(
                self._ws_url(), socket=sock, timeout=_CONNECT_S, redirect_limit=0, suppress_origin=True,
                header=[f"{name}: {value}" for name, value in self.request_headers.items()])
        except websocket.WebSocketBadStatusException as exc:
            sock.close()
            status = getattr(exc, "status_code", None)
            if status in (401, 403):
                raise TrueNASError(f"truenas: {self._where()} refused the WebSocket (HTTP {status}) - check any proxy "
                                   "login in front of TrueNAS") from None
            raise TrueNASError(f"truenas: no TrueNAS {API_VERSION} API at this URL (HTTP {status}) - check it") from None
        except websocket.WebSocketException as exc:
            sock.close()
            if "Redirect" in str(exc):
                raise TrueNASError("truenas: the URL redirects - use TrueNAS's final address") from None
            raise TrueNASError(f"truenas: no TrueNAS {API_VERSION} API at this URL - check it") from None
        except (OSError, ssl.SSLError) as exc:
            sock.close()
            raise self._unreachable(exc) from None
        return _Rpc(ws)

    def _login(self, rpc, username=None, key=None, timeout=_CALL_S):
        """auth.login_ex with the API key. Raises _KeyRefused for a refused
        or expired key, which is never retried."""
        username = self.username if username is None else username
        key = self.api_key if key is None else key
        if not username:
            raise TrueNASError("truenas: enter the username of the account the API key belongs to")
        try:
            answer = rpc.call("auth.login_ex", {"mechanism": "API_KEY_PLAIN", "username": username, "api_key": key},
                              timeout=timeout)
        except _RpcError as exc:
            if exc.errname == "EOPNOTSUPP":
                # STIG mode (Enterprise only) allows only password + 2FA sign-ins.
                raise _refusal("truenas: TrueNAS's STIG security mode allows no API key sign-ins, so Backuparr "
                               "can't back up this TrueNAS") from None
            raise TrueNASError("truenas: TrueNAS refused the sign-in - see " + _LOG) from None
        kind = answer.get("response_type") if isinstance(answer, dict) else None
        if kind == "SUCCESS":
            return
        if kind == "AUTH_ERR":
            raise _KeyRefused("truenas: TrueNAS refused the API key - check the username and the key, and that the "
                              "key hasn't been revoked", kind)
        if kind == "EXPIRED":
            raise _KeyRefused("truenas: TrueNAS says the API key has expired or been revoked - TrueNAS revokes a key "
                              "sent over plain HTTP, also by a reverse proxy that talks HTTP to it; " + _ABOUT_KEY,
                              kind)
        if kind == "REDIRECT":
            raise _refusal("truenas: this is the standby controller of a TrueNAS HA pair, which Backuparr doesn't "
                           "back up")
        if kind == "OTP_REQUIRED":
            raise TrueNASError("truenas: TrueNAS asked for a 2FA code, which an API key never needs - check the key")
        raise TrueNASError(f"truenas: TrueNAS refused the sign-in ({str(kind)[:40]})")

    def _check_admin(self, rpc):
        """Refuses an account without the Full Admin role (config.save and
        config.upload need it). Changes nothing."""
        me = rpc.call("auth.me")
        privilege = me.get("privilege") if isinstance(me, dict) else None
        roles = privilege.get("roles") if isinstance(privilege, dict) else None
        if isinstance(roles, dict):
            roles = roles.get("$set")
        if not isinstance(roles, list):
            raise TrueNASError("truenas: TrueNAS didn't say which roles the account has")
        if _FULL_ADMIN not in roles:
            raise _refusal("truenas: the account needs the Full Admin role to export or restore TrueNAS's "
                           "configuration - a read-only administrator can't")

    def _version(self, rpc):
        version = _short_version(rpc.call("system.version"))
        if not version:
            raise TrueNASError("truenas: TrueNAS didn't say its version")
        return version

    def _signed_in(self):
        """(rpc, version): a signed-in connection whose account has Full
        Admin, after the API check. The caller closes it."""
        self._require_https()
        if not self.username:
            raise TrueNASError("truenas: enter the username of the account the API key belongs to")
        self._check_api()
        rpc = self._open()
        try:
            self._login(rpc)
            version = self._version(rpc)
            self._check_admin(rpc)
        except _Closed:
            rpc.close()
            raise TrueNASError("truenas: TrueNAS closed the connection") from None
        except BaseException:
            rpc.close()
            raise
        return rpc, version

    # ----------------------------------------------------------- public --
    def test_connection(self):
        rpc, version = self._signed_in()
        rpc.close()
        return (f"truenas {version} reachable, signed in as {self.username}, who has the Full Admin role to export "
                "its configuration")

    def app_version(self):
        """The version this run's backup recorded, else TrueNAS's own (the
        Restore tab's check), once it's checked the account can restore."""
        if self._made_version:
            return self._made_version
        rpc, version = self._signed_in()
        rpc.close()
        return version

    def backup(self, dest_dir):
        os.makedirs(dest_dir, exist_ok=True)
        self._made_version = None
        path = os.path.join(dest_dir, BACKUP_FILE)
        rpc, version = self._signed_in()
        try:
            logger.info("truenas: asking TrueNAS %s for its configuration with its secret seed and SSH keys...", version)
            try:
                job_id, link = self._start_export(rpc)
                self._download(link, path)
                self._export_finished(rpc, job_id)
            except _Closed:
                raise TrueNASError("truenas: TrueNAS closed the connection during the backup - back up again") from None
        finally:
            rpc.close()
        logger.info("truenas: downloaded the configuration (%d bytes)", os.path.getsize(path))
        self._made_version = version
        return path

    def _start_export(self, rpc):
        try:
            answer = rpc.call("core.download", "config.save", [{"secretseed": True, "root_authorized_keys": True}],
                              BACKUP_FILE, False)
        except _RpcError as exc:
            if exc.errname == "EACCES":
                raise _refusal("truenas: the account needs the Full Admin role to export TrueNAS's configuration") \
                    from None
            raise TrueNASError("truenas: TrueNAS couldn't start the configuration export - see " + _LOG) from None
        if (not isinstance(answer, list) or len(answer) != 2 or not isinstance(answer[0], int)
                or not isinstance(answer[1], str)):
            raise TrueNASError("truenas: TrueNAS answered the export unexpectedly")
        job_id, link = answer
        parts = urlsplit(link)
        # Only ever a path on this TrueNAS, never another host.
        if parts.scheme or parts.netloc or not parts.path.startswith("/_download/"):
            raise TrueNASError("truenas: TrueNAS answered the export with an unexpected download link")
        return job_id, link

    def _download(self, link, path):
        """Fetches the export. The link holds a single-use token: no error
        text ever carries it."""
        written = 0
        try:
            with self.session.get(f"{self.url}{link}", stream=True, allow_redirects=False,
                                  headers={"Accept": "application/octet-stream"},
                                  timeout=(self.timeout, _EXPORT_S)) as res:
                if res.status_code == 422:
                    raise TrueNASError("truenas: TrueNAS couldn't make the configuration backup - see " + _LOG)
                if res.status_code != 200:
                    raise TrueNASError(f"truenas: TrueNAS refused the backup's download (HTTP {res.status_code}) - "
                                       "back up again")
                with open(path, "wb") as f:
                    for chunk in res.iter_content(chunk_size=1024 * 1024):
                        written += len(chunk)
                        if written > MAX_UPLOAD:
                            raise TrueNASError("truenas: the configuration is over the 10 MB TrueNAS takes back, so "
                                               "it couldn't be restored")
                        f.write(chunk)
        except cert_pin.CertificateUntrusted:
            raise
        except requests.RequestException as exc:
            raise TrueNASError(f"truenas: the backup's download failed ({type(exc).__name__}) - back up again") \
                from None

    def _export_finished(self, rpc, job_id):
        """Waits for the export's job to finish; raises unless it worked."""
        def state():
            jobs = rpc.call("core.get_jobs", [["id", "=", job_id]])
            job = jobs[0] if isinstance(jobs, list) and jobs and isinstance(jobs[0], dict) else None
            if job is None:
                raise TrueNASError("truenas: TrueNAS lost track of the export's job - back up again")
            return job.get("state") if job.get("state") in ("SUCCESS", "FAILED", "ABORTED") else None
        result = poll_until(state, 60, _JOB_POLL_S)
        if result != "SUCCESS":
            raise TrueNASError("truenas: TrueNAS didn't finish the configuration export - see " + _LOG)

    # ---------------------------------------------------------- restore --
    def restore_from_file(self, local_path, expected_version=None, card_key=None, card_username=None,
                          card_cert=None):
        """Restores TrueNAS's configuration from the backup; TrueNAS reboots
        with it. expected_version: the backup's, checked again right before
        the upload. card_key and card_username: the card's own key and its
        account, when the restore goes to the card's URL (None elsewhere:
        a saved key never goes to another URL); card_cert: the certificate
        the card trusts, which the restored configuration brings back.
        Returns {"back": TrueNAS answered with a new boot id, "version": its
        version after (None when it wasn't signed in to), "key_ok": the
        card's key signs in (None when there was none to check),
        "certificate": "untrusted" when it came back with one Backuparr
        doesn't trust, "kept" when, at the card's URL, it answered with the
        certificate trusted for this restore only, so the card's key wasn't
        sent}."""
        self._require_https()
        logger.info("truenas: checking the backup...")
        check_backup(local_path)
        rpc, version = self._signed_in()
        try:
            if expected_version and version != expected_version:
                raise _refusal(f"truenas: TrueNAS {version} is installed now and this backup is from "
                               f"{expected_version} - install TrueNAS {expected_version}, then restore")
            try:
                before = self._boot_id(self.session)
            except requests.RequestException as exc:
                raise self._unreachable(exc) from None
            if before is None:
                raise TrueNASError("truenas: TrueNAS didn't say its boot id, so Backuparr couldn't tell when it's "
                                   "back - nothing was restored")
            try:
                token = rpc.call("auth.generate_token", _TOKEN_TTL_S, {}, True, True)
            except _RpcError:
                raise TrueNASError("truenas: TrueNAS couldn't make a one-time token for the upload, so nothing was "
                                   "restored - see " + _LOG) from None
            if not isinstance(token, str) or not token:
                raise TrueNASError("truenas: TrueNAS answered the upload token unexpectedly, so nothing was restored")
            logger.info("truenas: sending the backup to TrueNAS - it replaces TrueNAS's configuration with the "
                        "backup's...")
            with _KeepAlive(rpc):
                job_id = self._upload(local_path, token)
        except _Closed:
            rpc.close()
            raise TrueNASError("truenas: TrueNAS closed the connection before the restore was sent, so nothing was "
                               "restored") from None
        except BaseException:
            rpc.close()
            raise
        # Sent: from here TrueNAS may restore it, so a lost connection isn't
        # "nothing was restored".
        try:
            logger.info("truenas: TrueNAS is checking the backup...")
            self._restore_job(rpc, job_id)
            logger.info("truenas: TrueNAS accepted the backup and reboots with it in 10 seconds")
        except _Closed:
            logger.warning("truenas: TrueNAS closed the connection while it checked the backup - waiting to see "
                           "whether it reboots with it")
        finally:
            rpc.close()
        return self._after_reboot(before, card_key, card_username, card_cert)

    def _boot_id(self, session):
        """TrueNAS's boot id (no sign-in), or None when it doesn't answer."""
        res = self._get("/api/boot_id", session=session, timeout=10)
        try:
            body = res.json() if res.status_code == 200 else None
        except ValueError:
            body = None
        return body if isinstance(body, str) and body else None

    def _upload(self, local_path, token):
        """POST /_upload with the single-use token; returns the job id."""
        body = MultipartFile(local_path, "file", BACKUP_FILE, "application/x-tar",
                             fields={"data": json.dumps({"method": "config.upload", "params": []})})
        try:
            res = self.session.post(f"{self.url}/_upload", data=body, allow_redirects=False,
                                    headers={"Content-Type": body.content_type, "Authorization": f"Token {token}"},
                                    timeout=(self.timeout, _JOB_S))
        except cert_pin.CertificateUntrusted:
            raise
        except requests.RequestException as exc:
            if reached_app(exc):
                raise TrueNASError("truenas: the upload to TrueNAS broke off before it answered - if TrueNAS "
                                   "reboots in the next few minutes it restored the backup; check it before restoring "
                                   "again") from None
            raise TrueNASError(f"truenas: the upload to TrueNAS failed ({type(exc).__name__}), so nothing was "
                               "restored") from None
        finally:
            body.close()
        if res.status_code in (401, 403):
            raise TrueNASError("truenas: TrueNAS refused the upload's one-time token, so nothing was restored")
        try:
            answer = res.json() if res.status_code == 200 else None
        except ValueError:
            answer = None
        job_id = answer.get("job_id") if isinstance(answer, dict) else None
        if not isinstance(job_id, int):
            raise TrueNASError(f"truenas: TrueNAS refused the upload (HTTP {res.status_code}), so nothing was "
                               "restored - see " + _LOG)
        return job_id

    def _restore_job(self, rpc, job_id):
        """Waits for config.upload's job: TrueNAS checks the file with its
        migrate tool, then stages it. Its own error (a shell trace with
        temporary paths) is never shown."""
        def state():
            jobs = rpc.call("core.get_jobs", [["id", "=", job_id]])
            job = jobs[0] if isinstance(jobs, list) and jobs and isinstance(jobs[0], dict) else None
            if job is None:
                raise TrueNASError("truenas: TrueNAS lost track of the restore's job - check it before restoring "
                                   "again")
            return job.get("state") if job.get("state") in ("SUCCESS", "FAILED", "ABORTED") else None
        result = poll_until(state, _JOB_S, _JOB_POLL_S, on_wait=lambda seconds: logger.info(
            "truenas: still waiting for TrueNAS to check the backup (%ds)...", seconds))
        if result is None:
            raise TrueNASError(f"truenas: TrueNAS didn't finish checking the backup within {_JOB_S // 60} minutes - "
                               "check it before restoring again")
        if result != "SUCCESS":
            raise TrueNASError("truenas: TrueNAS refused the backup, so nothing changed and it didn't reboot - see "
                               + _LOG)

    def _after_reboot(self, before, card_key, card_username, card_cert):
        result = {"back": False, "version": None, "key_ok": None, "certificate": None}
        # It comes back with the restored configuration's certificate, which
        # the card trusts, or the one trusted for this restore.
        after = self._session(card_cert)
        same = self._session(self.trusted_cert)

        def back():
            """(the session it answered on, its certificate), or None."""
            untrusted = False
            for session, which in ((after, "card"), (same, "restore")):
                try:
                    boot = self._boot_id(session)
                except cert_pin.CertificateUntrusted:
                    untrusted = True
                    continue
                except requests.RequestException:
                    return None
                if boot and boot != before:
                    return which
                return None
            return "untrusted" if untrusted else None

        which = poll_until(back, BACK_UP_S, _POLL_S, on_wait=lambda seconds: logger.info(
            "truenas: still waiting for TrueNAS to reboot and come back (%ds)...", seconds))
        if which is None:
            logger.warning("truenas: TrueNAS didn't come back within %d minutes - check it", BACK_UP_S // 60)
            return result
        if which == "untrusted":
            result["certificate"] = "untrusted"
            logger.warning("truenas: TrueNAS is back, with a certificate Backuparr doesn't trust - trust it in "
                           "Settings, then run Test connection")
            return result
        result["back"] = True
        logger.info("truenas: TrueNAS rebooted with the restored configuration")
        if not card_key:
            # Another URL: TrueNAS has the backup's keys now, and a saved key
            # never goes there.
            logger.info("truenas: it now has the backup's API keys - Backuparr didn't sign in to it again")
            return result
        if which == "restore" and card_cert != self.trusted_cert:
            # It answered with the certificate trusted for this restore only:
            # never the card's key over it (as #283's review).
            result["certificate"] = "kept"
            logger.warning("truenas: TrueNAS answered with the certificate trusted for this restore, not the one "
                           "Settings trusts - trust it in Settings, then run Test connection")
            return result
        key_ok, version = self._card_key_works(card_key, card_username or self.username,
                                               card_cert if which == "card" else self.trusted_cert)
        result["key_ok"], result["version"] = key_ok, version
        if key_ok:
            logger.info("truenas: TrueNAS %s is back, and the API key in Settings works", version)
        elif key_ok is False:
            logger.warning("truenas: the API key in Settings isn't in the restored configuration - %s", _ABOUT_KEY)
        return result

    def _card_key_works(self, key, username, trusted):
        """(whether the card's key signs in, TrueNAS's version) once TrueNAS
        has finished starting after its reboot: until then a sign-in gets
        no answer, which is tried again; a refused or expired key is the
        final answer, never retried. (None, None) when it never answered,
        or answered with another certificate."""
        def attempt():
            try:
                rpc = self._open(trusted_cert=trusted)
            except cert_pin.CertificateUntrusted:
                logger.warning("truenas: TrueNAS answered with a certificate Backuparr doesn't trust, so the API key "
                               "wasn't sent - trust it in Settings, then run Test connection")
                return None, None
            except TrueNASError:
                return None  # not taking connections yet
            try:
                self._login(rpc, username, key, timeout=_STARTING_LOGIN_S)
                return True, self._version(rpc)
            except _KeyRefused:
                return False, None
            except TrueNASError as exc:
                if getattr(exc, "refusal", False):  # it answered: no API key sign-ins, or an HA standby
                    logger.warning("%s", exc)
                    return None, None
                return None  # still starting: no answer yet
            except _Closed:
                return None
            finally:
                rpc.close()
        answer = poll_until(attempt, BACK_UP_S, _POLL_S, on_wait=lambda seconds: logger.info(
            "truenas: waiting for TrueNAS to finish starting (%ds)...", seconds))
        return answer or (None, None)
