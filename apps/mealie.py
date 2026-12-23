"""Backup/restore driver for Mealie (#287).

Mealie 3.25.0 or newer makes, lists, downloads, uploads and restores its
own backups over its API, for admins only, with a long-lived API token sent
as a Bearer token (mealie/routes/admin/admin_backups.py at v3.33.0,
43922816a2b8):

BACKUP: GET /api/admin/backups lists every *.zip in its backups folder,
newest first, with its time (the file's mtime) and a rounded size; POST
makes one and answers once it's written, without its name, which is
mealie_<version>_<YYYY.MM.DD.HH.MM.SS>.zip in UTC. So the run lists, makes,
lists again, and needs exactly one new file: one listed before whose time
changed is Backuparr's backup saved over another made in the same second,
never deleted. Its version for the manifest comes from that name. The file
is downloaded with a file token (GET /api/admin/backups/<name>, valid 30
minutes) from /api/utils/download?token=..., an address never logged or
shown. Mealie has no schedule or cleanup of its own; its copy is deleted
once Backuparr's own backup is confirmed good (#304, backups.app_copies).
Backuparr's archive is Mealie's zip unchanged: database.json (every table)
and data/ (its files, .secret included).

RESTORE: only backups recorded when made, from the installed version
(restore_version.RECORDED_ONLY): a restore drops every table before it
loads the backup, and nothing in Mealie checks the backup's schema first.
The archive is checked again, then, on PostgreSQL, the database login: the
app's own (postgres.check_app_database()), holding this install's users,
the only login connected to the database beside Backuparr's, and allowed
to set session_replication_role, which Mealie's restore sets (a superuser,
or GRANT SET ON PARAMETER). The backup is uploaded under a name of
Backuparr's (an upload replaces a file of the same name; one over Mealie's
MAX_UPLOAD_SIZE_MB is refused), without anything in data/backups/ or
data/.temp/, which would make Mealie's restore delete every backup it
keeps (restorable_copy()), then Mealie makes a backup of its data as
it is now, which stays if the restore fails, then restores the upload.
Mealie's signing key (.secret) comes back with it, and a new one is only
read at its next start. After a restore that worked, the card's token is
checked at the card's own URL: while it works, the uploaded file and the
safety backup are deleted; otherwise the log names them and the restart.
"""
import json
import logging
import os
import re
import secrets
import shutil
import tempfile
import uuid
import zipfile
from datetime import datetime, timezone
from urllib.parse import quote, urlsplit

import requests

from apps import cert_pin, postgres
from apps.base import AppError, listed, note_copy, note_late, reached_app
from apps.multipart import MultipartFile
from apps.servarr import SameHostSession, UnsendableError

logger = logging.getLogger(f"backuparr.{__name__}")

# 3.25.0: the first whose restore works on PostgreSQL when it's asked for
# with an API token. Before it, the request's own sign-in held a read
# transaction open, and the restore waited on its locks forever (Mealie
# #7897, 41e625767238). The version is in a backup's name from 3.20.0.
MIN_VERSION = (3, 25, 0)
# Mealie's name for a release's backup: the version is the image's tag.
_BACKUP_NAME = re.compile(r"mealie_(v?\d+\.\d+\.\d+)_\d{4}(?:\.\d{2}){5}\.zip")
_RELEASE = re.compile(r"v?(\d+)\.(\d+)\.(\d+)")
# Each wait (#287): Mealie answers only once its backup or restore is done.
_BACKUP_TIMEOUT_S = 30 * 60
_RESTORE_TIMEOUT_S = 30 * 60
_UPLOAD_TIMEOUT_S = 30 * 60
# Mealie's MAX_UPLOAD_SIZE_MB unless it's set (3.31.0 and newer): a larger
# upload, a backup's too, gets HTTP 413.
_DEFAULT_UPLOAD_LIMIT = 1024 * 1024 * 1024
# A proxy's answers when it gave up waiting for Mealie, which may go on.
_CUT_OFF = (502, 503, 504)
# Tables every Mealie has.
_TABLES = {"alembic_version", "users", "groups", "households", "recipes", "long_live_tokens"}
# The data folders Mealie makes at every start (core/settings/directories.py).
# Its restore replaces each folder a backup holds, and fails, after loading
# the database, on one this install doesn't have.
_OWN_FOLDERS = {"backups", "groups", "recipes", "templates", "users"}
# Folders whose files directly in them Mealie's backups leave out.
_LEFT_OUT = ("backups", ".temp")
_TOKEN_WHERE = "an admin's API token, from its profile's API Tokens page"
_BACKUPS_PAGE = "Mealie's Backups page"
_MIB = 1024 * 1024
_PERMISSION = re.compile(r"permission denied to set parameter")
_NO_PERMISSION = ("the database login isn't a superuser and doesn't have the permission Mealie needs to restore: "
                  "grant it SET ON PARAMETER session_replication_role (see the docs)")


