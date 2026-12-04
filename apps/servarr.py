"""Shared backup/restore driver for Radarr, Sonarr, Lidarr, Whisparr,
Prowlarr and Bookshelf (Readarr's revival, apps/bookshelf.py).

All six share the same .NET backend (the "Servarr" family), so they expose
identical system/backup endpoints - only the API version prefix differs
(Lidarr, Prowlarr and Bookshelf are on v1, the rest on v3). This drives the app's own
official backup mechanism end to end via HTTP: trigger a backup command,
wait for it to finish, download the resulting zip, and (for restore) upload
a zip straight back in. No filesystem/volume access at all. The backup run
deletes the app's copy once Backuparr's own backup is confirmed good
(#304, backups.app_copies).

A backup run (#302) lists the app's manual backups, asks for one, lists them
again and downloads the one new backup. Checked against the apps' source
(Radarr v7.0.3.10918 and the others at the tags in #302) and in the lab on
all of them:
- A backup's name holds the second it started; one started in the same
  second takes the other's place. So a backup counts as new when its name
  wasn't listed before, or its time or size changed under the same name.
  One that replaced a listed backup is never deleted from the app.
- The app's cleanup skips manual backups, the kind Backuparr makes, so it
  deletes them itself (#304).
- A Backup command already queued or running is returned instead of a new
  one (CommandQueueManager), so a backup the user started can be the one
  this run waits for. The app records who started a command from a request
  header - UserAgent on Radarr, Sonarr, Lidarr and Whisparr, User-Agent on
  Prowlarr and Bookshelf - and returns it in body.clientUserAgent. Each run sends its own
  marker in both, and the backup is left in the app unless that marker
  comes back.

On PostgreSQL (#301), the app's own backup holds only config.xml and INFO
(Radarr's BackupService.BackupDatabase backs up SQLite only), so the run
also dumps the app's main database with the card's database login
(apps/postgres.py) and returns a folder holding the app's backup unchanged,
the dump and backuparr-postgresql.json. Its /system/status says which
database it uses. Before dumping, the database must be this app's: its log
database (Logs, UpdateHistory, VersionInfo) and Bookshelf's cache database
(HttpResponse, VersionInfo) are refused, and so is one whose task history
shares no run time with the app's. Tables can't tell Sonarr's database from
Whisparr v2's, or two installs of one app apart, so each run also checks
the database holds the Backup command it just ran: the app keeps every
command in its main database's Commands table, with the marker this run
sent (or, when a proxy dropped the marker, its id and time). Checked in
#301's lab trial on all six apps.
"""
import json
import logging
import os
import re
import secrets
import shutil
import tempfile
from urllib.parse import urljoin, urlsplit
import zipfile

import requests

from apps import postgres
from apps.base import AppError, listed, note_copy, note_late, poll_until, reached_app

logger = logging.getLogger(f"backuparr.{__name__}")

ALLOW_CROSS_HOST_ENV = "BACKUPARR_ALLOW_CROSS_HOST_REDIRECTS"

_BACKUP_ACCESS_HINT = (
    "Use the app's internal URL if it already permits local access, or allow "
    "Backuparr through the reverse proxy; external login pages cannot be "
    "authenticated with an API key."
)


# Backup files are served by the app's web UI, not its API: they take the
# app's own login (Forms or Basic) and never the API key. With Authentication
# Required set to Disabled for Local Addresses, Backuparr's private address
# gets through without one; with Enabled, Backuparr signs in with the
# username and password from the app's card (checked against Sonarr 4.0,
# Radarr 6.4, Lidarr 3.1, Prowlarr 2.7 and Whisparr 2.2/3.6: Forms is a POST
# of username/password to /login answered by a redirect, ?loginFailed=true
# on a wrong password; Basic is the usual Authorization header. Whisparr v3
# has no Basic). The login method comes from the API's config/host.
_ASKS_FOR_LOGIN = "the app asks for a login to download backups. Enter its username and password in Settings."
_WRONG_LOGIN = "wrong username or password. Check them in Settings."
_LOGIN_METHODS = ("forms", "basic")

# How long a backup run waits for the app's backup (#302): these backups
# aren't that big.
BACKUP_WAIT_S = 15 * 60
# A Backup command that ends without a backup. A folder the app can't write
# to fails the command (checked in the lab on all of them), so a failure
# names the folder setting too.
_ENDED = {"failed": "failed: see its log, and check its backup folder setting",
          "aborted": "was stopped: see its log"}


# How long the restart request waits for its answer. A slow one means the app
# is busy restarting, not that the restore failed: it was already staged.
RESTART_TIMEOUT_S = 10

# A database restore (#301) waits this long for the user to start the app
# again, then restores the app's own settings (at most 1 hour, #301's waits).
START_WAIT_S = 15 * 60
_START_POLL_S = 5
# config.xml's PostgreSQL settings (Radarr's ConfigFileProvider): a backup
# holding them points the app at the database they name.
_CONFIG_DATABASE = re.compile(r"<Postgres(?:Host|Port|MainDb|MainDbConnectionString)>\s*[^<\s]")

