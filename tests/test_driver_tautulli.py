import http.server
import json
import re
import secrets
import socket
import threading
import zipfile
from http.cookies import SimpleCookie
from urllib.parse import parse_qs, urlsplit

import pytest
import requests

from apps.servarr import UnsafeRedirectError
from apps.tautulli import TautulliApp, TautulliError

KEY = "tautulli-secret-key"


SQLITE = b"SQLite format 3\x00" + b"\x00" * 84


class Reply:
    def __init__(self, status=200, data=None, content=b"", text=None, headers=None):
        self.status_code = status
        self.headers = headers or {}
        self._data = data
        self.content = content
        self.text = text if text is not None else json.dumps(data) if data is not None else ""

    def iter_content(self, chunk_size):
        yield self.content

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def json(self):
        if self._data is None:
            raise ValueError("no json")
        return self._data

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.exceptions.HTTPError(f"{self.status_code} for http://tautulli/api/v2?apikey={KEY}")


class Session:
    def __init__(self, *replies):
        self.replies = list(replies)
        self.sent = []

    def request(self, method, url, **kwargs):
        if hasattr(kwargs.get("data"), "read"):  # an upload, read from disk while it's sent
            assert not isinstance(kwargs["data"], (bytes, dict)) and "files" not in kwargs
            kwargs["data"] = kwargs["data"].read()
        self.sent.append((method, url, kwargs))
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


def app_with(*replies):
    app = TautulliApp("http://tautulli:8181/", KEY)
    app.session = Session(*replies)
    return app


def ok(message="done"):
    return Reply(data={"response": {"result": "success", "message": message}})


# --- connection ------------------------------------------------------------

def test_the_url_is_normalised_and_the_key_sent_as_a_parameter():
    app = app_with(ok())
    assert app.test_connection() == "tautulli reachable"
    method, url, kwargs = app.session.sent[0]
    assert (method, url) == ("GET", "http://tautulli:8181/api/v2")
    assert kwargs["params"] == {"apikey": KEY, "cmd": "get_settings", "key": "General"} and kwargs["timeout"] == 10


def test_an_error_result_is_reported_with_tautullis_message():
    app = app_with(Reply(data={"response": {"result": "error", "message": "Invalid apikey"}}))
    with pytest.raises(TautulliError, match="Invalid apikey"):
        app.test_connection()


def test_an_empty_response_is_reported_as_unexpected():
    with pytest.raises(TautulliError, match="unexpected response"):
        app_with(Reply(data={})).test_connection()


@pytest.mark.parametrize("reply", [Reply(401), Reply(400, data={"response": {"result": "error", "message": "Invalid apikey", "data": {}}})])
def test_a_wrong_key_is_named(reply):
    """Up to 2.17 that's a 400."""
    with pytest.raises(TautulliError, match="unauthorized - check the API key"):
        app_with(reply).test_connection()


def test_other_http_errors_name_the_command_but_not_the_url():
    with pytest.raises(TautulliError) as caught:
        app_with(Reply(500)).test_connection()
    assert "HTTP 500" in str(caught.value) and "get_settings" in str(caught.value)
    assert KEY not in str(caught.value) and KEY not in str(caught.value.__cause__ or "")


# --- backup ----------------------------------------------------------------

def test_backup_downloads_the_database_and_the_config(tmp_path):
    app = app_with(Reply(content=SQLITE), Reply(content=b"[General]\n"))
    out = tmp_path / "nested" / "dump"
    assert app.backup(str(out)) == str(out)
    assert all(kw["timeout"] == 120 and kw["stream"] is True for _, _, kw in app.session.sent)  # never held in memory
    assert [kw["params"]["cmd"] for _, _, kw in app.session.sent] == ["download_database", "download_config"]
    assert all(kw["timeout"] == 120 for _, _, kw in app.session.sent)


@pytest.mark.parametrize("database, config, message", [
    (b'{"response": {"result": "error", "message": "Database not found"}}', b"[General]\n", "download_database didn't return the file (Database not found)"),
    (b"<html>login</html>", b"[General]\n", "download_database didn't return the file"),
    (SQLITE, b'{"response": {"result": "error", "message": "Config not found"}}', "download_config didn't return the file (Config not found)"),
    (SQLITE, b"", "download_config didn't return the file"),
])
def test_an_api_error_isnt_saved_as_a_backup(tmp_path, database, config, message):
    app = app_with(Reply(content=database), Reply(content=config))
    with pytest.raises(TautulliError, match=re.escape(message)):
        app.backup(str(tmp_path / "out"))