class MealieError(AppError):
    pass


def _cut_off(exc=None, status=None):
    """What cut a request off while Mealie may still act on it, or None
    when it never reached Mealie: no answer within the wait, a dropped
    connection, or a proxy that gave up waiting (502, 503 or 504)."""
    if status in _CUT_OFF:
        return f"a proxy in front of Mealie gave up waiting (HTTP {status})"
    if isinstance(exc, requests.ReadTimeout):
        return "Mealie didn't answer within 30 minutes"
    if exc is not None and reached_app(exc):
        return "the connection to Mealie dropped"
    return None


def _named(folders):
    """"data/img" or "data/img and data/debug"."""
    names = [f"data/{folder}" for folder in folders]
    return ", ".join(names[:-1]) + " and " + names[-1] if len(names) > 1 else names[0]


def _then(exc, sentence):
    """An error's text with one more sentence."""
    return f"{str(exc).rstrip('.')}. {sentence}"


def _version_tuple(text):
    match = _RELEASE.fullmatch(text or "")
    return tuple(int(part) for part in match.groups()) if match else None


def backup_version(name):
    """The version in a Mealie backup's name ("v3.33.0"), or None."""
    match = _BACKUP_NAME.fullmatch(name or "")
    return match.group(1) if match else None


# The archive check, for a backup and again before a restore ---------------

def check_backup(path):
    """The archive check (archive_check's _SINGLE_FILE): Mealie's zip reads
    back intact, holds only database.json and data/, database.json is JSON
    with a schema version (alembic_version), and data/.secret, its signing
    key, is there and not empty: a restore needs them all, and Mealie
    checks none of it before it drops its tables. Returns the schema
    version."""
    try:
        archive = zipfile.ZipFile(path)
    except (OSError, zipfile.BadZipFile) as exc:
        raise MealieError(f"mealie: it can't be opened ({type(exc).__name__})") from None
    with archive:
        try:
            bad = archive.testzip()
        except (OSError, zipfile.BadZipFile, EOFError) as exc:
            raise MealieError(f"mealie: it's damaged ({type(exc).__name__})") from None
        if bad:
            raise MealieError(f"mealie: {bad} in it is damaged")
        names = archive.namelist()
        stray = next((name for name in names if name != "database.json" and not name.startswith("data/")), None)
        if stray is not None:
            raise MealieError(f"mealie: {stray} in it isn't part of a Mealie backup")
        if "database.json" not in names:
            raise MealieError("mealie: database.json is missing from it")
        try:
            with archive.open("database.json") as src:
                tables = json.load(src)
        except (ValueError, UnicodeDecodeError):
            raise MealieError("mealie: database.json in it isn't valid JSON") from None
        rows = tables.get("alembic_version") if isinstance(tables, dict) else None
        schema = rows[0].get("version_num") if isinstance(rows, list) and rows and isinstance(rows[0], dict) else None
        if not isinstance(schema, str) or not schema:
            raise MealieError("mealie: database.json in it has no schema version (alembic_version)")
        try:
            secret = archive.getinfo("data/.secret")
        except KeyError:
            raise MealieError("mealie: data/.secret, Mealie's signing key, is missing from it") from None
        if secret.file_size == 0:
            raise MealieError("mealie: data/.secret, Mealie's signing key, is empty in it")
    return schema


