"""Backup/restore driver for Portainer Community Edition (#283).

Read at 2.45.5 (tag commit 93a0aa0759fb, 2026-12-09) and checked in the lab
on 2.21.0 and 2.45.5. 2.21.0 is the oldest supported: every route used here
is there from 2.20.0, and from 2.21.0 a backup made with Portainer's own
backup password has a header Backuparr can check (api/crypto/aes.go).
Business Edition isn't supported: its code isn't public.

TEST CONNECTION: GET /api/system/version (any signed-in user) gives the
version and edition, and GET /api/users/me the token's user and its role;
the access token travels as X-API-Key, so every request goes through
SameHostSession. Portainer serves HTTPS on 9443 with a self-signed
certificate by default: it's trusted on the card and pinned.

BACKUP: POST /api/backup (admins only), with {"password": ...} when the card
has a Portainer backup password. Portainer copies its database and folders
into a temp folder, sends them as a tar.gz (AES-256-GCM with an Argon2id key
when there's a password) and deletes the folder: nothing stays in Portainer
for Backuparr to list or delete. The tar.gz's members have absolute names
(/portainer.db, /export-<unix>.json, /certs/...). export-<unix>.json is a
plain JSON copy of the whole database, even when Portainer encrypts its
database (portainer.edb): the version recorded for the backup is its
SchemaVersion, and /api/system/version's when Portainer couldn't write it
(it only logs that). check_backup() reads every member (opening Portainer's
password layer with the card's password), so a damaged backup isn't
uploaded.

RESTORE: only onto a fresh Portainer (no admin yet), within 5 minutes of its
start: after that every /api route but /api/status answers 303 with
redirect-reason AdminInitTimeout until it's restarted. GET
/api/system/status (public) gives the fresh install's version for the
version check and GET /api/users/admin/check (public) answers 204 once an
admin exists. POST /api/restore (public) takes the file and the backup
password as a multipart form, and from 2.39.4 and 2.43.0 the setup token
from Portainer's log as X-Setup-Token (none with --no-setup-token). Portainer
then restarts itself, in its own process, with the restored data and the
backed-up certificate (unless it was started with --sslcert/--sslkey). The
restore waits for it to answer again, then checks the card's token, which
is in the restored database.
"""
import json
import logging
import os
import re
import shutil
import tarfile
import tempfile

import requests
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.argon2 import Argon2id

from apps import cert_pin
from apps.http_headers import with_headers
from apps.base import AppError, poll_until
from apps.multipart import MultipartFile
from apps.servarr import SameHostSession, UnsendableError

logger = logging.getLogger(f"backuparr.{__name__}")

MIN_VERSION = (2, 21, 0)
_RELEASE = re.compile(r"(\d+)\.(\d+)\.(\d+)")
_ADMIN_ROLE = 1  # portainer.AdministratorRole
_CE_EDITION = 1  # portainer.PortainerCE, as the export records it
# Each wait (#283): Portainer answers once its backup is made or its restore
# done, and is back within seconds of a restore in the lab.
_BACKUP_TIMEOUT_S = 30 * 60
_RESTORE_TIMEOUT_S = 30 * 60
BACK_UP_S = 30 * 60
_POLL_S = 3
_TOKEN_WHERE = "an admin's access token, from My account > Access tokens in Portainer"
_SETUP_TOKEN_WHERE = "the setup_token=... line in Portainer's log, which changes each time it starts"
_TIMED_OUT = "AdminInitTimeout"
_MIB = 1024 * 1024

# Portainer's backup password (api/crypto/aes.go): "AES256-GCM", a 16-byte
# salt, a 12-byte nonce, then each 1 MiB of the tar.gz sealed with AES-GCM
# under the nonce, which goes up by one (big-endian) per block. The key is
# Argon2id (3 passes, 12 MiB, 1 lane). Business Edition's FIPS mode writes
# "FIPS-AES256-GCM" instead.
_HEADER = b"AES256-GCM"
_FIPS_HEADER = b"FIPS-AES256-GCM"
_SALT = 16
_NONCE = 12
_TAG = 16
_BLOCK = 1024 * 1024
# The export is parsed whole for its version: past this it's skipped, and
# the version comes from Portainer's API.
_MAX_EXPORT = 32 * _MIB
_EXPORT = re.compile(r"export-\d+\.json")
_DATABASES = ("portainer.db", "portainer.edb")
# A BoltDB file: its first page is a meta page, whose magic number, format
# version and page size follow the 16-byte page header (bbolt's meta).
_BOLT_MAGIC = 0xED0CDAED