def test_backup_stops_when_a_download_fails(tmp_path):
    app = app_with(Reply(content=SQLITE), Reply(500))
    with pytest.raises(TautulliError, match="download_config"):
        app.backup(str(tmp_path))


# --- restore ---------------------------------------------------------------

OLD_KEY, NEW_KEY = "b" * 32, "c" * 32  # the backup's, and the one Tautulli has before the restore
CONFIG = f"[Advanced]\nother_api_key = {'d' * 32}\n[General]\napi_enabled = 1\napi_key = {OLD_KEY}\n"
LOGIN = ("admin", "pä ss&word")
DATABASE_DONE, DATABASE_FAILED = "Tautulli database import complete.", "Failed to import Tautulli database: failed to create database backup"
ROW, RESTART = "Importing database table 'users'.", "it stops, and is started again"


class Tautulli(http.server.ThreadingHTTPServer):
    """Tautulli's API, log and the pages a restore needs, as each version
    answers them. did: what happened, in order; pages: what was asked of its
    web UI."""

    def __init__(self, version="v2.19.2", login=LOGIN, **answers):
        super().__init__(("127.0.0.1", 0), Handler)
        self.version, self.login, self.answers, self.release = version, login, answers, tuple(map(int, version[1:].split(".")))
        self.tokens = answers.get("tokens", self.release >= (2, 17, 1))
        self.key, self.staged, self.did, self.pages, self.going_down, self.importing, self.log = NEW_KEY, None, [], [], 0, [], []
        self.start()  # and earlier restores, one that failed and one that didn't
        for done in (False, True):
            self.say("Config", "Tautulli config import complete." if done else "Failed to import Tautulli config: an earlier one")
            self.start()
            self.say("Database", DATABASE_DONE if done else DATABASE_FAILED)
        threading.Thread(target=self.serve_forever, args=(0.01,), daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server_port}/tautulli"

    def start(self):
        self.sessions = {}  # its id: {"token", "in": signed in}
        self.write(f"Starting Tautulli {self.version}", "MainThread")
        self.write("Tautulli WebStart :: Starting Tautulli web server on http://0.0.0.0:8181/tautulli", "MainThread")

    def write(self, message, thread):
        self.log.append({"time": "2026-12-24 04:01:17 ", "loglevel": "INFO", "msg": message, "thread": thread})

    def say(self, what, text, start=None):
        """A line of an import's thread, whose name says which from Python
        3.10 on. The usernames Tautulli knows are masked in it."""
        message, username = (f"Tautulli {what} :: " if start is None else start) + text, self.answers.get("masks", "nobody")
        message = re.sub(re.escape(username), f"{username[:2]}********{username[-1]}", message, flags=re.IGNORECASE)
        name = {"Config": "import_tautulli_config", "Database": "import_tautulli_db"}[what]
        self.write(message, f"Thread-9 ({name}) " if self.release > (2, 14) else "Thread-9 ")

    def handle_error(self, request, client_address):
        pass  # a connection it drops on purpose


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def answer(self, status, body=b"", headers=()):
        self.send_response(status)
        for name, value in [("Content-Length", str(len(body))), *headers]:
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def say(self, result, status=200, **more):
        self.answer(status, json.dumps({"response": {"result": result, **more}}).encode())

    def hang_up(self):
        self.close_connection = True
        self.connection.shutdown(socket.SHUT_RDWR)

    def do_GET(self):
        self.handle_any(b"")

    def do_POST(self):
        self.handle_any(self.rfile.read(int(self.headers["Content-Length"])))

    def handle_any(self, body):
        tautulli, url = self.server, urlsplit(self.path)
        if tautulli.going_down:  # applying the config: still there for a moment, then gone, then back
            tautulli.going_down -= 1
            if not tautulli.going_down:
                tautulli.start()
            elif tautulli.going_down <= tautulli.answers.get("down", 5) - 3:
                return self.hang_up() if tautulli.going_down % 2 else self.answer(502)  # a proxy in front of it
        if url.path == "/tautulli/api/v2":
            return self.api({k: v[0] for k, v in parse_qs(url.query).items()}, body)
        return self.web_ui(url.path.removeprefix("/tautulli/"), body)

    # its web UI

    def cookie(self):
        return [("Set-Cookie", f"tautulli_token_1a2b={self.sid}; Path=/")]

    def page(self):
        token = f'<meta name="csrf-token" content="{self.session["token"]}">' if self.server.tokens else ""
        self.answer(200, f"<html><head>{token}</head></html>".encode(), self.cookie())

    def web_ui(self, page, body):
        tautulli = self.server
        tautulli.pages.append(page)
        cookie = SimpleCookie(self.headers.get("Cookie", "")).get("tautulli_token_1a2b")
        self.sid = cookie.value if cookie and cookie.value in tautulli.sessions else secrets.token_hex(8)
        self.session = tautulli.sessions.setdefault(self.sid, {"token": secrets.token_urlsafe(32), "in": False})
        if "home" in tautulli.answers and page == "home":
            return self.answer(tautulli.answers["home"], headers=[("Location", "https://tautulli.example/home")])
        if tautulli.login and not self.session["in"] and not page.startswith("auth/"):
            return self.answer(303, headers=[("Location", f"{tautulli.url}/auth/logout?redirect_uri=/{page}"), *self.cookie()])
        if self.command == "POST" and tautulli.tokens and self.headers.get("X-CSRF-Token") != self.session["token"]:
            return self.answer(403)
        if page == "auth/signin":
            return self.sign_in({k: v[0] for k, v in parse_qs(body.decode()).items()})
        if page == "restart_import_config":
            if self.command != "POST" or "apply" in tautulli.answers:
                return self.answer(tautulli.answers.get("apply", 405))
            self.apply()
            return self.hang_up() if tautulli.answers.get("cut_off") == "applying" else self.answer(tautulli.answers.get("applied", 200))
        return self.page()

    def sign_in(self, form):
        tautulli = self.server
        if "signin" in tautulli.answers:
            return self.answer(tautulli.answers["signin"])
        if (form.get("username"), form.get("password")) != tautulli.login:
            tautulli.did.append("refused a sign-in")
            return self.answer(401, b'{"status": "error"}')
        tautulli.did.append("signed in")
        self.session.update(token=secrets.token_urlsafe(32), **{"in": True})
        return self.answer(200, b'{"status": "success"}', self.cookie())

    def apply(self):
        """What the config import's thread does."""
        tautulli = self.server
        if tautulli.answers.get("stopped_first"):
            return tautulli.start()
        if "config_fails" in tautulli.answers:
            return tautulli.say("Config", tautulli.answers["config_fails"], *tautulli.answers.get("start", ()))
        tautulli.did.append("applied the config")
        if not tautulli.answers.get("own_key"):  # from its environment
            tautulli.key = re.search(r"^api_key = (\w+)$", tautulli.staged, re.M)[1]
        tautulli.say("Config", "Tautulli config import complete.")
        if tautulli.answers.get("restarts", True):
            tautulli.going_down = tautulli.answers.get("down", 5)

    # its API

    def api(self, query, body):
        tautulli, cmd = self.server, query.get("cmd")
        if query.get("apikey") != tautulli.key:
            return self.say("error", 401 if tautulli.release >= (2, 18) else 400, message="Invalid apikey")
        if cmd == "get_tautulli_info":
            return self.say("success", data={"tautulli_version": tautulli.version})
        if cmd == "get_logs":
            assert query["order"] == "asc"  # else the newest comes first
            if tautulli.importing:
                line = tautulli.importing.pop(0)
                tautulli.start() if line[0] == RESTART else tautulli.say("Database", *line)
                if line[0] == DATABASE_DONE:
                    tautulli.did.append("imported the database")
            return self.say("success", data=[entry for entry in tautulli.log if re.search(
                query["regex"], " ".join(f"{k}{v}" for k, v in entry.items()), re.IGNORECASE)])
        refused = tautulli.going_down and "a restart is in progress" or tautulli.answers.get(cmd)
        tautulli.did.append(f"{'refused' if refused else 'took'} {cmd}")
        if refused:
            return self.say("error", 400, message=refused)
        tautulli.form = form = parts(self.headers["Content-Type"], body)
        if cmd == "import_config":
            tautulli.staged = form.pop("config_file").decode()
            if tautulli.release >= (2, 19, 2):
                self.apply()
        else:
            tautulli.importing = list(tautulli.answers.get("log", [
                ("Database integrity check failed. The backup is marked as corrupt.",), *[(ROW,)] * 5, (DATABASE_DONE,)]))
        if tautulli.answers.get("cut_off") == cmd:
            return self.hang_up()
        if cmd in tautulli.answers.get("proxy", {}):
            return self.answer(tautulli.answers["proxy"][cmd])
        return self.say("success", message="started")


