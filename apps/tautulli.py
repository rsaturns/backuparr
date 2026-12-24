"""Backup/restore driver for Tautulli via its API v2 (/api/v2?apikey=...).

Backup: `download_database` and `download_config` each stream a fresh copy,
so there's no trigger-then-poll step. The database comes with Plex/server
tokens nulled; the config only has PMS_TOKEN/JWT_SECRET stripped, so the API
key and notification credentials are in it (see docs/apps/tautulli.md).

Restore, the config first, which `import_config` takes. From 2.19.2 on that
applies it too, and ends in Tautulli's restart. Before, it only stages it, and
the web UI's /restart_import_config, outside the API, applies it: a POST that
needs a signed-in session, as every install has a login from 2.19.0 on, and
from 2.17.1 the token Tautulli's pages hold against cross-site requests. So the
Restore tab asks for the login then (restore_asks()), for that restore only.

Then the database, with the API key the config brought back: `import_database`
checks the file, answers, and imports it in the background, table by table. In
this order as Tautulli refuses a config while it imports a database, and as
nothing restarts it any more once the import has begun. Before 2.19.0 its API
can't import one (it keeps the "app" that import_database needs for itself),
and it never takes an upload over 1 GB: then tautulli.db is imported by hand
(Settings > Import & Backups).

Tautulli answers before either is done, and only its log says how it went.
restore() waits for that: a backup meanwhile would hold half of the database.
"""
import json
import logging
import os
import re
from urllib.parse import urlsplit

import requests

from apps.base import PROXY_GAVE_UP, AppError, poll_until, reached_app, save_stream
from apps.multipart import MultipartFile
from apps.servarr import SameHostSession, UnsafeRedirectError

logger = logging.getLogger(f"backuparr.{__name__}")

# Enough of a download to tell a file from an API error's JSON body.
_ERROR_BODY_MAX = 64 * 1024
_HAS_TOKENS = (2, 17, 1)  # its pages, against cross-site requests
_IMPORTS_DATABASES = (2, 19)  # over its API
_APPLIES_CONFIGS = (2, 19, 2)  # its API, by itself
_UPLOAD_MAX = 1024 ** 3 - 4096  # its web server's limit, less what goes around the file
# Tautulli reads the whole database before it answers, then imports it: up to
# a gigabyte, on a Raspberry Pi's disk.
_IMPORT_TIMEOUT_S = 30 * 60
_IMPORTED_TIMEOUT_S = 60 * 60
_RESTART_TIMEOUT_S = 10 * 60
_POLL_S = 3
# What a restore reads in its log: Tautulli's starts, and all that the imports'
# threads say, by their name, or by their words before Python 3.10.
_LOG_LINES = "Starting Tautulli v|import_tautulli_|Tautulli Config ::"
_STARTED = "Starting Tautulli v"
_APPLIED = "Tautulli Config :: Tautulli config import complete."
_IMPORTED = "Tautulli Database :: Tautulli database import complete."
# An import ends with these: only the last can leave a database half done. It
# goes on after any other error.
_FAILED = ("Tautulli Config :: Failed to import Tautulli config:",
           "Tautulli Config :: Another Tautulli config is currently being imported.",
           "Tautulli Database :: Failed to import Tautulli database:",
           "Tautulli Database :: Another Tautulli database is currently being imported.", "Uncaught exception:")
_MASK = "*" * 8  # in its log, for the middle of a username
_PAGE_TOKEN = re.compile(r'<meta name="csrf-token" content="([\w-]+)"')
_API_KEY = re.compile(r"""^\s*api_key\s*=\s*["']?(\w{32})["']?\s*$""", re.MULTILINE)


class TautulliError(AppError):
    pass


class WrongKeyError(TautulliError):
    pass


class HalfRestoredError(TautulliError):
    """Some of its database is the backup's by now."""


def _says(entry, words):
    """Whether a log entry begins with these words. Tautulli masks the
    usernames it knows anywhere in its log, inside a word too: it says
    "da********abase" when a user is called Data."""
    logged = str(entry.get("msg"))
    if _MASK not in logged:
        return logged.startswith(words)
    return any(re.fullmatch(re.escape(logged[:end.end()]).replace(re.escape(_MASK), ".+"), words, re.IGNORECASE)
               for end in re.finditer(re.escape(words[-1]), logged))