class PortainerError(AppError):
    pass


def _refusal(message):
    """An error for an install a backup or restore can't use: it answered."""
    error = PortainerError(message)
    error.refusal = True
    return error


def _version_tuple(text):
    match = _RELEASE.fullmatch(text or "")
    return tuple(int(part) for part in match.groups()) if match else None


# The backup file -----------------------------------------------------------

def password_protected(path):
    """Whether the file is a backup made with Portainer's backup password."""
    with open(path, "rb") as f:
        start = f.read(len(_FIPS_HEADER))
    return start.startswith(_HEADER) or start.startswith(_FIPS_HEADER)


def _layer_problem(path):
    """Why a password-protected file can't be Portainer's (its blocks don't
    add up), or None. Read without the password."""
    with open(path, "rb") as f:
        start = f.read(len(_FIPS_HEADER))
    if start.startswith(_FIPS_HEADER):
        return "it was made in FIPS mode, which only Portainer Business Edition has"
    body = os.path.getsize(path) - len(_HEADER) - _SALT - _NONCE
    if body <= 0:
        return "it's cut short"
    last = body % (_BLOCK + _TAG)
    if 0 < last <= _TAG:
        return "it's cut short"
    return None


def decrypt(path, password, out_path):
    """Writes the tar.gz inside a password-protected backup to out_path.
    Raises PortainerError when the password doesn't open it or it's damaged."""
    problem = _layer_problem(path)
    if problem:
        raise PortainerError(f"portainer: {problem}")
    if not password:
        raise PortainerError("portainer: it's protected with a Portainer backup password, and none was given")
    with open(path, "rb") as src, open(out_path, "wb") as dst:
        src.read(len(_HEADER))
        salt = src.read(_SALT)
        nonce = bytearray(src.read(_NONCE))
        key = Argon2id(salt=salt, length=32, iterations=3, lanes=1, memory_cost=12 * 1024).derive(password.encode())
        gcm = AESGCM(key)
        first = True
        while True:
            block = src.read(_BLOCK + _TAG)
            if not block:
                break
            try:
                dst.write(gcm.decrypt(bytes(nonce), block, None))
            except InvalidTag:
                if first:
                    raise PortainerError("portainer: the Portainer backup password doesn't open it") from None
                raise PortainerError("portainer: it's damaged (a part of it doesn't decrypt)") from None
            first = False
            for i in reversed(range(_NONCE)):
                nonce[i] = (nonce[i] + 1) % 256
                if nonce[i]:
                    break


def _member_name(name):
    """A tar member's name as Portainer restores it: its absolute names
    without the leading /. None for one that leaves the archive."""
    name = name.lstrip("/")
    while name.startswith("./"):
        name = name[2:]
    parts = name.split("/")
    return None if ".." in parts else name


def _bolt_problem(fileobj, size):
    """Why a member isn't a whole BoltDB file, or None."""
    head = fileobj.read(32)
    if len(head) < 28 or int.from_bytes(head[16:20], "little") != _BOLT_MAGIC:
        return "isn't a Portainer database"
    version, page = int.from_bytes(head[20:24], "little"), int.from_bytes(head[24:28], "little")
    if version != 2 or page < 512 or page & (page - 1):
        return "isn't a Portainer database"
    if size % page or size < 4 * page:
        return "is cut short"
    return None


def _export_version(data):
    """(version, edition) from the export's version record: an object, or
    in older exports its JSON text."""
    record = data.get("version") if isinstance(data, dict) else None
    if isinstance(record, dict) and isinstance(record.get("VERSION"), str):
        try:
            record = json.loads(record["VERSION"])
        except ValueError:
            record = None
    if not isinstance(record, dict):
        return None, None
    version = record.get("SchemaVersion")
    edition = record.get("Edition")
    return (version if isinstance(version, str) and _version_tuple(version) else None,
            edition if isinstance(edition, int) else None)