def parts(content_type, body):
    """{field: its value} of an upload, from its body and Content-Type."""
    boundary = content_type.split("boundary=")[1].encode()
    found = [part.split(b"\r\n\r\n", 1) for part in body.split(b"--" + boundary)[1:-1]]
    return {re.search(rb' name="([^"]*)"', head).group(1).decode(): value[:-2] for head, value in found}


@pytest.fixture
def tautulli(monkeypatch):
    """tautulli(**how it answers): one that runs; its restarts take no time."""
    running = []
    monkeypatch.setattr("apps.tautulli._POLL_S", 0.01)
    for name in ("_RESTART_TIMEOUT_S", "_IMPORTED_TIMEOUT_S"):
        monkeypatch.setattr(f"apps.tautulli.{name}", 3)

    def run(**how):
        running.append(Tautulli(**how))
        return running[-1]
    yield run
    for server in running:
        server.shutdown()
        server.server_close()


def folder(tmp_path, db=True, config=True):
    if db:
        (tmp_path / "tautulli.db").write_bytes(b"db")
    if config:
        (tmp_path / "config.ini").write_text(CONFIG)
    return str(tmp_path)


def restore(server, path, login=LOGIN):
    app = TautulliApp(server.url, NEW_KEY)
    return app, app.restore(path, *(login or ()))