_PROXY_HINT = "if a proxy is in front, let it pass the UserAgent and User-Agent headers unchanged"


class ServarrError(AppError):
    pass


class DatabaseLoginRequiredError(ServarrError):
    """The app keeps its data in PostgreSQL and the card has no database
    login. Test connection then shows the card's database settings."""
    needs_database = True


# The tables of a Servarr app's other databases (#301's lab trial).
_LOG_TABLES = {"Logs", "UpdateHistory", "VersionInfo"}
_CACHE_TABLES = {"HttpResponse", "VersionInfo"}
# Every Servarr app's main database has these.
_MAIN_TABLES = {"Commands", "ScheduledTasks"}
# The columns the checks read, and the types of PostgreSQL's own each may
# have (the six apps' real dumps: integer, text, timestamp with time zone).
# A type of the app's could bring a cast of its own, which would run with
# the backup login's rights (#326's fifth review).
_READ_COLUMNS = {("Commands", "Id"): {"int4", "int8"}, ("Commands", "Body"): {"text", "varchar"},
                 ("Commands", "QueuedAt"): {"timestamptz", "timestamp"},
                 ("ScheduledTasks", "Id"): {"int4", "int8"},
                 ("ScheduledTasks", "LastExecution"): {"timestamptz", "timestamp"}}
# A task that never ran: the same in every install.
_NEVER = "0001-01-01"


class StillRunningError(ServarrError):
    """The backup command was still running when Backuparr stopped waiting."""


class CommandFailedError(ServarrError):
    """The app said the backup command failed or was aborted: no backup."""


class NoNewBackupError(ServarrError):
    """The command finished, but no backup this run could have made is
    listed: nothing to look for later."""


class MoreThanOneBackupError(ServarrError):
    """More than one new manual backup appeared during the run. Backuparr
    can't tell which is its own, so it uploads and deletes none (#302)."""


def _started_by(command):
    """Who the app says started a finished command (body.clientUserAgent),
    or None."""
    body = command.get("body") if isinstance(command, dict) else None
    return body.get("clientUserAgent") if isinstance(body, dict) else None


class LoginRequiredError(ServarrError):
    """The web UI wants a login Backuparr doesn't have, or that was refused.
    Test connection then shows the card's username and password fields."""
    needs_login = True


class UnsafeRedirectError(requests.RequestException):
    """A redirect would send the service's API key to a different host."""


def _redirect_ok(source, target):
    """Whether a redirect to ``target`` can safely carry the API key.

    Requests keeps a custom X-Api-Key header across redirects, so only the same
    host qualifies (an http->https upgrade or port change is fine), never a
    downgrade to http. The target may carry the configured URL's own
    credentials (http://user:pass@host works) but never new ones.
    """
    try:
        src, dst = urlsplit(source), urlsplit(target)
        _ = dst.port  # raises ValueError on a malformed port
        return (
            src.hostname is not None and src.hostname == dst.hostname
            and (dst.username, dst.password) in ((None, None), (src.username, src.password))
            and (dst.scheme == src.scheme or (src.scheme, dst.scheme) == ("http", "https"))
        )
    except ValueError:
        return False


def _cross_host_allowed():
    return os.environ.get(ALLOW_CROSS_HOST_ENV, "").lower() in ("1", "true", "yes")


def _same_origin(source, target):
    try:
        src, dst = urlsplit(source), urlsplit(target)
        default = {"http": 80, "https": 443}
        return (_redirect_ok(source, target) and src.scheme == dst.scheme
                and (src.port or default[src.scheme]) == (dst.port or default[dst.scheme]))
    except (ValueError, KeyError):
        return False


class SameHostSession(requests.Session):
    """A session that won't carry its API key, or a request body, to another
    host: requests drops Authorization on a cross-host redirect but keeps
    custom headers such as X-Api-Key, and resends the body on a 307/308."""

    def __init__(self, service_url, strict=False):
        super().__init__()
        self._service_url = requests.Request("GET", service_url).prepare().url
        self._strict = strict
        self._warned = False

    def redirect_allowed(self, target):
        if self._strict:
            return _same_origin(self._service_url, target)
        if _redirect_ok(self._service_url, target):
            return True
        if _cross_host_allowed():
            if not self._warned:
                self._warned = True
                logger.warning("following a redirect to a different host because %s is set", ALLOW_CROSS_HOST_ENV)
            return True
        return False

    def send(self, request, **kwargs):
        # Runs on every hop, so redirected POSTs and uploads are refused too.
        if not self.redirect_allowed(request.url):
            raise UnsafeRedirectError(
                "the request was redirected to a different host and not sent, to avoid "
                "exposing the API key. Update the app's URL to its final address, or set "
                f"{ALLOW_CROSS_HOST_ENV}=true to follow cross-host redirects."
            )
        return super().send(request, **kwargs)