def _check_tar(path):
    """{"version", "edition", "encrypted_database"} from a whole Portainer
    tar.gz, every member read back (gzip checks each byte). Raises
    PortainerError saying what's wrong."""
    info = {"version": None, "edition": None, "encrypted_database": False}
    databases = []
    try:
        with tarfile.open(path, "r:gz") as tar:
            for member in tar:
                name = _member_name(member.name)
                if name is None:
                    raise PortainerError(f"portainer: {member.name} in it points outside the backup")
                if not member.isfile():
                    continue
                with tar.extractfile(member) as f:
                    if name in _DATABASES:
                        databases.append(name)
                        problem = _bolt_problem(f, member.size)
                        if problem:
                            raise PortainerError(f"portainer: {name} in it {problem}")
                    elif _EXPORT.fullmatch(name) and member.size <= _MAX_EXPORT:
                        try:
                            data = json.load(f)
                        except ValueError:
                            raise PortainerError(f"portainer: {name} in it isn't valid JSON") from None
                        info["version"], info["edition"] = _export_version(data)
                    while f.read(_MIB):
                        pass
    except (OSError, tarfile.TarError, EOFError) as exc:
        raise PortainerError(f"portainer: it's damaged ({type(exc).__name__})") from None
    if not databases:
        raise PortainerError("portainer: it holds no Portainer database (portainer.db)")
    if len(databases) > 1:
        raise PortainerError("portainer: it holds more than one Portainer database")
    if info["edition"] not in (None, _CE_EDITION):
        raise PortainerError("portainer: it's a Portainer Business Edition backup, which Backuparr doesn't restore")
    info["encrypted_database"] = databases[0] == "portainer.edb"
    return info


def check_backup(path, password=None):
    """The archive check (archive_check's _SINGLE_FILE), and again with the
    password before a restore. Returns {"version", "edition",
    "encrypted_database", "protected"}; for a password-protected backup
    without its password only "protected" (the driver checked inside it,
    with the card's password, when it made it)."""
    if password_protected(path):
        if password is None:
            problem = _layer_problem(path)
            if problem:
                raise PortainerError(f"portainer: {problem}")
            return {"protected": True}
        work = tempfile.mkdtemp(prefix="portainer-check-", dir=os.path.dirname(path) or None)
        try:
            plain = os.path.join(work, "backup.tar.gz")
            decrypt(path, password, plain)
            return {**_check_tar(plain), "protected": True}
        finally:
            shutil.rmtree(work, ignore_errors=True)
    return {**_check_tar(path), "protected": False}


def read_version(path):
    """The version a plain backup records, for the manifest backfill; None
    for one protected with Portainer's backup password."""
    if password_protected(path):
        return None
    return _check_tar(path)["version"]


# The app ---------------------------------------------------------------------