THE_CONFIG, THE_DATABASE = ["took import_config", "applied the config"], ["took import_database", "imported the database"]
BOTH = {"config": True, "database": True}
TOO_OLD = {"config": True, "database": False, "by_hand": "Tautulli before 2.19.0 can't import one over its API"}


def test_a_restore_brings_both_back_over_the_api_alone(tautulli, tmp_path):
    """From 2.19.2 on: no login, though Tautulli has one."""
    server = tautulli()
    app, result = restore(server, folder(tmp_path), login=None)
    assert server.did == THE_CONFIG + THE_DATABASE and server.pages == [] and server.staged == CONFIG
    assert server.form == {"method": b"overwrite", "backup": b"true", "database_file": b"db"}
    assert result == BOTH and app.api_key == OLD_KEY  # Tautulli has the backup's now


def test_before_2_19_2_it_signs_in_to_have_the_config_applied(tautulli, tmp_path):
    server = tautulli(version="v2.19.1")
    app, result = restore(server, folder(tmp_path))
    assert server.did == ["signed in", *THE_CONFIG, *THE_DATABASE] and result == BOTH and app.api_key == OLD_KEY
    server = tautulli(version="v2.19.1", login=None)
    assert restore(server, folder(tmp_path), login=None)[1] == BOTH and server.did == THE_CONFIG + THE_DATABASE


@pytest.mark.parametrize("version", ["v2.19.1", "v2.18.2", "v2.17.0"])
@pytest.mark.parametrize("login, message", [
    (None, "enter Tautulli's username and password"), (("admin", None), "enter Tautulli's username and password"),
    (("admin", "wrong"), "Tautulli refused that username or password")])
def test_without_the_right_login_nothing_is_restored(tautulli, tmp_path, version, login, message):
    server = tautulli(version=version)
    with pytest.raises(TautulliError, match=message) as caught:
        restore(server, folder(tmp_path), login)
    assert "wrong" not in str(caught.value) and server.key == NEW_KEY
    assert server.did == (["refused a sign-in"] if login and login[1] else [])  # tried once
    # A setting from 2.19.0 on: every login is wrong while it's off.
    assert ("Allow Tautulli Login" in str(caught.value)) == bool(login and login[1] and version == "v2.19.1")


CONFIG_FAILED = "Failed to import Tautulli config: failed to create config backup"


@pytest.mark.parametrize("how, message", [
    ({"signin": 429}, "takes no sign-ins for now"), ({"signin": 500}, "HTTP 500 signing in to Tautulli"),
    ({"home": 401}, "HTTP 401 opening Tautulli's web UI, .* before 2.19.2"), ({"home": 500}, "HTTP 500 opening Tautulli's web UI$"),
    ({"home": 301}, "redirects to another address"), ({"tokens": False}, "isn't Tautulli's web UI, .* before 2.19.2"),
    ({"import_config": "not a config"}, "^tautulli: not a config$"), ({"apply": 403}, "HTTP 403 .* so nothing was restored$")])