def _left_out(name):
    """Whether a member is in data/backups/ or data/.temp/, the folders
    Mealie's backups mean to leave out (only files directly in them are)."""
    parts = name.split("/")
    return len(parts) > 2 and parts[0] == "data" and parts[1] in _LEFT_OUT


def restorable_copy(path, work):
    """The backup to upload, and the members left out of it: path itself,
    or a copy in work without anything in data/backups/ or data/.temp/.
    Mealie's restore replaces each folder a backup holds, so a file in a
    subfolder of its backups folder would make it delete every backup it
    keeps there, the one it makes first included (#287's review). The
    backup itself stays as Mealie made it."""
    with zipfile.ZipFile(path) as archive:
        members = archive.infolist()
        left = [info.filename for info in members if _left_out(info.filename)]
        if not left:
            return path, []
        copy = os.path.join(work, "restore.zip")
        with zipfile.ZipFile(copy, "w") as out:
            for info in members:
                if _left_out(info.filename):
                    continue
                entry = zipfile.ZipInfo(info.filename, info.date_time)
                entry.compress_type, entry.external_attr = info.compress_type, info.external_attr
                entry.file_size = info.file_size  # its size up front: zip64 for a member over 2 GiB
                with archive.open(info) as src, out.open(entry, "w") as dst:
                    shutil.copyfileobj(src, dst, _MIB)
    return copy, left


def other_folders(path):
    """The top-level folders of the backup's data/ that Mealie doesn't make
    itself: a restore fails without them in its data folder."""
    with zipfile.ZipFile(path) as archive:
        tops = {name.split("/")[1] for name in archive.namelist() if name.startswith("data/") and name.count("/") >= 2}
    return sorted(tops - _OWN_FOLDERS)


def _database_hint(about):
    """The database's host, port and name from Mealie's report (its login
    hidden), for the card's empty fields; {} when it doesn't say, as with
    POSTGRES_URL_OVERRIDE."""
    url = about.get("dbUrl")
    if not isinstance(url, str) or not url.startswith(("postgresql://", "postgres://")):
        return {}
    try:
        parts = urlsplit(url)
        host, port = parts.hostname, parts.port
    except ValueError:
        return {}
    name = parts.path.lstrip("/")
    hint = {"db_host": host, "db_port": str(port) if port else None, "db_name": name}
    return {key: value for key, value in hint.items() if value and len(value) <= 253 and "\n" not in value}