class PortainerApp:
    def __init__(self, url, api_key, backup_password=None, trusted_cert=None, timeout=60):
        self.url = url.rstrip("/")
        self.api_key = api_key
        self.backup_password = backup_password or None
        self.trusted_cert = trusted_cert
        self.timeout = timeout
        self.request_headers = {}  # configure_app_headers' rows, for the sessions after a restore too
        self.session = self._session(trusted_cert)
        self._made_version = None
        self.made_details = None

    def set_request_headers(self, headers):
        """The global request headers (apps/http_headers): the sessions made
        after a restore's restart need them through a proxy too (#293's
        review)."""
        self.request_headers = dict(headers)

    # ----------------------------------------------------------------- API --
    def _session(self, trusted_cert):
        session = SameHostSession(self.url)
        session.headers.update({"Accept": "application/json"})
        cert_pin.pin(session, "portainer", trusted_cert)
        with_headers(session, self.url, self.request_headers)
        if hasattr(self, "session"):
            session.hooks["response"].extend(self.session.hooks["response"])  # note_refusals
        return session

    def _request(self, method, path, key=None, session=None, **kwargs):
        """key: the token to send; False for a public route (none sent)."""
        headers = kwargs.pop("headers", {})
        if key is not False:
            headers["X-API-Key"] = key or self.api_key
        kwargs.setdefault("timeout", self.timeout)
        return (session or self.session).request(method, f"{self.url}{path}", headers=headers,
                                                 allow_redirects=False, **kwargs)

    @staticmethod
    def _timed_out(res):
        return res.status_code == 303 and res.headers.get("redirect-reason") == _TIMED_OUT

    @staticmethod
    def _json(res):
        try:
            body = res.json()
        except ValueError:
            return None
        return body if isinstance(body, dict) else None

    def _refused(self, res):
        """The error for a refused token, or None."""
        if res.status_code == 401:
            return PortainerError(f"portainer: the access token was refused - check it ({_TOKEN_WHERE})")
        if res.status_code == 403:
            return _refusal("portainer: the access token's user isn't an admin - use a token of an admin account")
        if self._timed_out(res):
            return _refusal("portainer: Portainer isn't set up yet and stopped waiting after 5 minutes - restart it")
        return None

    def _check(self):
        """Portainer's version ("2.45.5"), once it's checked this is
        Portainer Community Edition 2.21.0 or newer and the token is an
        admin's. Changes nothing."""
        res = self._request("GET", "/api/system/version")
        refused = self._refused(res)
        if refused:
            raise refused
        body = self._json(res) if res.ok else None
        version = body.get("ServerVersion") if body else None
        if not isinstance(version, str) or not version.strip():
            raise PortainerError("portainer: no Portainer at this URL - check it (e.g. https://portainer:9443)")
        version = version.strip()
        if body.get("ServerEdition") != "CE":
            raise _refusal("portainer: this is Portainer Business Edition, and Backuparr backs up only Portainer "
                           "Community Edition")
        found = _version_tuple(version)
        if found is None:
            raise _refusal(f"portainer: Portainer {version[:40]} is a development build - use a release, 2.21.0 or "
                           "newer")
        if found < MIN_VERSION:
            raise _refusal(f"portainer: Portainer {version} is too old - update it to 2.21.0 or newer")
        res = self._request("GET", "/api/users/me")
        refused = self._refused(res)
        if refused:
            raise refused
        me = self._json(res) if res.ok else None
        if not me or not isinstance(me.get("Role"), int):
            raise PortainerError("portainer: Portainer didn't say whose access token this is")
        if me["Role"] != _ADMIN_ROLE:
            raise _refusal("portainer: the access token's user isn't an admin - use a token of an admin account")
        return version

    def _status(self, session=None):
        """The version a running Portainer answers with no sign-in
        (/api/system/status): a fresh install's too."""
        res = self._request("GET", "/api/system/status", key=False, session=session)
        if self._timed_out(res):
            raise _refusal("portainer: Portainer isn't set up yet and stopped waiting after 5 minutes - restart it, "
                           "then restore within 5 minutes")
        body = self._json(res) if res.ok else None
        version = body.get("Version") if body else None
        if not isinstance(version, str) or not version.strip():
            raise PortainerError("portainer: no Portainer at this URL - check it (e.g. https://portainer:9443)")
        version = version.strip()
        found = _version_tuple(version)
        if found is not None and found < MIN_VERSION:
            raise _refusal(f"portainer: Portainer {version} is too old - update it to 2.21.0 or newer")
        return version

    def app_version(self):
        """The version this run's backup records, else Portainer's own, asked
        without a sign-in (the Restore tab asks a fresh install)."""
        return self._made_version or self._status()

    def test_connection(self):
        version = self._check()
        password = (", backups use the Portainer backup password" if self.backup_password
                    else "")
        return f"portainer {version} reachable, the access token is an admin's{password}"

    # ----------------------------------------------------------- backup --
    def backup(self, dest_dir):
        os.makedirs(dest_dir, exist_ok=True)
        self._made_version = None
        self.made_details = None
        api_version = self._check()
        name = "portainer-backup.tar.gz.encrypted" if self.backup_password else "portainer-backup.tar.gz"
        path = os.path.join(dest_dir, name)
        logger.info("portainer: asking Portainer for a backup%s...",
                    " (protected with its backup password)" if self.backup_password else "")
        body = {"password": self.backup_password} if self.backup_password else {}
        try:
            with self._request("POST", "/api/backup", json=body, stream=True,
                               headers={"Accept": "*/*", "Accept-Encoding": "identity"},
                               timeout=(self.timeout, _BACKUP_TIMEOUT_S)) as res:
                refused = self._refused(res)
                if refused:
                    raise refused
                if res.status_code != 200:
                    answer = self._json(res) or {}
                    message = answer.get("message") if isinstance(answer.get("message"), str) else ""
                    reason = f": {message[:200]}" if message else ""
                    raise PortainerError(f"portainer: Portainer couldn't make a backup (HTTP {res.status_code}"
                                         f"{reason}) - see its log")
                expected = res.headers.get("Content-Length")
                with open(path, "wb") as f:
                    for chunk in res.iter_content(chunk_size=_MIB):
                        f.write(chunk)
        except requests.RequestException as exc:
            raise PortainerError(f"portainer: the backup's download failed ({type(exc).__name__})") from None
        if expected and expected.isdigit() and os.path.getsize(path) != int(expected):
            raise PortainerError("portainer: the backup's download was cut short - back up again")
        if bool(self.backup_password) != password_protected(path):
            raise PortainerError("portainer: Portainer didn't apply the backup password as asked - back up again")
        logger.info("portainer: downloaded the backup (%d bytes), checking it...", os.path.getsize(path))
        info = check_backup(path, self.backup_password or None)
        if info["version"] is None:
            logger.info("portainer: the backup's database export isn't there or couldn't be read, so its version is "
                        "Portainer's own (%s)", api_version)
        self._made_version = info["version"] or api_version
        self.made_details = {"encrypted_database": info["encrypted_database"]}
        return path

    # ---------------------------------------------------------- restore --
    @staticmethod
    def restore_notices(details):
        """What the Restore tab says about a backup before its restore, from
        what was recorded when it was made."""
        if (details or {}).get("encrypted_database"):
            return ["This backup's database is encrypted: start the new Portainer with the same secret before "
                    "restoring."]
        return []

    def check_restore_target(self):
        """The Restore tab's check, after the version check: Portainer only
        restores onto a fresh install (no admin yet)."""
        res = self._request("GET", "/api/users/admin/check", key=False)
        if self._timed_out(res):
            raise _refusal("portainer: Portainer isn't set up yet and stopped waiting after 5 minutes - restart it, "
                           "then restore within 5 minutes")
        if res.status_code == 204:
            raise _refusal("portainer: Portainer is already set up here, and it only restores onto a fresh install - "
                           "start a new Portainer and restore within 5 minutes of its start")
        if res.status_code != 404:
            raise PortainerError(f"portainer: Portainer didn't say whether it's set up (HTTP {res.status_code})")

    def _password_for(self, path):
        """(the backup password to send with this backup, None for a plain
        one; what check_backup() found). Checks the backup opens with it,
        before anything is sent."""
        if not password_protected(path):
            return None, check_backup(path)
        if not self.backup_password:
            raise PortainerError("portainer: this backup is protected with a Portainer backup password - enter it "
                                 "under Restore to a different target")
        try:
            info = check_backup(path, self.backup_password)
        except PortainerError as exc:
            if "doesn't open" in str(exc):
                raise PortainerError("portainer: the Portainer backup password doesn't open this backup - enter the "
                                     "one it was made with under Restore to a different target") from None
            raise
        return self.backup_password, info

    def _send(self, path, password, setup_token):
        """POST /api/restore. Raises PortainerError, saying whether anything
        changed."""
        fields = {"password": password} if password else None
        body = MultipartFile(path, "file", os.path.basename(path), "application/octet-stream", fields=fields)
        headers = {"Content-Type": body.content_type}
        if setup_token:
            headers["X-Setup-Token"] = setup_token
        try:
            res = self._request("POST", "/api/restore", key=False, data=body, headers=headers,
                                timeout=(self.timeout, _RESTORE_TIMEOUT_S))
        except requests.RequestException as exc:
            raise PortainerError(f"portainer: the restore's upload to Portainer failed ({type(exc).__name__}) - if "
                                 "Portainer doesn't come back with the restored data, start it again, set it up from "
                                 "new and restore again") from None
        finally:
            body.close()
        if res.ok:
            return
        answer = self._json(res) or {}
        message = answer.get("message") if isinstance(answer.get("message"), str) else ""
        details = answer.get("details") if isinstance(answer.get("details"), str) else ""
        if self._timed_out(res):
            raise _refusal("portainer: Portainer stopped waiting to be set up after 5 minutes, so nothing was "
                           "restored - restart it, then restore within 5 minutes")
        if res.status_code == 403:
            if setup_token:
                raise PortainerError(f"portainer: Portainer refused the setup token, so nothing was restored - enter "
                                     f"the one from {_SETUP_TOKEN_WHERE}")
            raise PortainerError(f"portainer: Portainer needs its setup token for a restore, so nothing was restored - "
                                 f"enter it from {_SETUP_TOKEN_WHERE}")
        if res.status_code == 400 and "initialized" in message.lower():
            raise PortainerError("portainer: Portainer is already set up, and it only restores onto a fresh install, "
                                 "so nothing was restored")
        if "decrypt" in details.lower():
            raise PortainerError("portainer: Portainer couldn't open the backup with its backup password, so nothing "
                                 "was restored")
        reason = f": {message[:200]}" if message else ""
        raise PortainerError(f"portainer: Portainer's restore failed (HTTP {res.status_code}{reason}) - see its log")

    def _answers(self, session):
        """Portainer's version once it answers on session, else None."""
        try:
            return self._status(session)
        except cert_pin.CertificateUntrusted:
            raise
        except (PortainerError, requests.RequestException):
            return None

    def restore_from_file(self, local_path, setup_token=None, card_key=None, card_cert=None):
        """Restores Portainer onto a fresh install. card_key: the card's own
        token, when the restore goes to the card's URL; card_cert: the
        certificate the card trusts, which the restored data brings back.
        Returns {"back": Portainer answered again, "version": its version,
        "key_ok": the card's token (or the one given for this restore)
        works, None when there was none to check, "certificate":
        "untrusted" when it came back with one Backuparr doesn't trust,
        "kept" when, at the card's URL, it kept the certificate trusted for
        this restore (started with --sslcert) and the card's token wasn't
        sent, "encrypted_database": the backup's database is encrypted}."""
        logger.info("portainer: checking the backup...")
        password, info = self._password_for(local_path)
        self.check_restore_target()
        logger.info("portainer: sending the backup to Portainer - it replaces the new install's settings with the "
                    "backup's...")
        self._send(local_path, password, setup_token)
        logger.info("portainer: Portainer restored the backup and restarts with it")
        # It comes back with the backed-up certificate, which the card trusts,
        # or the new install's own when it was started with one. New
        # sessions: the restore's connection was to the Portainer that left.
        after = self._session(card_cert)
        same = self._session(self.trusted_cert)

        def back():
            """(its version, which certificate it answered with), or None."""
            for session, which in ((after, "card"), (same, "restore")):
                try:
                    version = self._answers(session)
                    return (version, which) if version else None
                except cert_pin.CertificateUntrusted:
                    continue
            return "untrusted", None

        answered = poll_until(back, BACK_UP_S, _POLL_S, on_wait=lambda seconds: logger.info(
            "portainer: still waiting for Portainer to come back online (%ds)...", seconds))
        version, which = answered or (None, None)
        result = {"back": version is not None, "version": None, "key_ok": None, "certificate": None,
                  "encrypted_database": info["encrypted_database"]}
        if version is None:
            # Without its database's secret, Portainer can't open the restored
            # database, and stops each time it starts (seen in the lab).
            secret = (": this backup's database is encrypted, so Portainer needs the same secret it was made with "
                      "(/run/secrets/portainer)" if info["encrypted_database"] else "")
            logger.warning("portainer: Portainer didn't come back within %d minutes - start it again%s",
                           BACK_UP_S // 60, secret)
            return result
        if version == "untrusted":
            result["certificate"] = "untrusted"
            logger.warning("portainer: Portainer is back, with a certificate Backuparr doesn't trust - trust it in "
                           "Settings, then run Test connection")
            return result
        result["version"] = version
        logger.info("portainer: Portainer %s is back", version)
        if which == "restore" and card_key:
            # Started with its own certificate (--sslcert), it keeps it, and the
            # card trusts the backup's: never the card's token over it (#283's review).
            result["certificate"] = "kept"
            logger.warning("portainer: Portainer kept the certificate it was started with, which the card doesn't "
                           "trust - trust it in Settings, then run Test connection")
            return result
        # The card's token at the card's URL; at another, only one given for
        # this restore (a saved token never goes there).
        key = card_key or self.api_key or None
        if key:
            # Over the certificate Portainer just answered with: the card's, or
            # at another URL the one trusted for this restore.
            try:
                res = self._request("GET", "/api/users/me", key=key, session=after if which == "card" else same)
                result["key_ok"] = res.status_code == 200
            except (cert_pin.CertificateUntrusted, UnsendableError, requests.RequestException):
                result["key_ok"] = False
            if not result["key_ok"]:
                logger.warning("portainer: the access token doesn't work with the restored data: make one for an "
                               "admin of the restored Portainer and enter it in Settings")
        return result