def test_what_stops_the_config_stops_the_restore(tautulli, tmp_path, how, message):
    server = tautulli(version="v2.19.1", **how)
    with pytest.raises(TautulliError, match=message):
        restore(server, folder(tmp_path))
    assert "applied the config" not in server.did and "took import_database" not in server.did


@pytest.mark.parametrize("version", ["v2.19.2", "v2.19.1", "v2.17.0", "v2.13.4"])
def test_a_config_that_fails_or_never_applies_isnt_called_restored(tautulli, tmp_path, monkeypatch, version):
    """The answer only says that it has begun; its log says how it went."""
    server = tautulli(version=version, config_fails=CONFIG_FAILED)
    with pytest.raises(TautulliError, match=f"^tautulli: nothing was restored, Tautulli's log says: {CONFIG_FAILED}$"):
        restore(server, folder(tmp_path))
    monkeypatch.setattr("apps.tautulli._RESTART_TIMEOUT_S", 0.1)
    server = tautulli(version=version, restarts=False)
    with pytest.raises(TautulliError, match="didn't restart to apply the config - its log says why. Tautulli has the backup's API key now$"):
        restore(server, folder(tmp_path))
    assert "took import_database" not in server.did


@pytest.mark.parametrize("version", ["v2.19.2", "v2.19.1"])
@pytest.mark.parametrize("how", [
    {"cut_off": "applying"}, {"applied": 502}, {"cut_off": "import_database"}, {"proxy": {"import_database": 504}}, {"down": 60}])
def test_an_answer_that_never_arrives_isnt_a_failure(tautulli, tmp_path, version, how):
    """The restart cuts it off, or a proxy stops waiting: Tautulli goes on.
    Nor is one that's a long time coming back."""
    if version == "v2.19.2" and how.get("cut_off") == "applying":
        how = {"cut_off": "import_config"}
    server = tautulli(version=version, **how)
    app, result = restore(server, folder(tmp_path))
    assert result == BOTH and app.api_key == OLD_KEY and server.did[-4:] == THE_CONFIG + THE_DATABASE


@pytest.mark.parametrize("version, stops_at", [
    ("v2.19.2", "import_config"), ("v2.19.2", "import_database"), ("v2.19.1", "import_config"), ("v2.19.1", "restart_import_config"),
    ("v2.17.0", "restart_import_config")])
def test_a_request_that_never_got_there_is_one(tautulli, tmp_path, monkeypatch, version, stops_at):
    server, send = tautulli(version=version), TautulliApp._send

    def stopped(self, method, cmd, url=None, **kwargs):
        return send(self, method, cmd, "http://127.0.0.1:1" if cmd == stops_at else url, **kwargs)  # nothing listens there
    monkeypatch.setattr(TautulliApp, "_send", stopped)
    with pytest.raises((TautulliError, requests.exceptions.ConnectionError), match=f"ConnectionError calling {stops_at}"):
        restore(server, folder(tmp_path))


def test_a_config_whose_answer_is_lost_isnt_applied_before_2_19_2(tautulli, tmp_path):
    """It's only waiting there, or not even that."""
    server = tautulli(version="v2.19.1", proxy={"import_config": 504})
    with pytest.raises(TautulliError, match=r"^tautulli: a proxy in front of Tautulli gave up waiting \(HTTP 504\)$"):
        restore(server, folder(tmp_path))
    assert server.did == ["signed in", "took import_config"]


@pytest.mark.parametrize("username", ["Data", "port", "complete", "tautulli", "Tautulli Database", "config", "nobody"])
def test_a_username_masked_in_its_log_doesnt_hide_how_it_ended(tautulli, tmp_path, username):
    assert restore(tautulli(masks=username), folder(tmp_path))[1] == BOTH
    for how in ({"config_fails": CONFIG_FAILED}, {"log": [(ROW,), (DATABASE_FAILED,)]}):
        with pytest.raises(TautulliError, match="Tautulli's log says: "):
            restore(tautulli(masks=username, **how), folder(tmp_path))


def test_an_import_a_proxy_gave_up_on_has_as_long_as_any_once_it_began(tautulli, tmp_path, monkeypatch):
    server = tautulli(proxy={"import_database": 504}, log=[*[(ROW,)] * 25, (DATABASE_DONE,)])
    app = TautulliApp(server.url, NEW_KEY)
    send = app._import

    def impatient(cmd, *args, **kwargs):
        if cmd == "import_database":
            monkeypatch.setattr("apps.tautulli._RESTART_TIMEOUT_S", 0.05)
        return send(cmd, *args, **kwargs)
    app._import = impatient
    assert app.restore(folder(tmp_path)) == BOTH