class ServarrApp:
    api_version = "v3"  # Lidarr, Prowlarr and Bookshelf override it with v1
    # What to do about a login method Backuparr can't use (sign_in()).
    other_login_fix = ("In the app, set Settings > General > Security > Authentication Required to Disabled for "
                       "Local Addresses.")

    def __init__(self, name, url, api_key, timeout=30, strict_redirects=False, username=None, password=None,
                 db_host=None, db_port=None, db_name=None, db_username=None, db_password=None, db_tls=False,
                 db_trusted_cert=None):
        self.name = name
        self.url = url.rstrip("/")
        self.timeout = timeout
        self.session = SameHostSession(self.url, strict=strict_redirects)
        self.session.headers.update({"X-Api-Key": api_key, "Accept": "application/json"})
        # Only for the web UI (backup downloads), and only once it asks.
        self.username = username or None
        self.password = password or ""
        self._web_auth = None  # (username, password) once Basic is in use
        self.signed_in = False
        # The card's database settings (#301), used when the app is on PostgreSQL.
        self._db = (db_host, db_port, db_name, db_username, db_password, bool(db_tls), db_trusted_cert)

    def _api(self, path):
        return f"{self.url}/api/{self.api_version}{path}"

    @property
    def label(self):
        """The app's name as people know it: Radarr, Whisparr."""
        return self.name.capitalize()

    def _status(self):
        res = self.session.get(self._api("/system/status"), timeout=10)
        if res.status_code == 401:
            raise ServarrError(f"{self.name}: unauthorized - check the API key")
        res.raise_for_status()
        return res.json()

    def test_connection(self):
        status = self._status()
        version = status.get("version", "?")
        database = self._postgres_for(status)
        if database is not None:
            major = self._check_database(database)
            self.card_info = {"database": "postgresql"}
            reached = f"{self.name} {version} reachable, its PostgreSQL {major} database readable"
        elif any(self._db[:5]):
            reached = f"{self.name} {version} reachable; it keeps its data in SQLite, so the database settings aren't used"
        else:
            reached = f"{self.name} {version} reachable"
        response = self._front_page()
        if response is not None and self._is_login(response):
            if not self.username:
                raise LoginRequiredError(f"{self.name} {version} asks for a login. Enter its username and password.")
            self.sign_in(response)
            response = self._front_page()
            if response is not None and self._is_login(response):
                raise self._login_error()
            return f"{reached}, signed in"
        return reached

    # PostgreSQL (#301) ------------------------------------------------------

    def _database_settings(self):
        """The card's database settings, or None when none are filled in."""
        host, port, name, username, password, tls, trusted = self._db
        if not any((host, port, name, username, password)):
            return None
        return postgres.make_settings(self.name, host, port, name, username, password, tls, trusted)

    def _postgres_for(self, status):
        """The database settings when the app keeps its data in PostgreSQL
        (its /system/status says so), None for SQLite. With PostgreSQL and no
        database login, Test connection and backups fail."""
        if str(status.get("databaseType") or "").lower() != "postgresql":
            return None
        settings = self._database_settings()
        if settings is None:
            raise DatabaseLoginRequiredError(f"{self.name}: {self.label} uses PostgreSQL: add its database login.")
        return settings

    def _check_database(self, settings):
        """Checks the login can read the whole database, and that it's this
        app's main database, changing nothing. Returns the server's major
        version."""
        major = postgres.check_readable(self.name, settings)
        tables = postgres.table_names(self.name, settings, major)
        if tables and tables <= _LOG_TABLES:
            raise ServarrError(f"{self.name}: this is {self.label}'s log database: enter its main database.")
        if tables and tables <= _CACHE_TABLES:
            raise ServarrError(f"{self.name}: this is {self.label}'s cache database: enter its main database.")
        if not _MAIN_TABLES <= tables or not self._columns_are_postgresqls(settings, major):
            raise ServarrError(f"{self.name}: this database isn't {self.label}'s: enter its main database.")
        self._check_task_history(settings, major)
        return major

    def _columns_are_postgresqls(self, settings, major):
        """Whether the columns the checks read are plain tables' and of
        PostgreSQL's own types (_READ_COLUMNS)."""
        rows = postgres.query(self.name, settings, """
            SELECT c.relname, a.attname, t.typname FROM pg_class c
              JOIN pg_namespace n ON n.oid = c.relnamespace JOIN pg_attribute a ON a.attrelid = c.oid
              JOIN pg_type t ON t.oid = a.atttypid JOIN pg_namespace tn ON tn.oid = t.typnamespace
            WHERE n.nspname = 'public' AND c.relkind = 'r' AND c.relname IN ('Commands', 'ScheduledTasks')
              AND a.attname IN ('Id', 'Body', 'QueuedAt', 'LastExecution') AND NOT a.attisdropped
              AND tn.nspname = 'pg_catalog'""", major=major)
        found = {(row[0], row[1]): row[2] for row in rows if len(row) == 3}
        return all(found.get(column) in types for column, types in _READ_COLUMNS.items())

    def _check_task_history(self, settings, major):
        """Refuses a database whose scheduled tasks last ran at none of the
        times the app says its own did: another install's. Two installs
        started in the same second can look alike here; each backup checks
        more closely (_prove_database)."""
        res = self.session.get(self._api("/system/task"), timeout=self.timeout)
        res.raise_for_status()
        tasks = res.json()
        api = {task.get("id"): str(task.get("lastExecution") or "")[:19]
               for task in tasks if isinstance(task, dict)} if isinstance(tasks, list) else {}
        rows = postgres.query(self.name, settings, 'SELECT "Id", to_char("LastExecution", '
                                                   '\'YYYY-MM-DD"T"HH24:MI:SS\') FROM ONLY public."ScheduledTasks"',
                              major=major, options=("TimeZone=UTC",))
        database = {int(row[0]): row[1] for row in rows if row[0] and row[0].isdigit() and row[1]}
        shared = [task_id for task_id, ran in api.items()
                  if task_id in database and ran and not ran.startswith(_NEVER) and not database[task_id].startswith(_NEVER)]
        if shared and not any(api[task_id] == database[task_id] for task_id in shared):
            raise ServarrError(f"{self.name}: this database's task history isn't this {self.label}'s: check the "
                               "database's host and name.")

    def _prove_database(self, settings, major, command, marker):
        """Refuses a database without a record of the Backup command this run
        just ran: found by this run's marker in its body, or, when the app
        didn't return the marker (a proxy dropped the header), by its id and
        the time it was queued."""
        try:
            command_id = int(command.get("id"))
        except (TypeError, ValueError):
            raise ServarrError(f"{self.name}: {self.label} didn't say which backup command it ran.") from None
        if _started_by(command) == marker:
            sql = (f'SELECT count(*) FROM ONLY public."Commands" WHERE "Id" = {command_id} '
                   f'AND position({postgres.literal(marker)} in "Body"::text) > 0')
        else:
            queued = str(command.get("queued") or "")[:19]
            sql = (f'SELECT count(*) FROM ONLY public."Commands" WHERE "Id" = {command_id} '
                   f'AND to_char("QueuedAt", \'YYYY-MM-DD"T"HH24:MI:SS\') = {postgres.literal(queued)}')
        rows = postgres.query(self.name, settings, sql, major=major, options=("TimeZone=UTC",))
        if not rows or rows[0][0] != "1":
            raise ServarrError(f"{self.name}: this database has no record of the backup {self.label} just made, so "
                               "it isn't this one's: check the database's host and name.")

    def _with_dump(self, settings, major, own_backup, dest_dir):
        """A folder holding the app's own backup, unchanged, the database's
        dump and backuparr-postgresql.json."""
        folder = os.path.join(dest_dir, "postgresql-backup")
        os.makedirs(folder)
        shutil.move(own_backup, os.path.join(folder, os.path.basename(own_backup)))
        dump = os.path.join(folder, postgres.DUMP_NAME)
        logger.info("%s: dumping %s's database (PostgreSQL %d)...", self.name, self.label, major)
        postgres.dump(self.name, settings, major, dump)
        contents = postgres.dump_contents(self.name, settings, major, dump)
        with open(os.path.join(folder, postgres.INFO_NAME), "w", encoding="utf-8") as f:
            json.dump(postgres.archive_info(contents), f, indent=2)
        logger.info("%s: dumped the database (%d bytes)", self.name, os.path.getsize(dump))
        return folder

    def _is_login(self, response):
        """Whether a response is the app's own login: a Basic challenge, or
        a redirect to its /login page on the same host."""
        if response.status_code == 401:
            return True
        location = response.headers.get("Location")
        if response.status_code not in (301, 302, 303, 307, 308) or not location:
            return False
        base, target = urlsplit(self.url), urlsplit(urljoin(response.url, location))
        return (target.hostname == base.hostname
                and target.path.rstrip("/").lower() == base.path.rstrip("/").lower() + "/login")

    def _web_get(self, url, timeout=None):
        """A web UI request (never redirected), with the Basic login once in use."""
        return self.session.get(url, timeout=timeout or self.timeout, stream=True,
                                allow_redirects=False, auth=self._web_auth)

    def _front_page(self):
        """The web UI's front page response, or None if it can't be reached.
        It's behind the same login check as /backup/, and asking for it
        leaves nothing in the app's log."""
        try:
            with self._web_get(self.url + "/", timeout=10) as response:
                return response
        except requests.RequestException:
            return None  # the API answered; a backup reports anything else

    def _login_error(self):
        return LoginRequiredError(f"{self.name}: {_WRONG_LOGIN if self.username else _ASKS_FOR_LOGIN}")

    def _login_method(self, response):
        """forms or basic: what config/host says, else what ``response`` was."""
        try:
            res = self.session.get(self._api("/config/host"), timeout=10)
            res.raise_for_status()
            method = res.json().get("authenticationMethod")
            if isinstance(method, str) and method:
                return method.lower()
        except (requests.RequestException, ValueError, AttributeError):
            pass
        return "basic" if response.status_code == 401 else "forms"

    def _forms_login(self):
        try:
            res = self.session.post(self.url + "/login", data={"username": self.username, "password": self.password},
                                    timeout=self.timeout, allow_redirects=False)
        except UnsafeRedirectError:
            raise
        except requests.RequestException:
            raise ServarrError(f"{self.name}: could not connect to sign in. Check the app URL.") from None
        location = res.headers.get("Location", "")
        if res.status_code not in (301, 302, 303) or "loginfailed" in location.lower():
            raise self._login_error()

    def sign_in(self, response):
        """Signs in to the web UI after ``response`` asked for a login - once:
        a refused login is never retried, as each is an Auth-Failure in the
        app's log, which fail2ban may act on."""
        if self.signed_in or not self.username:
            raise self._login_error()
        method = self._login_method(response)
        if method not in _LOGIN_METHODS:
            raise ServarrError(f"{self.name}: its {method} login can't be used by Backuparr. {self.other_login_fix}")
        self.signed_in = True
        if method == "basic":
            self._web_auth = (self.username, self.password)
        else:
            self._forms_login()

    def app_version(self):
        return self._status().get("version")

    def trigger_backup(self, poll_interval=2, timeout_s=300, request_headers=None):
        """Run a Backup command and wait for it; returns the finished command."""
        res = self.session.post(self._api("/command"), json={"name": "Backup"},
                                timeout=self.timeout, headers=request_headers)
        res.raise_for_status()
        command_id = res.json()["id"]
        self.backup_started = True  # the app took it: it may make a backup now, whatever happens next
        # What the last check said: its status, and who the app says started
        # the command (backup() leaves no late note for someone else's).
        last = self.command_seen = {}

        def finished():
            res = self.session.get(self._api(f"/command/{command_id}"), timeout=self.timeout)
            res.raise_for_status()
            command = res.json()
            status = last["status"] = command.get("status")
            last["started_by"] = _started_by(command)
            if isinstance(status, str) and status in _ENDED:
                raise CommandFailedError(f"{self.name}: {self.label}'s backup {_ENDED[status]}")
            return command if status == "completed" else None

        def waiting(seconds):
            logger.info("%s: waiting for %s's backup (%ds)...", self.name, self.label, seconds)

        command = poll_until(finished, timeout_s, poll_interval, on_wait=waiting)
        if command is None:
            if last.get("status") == "queued":
                # The app's command threads were busy the whole time, or the
                # command was cancelled in System > Tasks: cancelling only
                # takes it off the app's queue, and it's still listed as
                # queued (Radarr's, Sonarr's and Prowlarr's
                # CommandQueueManager.Cancel; reproduced on Radarr).
                raise StillRunningError(f"{self.name}: {self.label} didn't start its backup in {timeout_s // 60} "
                                        "minutes - it may have been cancelled: see System > Tasks")
            raise StillRunningError(f"{self.name}: {self.label} was still making its backup after "
                                    f"{timeout_s // 60} minutes: see its log")
        return command

    def list_backups(self):
        res = self.session.get(self._api("/system/backup"), timeout=self.timeout)
        res.raise_for_status()
        return res.json()

    def _next_download_url(self, response, current, base):
        """The same-host /backup/ URL a redirect points to, or a ServarrError."""
        status = response.status_code
        location = response.headers.get("Location")
        target = urljoin(current, location) if location else ""
        parts = urlsplit(target)
        if target and not parts.fragment and self.session.redirect_allowed(target):
            if parts.hostname != base.hostname or parts.path.startswith(base.path.rstrip("/") + "/backup/"):
                return target
        raise ServarrError(
            f"{self.name}: backup download was redirected (HTTP {status}) "
            f"outside the app's /backup/ route. {_BACKUP_ACCESS_HINT}")

    def _save_zip(self, response, dest, max_bytes):
        """Stream ``response`` to ``dest`` via a private temp file, only if it is a real ZIP."""
        fd, staged = tempfile.mkstemp(dir=os.path.dirname(os.path.abspath(dest)), prefix=".backup-")
        try:
            size = 0
            with os.fdopen(fd, "wb") as out:
                for chunk in response.iter_content(chunk_size=1024 * 1024):
                    size += len(chunk)
                    if max_bytes is not None and size > max_bytes:
                        raise ServarrError(f"{self.name}: backup is too large to download")
                    out.write(chunk)
            if not zipfile.is_zipfile(staged):
                raise ServarrError(
                    f"{self.name}: backup download did not return a valid ZIP archive. "
                    "Check authentication and reverse proxy access to /backup/.")
            os.replace(staged, dest)
        finally:
            if os.path.exists(staged):
                os.remove(staged)

    def download_backup(self, path, dest, max_bytes=None):
        """Download a backup zip with the API key, following only safe redirects."""
        if not isinstance(path, str) or not path.startswith("/backup/"):
            raise ServarrError(f"{self.name}: invalid backup path")
        base = urlsplit(self.url)
        url = self.url + path
        try:
            for _ in range(6):
                with self._web_get(url) as response:
                    if self._is_login(response):
                        self.sign_in(response)  # or the login error
                        url = self.url + path
                        continue
                    if response.status_code in (301, 302, 303, 307, 308):
                        url = self._next_download_url(response, url, base)
                        continue
                    if response.status_code != 200:
                        raise ServarrError(
                            f"{self.name}: could not download the backup (HTTP {response.status_code}). "
                            f"Check the API key and access to /backup/. {_BACKUP_ACCESS_HINT}")
                    self._save_zip(response, dest, max_bytes)
                    return dest
            raise ServarrError(
                f"{self.name}: too many backup redirects. Check authentication and reverse proxy access to /backup/.")
        except UnsafeRedirectError:
            raise
        except requests.RequestException:
            raise ServarrError(
                f"{self.name}: could not connect while downloading the backup. "
                "Check the app URL and reverse proxy access to /backup/.") from None

    @staticmethod
    def _copy_of(backup):
        """A listed backup in apps.base.note_copy()'s form: its id comes from
        its name, so its size and time say it's the same file."""
        return {"name": os.path.basename(str(backup.get("path") or "")), "id": backup.get("id"),
                "path": backup.get("path"), "size": backup.get("size"), "time": backup.get("time")}

    @staticmethod
    def _key(copy):
        return copy["name"], copy.get("time"), copy.get("size")

    def new_backup(self, before, ours=True):
        """The one manual backup the app lists now that it didn't in before
        (copies_now() from before the command): a new name, or a listed name
        with a different time or size. Never chosen by its time, which a
        clock moved back can make older. None or more than one fails.
        ours: whether this run started the command. When it didn't, the
        backup it waited for can finish just before the first list, which
        then holds it already."""
        listed_before = {self._key(copy) for copy in before}
        new = [copy for copy in self.copies_now() if self._key(copy) not in listed_before]
        if not new and not ours:
            raise NoNewBackupError(f"{self.name}: {self.label} finished a backup that was already running just as "
                                   "Backuparr asked for one: run it again")
        if not new:
            raise NoNewBackupError(f"{self.name}: {self.label} didn't make a backup: see its log, and check its "
                                   "backup folder setting")
        if len(new) > 1:
            logger.warning("%s: new backups in %s: %s", self.name, self.label,
                           ", ".join(sorted(copy["name"] for copy in new)))
            raise MoreThanOneBackupError(f"{self.name}: {self.label} made more than one backup during this run: "
                                         "run it again")
        return new[0]

    def download_new(self, copy, dest_dir, before, started_by, ours):
        """Downloads the new backup (new_backup()). It's noted as the copy
        to delete (#304) only when this run started it (ours: the app
        returned this run's marker as started_by) and it didn't take the
        place of a backup listed before."""
        # Not this run's marker: a backup the app was already making, or a
        # proxy that drops or changes the headers - on every run, then, and
        # each backup would stay in the app.
        if not ours and not started_by:
            logger.warning("%s: %s didn't say who started this backup, so it stays in %s: %s", self.name,
                           self.label, self.label, _PROXY_HINT)
        elif not ours:
            shown = str(started_by)
            shown = shown if len(shown) <= 80 else shown[:80] + "..."
            logger.warning('%s: %s says this backup was started by "%s", not by this run, so it stays in %s: %s',
                           self.name, self.label, shown, self.label, _PROXY_HINT)
        elif copy["name"] in {listed["name"] for listed in before}:
            logger.info("%s: %s saved this backup in place of one with the same name, so Backuparr leaves it "
                        "there", self.name, self.label)
        elif copy.get("id") is not None:
            note_copy(self, self.name, copy["name"], id=copy["id"], path=copy["path"], size=copy.get("size"),
                      time=copy.get("time"))
        dest = os.path.join(dest_dir, copy["name"])
        self.download_backup(copy["path"], dest)
        return dest

    def delete_backup(self, backup_id):
        res = self.session.delete(self._api(f"/system/backup/{backup_id}"), timeout=self.timeout)
        res.raise_for_status()

    def copy_place(self):
        return self.url

    def copy_present(self, copy):
        return listed(copy, [self._copy_of(b) for b in self.list_backups() if isinstance(b, dict)])

    def copies_now(self):
        """The manual backups, the kind Backuparr makes."""
        return [self._copy_of(b) for b in self.list_backups() if isinstance(b, dict) and b.get("type") == "manual"]

    def delete_copy(self, copy):
        self.delete_backup(copy["id"])

    def backup(self, dest_dir, status=None):
        """Makes a manual backup and downloads it (#302): lists the manual
        backups, asks for one with this run's marker in both headers the apps
        read, waits up to BACKUP_WAIT_S, and downloads the one new backup.
        Backuparr's copy stays in the app until the backup run deletes it
        (#304). On PostgreSQL (#301) the database is checked first, then
        dumped beside the app's backup: a folder is returned. status: the
        app's /system/status, if the caller just read it."""
        database = self._postgres_for(status if status is not None else self._status())
        major = self._check_database(database) if database is not None else None
        marker = "Backuparr/" + secrets.token_urlsafe(24)
        path = self._own_backup(dest_dir, marker)
        if database is None:
            return path
        self._prove_database(database, major, self.command_seen.get("command") or {}, marker)
        return self._with_dump(database, major, path, dest_dir)

    def _own_backup(self, dest_dir, marker):
        """The app's own backup, downloaded (backup())."""
        before = self.copies_now()
        self.backup_started = False
        self.command_seen = {}
        try:
            command = self.trigger_backup(timeout_s=BACKUP_WAIT_S,
                                          request_headers={"UserAgent": marker, "User-Agent": marker})
            self.command_seen["command"] = command
            started_by = _started_by(command)
            copy = self.new_backup(before, ours=started_by == marker)
        except (CommandFailedError, NoNewBackupError, MoreThanOneBackupError):
            raise
        except Exception as exc:
            # The app took the command (or the request reached it), but this
            # run doesn't know the backup it made: the wait ended, or the list
            # or a poll failed. Names only. Not for a command the app says
            # someone else started: what it makes isn't Backuparr's.
            others = getattr(self, "command_seen", {}).get("started_by")
            if (self.backup_started or reached_app(exc)) and not (others and others != marker):
                note_late(self, self.name, before=[copy["name"] for copy in before])
            raise
        return self.download_new(copy, dest_dir, before, started_by, started_by == marker)

    def restore_upload(self, file_path):
        """Uploads the zip to /system/backup/restore/upload. That only stages
        it ({"RestartRequired": true}): the app swaps the staged files in on
        startup, so it's restarted here, or the restore would never apply."""
        result = self.upload_restore(file_path)
        self.restart()
        return result

    def upload_restore(self, file_path):
        """Uploads the zip to /system/backup/restore/upload, without the
        restart that applies it. config.xml is written at once, the database
        kept for the next start (Radarr's BackupService.Restore)."""
        with open(file_path, "rb") as f:
            files = {"file": (os.path.basename(file_path), f, "application/zip")}
            res = self.session.post(self._api("/system/backup/restore/upload"), files=files, timeout=120)
        res.raise_for_status()
        return res.json()

    def database_type(self):
        """"postgresql" or "sqlite": what the app keeps its data in (#301)."""
        status = self._status()
        return "postgresql" if str(status.get("databaseType") or "").lower() == "postgresql" else "sqlite"

    def _answering(self):
        """The app's /system/status while it answers with the card's key, else
        None."""
        try:
            res = self.session.get(self._api("/system/status"), timeout=5)
            return res.json() if res.status_code == 200 else None
        except (requests.RequestException, ValueError):
            return None

    def restore_with_database(self, archive, work_dir, database, elsewhere=False, card_key=None):
        """Restores a backup with a PostgreSQL dump (#301), database first:
        with the app stopped, its database is checked and replaced, all or
        nothing; then, once the user starts the app (within START_WAIT_S),
        its own backup is uploaded. In Docker the app isn't asked to restart
        itself, which the images' supervisor can't follow (linuxserver's
        docker-sonarr #300): the user restarts the container. database:
        Settings with the restore's login, the app's own. elsewhere: the restore goes to
        another URL or database than the card's, so settings naming a
        database are left out - they'd point the app at the original one.
        card_key: the card's API key (None for another URL): when the
        backup's settings bring back another one, key_changed says so.

        Returns {"database": True, "settings": "restored" | "restart_container"
        | "not_started" | "names_database" | "restart_failed" | "upload_failed" (with
        "upload_error", the exception), "restart_unanswered": bool,
        "key_changed": bool}."""
        own, dump, info = _unpack_database_backup(archive, work_dir)
        if self._answering() is not None:
            raise ServarrError(f"{self.name}: stop {self.label} before restoring its database: it's still answering.")
        major = postgres.info_major(info)
        if major is None:
            raise ServarrError(f"{self.name}: this backup doesn't say which PostgreSQL version its database is from.")
        postgres.check_supported(self.name, major)
        contents = postgres.dump_contents(self.name, database, major, dump)
        postgres.check_restore(self.name, database, contents)
        logger.info("%s: restoring %s's database (PostgreSQL %d)...", self.name, self.label, major)
        postgres.restore(self.name, database, major, dump)
        logger.info("%s: the database is restored. Start %s now: Backuparr waits up to %d minutes to restore its "
                    "settings", self.name, self.label, START_WAIT_S // 60)

        def waiting(seconds):
            logger.info("%s: waiting for %s to start (%ds)...", self.name, self.label, seconds)

        status = poll_until(self._answering, START_WAIT_S, _START_POLL_S, on_wait=waiting)
        result = {"database": True, "restart_unanswered": False, "key_changed": False}
        if status is None:
            return {**result, "settings": "not_started"}
        if elsewhere and _names_database(own):
            return {**result, "settings": "names_database"}
        try:
            self.upload_restore(own)
        except (requests.RequestException, AppError) as exc:
            # The database is restored: say so, with why its settings aren't.
            logger.warning("%s: the database is restored, but uploading %s's settings failed", self.name, self.label)
            return {**result, "settings": "upload_failed", "upload_error": exc}
        backup_key = _api_key_in(own)
        result["key_changed"] = bool(card_key and backup_key and backup_key != card_key)
        if status.get("isDocker"):
            return {**result, "settings": "restart_container"}
        try:
            self.restart()
        except (requests.RequestException, AppError) as exc:
            # The database and settings are in: the restart is all that's left.
            # A request error's text can hold the URL: only its kind is logged.
            logger.warning("%s: %s's restart request failed after the restore: %s", self.name, self.label,
                           str(exc) if isinstance(exc, AppError) else type(exc).__name__)
            return {**result, "settings": "restart_failed"}
        return {**result, "settings": "restored", "restart_unanswered": self.restart_unanswered}

    def restart(self):
        """Asks the app to restart. restart_unanswered says whether its answer
        never came: the app may be restarting, or hung with the restore
        staged until it next starts."""
        self.restart_unanswered = False
        try:
            res = self.session.post(self._api("/system/restart"), timeout=RESTART_TIMEOUT_S)
            res.raise_for_status()
        except requests.exceptions.ConnectionError as exc:
            if not reached_app(exc):
                # Refused, or never connected: the backup is staged and the
                # app swaps it in at its next start, whenever that is.
                raise ServarrError(f"{self.name}: the backup was uploaded, but the restart request didn't reach "
                                   f"{self.label}: restart it to finish the restore") from None
            # The app tears its connections down as it restarts - seeing
            # that happen right after a 200 here is the expected outcome,
            # not a failure.
            logger.info("%s: restart request sent (connection dropped as expected)", self.name)
        except requests.exceptions.Timeout:
            self.restart_unanswered = True
            logger.warning("%s: %s didn't answer its restart request within %d s", self.name, self.label,
                           RESTART_TIMEOUT_S)


def _unpack_database_backup(archive, work_dir):
    """(the app's own backup, the dump, backuparr-postgresql.json's content)
    from a backup with a PostgreSQL dump, extracted into work_dir."""
    with zipfile.ZipFile(archive) as zf:
        names = [info.filename for info in zf.infolist() if not info.is_dir()]
        inner = [name for name in names if name not in (postgres.INFO_NAME, postgres.DUMP_NAME)]
        if postgres.DUMP_NAME not in names or postgres.INFO_NAME not in names or len(inner) != 1 \
                or "/" in inner[0] or not inner[0].endswith(".zip"):
            raise ServarrError("this backup isn't one with a PostgreSQL database that Backuparr made")
        try:
            info = json.loads(zf.read(postgres.INFO_NAME))
        except ValueError:
            raise ServarrError(f"{postgres.INFO_NAME} in this backup isn't valid JSON") from None
        own = os.path.join(work_dir, os.path.basename(inner[0]))
        dump = os.path.join(work_dir, postgres.DUMP_NAME)
        for name, target in ((inner[0], own), (postgres.DUMP_NAME, dump)):
            with zf.open(name) as src, open(target, "wb") as dst:
                shutil.copyfileobj(src, dst, 1024 * 1024)
    return own, dump, info


def _config_xml(own_backup):
    """The text of config.xml in the app's own backup, or ""."""
    try:
        with zipfile.ZipFile(own_backup) as zf:
            name = next((n for n in zf.namelist() if n.lower() == "config.xml"), None)
            return zf.read(name).decode("utf-8", "replace") if name else ""
    except (OSError, zipfile.BadZipFile):
        return ""


def _api_key_in(own_backup):
    """The API key the app's own backup brings back with its config.xml."""
    match = re.search(r"<ApiKey>\s*([^<\s]+)\s*</ApiKey>", _config_xml(own_backup))
    return match.group(1) if match else None


def _names_database(own_backup):
    """Whether the app's own backup's config.xml names a PostgreSQL database
    (the Servarr wiki's setup puts it there)."""
    return bool(_CONFIG_DATABASE.search(_config_xml(own_backup)))