class TautulliApp:
    def __init__(self, url, api_key, timeout=30):
        self.url = url.rstrip("/")
        self.api_key = api_key
        self.other_key = None  # the backup's, during a restore
        self.timeout = timeout
        self.session = SameHostSession(self.url)

    def _api_url(self):
        return f"{self.url}/api/v2"

    def _send(self, method, cmd, url=None, **kwargs):
        """The API key travels in the query string, and requests' network
        error messages embed the full URL, so they are re-raised without it
        (same exception class, so callers still tell a refused connection
        from a timeout) and without the chained original."""
        try:
            return self.session.request(method, url or self._api_url(), **kwargs)
        except UnsafeRedirectError:
            raise  # its own words, which hold no URL
        except requests.exceptions.RequestException as exc:
            clean = type(exc)(f"tautulli: {type(exc).__name__} calling {cmd}")
            clean.reached = reached_app(exc)
            raise clean from None

    def _call(self, cmd, timeout=None, stream=False, **params):
        payload = {"apikey": self.api_key, "cmd": cmd, **params}
        res = self._send("GET", cmd, params=payload, timeout=timeout or self.timeout, stream=stream)
        if res.status_code == 401 or (res.status_code == 400 and "Invalid apikey" in res.text):  # a 400 up to 2.17
            raise WrongKeyError("tautulli: unauthorized - check the API key")
        try:
            res.raise_for_status()
        except requests.exceptions.HTTPError:
            # Don't let requests' default message through - it embeds the
            # full request URL, apikey included - or chain it (from None).
            raise TautulliError(f"tautulli: HTTP {res.status_code} calling {cmd}") from None
        return res

    def test_connection(self):
        res = self._call("get_settings", key="General", timeout=10)
        data = res.json().get("response", {})
        if data.get("result") != "success":
            raise TautulliError(f"tautulli: {data.get('message') or 'unexpected response'}")
        return "tautulli reachable"

    def app_version(self):
        res = self._call("get_tautulli_info", timeout=10)
        return ((res.json().get("response") or {}).get("data") or {}).get("tautulli_version")

    def _version(self):
        """(2, 19, 2) for v2.19.2."""
        return tuple(map(int, re.findall(r"\d+", self.app_version() or "")[:3]))

    @staticmethod
    def _check_download(cmd, path):
        """An API error comes back as a JSON body, not an HTTP error: refuse
        to keep it as a "backup" of the database or config."""
        with open(path, "rb") as f:
            content = f.read(_ERROR_BODY_MAX)
        if cmd == "download_database":
            if content.startswith(b"SQLite format 3\x00"):
                return
        elif content.strip() and content.lstrip()[:1] not in (b"{", b"<"):
            return
        try:
            message = json.loads(content).get("response", {}).get("message")
        except (ValueError, AttributeError):
            message = None
        raise TautulliError(f"tautulli: {cmd} didn't return the file ({message or 'unexpected response'})")

    def backup(self, dest_dir):
        os.makedirs(dest_dir, exist_ok=True)
        for cmd, filename in (("download_database", "tautulli.db"), ("download_config", "config.ini")):
            path = os.path.join(dest_dir, filename)
            # Streamed: tautulli.db can be gigabytes.
            with self._call(cmd, timeout=120, stream=True) as res:
                save_stream(res, path)
            self._check_download(cmd, path)
        return dest_dir

    def _import(self, cmd, field_name, file_path, **extra):
        # Streamed: tautulli.db can be gigabytes. Tautulli backs its own up first.
        body = MultipartFile(file_path, field_name, os.path.basename(file_path), "application/octet-stream",
                             fields={**extra, "backup": "true"})
        try:
            res = self._send("POST", cmd, params={"apikey": self.api_key, "cmd": cmd}, data=body,
                             headers={"Content-Type": body.content_type}, timeout=(self.timeout, _IMPORT_TIMEOUT_S))
        finally:
            body.close()
        if res.status_code == 401:
            raise TautulliError("tautulli: unauthorized - check the API key")
        if res.status_code in PROXY_GAVE_UP:
            error = TautulliError(f"tautulli: a proxy in front of Tautulli gave up waiting (HTTP {res.status_code})")
            error.reached = True  # Tautulli may go on all the same
            raise error
        # Tautulli's API wraps its own {"result": "error", "message": ...}
        # responses as an HTTP 400 - read the body before raise_for_status()
        # discards it as a generic "400 Bad Request".
        if res.status_code == 400:
            try:
                data = res.json().get("response", {})
            except ValueError:
                data = {}
            raise TautulliError(f"tautulli: {data.get('message') or res.text or 'import failed'}")
        try:
            res.raise_for_status()
        except requests.exceptions.HTTPError:
            raise TautulliError(f"tautulli: HTTP {res.status_code} calling {cmd}") from None
        data = res.json().get("response", {})
        if data.get("result") != "success":
            raise TautulliError(f"tautulli: {data.get('message') or 'import failed'}")

    # The web UI, which a config needs before 2.19.2 --------------------------

    def _page(self, name, method="GET", token=None, **kwargs):
        """One of the web UI's pages, redirects not followed. token: from the
        page before it, for a POST."""
        return self._send(method, name, url=f"{self.url}/{name}", headers={"X-CSRF-Token": token} if token else {},
                          allow_redirects=False, timeout=self.timeout, **kwargs)

    @staticmethod
    def _token(page):
        """The token a page holds; None before 2.17.1, or when it isn't one of Tautulli's."""
        found = _PAGE_TOKEN.search(page.text) if page.status_code == 200 else None
        return found and found[1]

    @staticmethod
    def _asks_to_sign_in(page):
        """Whether it leads to Tautulli's login page instead."""
        return 300 <= page.status_code < 400 and urlsplit(page.headers.get("Location", "")).path.endswith(("/auth/login", "/auth/logout"))

    def _sign_in(self, username, password, version):
        """Opens the web UI, with Tautulli's own login if it has one: tried
        once, as Tautulli stops taking sign-ins after a few wrong ones.
        Returns the page's token."""
        page = self._page("home")
        if self._asks_to_sign_in(page):
            if not username or not password:
                raise TautulliError("tautulli: enter Tautulli's username and password to restore its config")
            answer = self._page("auth/signin", "POST", token=self._token(self._page("auth/login")),
                                data={"username": username, "password": password, "remember_me": "0"})
            if answer.status_code == 401:
                off = ', or "Allow Tautulli Login" is off in its settings' if version >= _IMPORTS_DATABASES else ""
                raise TautulliError(f"tautulli: Tautulli refused that username or password{off}")
            if answer.status_code == 429:
                raise TautulliError("tautulli: Tautulli takes no sign-ins for now, after too many wrong ones - try again in a few minutes")
            if answer.status_code != 200:
                raise TautulliError(f"tautulli: HTTP {answer.status_code} signing in to Tautulli")
            page = self._page("home")
        if 300 <= page.status_code < 400:
            raise TautulliError("tautulli: Tautulli's web UI redirects to another address - enter that as its URL")
        if page.status_code == 401:
            raise TautulliError("tautulli: HTTP 401 opening Tautulli's web UI, which its config needs before 2.19.2 - a proxy in front "
                                "of it, or its own http_basic_auth setting, asks for another login")
        if page.status_code != 200:
            raise TautulliError(f"tautulli: HTTP {page.status_code} opening Tautulli's web UI")
        token = self._token(page)
        if not token and version >= _HAS_TOKENS:
            raise TautulliError("tautulli: what answers at its URL isn't Tautulli's web UI, which its config needs before 2.19.2 - "
                                "is there another login page in front of it?")
        return token

    def _ask_to_apply(self, token):
        """Has the web UI apply the config that import_config staged."""
        try:
            answer = self._page("restart_import_config", "POST", token=token)
        except requests.RequestException as exc:
            if getattr(exc, "reached", False):
                return  # the restart cut its answer off
            raise
        if answer.status_code != 200 and answer.status_code not in PROXY_GAVE_UP:
            raise TautulliError(f"tautulli: HTTP {answer.status_code} when asked to apply the config, so nothing was restored")

    # How an import went ------------------------------------------------------

    def _log(self):
        """The lines of its log that matter here, oldest first. api_key is the
        one Tautulli takes after it: a config brings the backup's, unless
        Tautulli gets its own from the environment (TAUTULLI_API_KEY)."""
        try:
            answer = self._call("get_logs", regex=_LOG_LINES, order="asc")
        except WrongKeyError:
            if not self.other_key:
                raise
            self.api_key, self.other_key = self.other_key, self.api_key
            answer = self._call("get_logs", regex=_LOG_LINES, order="asc")
        entries = (answer.json().get("response") or {}).get("data")
        return [entry for entry in entries if isinstance(entry, dict)] if isinstance(entries, list) else []

    def _wait_for(self, words, before, timeout_s, doing):
        """Waits for a line in its log that begins with these words. before:
        what the log held until now. Returns True, or what the log says when
        an import failed or Tautulli started again before that, or None when
        nothing came in time."""
        def said():
            try:
                entries = self._log()
            except (TautulliError, requests.RequestException):
                return None  # it restarts, or is busy
            if entries[:len(before)] == before:  # else its log has started a new file
                entries = entries[len(before):]
            for entry in entries:
                if _says(entry, words):
                    return True
                if any(_says(entry, end) for end in (_STARTED, *_FAILED)):
                    text = re.sub("^[^ ]+ [^ ]+ :: ", "", str(entry["msg"]))
                    return text if len(text) < 300 else f"{text[:100]} ... {text[-190:]}"
            return None
        return poll_until(said, timeout_s, _POLL_S, lambda waited: logger.info(
            "tautulli: waiting for Tautulli to %s (%ds)...", doing, waited))

    def _restore_config(self, config, username, password, version):
        """Has Tautulli apply the config, which ends in its restart."""
        by_itself, token = version >= _APPLIES_CONFIGS, None
        if not by_itself:
            token = self._sign_in(username, password, version)  # before anything changes
        with open(config, encoding="utf-8", errors="replace") as f:
            key = _API_KEY.search(f.read())
        before, self.other_key = self._log(), key and key[1]
        try:
            self._import("import_config", "config_file", config)
        except (TautulliError, requests.RequestException) as exc:
            if not by_itself or not getattr(exc, "reached", False):  # else the restart cut its answer off
                raise
        if not by_itself:
            self._ask_to_apply(token)
        for words, doing in ((_APPLIED, "apply the config"), (_STARTED, "restart")):
            how = self._wait_for(words, before, _RESTART_TIMEOUT_S, doing)
            if how is None:
                raise TautulliError("tautulli: Tautulli didn't restart to apply the config - its log says why")
            if how is not True and how.startswith(_STARTED):
                raise TautulliError("tautulli: Tautulli restarted, but its log doesn't say that it applied the config - restore again")
            if how is not True:
                raise TautulliError(f"tautulli: nothing was restored, Tautulli's log says: {how}")

    def _restore_database(self, database):
        """Sends the database, and waits until Tautulli has imported it. It
        empties and refills one table after the other, for good."""
        before, cut_off = self._log(), None
        try:
            self._import("import_database", "database_file", database, method="overwrite")
        except (TautulliError, requests.RequestException) as exc:
            if not getattr(exc, "reached", False):
                raise
            cut_off = exc
        if cut_off and self._wait_for("Tautulli Database ::", before, _RESTART_TIMEOUT_S, "begin importing the database") is None:
            raise cut_off
        logger.info("tautulli: Tautulli is importing the database...")
        how = self._wait_for(_IMPORTED, before, _IMPORTED_TIMEOUT_S, "import the database")
        if how is True:
            return
        if how is None:
            why = "Tautulli was still importing it after an hour - its log says when it's done"
        elif how.startswith(_STARTED):
            why = "Tautulli restarted before it was done"
        else:
            why = f"Tautulli's log says: {how}"
            if how.startswith(("Failed to import", "Another Tautulli")):
                raise TautulliError(f"tautulli: {why}")
        raise HalfRestoredError(f"tautulli: the database may be incomplete: {why}. A copy from before is in Tautulli's Backup Directory")

    def restore_asks(self, details):
        """The restore_fields the Restore tab asks for: Tautulli's login, when
        it has one and its config needs the web UI."""
        if self._version() >= _APPLIES_CONFIGS:
            return []
        return ["username", "password"] if self._asks_to_sign_in(self._page("home")) else []

    def restore(self, extract_dir, username=None, password=None):
        """extract_dir must contain the files backup() wrote (tautulli.db
        and/or config.ini) - either or both may be present, since a user
        could restore an older backup taken before this pairing existed.
        username, password: Tautulli's own login, which its config needs
        before 2.19.2.

        Returns {"config": True, "database": True, or False with why it's left
        to the user in "by_hand"}, each only for a file the backup has. api_key
        is then the one Tautulli takes."""
        database, config = (os.path.join(extract_dir, name) for name in ("tautulli.db", "config.ini"))
        has_database, has_config = os.path.isfile(database), os.path.isfile(config)
        if not has_database and not has_config:
            raise TautulliError("tautulli: backup contained neither tautulli.db nor config.ini")
        version, by_hand = self._version(), None
        if has_database and version < _IMPORTS_DATABASES:
            by_hand = "Tautulli before 2.19.0 can't import one over its API"
        elif has_database and os.path.getsize(database) > _UPLOAD_MAX:
            by_hand = "Tautulli takes no upload over 1 GB"
        if by_hand and not has_config:
            raise TautulliError(f"tautulli: nothing was restored: {by_hand}. Import tautulli.db by hand in Tautulli")
        result, mine = {}, self.api_key
        try:
            if has_config:
                self._restore_config(config, username, password, version)
                logger.info("tautulli: Tautulli restarted with the backup's config")
                result["config"] = True
            if by_hand:
                result.update(database=False, by_hand=by_hand)
            elif has_database:
                self._restore_database(database)
                result["database"] = True
        except (TautulliError, requests.RequestException) as exc:
            if not result and self.api_key == mine:
                raise
            part = "the config was restored, but " if result else ""
            if result and not isinstance(exc, HalfRestoredError):
                part += "not the database: "
            key = "" if self.api_key == mine else ". Tautulli has the backup's API key now"
            raise TautulliError(f"tautulli: {part}{str(exc).removeprefix('tautulli: ')}{key}") from None
        return result