NOT, INCOMPLETE = "not the database: ", "the database may be incomplete: "
COPY = r"\. A copy from before is in Tautulli's Backup Directory"


@pytest.mark.parametrize("how, message", [
    ({"import_database": "Database file is damaged"}, NOT + "Database file is damaged"),
    ({"log": [(DATABASE_FAILED,)]}, f"{NOT}Tautulli's log says: {DATABASE_FAILED}"),
    ({"log": [("Another Tautulli database is currently being imported. Please wait.",)]}, NOT + "Tautulli's log says: Another.*"),
    ({"proxy": {"import_database": 504}, "log": []}, NOT + r"a proxy in front of Tautulli gave up waiting \(HTTP 504\)"),
    # From here on, some of its tables are the backup's, some empty, some as before.
    ({"log": [(ROW,)]}, INCOMPLETE + "Tautulli was still importing it after an hour - its log says when it's done" + COPY),
    ({"log": [(ROW,), (RESTART,)]}, INCOMPLETE + "Tautulli restarted before it was done" + COPY),
    ({"proxy": {"import_database": 504}, "log": [(ROW,), (RESTART,)]}, INCOMPLETE + "Tautulli restarted before it was done" + COPY),
    ({"log": [(ROW,), ("x" * 90 + " y" * 200 + " sqlite3.DatabaseError: malformed", "Uncaught exception: ")]},
     INCOMPLETE + "Tautulli's log says: Uncaught exception: x+.* \\.\\.\\. .*malformed" + COPY)])
def test_a_database_that_fails_after_the_config_says_what_was_restored(tautulli, tmp_path, monkeypatch, how, message):
    server = tautulli(**how)
    monkeypatch.setattr("apps.tautulli._RESTART_TIMEOUT_S" if "proxy" in how else "apps.tautulli._IMPORTED_TIMEOUT_S", 0.4)
    with pytest.raises(TautulliError, match=rf"^tautulli: the config was restored, but {message}\. Tautulli has the backup's API key now$"):
        restore(server, folder(tmp_path))


def test_a_database_restored_alone_says_so_too(tautulli, tmp_path):
    for log, message in (((RESTART,), INCOMPLETE + "Tautulli restarted before it was done" + COPY), ((DATABASE_FAILED,), "Tautulli's log says: Failed.*")):
        with pytest.raises(TautulliError, match=f"^tautulli: {message}$"):
            restore(tautulli(log=[(ROW,), log]), folder(tmp_path, config=False))


@pytest.mark.parametrize("version", ["v2.19.2", "v2.19.1", "v2.13.4"])
def test_a_restart_that_isnt_the_configs_doesnt_count(tautulli, tmp_path, version):
    """Someone stopped it before it had applied the config."""
    server = tautulli(version=version, stopped_first=True)
    with pytest.raises(TautulliError, match="^tautulli: Tautulli restarted, but its log doesn't say that it applied the config - restore again$"):
        restore(server, folder(tmp_path))
    assert "took import_database" not in server.did


@pytest.mark.parametrize("lines", [1, 4, 12])
def test_a_log_file_that_starts_anew_meanwhile_is_read_from_its_start(tautulli, tmp_path, lines):
    """Also once it holds as many lines as the one before did."""
    server = tautulli(log=[*[(ROW,)] * lines, (DATABASE_DONE,)])
    app, send = TautulliApp(server.url, NEW_KEY), TautulliApp._import

    def rotated(self, cmd, *args, **kwargs):
        send(self, cmd, *args, **kwargs)
        if cmd == "import_database":
            server.log.clear()
    app._import = rotated.__get__(app)
    assert app.restore(folder(tmp_path)) == BOTH


def test_a_key_from_tautullis_environment_goes_on_working(tautulli, tmp_path):
    """TAUTULLI_API_KEY: the config's never counts there."""
    app, result = restore(tautulli(own_key=True), folder(tmp_path))
    assert result == BOTH and app.api_key == NEW_KEY