class MealieApp(postgres.AppDatabase):
    # Its id and its name, for postgres.AppDatabase's messages.
    name = "mealie"
    label = "Mealie"
    db_error = MealieError
    db_login_required = MealieError
    db_not_theirs = "this database isn't Mealie's: enter Mealie's database."

    def __init__(self, url, api_key, db_host=None, db_port=None, db_name=None, db_username=None, db_password=None,
                 db_tls=False, db_trusted_cert=None, trusted_cert=None, timeout=60):
        self.url = url.rstrip("/").removesuffix("/api")
        self.api_key = api_key
        self.timeout = timeout
        self.session = SameHostSession(self.url)
        self.session.headers.update({"Accept": "application/json"})
        cert_pin.pin(self.session, "mealie", trusted_cert)
        # The card's database settings (#301), used only by restores.
        self._db = (db_host, db_port, db_name, db_username, db_password, bool(db_tls), db_trusted_cert)
        self._made_version = None

    # ----------------------------------------------------------------- API --
    def _request(self, method, path, token=None, **kwargs):
        headers = kwargs.pop("headers", {})
        headers["Authorization"] = f"Bearer {token or self.api_key}"
        kwargs.setdefault("timeout", self.timeout)
        return self.session.request(method, f"{self.url}{path}", headers=headers, **kwargs)

    @staticmethod
    def _refused(res):
        """The MealieError for a refused token, or None."""
        if res.status_code == 401:
            return MealieError(f"mealie: the API token was refused - check it ({_TOKEN_WHERE})")
        if res.status_code == 403:
            return MealieError("mealie: the API token's user isn't an admin - use a token of a dedicated admin account")
        return None

    def _call(self, method, path, **kwargs):
        res = self._request(method, path, **kwargs)
        refused = self._refused(res)
        if refused:
            raise refused
        res.raise_for_status()
        return res

    def _json(self, method, path, **kwargs):
        try:
            body = self._call(method, path, **kwargs).json()
        except ValueError:
            body = None
        if not isinstance(body, dict):
            raise MealieError(f"mealie: Mealie's answer to {path} wasn't what Backuparr expects")
        return body

    def _version(self):
        """Mealie's version ("v3.33.0", no login needed): refuses one older
        than 3.25.0, and nightly and development builds, which can share a
        version with a different schema."""
        try:
            res = self.session.get(f"{self.url}/api/app/about", timeout=self.timeout)
            version = res.json().get("version") if res.ok else None
        except (ValueError, AttributeError):
            version = None
        if not isinstance(version, str) or not version.strip():
            raise MealieError("mealie: no Mealie at this URL - check it (e.g. http://mealie:9000)")
        version = version.strip()
        found = _version_tuple(version)
        if found is None:
            error = MealieError(f"mealie: Mealie {version[:40]} is a nightly or development build, which Backuparr "
                                "doesn't back up: use a release, 3.25.0 or newer")
            error.refusal = True
            raise error
        if found < MIN_VERSION:
            error = MealieError(f"mealie: Mealie {version} is too old - update it to 3.25.0 or newer")
            error.refusal = True
            raise error
        return version

    def app_version(self):
        """The version in the name of the backup this run made, else
        Mealie's own."""
        return self._made_version or self._version()

    def _entries(self, token=None):
        """Each backup Mealie lists, in note_copy()'s form: {"name", "date"}."""
        body = self._json("GET", "/api/admin/backups", token=token)
        imports = body.get("imports")
        if not isinstance(imports, list):
            raise MealieError("mealie: Mealie's list of backups didn't come back as expected")
        return [{"name": entry["name"], "date": str(entry.get("date"))} for entry in imports
                if isinstance(entry, dict) and isinstance(entry.get("name"), str)]

    def _token_works(self, token=None):
        try:
            return self._request("GET", "/api/admin/backups", token=token).status_code == 200
        except (UnsendableError, requests.RequestException):
            return False

    def _admin_about(self):
        return self._json("GET", "/api/admin/about")

    def database_type(self):
        """"postgresql" or "sqlite": what Mealie keeps its data in."""
        return "postgresql" if self._admin_about().get("dbType") == "postgres" else "sqlite"

    # -------------------------------------------------------- app copies --
    def copy_place(self):
        return self.url

    def copy_present(self, copy):
        return listed(copy, self._entries())

    def copies_now(self):
        return [entry for entry in self._entries() if _BACKUP_NAME.fullmatch(entry["name"])]

    def delete_copy(self, copy):
        self._call("DELETE", f"/api/admin/backups/{quote(copy['name'], safe='')}")

    # ---------------------------------------------------------- database --
    @staticmethod
    def _uses_postgresql(status):
        return status.get("dbType") == "postgres"

    @staticmethod
    def _tables_problem(tables):
        """Why these tables aren't Mealie's, or None."""
        return None if _TABLES <= tables else MealieApp.db_not_theirs

    def _prove_its_own(self, settings, major):
        """The database holds the token's own user: this install's, as
        Mealie's user ids are random."""
        user = self._json("GET", "/api/users/self").get("id")
        try:
            user = str(uuid.UUID(str(user)))
        except ValueError:
            raise MealieError("mealie: Mealie didn't say which user the API token belongs to") from None
        rows = postgres.query(self.name, settings, f"SELECT count(*) FROM ONLY public.users WHERE id = "
                                                   f"{postgres.literal(user)}", major=major)
        if not rows or rows[0][0] != "1":
            raise MealieError("mealie: this database doesn't hold this Mealie's users: check the database's host and "
                              "name")

    def _check_sessions(self, settings, major):
        """Mealie, asked something just before, is connected to the database
        with this login and no other: the login it restores with."""
        login = postgres.login_role(self.name, settings, major)[0]
        rows = postgres.query(self.name, settings, "SELECT usename FROM pg_stat_activity WHERE datname = "
                                                   "current_database() AND pid <> pg_backend_pid() AND (backend_type = "
                                                   "'client backend' OR (backend_type IS NULL AND usesysid IS NOT NULL))",
                              major=major)
        names = {row[0] for row in rows if row}
        if not names or names != {login}:
            raise MealieError("mealie: couldn't confirm that Mealie connects to this database with this login: see the "
                              "docs if another tool or a connection pooler uses it")

    def _check_permission(self, settings, major):
        """The login may set session_replication_role, as Mealie's restore
        does once it has dropped every table: tried in a transaction that's
        always rolled back."""
        postgres.query(self.name, settings, "BEGIN; SET LOCAL session_replication_role = 'replica'; ROLLBACK",
                       major=major, messages=((_PERMISSION, _NO_PERMISSION),))

    def _check_database(self, settings):
        """Every check before a PostgreSQL restore, changing nothing.
        Returns the server's major version."""
        major = super()._check_database(settings)
        self._check_sessions(settings, major)
        self._check_permission(settings, major)
        return major

    def _database_settings(self):
        """The card's database settings, or None until its login is given:
        Test connection fills the host, port and name in from Mealie's
        report, and only restores use them (#287's review)."""
        if not (self._db[3] or self._db[4]):
            return None
        return super()._database_settings()

    def _restore_database(self):
        """The database login's checks for a restore, when Mealie uses
        PostgreSQL. Returns whether it does."""
        if self.database_type() != "postgresql":
            return False
        settings = self._database_settings()
        if settings is None:
            raise MealieError("mealie: Mealie uses PostgreSQL: add its database login in Settings, or under Restore to "
                              "a different target, to restore it")
        self._check_database(settings)
        return True

    def check_restore_target(self):
        """The Restore tab's check (restore_version), while Mealie runs: the
        token is an admin's, and on PostgreSQL the database login passes."""
        self._entries()
        self._restore_database()

    # ------------------------------------------------------------- test --
    def test_connection(self):
        version = self._version()
        count = len(self._entries())
        message = f"mealie {version} reachable, the API token is an admin's, {count} backup" \
                  f"{'' if count == 1 else 's'} in Mealie"
        about = self._admin_about()
        if not self._uses_postgresql(about):
            if any(self._db[:5]):
                message += "; it keeps its data in SQLite, so the database settings aren't used"
            return message
        self.card_info = {"database": "postgresql", "database_hint": _database_hint(about)}
        settings = self._database_settings()
        if settings is None:
            return message + "; it uses PostgreSQL: add its database login to restore it"
        return message + f", its PostgreSQL {self._check_database(settings)} database ready for restores"

    # ----------------------------------------------------------- backup --
    def _make_backup(self, before, what="its backup"):
        """Has Mealie make a backup, and returns it as listed ({"name",
        "date"}) and whether it was saved over a file of the same name
        (another backup made in the same second), which is never Backuparr's
        to delete."""
        logger.info("mealie: asking Mealie to make %s (up to 30 minutes)...", what)

        def late(cause):
            note_late(self, "mealie", before=before)
            return MealieError(f"mealie: {cause}, so it may still be making the backup: check {_BACKUPS_PAGE} for a "
                               "leftover file")
        try:
            res = self._request("POST", "/api/admin/backups", timeout=(self.timeout, _BACKUP_TIMEOUT_S))
        except requests.RequestException as exc:
            cause = _cut_off(exc)
            if cause:
                raise late(cause) from None
            raise
        if res.status_code in _CUT_OFF:
            raise late(_cut_off(status=res.status_code))
        refused = self._refused(res)
        if refused:
            raise refused
        after = self._entries()
        new = [entry for entry in after if entry["name"] not in before]
        replaced = [entry for entry in after if entry["name"] in before and entry["date"] != before[entry["name"]]]
        if not res.ok:
            left = "".join(f"; it left {entry['name']} there: delete it on {_BACKUPS_PAGE}" for entry in new[:1])
            raise MealieError(f"mealie: Mealie couldn't make a backup (HTTP {res.status_code}): see its log, and check "
                              f"its data folder has free space{left}")
        if len(new) + len(replaced) > 1:
            raise MealieError("mealie: Mealie made more than one backup during this run: run it again")
        if not new and not replaced:
            raise MealieError("mealie: Mealie couldn't make a backup: see its log, and check its data folder has free "
                              "space")
        if replaced:
            logger.warning("mealie: Mealie saved this backup over %s, which it already had (another backup made in the "
                           "same second), so Backuparr leaves it there", replaced[0]["name"])
            return replaced[0], True
        return new[0], False

    def _download(self, name, path):
        """Downloads one of Mealie's backups with a file token. The address
        holds the token, so no error names it. Asked for as it is: Mealie
        gzips answers for a client that accepts it, and its Content-Length is
        then the gzipped size."""
        token = self._json("GET", f"/api/admin/backups/{quote(name, safe='')}").get("fileToken")
        if not isinstance(token, str) or not token:
            raise MealieError(f"mealie: Mealie didn't give a file token to download {name}")
        try:
            with self._request("GET", "/api/utils/download", params={"token": token}, stream=True,
                               headers={"Accept-Encoding": "identity"}, timeout=(self.timeout, 10 * 60)) as res:
                if res.status_code != 200:
                    raise MealieError(f"mealie: Mealie refused the download of {name} (HTTP {res.status_code})")
                encoded = res.headers.get("Content-Encoding", "identity").lower() != "identity"
                expected = None if encoded else res.headers.get("Content-Length")
                with open(path, "wb") as f:
                    for chunk in res.iter_content(chunk_size=_MIB):
                        f.write(chunk)
        except requests.RequestException as exc:
            raise MealieError(f"mealie: the download of {name} failed ({type(exc).__name__})") from None
        if expected and expected.isdigit() and os.path.getsize(path) != int(expected):
            raise MealieError(f"mealie: the download of {name} was cut short - back up again")

    def backup(self, dest_dir):
        os.makedirs(dest_dir, exist_ok=True)
        self._made_version = None
        self._version()
        before = {entry["name"]: entry["date"] for entry in self._entries()}
        entry, replaced = self._make_backup(before)
        name = entry["name"]
        if not replaced:
            note_copy(self, "mealie", name, date=entry["date"])
        version = backup_version(name)
        if version is None:
            raise MealieError(f"mealie: Mealie named its backup {name}, without a release version - Backuparr backs up "
                              "releases only")
        path = os.path.join(dest_dir, "mealie.zip")
        self._download(name, path)
        logger.info("mealie: downloaded %s (%d bytes)", name, os.path.getsize(path))
        self._made_version = version
        return path

    # ---------------------------------------------------------- restore --
    def _upload(self, path, before):
        """Uploads the backup under a name of Backuparr's, which no file in
        Mealie has: an upload replaces one of the same name. Returns it."""
        stamp = datetime.now(timezone.utc).strftime("%Y.%m.%d.%H.%M.%S")
        name = f"backuparr-restore_{stamp}_{secrets.token_hex(3)}.zip"
        if name in before:
            raise MealieError("mealie: Mealie already has a file named like the upload: try again")
        size = os.path.getsize(path)
        too_large = (f"Mealie refused the upload as too large: set its MAX_UPLOAD_SIZE_MB (1024 unless it's set) "
                     f"above the backup's {size / _MIB:,.0f} MiB, and a reverse proxy's limit too, then restore again")
        late = f"Mealie may still save it as {name}: delete that on {_BACKUPS_PAGE} if it shows there"
        body = MultipartFile(path, "archive", name, "application/zip")
        try:
            res = self._request("POST", "/api/admin/backups/upload", data=body,
                                headers={"Content-Type": body.content_type}, timeout=(self.timeout, _UPLOAD_TIMEOUT_S))
        except requests.RequestException as exc:
            # Mealie refuses a body over its limit before reading it, which
            # can drop the connection while it's still being sent.
            if isinstance(exc, requests.ConnectionError) and size > _DEFAULT_UPLOAD_LIMIT:
                raise MealieError(f"mealie: {too_large}") from None
            cause = _cut_off(exc)
            if cause:
                raise MealieError(f"mealie: {cause} during the upload, so {late}") from None
            raise
        finally:
            body.close()
        if res.status_code == 413:
            raise MealieError(f"mealie: {too_large}")
        if res.status_code in _CUT_OFF:
            raise MealieError(f"mealie: {_cut_off(status=res.status_code)} during the upload, so {late}")
        refused = self._refused(res)
        if refused:
            raise refused
        res.raise_for_status()
        if name not in {entry["name"] for entry in self._entries()}:
            raise MealieError("mealie: Mealie doesn't list the uploaded backup")
        return name

    def _delete(self, name, token=None):
        """Deletes a file from Mealie's backups. True once it's gone."""
        try:
            self._call("DELETE", f"/api/admin/backups/{quote(name, safe='')}", token=token)
            logger.info("mealie: deleted %s from Mealie's backups", name)
            return True
        except (MealieError, requests.RequestException) as exc:
            reason = str(exc).removeprefix("mealie: ") if isinstance(exc, MealieError) else type(exc).__name__
            logger.warning("mealie: couldn't delete %s from Mealie's backups (%s) - delete it on %s", name, reason,
                           _BACKUPS_PAGE)
            return False

    def _run_restore(self, name, safety, folders=()):
        """Has Mealie restore the uploaded backup; raises MealieError,
        naming the safety backup, unless it answers that it did. folders:
        the backup's folders Mealie doesn't make itself (other_folders())."""
        then = (f"restore {safety}, the backup it made first, on {_BACKUPS_PAGE}, and delete {name}, the uploaded "
                "backup, there")

        def late(cause):
            return MealieError(f"mealie: {cause}, so it may still be restoring: don't restart Mealie or try again until "
                               f"its log shows the restore has ended. Then, if its data isn't as you want it, {then}")
        try:
            res = self._request("POST", f"/api/admin/backups/{quote(name, safe='')}/restore",
                                timeout=(self.timeout, _RESTORE_TIMEOUT_S))
        except requests.RequestException as exc:
            cause = _cut_off(exc)
            if cause:
                raise late(cause) from None
            raise MealieError(f"mealie: couldn't ask Mealie to restore {name} ({type(exc).__name__}), so nothing was "
                              f"restored: delete it and {safety} on {_BACKUPS_PAGE}") from None
        if res.status_code in _CUT_OFF:
            raise late(_cut_off(status=res.status_code))
        if not res.ok:
            cause = (f" If it says a folder is missing, create {_named(folders)} in Mealie's data folder and restore "
                     f"{name} again there." if folders else "")
            raise MealieError(f"mealie: Mealie's restore failed (HTTP {res.status_code}) - its log says why.{cause} If "
                              f"its data isn't as it was, {then}")

    def restore_from_file(self, local_zip_path, card_key=None):
        """Restores Mealie's backup. card_key: the card's own token, when the
        restore goes to the card's URL. Returns {"safety": the backup Mealie
        made first, "uploaded": the uploaded file's name, "key_ok": the
        card's token works afterwards (None when it wasn't checked: another
        URL), "cleaned": both files were deleted, "old_database": the copy
        of its SQLite database Mealie kept, or None}."""
        logger.info("mealie: checking the backup...")
        check_backup(local_zip_path)
        folders = other_folders(local_zip_path)
        if folders:
            logger.warning("mealie: the backup holds %s, which Mealie doesn't make itself: if its data folder doesn't "
                           "have %s (a new install doesn't), create %s there first, as its restore fails without",
                           _named(folders), "it" if len(folders) == 1 else "them",
                           "it" if len(folders) == 1 else "them")
        self._version()
        self._entries()
        try:
            on_postgresql = self._restore_database()
        except postgres.DatabaseCertificateUntrusted:
            raise
        except AppError as exc:
            raise MealieError(_then(exc, "Nothing was changed.")) from None
        # The upload first: it changes none of Mealie's data, so one refused
        # (too large, say) leaves nothing to clean up.
        work = tempfile.mkdtemp(prefix="mealie-", dir=os.path.dirname(local_zip_path) or None)
        try:
            upload, left = restorable_copy(local_zip_path, work)
            if left:
                logger.warning("mealie: %d file%s in data/backups or data/.temp %s restored (%s): Mealie's restore "
                               "would otherwise delete every backup it keeps", len(left), "" if len(left) == 1 else "s",
                               "isn't" if len(left) == 1 else "aren't", ", ".join(left[:3]) +
                               (f" and {len(left) - 3} more" if len(left) > 3 else ""))
            logger.info("mealie: uploading the backup to Mealie...")
            uploaded = self._upload(upload, {entry["name"] for entry in self._entries()})
        except (MealieError, requests.RequestException) as exc:
            reason = str(exc).removeprefix("mealie: ") if isinstance(exc, MealieError) else type(exc).__name__
            raise MealieError(f"mealie: couldn't upload the backup to Mealie ({reason}). Nothing was restored.") \
                from None
        finally:
            shutil.rmtree(work, ignore_errors=True)
        before = {entry["name"]: entry["date"] for entry in self._entries()}
        try:
            entry, replaced = self._make_backup(before, what="a backup of its data as it is now")
        except MealieError as exc:
            self._delete(uploaded)
            raise MealieError(_then(exc, "Nothing was restored.")) from None
        safety = entry["name"]
        logger.info("mealie: Mealie saved its data as it is now as %s, which stays there until the restore has worked",
                    safety)
        old_database = None if on_postgresql else f"mealie_{datetime.now(timezone.utc):%Y.%m.%d}.bak.db"
        logger.info("mealie: restoring %s in Mealie - it replaces all of its data (up to 30 minutes)...", uploaded)
        self._run_restore(uploaded, safety, folders)
        logger.info("mealie: Mealie restored the backup")
        result = {"safety": safety, "uploaded": uploaded, "key_ok": None, "cleaned": False,
                  "old_database": old_database}
        leftovers = [uploaded] + ([] if replaced else [safety])
        if card_key:
            result["key_ok"] = self._token_works(card_key)
        if result["key_ok"]:
            result["cleaned"] = all([self._delete(name, token=card_key) for name in leftovers])
        elif result["key_ok"] is False:
            logger.warning("mealie: the API token in Settings doesn't work after the restore: restart Mealie, then run Test "
                           "connection. If it fails, make a new API token. Delete %s on %s", " and ".join(leftovers),
                           _BACKUPS_PAGE)
        else:
            logger.warning("mealie: restart Mealie so it signs in with the restored signing key, then delete %s on %s",
                           " and ".join(leftovers), _BACKUPS_PAGE)
        if old_database:
            logger.warning("mealie: Mealie kept a copy of its old database as %s in its data folder: delete it once "
                           "you've checked the restore, as later backups include it", old_database)
        return result
