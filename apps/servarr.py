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

A restore (#325) uploads the app's own backup, which the app only stages:
it swaps it in at its next start, so the app is asked to restart. Not when
that restart would loop (own_restart_loops()): an app with the older
restart starts a second copy of itself and exits, and in a container the
image's supervisor (s6 in the linuxserver and hotio images) starts it
again too, so two copies start at once and one keeps failing to bind the
port. Then the user restarts the container, which the restore waits for
(START_WAIT_S). Radarr, Lidarr, Prowlarr and Sonarr 5 restart in the same
process (Sonarr PR #8239) and say so with isContainerized in their status;
Sonarr 4, Whisparr and Bookshelf don't.
"""
import logging
import os
import re
import secrets
import tempfile
import threading
from urllib.parse import urljoin, urlsplit
import zipfile

import requests
from urllib3.exceptions import MaxRetryError, NewConnectionError

from apps import postgres
from apps.base import AppError, listed, note_copy, note_late, poll_until, reached_app
from apps.multipart import MultipartFile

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
# A restore waits as long for the user to restart the app's container (#325).
START_WAIT_S = 15 * 60
_START_POLL_S = 5
# What a restarted app answering with a redirect means: the backup's
# config.xml gave it another URL base (_restarted()).
MOVED = "moved"

# Restores whose wait for a container restart ran out (#325): the app's URL
# -> the start time it still had then. Its backups fail until it answers
# with another one: they'd pair the restored config.xml with the old
# database, and the staged database replaces anything done meanwhile once
# the app next starts. Kept in memory only (Tim, #325): Backuparr
# restarting forgets them.
_NOT_RESTARTED = {}
_NOT_RESTARTED_LOCK = threading.Lock()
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


class UnsendableError(RuntimeError):
    """A key, login or header with a character HTTP can't carry, so nothing
    was sent. Never a RequestException, nor a ValueError as the errors it
    stands for are: drivers take those for an app that doesn't answer, and
    some then restore over it as stopped. Only a check of the saved key after
    a restore catches it, as that restore is done."""


# Answers from something in front of the app, which may still run: an auth
# proxy refusing Backuparr (Service Authentication headers missing or
# expired) or a proxy's rate limit (#301's review).
UNCLEAR_STATUSES = {401, 403, 407, 429}


def _never_connected(exc):
    """Whether a requests.ConnectionError never reached a server: refused,
    or a name that doesn't resolve (Docker drops a stopped container's
    name). A connection reset after connecting says nothing."""
    reason = exc.args[0] if exc.args else None
    if isinstance(reason, MaxRetryError):
        reason = reason.reason
    return isinstance(reason, NewConnectionError)


def stopped(session, url, tries, timeout_s):
    """For a restore of an app that must be stopped (Seerr, Vaultwarden,
    Navidrome):
    False while url answers; True for any other answer, a proxy's 502, 503
    or 504 included, or a request that never connects (refused, a name that
    doesn't resolve, or a connection that times out on every try: a
    firewall dropping it once the app's port is gone). What says neither is
    asked again, tries times in all, then None is returned: a connection
    made that gets no answer in time or is cut off (a busy or hung app
    still runs), an auth proxy's 401, 403 or 407, a proxy's 429, a TLS
    error or a redirect to another host (#332's and #301's reviews)."""
    never_connected = 0
    for _try in range(tries):
        try:
            res = session.get(url, timeout=timeout_s)
        except requests.ConnectTimeout:  # a Timeout too: lost packets, or nothing there
            never_connected += 1
            continue
        except (requests.Timeout, requests.exceptions.SSLError, UnsafeRedirectError):
            continue
        except requests.ConnectionError as exc:
            if _never_connected(exc):
                return True
            continue
        except requests.RequestException:  # cut off after connecting, too many redirects
            continue
        if res.status_code in UNCLEAR_STATUSES:
            continue
        return not res.ok
    return True if never_connected == tries else None


def own_restart_loops(status):
    """Whether asking the app to restart itself would loop (#325), from its
    /system/status: it has the older restart, which starts a second process
    (no isContainerized, which came with the in-process restart: Radarr's
    SystemController), and runs in a container, whose supervisor starts the
    app again too. isDocker alone misses Podman and Kubernetes (it reads
    /.dockerenv and /proc/1/cgroup), so an image updated through Docker
    counts too: the linuxserver, hotio and Bookshelf images say so in
    packageUpdateMechanism."""
    if not isinstance(status, dict) or "isContainerized" in status:
        return False
    return status.get("isDocker") is True or str(status.get("packageUpdateMechanism") or "").lower() == "docker"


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

    def request(self, *args, **kwargs):
        try:
            return super().request(*args, **kwargs)
        except (UnicodeEncodeError, requests.exceptions.InvalidHeader):
            # Neither error's own text: both can hold the key.
            raise UnsendableError("the key, token, password or a header has a character that can't be sent, such as a "
                                  "line break or a curly quote - enter it again") from None

    def send(self, request, **kwargs):
        # Runs on every hop, so redirected POSTs and uploads are refused too.
        if not self.redirect_allowed(request.url):
            raise UnsafeRedirectError(
                "the request was redirected to a different host and not sent, to avoid "
                "exposing the API key. Update the app's URL to its final address, or set "
                f"{ALLOW_CROSS_HOST_ENV}=true to follow cross-host redirects."
            )
        return super().send(request, **kwargs)


class ServarrApp(postgres.AppDatabase):
    api_version = "v3"  # Lidarr, Prowlarr and Bookshelf override it with v1
    # What to do about a login method Backuparr can't use (sign_in()).
    other_login_fix = ("In the app, set Settings > General > Security > Authentication Required to Disabled for "
                       "Local Addresses.")
    # PostgreSQL (#301): what postgres.AppDatabase needs.
    db_error = ServarrError
    db_login_required = DatabaseLoginRequiredError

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
        reached = f"{self.name} {version} reachable{self._database_clause(status)}"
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

    @property
    def db_not_theirs(self):
        return f"this database isn't {self.label}'s: enter its main database."

    @staticmethod
    def _uses_postgresql(status):
        """Whether the app's /system/status says it keeps its data in PostgreSQL."""
        return _on_postgresql(status)

    def _tables_problem(self, tables):
        """Why these tables aren't the app's main database's, or None."""
        if tables and tables <= _LOG_TABLES:
            return f"this is {self.label}'s log database: enter its main database."
        if tables and tables <= _CACHE_TABLES:
            return f"this is {self.label}'s cache database: enter its main database."
        if not _MAIN_TABLES <= tables:
            return f"this database isn't {self.label}'s: enter its main database."
        return None

    def _prove_its_own(self, settings, major):
        """Test connection's and each backup's proof (postgres.AppDatabase):
        the task history; each backup also finds its own command
        (_prove_database)."""
        self._check_task_history(settings, major)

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
        app's /system/status, if the caller just read it. Refused while
        the app hasn't restarted since a restore's wait for its container
        ran out (#325)."""
        status = status if status is not None else self._status()
        self._check_restarted(status)
        database = self._postgres_for(status)
        marker = "Backuparr/" + secrets.token_urlsafe(24)
        return postgres.backup_with_database(
            self.name, self.label, database, dest_dir, self._check_database,
            lambda: self._own_backup(dest_dir, marker),
            prove=lambda settings, major: self._prove_database(settings, major, self.command_seen.get("command") or {},
                                                               marker))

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

    def restore_upload(self, file_path, card_key=None):
        """Uploads the zip to /system/backup/restore/upload. That only stages
        it ({"RestartRequired": true}): the app swaps the staged files in on
        startup, so it has to restart, or the restore would never apply. It's
        asked to, unless its own restart would loop (own_restart_loops()):
        then the user restarts its container, waited for here (#325). One
        that restarts in the same process does it twice (#381,
        _restart_again()), except on PostgreSQL, where no database file is
        replaced. card_key: the card's API key (None for another URL):
        key_changed says whether the backup's config.xml brings back
        another one.

        Returns {"container": False, "restart_unanswered": bool,
        "unfinished": _restart_again()'s, "key_changed": bool}, or after a
        container restart {"container": True, "back": it restarted within
        START_WAIT_S, "staged": it didn't, but kept answering as before,
        "moved": it came back on another URL base, "key_changed": bool}."""
        status = self._status()
        key_changed = backup_key_changed(file_path, card_key)
        container = own_restart_loops(status)
        twice = not container and "isContainerized" in status and not _on_postgresql(status)
        follow = self._redirected() if container or twice else False
        self.upload_restore(file_path)
        if not container:
            self.restart()
            unfinished = self._restart_again(status.get("startTime"), follow, file_path) if twice else None
            return {"container": False, "restart_unanswered": self.restart_unanswered and not twice,
                    "unfinished": unfinished, "key_changed": key_changed}
        answer, staged = self._wait_for_container(status.get("startTime"), follow, self._brings_new_key(file_path))
        return {"container": True, "back": answer is not None, "staged": staged, "moved": answer == MOVED,
                "key_changed": key_changed}

    def _redirected(self):
        """Whether the URL's /system/status answers with a redirect: after a
        restart, a new one then says nothing (_restarted())."""
        try:
            return self.session.get(self._api("/system/status"), timeout=10, allow_redirects=False).is_redirect
        except requests.RequestException:
            return False

    def _brings_new_key(self, own_backup):
        """Whether the app's own backup brings back another API key than the
        one this restore uses, or one it can't tell: only then can a 401 be
        the restarted app's (_restarted())."""
        backup_key = _api_key_in(own_backup)
        return backup_key is None or backup_key != self.session.headers.get("X-Api-Key")

    def _restarted(self, started, follow, wait_s, poll_s, new_key=True, what=None):
        """Waits up to wait_s, polling every poll_s, for the app to come back
        from a restart. Returns (200 once it answers with a startTime of its
        own other than started, 401 once it refuses the key this restore
        used when the backup brings back another (new_key: only the
        restarted one can then; otherwise it's something in front, such as
        an auth proxy), MOVED once it redirects (unless follow: the URL
        already did), or None if none of those happens in time; whether its
        last answer was still the old one: it never restarted). what: what
        the log says it waits for, the app unless given."""
        seen_down = False
        old = False

        def answer():
            nonlocal seen_down, old
            old = False
            try:
                res = self.session.get(self._api("/system/status"), timeout=10, allow_redirects=follow)
                body = res.json() if res.status_code == 200 else None
            except (requests.RequestException, ValueError):
                seen_down = True
                return None
            if res.status_code == 401:
                return 401 if new_key else None
            if res.is_redirect:
                return MOVED  # the old one answered here, so it's the restarted one
            start = body.get("startTime") if isinstance(body, dict) else None
            # Something in front answering without a startTime isn't the app (#325's review).
            if res.status_code == 200 and ((start is not None and start != started) or (started is None and seen_down)):
                return 200
            old = res.status_code == 200 and start is not None
            return None

        def waiting(seconds):
            logger.info("%s: waiting for %s to restart (%ds)...", self.name, what or self.label, seconds)

        result = poll_until(answer, wait_s, poll_s, on_wait=waiting)
        return result, result is None and old

    def _restart_again(self, started, follow, own_backup):
        """Waits for an app that restarts in the same process to come back
        (_restarted()), has it close the old database (_close_database()),
        then asks it to restart once more (#381). Its first start can go
        on using the database file the restore replaced, through
        connections it kept open: it then shows the old data, and what it
        saves is lost. Seen on all four (Radarr 7, Lidarr 3 and 4, Prowlarr
        3, Sonarr 5), mostly shortly after they had started. Never raises,
        as the backup is in. Returns None, "restart" if it has to be stopped
        and started by hand, or "not_back" if it didn't answer after the
        first restart."""
        logger.info("%s: waiting for %s to restart, to restart it once more...", self.name, self.label)
        answer, staged = self._restarted(started, follow, START_WAIT_S, _START_POLL_S,
                                         new_key=self._brings_new_key(own_backup))
        if answer is None:
            return "restart" if staged else "not_back"
        backup_key = _api_key_in(own_backup)
        if answer == 401 and backup_key:  # it redirects (MOVED) only a key it takes
            self.session.headers["X-Api-Key"] = backup_key  # the restored config.xml's
        self.backup_started = False
        try:
            self._close_database()
            self.restart()
        except Exception as exc:  # noqa: BLE001 - the backup is in: only this step is left to the user
            logger.warning("%s: %s couldn't be restarted once more after the restore: %s", self.name, self.label,
                           _reason(exc))
            if self.backup_started:
                logger.warning("%s: a backup %s made to finish the restore can still be in its System > Backup",
                               self.name, self.label)
            return "restart"
        return "restart" if self.restart_unanswered else None

    def _close_database(self):
        """Has the app close the database connections it keeps open for
        reuse: making a backup is the one thing it can be asked for that
        does it (Radarr's MakeDatabaseBackup). They also go when .NET
        collects its garbage, as the pool holds them by weak references, but
        a quiet app that has just started may not have done that yet, and a
        restart without a backup often left them open. Deletes that backup
        if this call started it and it didn't take the place of a listed
        one, as download_new()'s copies. backup_started: whether one can be
        left when this raises."""
        before = self.copies_now()
        marker = "Backuparr/" + secrets.token_urlsafe(24)
        command = self.trigger_backup(timeout_s=BACKUP_WAIT_S,
                                      request_headers={"UserAgent": marker, "User-Agent": marker})
        if _started_by(command) != marker:
            self.backup_started = False
            return
        try:
            copy = self.new_backup(before)
            if copy["name"] not in {listed["name"] for listed in before}:
                self.delete_backup(copy["id"])
            self.backup_started = False
        except (requests.RequestException, AppError) as exc:
            logger.warning("%s: the backup %s made to finish the restore stays in %s: %s", self.name, self.label,
                           self.label, _reason(exc))

    def _wait_for_container(self, started, follow, new_key=True):
        """For an app whose own restart would loop (#325): asks the user to
        restart its container, and waits up to START_WAIT_S for it
        (_restarted(), given new_key). If the wait runs out, the app's
        backups are refused until it answers with another start time
        (_check_restarted())."""
        logger.info("%s: restart %s's container now to finish the restore, as its own restart would loop there: "
                    "Backuparr waits up to %d minutes", self.name, self.label, START_WAIT_S // 60)
        answer, staged = self._restarted(started, follow, START_WAIT_S, _START_POLL_S, new_key=new_key,
                                         what=f"{self.label}'s container")
        with _NOT_RESTARTED_LOCK:
            if answer is None and started is not None:
                _NOT_RESTARTED[self.url] = started
            else:
                _NOT_RESTARTED.pop(self.url, None)
        return answer, staged

    def _check_restarted(self, status):
        """Refuses a backup while the app still has the start time a
        restore's wait for its container restart ended with (#325)."""
        with _NOT_RESTARTED_LOCK:
            started = _NOT_RESTARTED.get(self.url)
            if started is None:
                return
            if (status.get("startTime") if isinstance(status, dict) else None) != started:
                del _NOT_RESTARTED[self.url]
                return
        raise ServarrError(f"{self.name}: restart {self.label}'s container to finish its restore first")

    def upload_restore(self, file_path):
        """Uploads the zip to /system/backup/restore/upload, without the
        restart that applies it. config.xml is written at once, the database
        kept for the next start (Radarr's BackupService.Restore)."""
        body = MultipartFile(file_path, "file", os.path.basename(file_path), "application/zip")
        try:
            res = self.session.post(self._api("/system/backup/restore/upload"), data=body,
                                    headers={"Content-Type": body.content_type}, timeout=120)
        finally:
            body.close()
        res.raise_for_status()
        return res.json()

    def database_type(self):
        """"postgresql" or "sqlite": what the app keeps its data in (#301)."""
        return "postgresql" if _on_postgresql(self._status()) else "sqlite"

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
        its own backup is uploaded, and the app restarts to load it: by
        itself, or when its own restart would loop (own_restart_loops(),
        #325), the user restarts its container, waited for up to
        START_WAIT_S. database: Settings with the app's own login.
        elsewhere: the restore goes to another URL or database than the
        card's, so settings naming a database are left out - they'd point
        the app at the original one. card_key: the card's API key (None for
        another URL): when the backup's settings bring back another one,
        key_changed says so.

        Returns postgres.restore_with_database's result: "settings" is also
        "restored" (with "back" and "moved" after a container restart),
        "restart_container" (the container wasn't restarted in time),
        "not_back" (the app didn't answer then) or "restart_failed" here."""
        def restore_settings(own, status):
            """The app's own backup, uploaded (config.xml is written at once),
            then the app restarted, or its container."""
            container = own_restart_loops(status)
            follow = self._redirected() if container else False
            self.upload_restore(own)
            changed = {"key_changed": backup_key_changed(own, card_key)}
            if container:
                answer, staged = self._wait_for_container(status.get("startTime"), follow, self._brings_new_key(own))
                if answer is None:
                    return {**changed, "settings": "restart_container" if staged else "not_back",
                            "waited": START_WAIT_S // 60}
                return {**changed, "settings": "restored", "back": True, "moved": answer == MOVED}
            try:
                self.restart()
            except (requests.RequestException, AppError) as exc:
                # The database and settings are in: the restart is all that's left.
                logger.warning("%s: %s's restart request failed after the restore: %s", self.name, self.label,
                               _reason(exc))
                return {**changed, "settings": "restart_failed"}
            return {**changed, "settings": "restored", "restart_unanswered": self.restart_unanswered}

        return postgres.restore_with_database(
            self.name, self.label, archive, work_dir, database, error=ServarrError,
            still_running=lambda: self._answering() is not None, answering=self._answering, start_wait=START_WAIT_S,
            poll=_START_POLL_S, uses_postgresql=_on_postgresql, elsewhere=elsewhere, names_database=_names_database,
            restore_settings=restore_settings)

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


def _reason(exc):
    """An error as the log may show it: a request error's text can hold the
    URL, so only its kind."""
    return str(exc) if isinstance(exc, AppError) else type(exc).__name__


def _on_postgresql(status):
    """Whether the app's /system/status says it keeps its data in PostgreSQL."""
    return str(status.get("databaseType") or "").lower() == "postgresql"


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


def backup_key_changed(own_backup, card_key):
    """Whether the app's own backup brings back another API key than
    card_key, the card's (None for a restore to another URL: not
    compared)."""
    backup_key = _api_key_in(own_backup)
    return bool(card_key and backup_key and backup_key != card_key)


def _names_database(own_backup):
    """Whether the app's own backup's config.xml names a PostgreSQL database
    (the Servarr wiki's setup puts it there)."""
    return bool(_CONFIG_DATABASE.search(_config_xml(own_backup)))