@pytest.mark.parametrize("version", ["v2.18.2", "v2.17.0", "v2.13.4"])
def test_an_older_tautulli_gets_the_config_only(tautulli, tmp_path, version):
    """Its API can't import a database, so gigabytes aren't sent for nothing."""
    server = tautulli(version=version)
    app, result = restore(server, folder(tmp_path))
    assert result == TOO_OLD and app.api_key == OLD_KEY and server.did == ["signed in", *THE_CONFIG]


def test_a_database_tautulli_wont_take_isnt_sent(tautulli, tmp_path, monkeypatch):
    monkeypatch.setattr("apps.tautulli._UPLOAD_MAX", 1)
    server = tautulli()
    assert restore(server, folder(tmp_path))[1] == {**TOO_OLD, "by_hand": "Tautulli takes no upload over 1 GB"} and server.did == THE_CONFIG


def test_older_backups_with_only_one_file_still_restore(tautulli, tmp_path):
    database, config = tautulli(version="v2.19.1"), tautulli()
    for name in ("d", "c"):
        (tmp_path / name).mkdir()
    assert restore(database, folder(tmp_path / "d", config=False), login=None)[1] == {"database": True}
    assert database.did == THE_DATABASE and database.pages == []  # no login needed
    assert restore(config, folder(tmp_path / "c", db=False))[1] == {"config": True}


def test_a_backup_nothing_can_be_restored_from_is_an_error(tautulli, tmp_path):
    with pytest.raises(TautulliError, match="neither"):
        restore(tautulli(), str(tmp_path))
    with pytest.raises(TautulliError, match="nothing was restored: Tautulli before 2.19.0 can't import one over its API"):
        restore(tautulli(version="v2.18.2"), folder(tmp_path, config=False))


@pytest.mark.parametrize("how, asks", [
    ({"version": "v2.19.1"}, ["username", "password"]), ({"version": "v2.13.4"}, ["username", "password"]),
    ({"version": "v2.19.1", "login": None}, []), ({"version": "v2.19.1", "home": 301}, []), ({}, []), ({"version": "v2.20.0"}, [])])
def test_the_restore_tab_asks_for_a_login_only_when_its_needed(tautulli, how, asks):
    server = tautulli(**how)
    assert TautulliApp(server.url, NEW_KEY).restore_asks({}) == asks and server.did == []


INFO, LOG = (Reply(data={"response": {"data": data}}) for data in ({"tautulli_version": "v2.19.1"}, []))


def test_a_large_database_has_time_to_be_checked(tmp_path):
    """Tautulli reads all of it before it answers."""
    app = app_with(INFO, LOG, ok(), Reply(data={"response": {"data": [{"msg": f"Tautulli Database :: {DATABASE_DONE}"}]}}))
    app.restore(folder(tmp_path, config=False))
    assert app.session.sent[2][2]["timeout"] == (30, 1800)


@pytest.mark.parametrize("reply, message", [
    (Reply(401), "unauthorized"),
    (Reply(400, text="plain text failure"), "plain text failure"),
    (Reply(400, data={"response": {}}, text=""), "import failed"),
    (Reply(400, data={"response": {}}), "response"),
    (Reply(500), "HTTP 500"),
    (Reply(data={"response": {"result": "error", "message": "bad file"}}), "bad file"),
    (Reply(data={"response": {"result": "error"}}), "import failed"),
])
def test_import_failures_are_explained(tmp_path, reply, message):
    with pytest.raises(TautulliError, match=message):
        app_with(INFO, LOG, reply).restore(folder(tmp_path, config=False))


@pytest.mark.parametrize("answered", range(8))
def test_network_errors_never_hold_the_key_or_the_login(tmp_path, answered):
    """At each of the requests a restore makes until the config is applied."""
    home, asks = Reply(200, text='<meta name="csrf-token" content="t0">'), Reply(303, headers={"Location": "/auth/logout"})
    app = app_with(*[INFO, asks, home, Reply(200), home, LOG, ok()][:answered],
                   requests.exceptions.ConnectTimeout(f"/api/v2?apikey={KEY} {LOGIN[1]}"))
    with pytest.raises(requests.exceptions.ConnectTimeout) as caught:
        app.restore(folder(tmp_path), *LOGIN)
    assert KEY not in str(caught.value) and LOGIN[1] not in str(caught.value) and caught.value.__cause__ is None


def test_a_restore_is_never_sent_on_to_another_host(tmp_path):
    """Neither the config nor the login, wherever a page says to sign in."""
    from test_servarr_redirects import RedirectAdapter

    def redirected():
        app, adapter = TautulliApp("https://tautulli.example", KEY), RedirectAdapter("https://login.example/auth/login", 307)
        app.session.trust_env = False
        app.session.mount("https://", adapter)
        return app, adapter
    app, adapter = redirected()
    with pytest.raises(UnsafeRedirectError, match="redirected to a different host"):  # and says what to do
        app._import("import_config", "config_file", folder(tmp_path) + "/config.ini")
    assert len(adapter.sent) == 1
    app, adapter = redirected()
    app._sign_in(*LOGIN, version=(2, 17, 0))
    assert [request.url for request in adapter.sent] == [
        f"https://tautulli.example/{page}" for page in ("home", "auth/login", "auth/signin", "home")]


# --- the web UI --------------------------------------------------------------

@pytest.fixture
def run(authed_client, monkeypatch):
    """run(**body): asks for a restore; run.seen is what it would start with."""
    from webui import backups as webui_backups
    assert authed_client.post("/api/config", json={"apps": {"tautulli": {
        "enabled": True, "url": "http://tautulli:8181", "api_key": NEW_KEY}}}).status_code == 200

    def ask(**body):
        return authed_client.post("/api/restore/local/tautulli", json={
            "confirm": True, "file": "tautulli_20261224_030000.zip.enc", **body})
    ask.seen = {}
    monkeypatch.setattr(webui_backups, "_start_restore_run", lambda app_id, root, app_cfg, data, *args: ask.seen.update(
        app_cfg=app_cfg, fields=data["restore_fields"]) or True)
    return ask


def test_the_login_is_asked_for_with_each_restore_and_never_saved(run, authed_client):
    from core import config_store
    fields = config_store.app_meta("tautulli")["restore_fields"]
    assert [(f["name"], f["type"], f["asked"]) for f in fields] == [("username", "text", True), ("password", "password", True)]
    login = dict(zip(("username", "password"), LOGIN))
    assert run(restore_fields=login).status_code == 200 and run.seen["fields"] == login
    assert LOGIN[1] not in json.dumps(authed_client.get("/api/config").get_json()) + open(config_store.CONFIG_PATH, encoding="utf-8").read()
    assert run(restore_fields={"api_key": "x"}).status_code == 400
    # As typed, but for a name's stray spaces.
    assert run(restore_fields={"username": " admin ", "password": " p w "}).status_code == 200
    assert run.seen["fields"] == {"username": "admin", "password": " p w "}


def test_the_login_goes_to_the_restore_and_the_cards_key_is_compared(tautulli, tmp_path):
    from backups import restore_actions
    server, archive = tautulli(version="v2.19.1"), tmp_path / "tautulli.zip"
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr("tautulli.db", "db")
        z.writestr("config.ini", CONFIG)
    result = restore_actions.restore_app("tautulli", {"url": server.url, "api_key": NEW_KEY}, str(tmp_path), str(archive), card_key=NEW_KEY,
                                         restore_fields=dict(zip(("username", "password"), LOGIN)))
    assert server.did[0] == "signed in" and result["key_lost"] and result["attention"]
    assert "It has the backup's API key now: enter that in Settings" in restore_actions.restore_message("tautulli", result)
    assert server.form["database_file"] == b"db"
    for other, card_key in ((tautulli(), OLD_KEY), (tautulli(), None)):
        result = restore_actions.restore_app("tautulli", {"url": other.url, "api_key": NEW_KEY}, str(tmp_path), str(archive), card_key=card_key)
        assert not result["key_lost"] and not result["attention"]
    older = tautulli(version="v2.18.2", login=None)
    result = restore_actions.restore_app("tautulli", {"url": older.url, "api_key": NEW_KEY}, str(tmp_path), str(archive), card_key=OLD_KEY)
    assert result["database"] is False and result["attention"]


@pytest.mark.version_check
def test_the_restore_check_asks_for_the_login_of_the_tautulli_restored_to(tautulli):
    from backups import manifest, restore_version
    file = "tautulli_20261224_030000.zip.enc"
    manifest.record("tautulli", file, ["local"], app_version="2.19.1", sha256="a", size=1, backuparr_version="3.5.0")
    for server, asks in ((tautulli(version="v2.19.1"), ["username", "password"]), (tautulli(version="v2.19.1", login=None), [])):
        assert restore_version.check("tautulli", file, {"url": server.url, "api_key": NEW_KEY})["asks"] == asks
