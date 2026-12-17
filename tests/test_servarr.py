"""Exercise API-key downloads, redirects, protected web routes and signing
in to them with the app's own login."""
import base64
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import threading
from urllib.parse import parse_qs, urlsplit
import zipfile

import pytest

from apps.servarr import LoginRequiredError, ServarrApp, ServarrError

BASIC_OK = "Basic " + base64.b64encode(b"admin:s3cret").decode()


@pytest.fixture
def server():
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as output:
        output.writestr("config.xml", "<Config />")
    # host_method: what config/host reports (None = the call fails).
    # reads: the header the app records who started a command from, as
    # Radarr reads UserAgent and Prowlarr User-Agent (#302); started_by:
    # what it was, for a command someone else started.
    state = {"mode": "plain", "requests": [], "deleted": [], "archive": archive.getvalue(), "host_method": "auto",
             "reads": "UserAgent", "started_by": None, "status": "completed"}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def reply(self, status, body=b"", **headers):
            self.send_response(status)
            for key, value in headers.items():
                self.send_header(key.replace("_", "-"), value)
            self.end_headers()
            self.wfile.write(body)

        def record(self, body=b""):
            state["requests"].append((self.command, self.path, dict(self.headers), body))

        def signed_in(self):
            """Like Servarr: the Forms cookie, or a valid Basic header."""
            if state["mode"] == "forms":
                return "RadarrAuth=ok" in self.headers.get("Cookie", "")
            if state["mode"] == "basic":
                return self.headers.get("Authorization") == BASIC_OK
            return False

        def do_GET(self):
            self.record()
            path = urlsplit(self.path).path
            if path.endswith("/system/status"):
                return self.reply(200, b'{"version":"fixture"}')
            if path.endswith("/config/host"):
                method = state["mode"] if state["host_method"] == "auto" else state["host_method"]
                if method is None:
                    return self.reply(500)
                return self.reply(200, json.dumps({"authenticationMethod": method, "authenticationRequired": "enabled"}).encode())
            if self.signed_in():
                if path == "/arr/":
                    return self.reply(200, b"<html>app</html>")
                return self.reply(200, state["archive"])
            if path.endswith("/command/7"):
                return self.reply(200, json.dumps({"id": 7, "status": state["status"],
                                                   "body": {"clientUserAgent": state["started_by"]}}).encode())
            if path.endswith("/system/backup"):
                # Listed only once a Backup command was sent, as a real app's new backup is (#304's guard).
                commanded = any(r[0] == "POST" and r[1].endswith("/command") for r in state["requests"])
                return self.reply(200, json.dumps([{
                    "id": 8, "type": "manual", "path": "/backup/manual/current.zip",
                }] if commanded else []).encode())
            mode = state["mode"]
            if path == "/arr/":  # the web UI's front page, behind the same login as /backup/
                if mode == "forms":
                    return self.reply(302, Location="/arr/login?returnUrl=%2Farr%2F")
                if mode == "basic":
                    return self.reply(401, WWW_Authenticate='Basic realm="Servarr"')
                if mode == "external":
                    return self.reply(302, Location="https://login.example/login?token=do-not-leak")
                if mode == "down":
                    self.close_connection = True
                    return None
                return self.reply(200, b"<html>app</html>")
            assert path.startswith("/arr/backup/"), path
            if mode == "forms":
                return self.reply(302, Location="/arr/login?returnUrl=%2Farr%2Fbackup%2Fmanual%2Fcurrent.zip")
            if mode == "basic":
                return self.reply(401, WWW_Authenticate='Basic realm="Servarr"')
            if mode == "file-redirect" and path.endswith("current.zip"):
                return self.reply(302, Location="final.zip")
            if mode == "external":
                return self.reply(302, Location="https://login.example/login?token=do-not-leak")
            if mode == "proxy":
                return self.reply(302, Location="/sso/login?token=do-not-leak")
            if mode == "loop":
                return self.reply(302, Location=self.path)
            if mode == "html":
                return self.reply(200, b"<html>secret login page</html>")
            if mode == "denied":
                return self.reply(403, b"private response")
            return self.reply(200, state["archive"])

        def do_POST(self):
            body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            self.record(body)
            if self.path == "/arr/login":  # Servarr's AuthenticationController
                form = parse_qs(body.decode())
                if form.get("username") == ["admin"] and form.get("password") == ["s3cret"]:
                    return self.reply(302, Location="/arr/", Set_Cookie="RadarrAuth=ok; path=/; httponly")
                return self.reply(302, Location="/arr/login?returnUrl=&loginFailed=true")
            assert self.path.endswith("/command")
            if state["started_by"] is None:
                state["started_by"] = self.headers.get(state["reads"])
            return self.reply(200, b'{"id":7}')

        def do_DELETE(self):
            self.record()
            state["deleted"].append(self.path)
            return self.reply(200)

    http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=http.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{http.server_port}/arr", state
    http.shutdown()
    http.server_close()
    thread.join()


def driver(server, **login):
    return ServarrApp("radarr", server[0], "test-api-key", **login)


def logins(state):
    return [r for r in state["requests"] if r[0] == "POST" and r[1] == "/arr/login"]


def sent_credentials(state):
    return [r for r in state["requests"] if "Authorization" in r[2] or "Cookie" in r[2]]


def test_api_key_downloads_zip_and_notes_the_copy_left_in_the_app(server, tmp_path):
    instance = driver(server)
    assert instance.test_connection() == "radarr fixture reachable"
    assert not any(r[0] == "POST" for r in server[1]["requests"])
    dest = instance.backup(tmp_path)
    assert zipfile.is_zipfile(dest)
    # The backup run deletes the copy once Backuparr's own is confirmed good (#304).
    assert not server[1]["deleted"]
    assert instance.made_copy == {"name": "current.zip", "id": 8, "path": "/backup/manual/current.zip"}
    assert all(r[2].get("X-Api-Key") == "test-api-key" for r in server[1]["requests"])
    assert not any(r[1] == "/arr/login" for r in server[1]["requests"])
    assert not list(tmp_path.glob(".backup-*"))


def test_the_copy_is_found_by_every_detail_and_deleted_by_its_id(server, tmp_path):
    instance = driver(server)
    instance.backup(tmp_path)
    copy = instance.made_copy
    assert instance.copy_present(copy)
    assert not instance.copy_present({**copy, "id": 9})
    assert not instance.copy_present({**copy, "size": 123})
    assert instance.copy_place() == server[0]
    instance.delete_copy(copy)
    assert server[1]["deleted"] == ["/arr/api/v3/system/backup/8"]


def test_local_file_redirect_preserves_api_key(server, tmp_path):
    server[1]["mode"] = "file-redirect"
    dest = tmp_path / "backup.zip"
    assert driver(server).download_backup("/backup/manual/current.zip", dest) == dest
    assert zipfile.is_zipfile(dest)
    assert len(server[1]["requests"]) == 2
    assert all(r[2].get("X-Api-Key") == "test-api-key" for r in server[1]["requests"])
    assert all("apikey" not in r[1].lower() for r in server[1]["requests"])


@pytest.mark.parametrize("mode", ["forms", "basic"])
def test_protected_backup_without_a_login_asks_for_one_and_preserves_files(server, tmp_path, mode):
    server[1]["mode"] = mode
    instance = driver(server)
    existing = tmp_path / "current.zip"
    existing.write_bytes(b"existing file")
    with pytest.raises(LoginRequiredError) as error:
        instance.backup(tmp_path)
    assert str(error.value) == ("radarr: the app asks for a login to download backups. "
                                "Enter its username and password in Settings.")
    assert error.value.needs_login
    assert existing.read_bytes() == b"existing file"
    assert not server[1]["deleted"]
    assert not list(tmp_path.glob(".backup-*"))
    assert all("Authorization" not in r[2] and "Cookie" not in r[2] for r in server[1]["requests"])
    assert not any(r[1].startswith("/arr/login") for r in server[1]["requests"])


@pytest.mark.parametrize("mode,reason", [
    ("external", "reverse proxy"), ("proxy", "reverse proxy"),
    ("html", "valid ZIP"), ("denied", "HTTP 403"), ("loop", "too many"),
])
def test_invalid_downloads_fail_without_credentials_leaks_or_deleting_backup(server, tmp_path, mode, reason):
    server[1]["mode"] = mode
    with pytest.raises(ServarrError, match=reason) as error:
        driver(server).backup(tmp_path)
    assert not server[1]["deleted"]
    assert not list(tmp_path.iterdir())
    assert not any(r[1].startswith("/sso") or r[1] == "/arr/login" for r in server[1]["requests"])
    assert all("Authorization" not in r[2] for r in server[1]["requests"])
    assert "do-not-leak" not in str(error.value)
    assert "secret login page" not in str(error.value)
    assert "private response" not in str(error.value)


def test_size_limit_removes_partial_download(server, tmp_path):
    server[1]["mode"] = "plain"
    with pytest.raises(ServarrError, match="too large"):
        driver(server).download_backup("/backup/manual/current.zip", tmp_path / "backup.zip", max_bytes=10)
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("mode", ["forms", "basic"])
def test_connection_asks_for_the_apps_login_when_it_wants_one(server, mode):
    """The API key works, but the app asks every address to log in, so no
    backup could be downloaded: Test connection asks for its username and
    password (and the card shows those fields)."""
    server[1]["mode"] = mode
    with pytest.raises(LoginRequiredError) as error:
        driver(server).test_connection()
    assert str(error.value) == "radarr fixture asks for a login. Enter its username and password."
    assert error.value.needs_login
    assert not any(r[1].startswith("/arr/login") for r in server[1]["requests"])
    assert all("Authorization" not in r[2] and "Cookie" not in r[2] for r in server[1]["requests"])


@pytest.mark.parametrize("mode", ["plain", "external", "down"])
def test_connection_passes_when_the_web_ui_isnt_the_apps_own_login(server, mode):
    """Open (External or Disabled for Local Addresses), another host's login
    (a reverse proxy - the backup itself reports that), or no answer at all."""
    server[1]["mode"] = mode
    assert driver(server).test_connection() == "radarr fixture reachable"



@pytest.mark.parametrize("mode", ["forms", "basic"])
def test_signs_in_with_the_apps_login_and_backs_up(server, tmp_path, mode):
    server[1]["mode"] = mode
    instance = driver(server, username="admin", password="s3cret")
    assert instance.test_connection() == "radarr fixture reachable, signed in"
    instance = driver(server, username="admin", password="s3cret")  # a fresh run
    dest = instance.backup(tmp_path)
    assert zipfile.is_zipfile(dest)
    assert instance.made_copy["id"] == 8 and not server[1]["deleted"]
    requests_ = server[1]["requests"]
    if mode == "forms":
        assert len(logins(server[1])) == 2  # one per run
        assert parse_qs(logins(server[1])[0][3].decode()) == {"username": ["admin"], "password": ["s3cret"]}
        assert not any("Authorization" in r[2] for r in requests_)
    else:
        assert not logins(server[1])
        # Basic goes only to the web UI, never to the API.
        assert all(not r[1].startswith("/arr/api/") for r in requests_ if "Authorization" in r[2])
        assert any(r[1].startswith("/arr/backup/") and r[2].get("Authorization") == BASIC_OK for r in requests_)


@pytest.mark.parametrize("mode", ["forms", "basic"])
def test_login_method_falls_back_to_the_response_without_config_host(server, tmp_path, mode):
    server[1]["mode"] = mode
    server[1]["host_method"] = None
    assert zipfile.is_zipfile(driver(server, username="admin", password="s3cret").backup(tmp_path))


@pytest.mark.parametrize("mode", ["forms", "basic"])
def test_wrong_login_fails_once_without_retrying(server, tmp_path, mode):
    server[1]["mode"] = mode
    with pytest.raises(LoginRequiredError) as error:
        driver(server, username="admin", password="wrong").backup(tmp_path)
    assert str(error.value) == "radarr: wrong username or password. Check them in Settings."
    assert not server[1]["deleted"]
    assert not list(tmp_path.iterdir())
    attempts = logins(server[1]) if mode == "forms" else [r for r in server[1]["requests"] if "Authorization" in r[2]]
    assert len(attempts) == 1  # each refused login is an Auth-Failure in the app's log


@pytest.mark.parametrize("mode", ["forms", "basic"])
def test_connection_reports_a_wrong_login(server, mode):
    server[1]["mode"] = mode
    with pytest.raises(LoginRequiredError, match="wrong username or password"):
        driver(server, username="admin", password="wrong").test_connection()


def test_unsupported_login_method_is_never_tried(server, tmp_path):
    """e.g. Whisparr v2's develop branch adds OIDC, which no password signs in to."""
    server[1]["mode"] = "forms"
    server[1]["host_method"] = "oidc"
    with pytest.raises(ServarrError, match="its oidc login can't be used by Backuparr") as error:
        driver(server, username="admin", password="s3cret").backup(tmp_path)
    assert "Disabled for Local Addresses" in str(error.value)
    assert not logins(server[1]) and not sent_credentials(server[1])


@pytest.mark.parametrize("mode", ["plain", "external", "proxy"])
def test_a_saved_login_is_only_used_when_the_app_itself_asks(server, tmp_path, mode):
    """Open apps (Disabled for Local Addresses) and other hosts' or a proxy's
    login pages never get the username and password."""
    server[1]["mode"] = mode
    instance = driver(server, username="admin", password="s3cret")
    try:
        instance.backup(tmp_path)
    except ServarrError:
        assert mode != "plain"
    assert not logins(server[1]) and not sent_credentials(server[1])
    assert not instance.signed_in


def test_a_backup_still_running_when_backuparr_stops_waiting_is_noted_as_late(server, tmp_path, monkeypatch):
    from apps.servarr import StillRunningError
    instance = driver(server)

    def still_running(**kwargs):
        instance.backup_started = True  # the app took the command
        raise StillRunningError("radarr: backup command timed out after 300s")

    monkeypatch.setattr(instance, "trigger_backup", still_running)
    with pytest.raises(StillRunningError):
        instance.backup(tmp_path)
    assert instance.late_copy == {"before": []}  # nothing was there before
    assert getattr(instance, "made_copy", None) is None


def test_a_newest_backup_that_was_there_before_is_never_taken_as_this_runs(server, tmp_path, monkeypatch):
    from apps.servarr import ServarrError
    instance = driver(server)
    server[1]["requests"].append(("POST", "/arr/api/v3/command", {}, b""))  # the user's own manual backup exists
    monkeypatch.setattr(instance, "trigger_backup", ours(instance))  # this run's command, but no new backup
    with pytest.raises(ServarrError, match="Radarr didn't make a backup: see its log"):
        instance.backup(tmp_path)
    assert getattr(instance, "made_copy", None) is None and not server[1]["deleted"]


def ours(instance):
    """A trigger_backup() the app took, whose finished command says this run
    started it."""
    def trigger(**kwargs):
        instance.backup_started = True
        return {"id": 7, "status": "completed", "body": {"clientUserAgent": kwargs["request_headers"]["UserAgent"]}}
    return trigger


def test_an_older_backup_with_a_later_time_isnt_taken_over_the_new_one(server, tmp_path, monkeypatch):
    instance = driver(server)
    old = {"id": 1, "type": "manual", "path": "/backup/manual/copied-in.zip", "time": "2099-01-01T00:00:00Z"}
    new = {"id": 8, "type": "manual", "path": "/backup/manual/current.zip", "time": "2026-12-02T03:00:00Z"}
    lists = iter([[old], [old, new]])
    monkeypatch.setattr(instance, "list_backups", lambda: next(lists))
    monkeypatch.setattr(instance, "trigger_backup", ours(instance))
    assert instance.backup(tmp_path).endswith("current.zip")
    assert instance.made_copy["id"] == 8


# #302: the marker, and what counts as this run's backup.

def commands(state):
    return [r for r in state["requests"] if r[0] == "POST" and r[1].endswith("/command")]


@pytest.mark.parametrize("reads", ["UserAgent", "User-Agent"])  # Radarr, Sonarr, Lidarr, Whisparr; Prowlarr
def test_the_marker_goes_in_both_headers_and_the_copy_is_noted_when_it_comes_back(server, tmp_path, reads):
    server[1]["reads"] = reads
    instance = driver(server)
    assert zipfile.is_zipfile(instance.backup(tmp_path))
    [command] = commands(server[1])
    marker = command[2]["UserAgent"]
    assert command[2]["User-Agent"] == marker == server[1]["started_by"]
    assert marker.startswith("Backuparr/") and len(marker) > 40
    assert instance.made_copy["id"] == 8 and not server[1]["deleted"]


def test_each_run_has_its_own_marker_and_waits_up_to_15_minutes(server, tmp_path, monkeypatch):
    from apps.servarr import CommandFailedError
    sent = []

    def trigger(**kwargs):
        sent.append(kwargs)
        raise CommandFailedError("radarr: Radarr's backup failed: see its log")

    for _ in range(2):
        instance = driver(server)
        monkeypatch.setattr(instance, "trigger_backup", trigger)
        with pytest.raises(CommandFailedError):
            instance.backup(tmp_path)
    assert all(kwargs["timeout_s"] == 15 * 60 for kwargs in sent)
    markers = [kwargs["request_headers"]["UserAgent"] for kwargs in sent]
    assert [kwargs["request_headers"]["User-Agent"] for kwargs in sent] == markers
    assert markers[0] != markers[1]


HINT = "if a proxy is in front, let it pass the UserAgent and User-Agent headers unchanged"
NO_STARTER = f"Radarr didn't say who started this backup, so it stays in Radarr: {HINT}"


def started_by_other(starter):
    return f'Radarr says this backup was started by "{starter}", not by this run, so it stays in Radarr: {HINT}'


@pytest.mark.parametrize("started_by, says, level", [
    # e.g. Prowlarr's own UI, or a proxy that sets its own User-Agent on every run.
    ("Mozilla/5.0 (X11; Linux x86_64)", started_by_other("Mozilla/5.0 (X11; Linux x86_64)"), "WARNING"),
    ("SomeProxy/1.0", started_by_other("SomeProxy/1.0"), "WARNING"),
    ("x" * 200, started_by_other("x" * 80 + "..."), "WARNING"),
    # Radarr's own UI sends no UserAgent header; a proxy may drop it on every run.
    ("", NO_STARTER, "WARNING"),
])
def test_a_backup_someone_else_started_is_uploaded_and_left_in_the_app(server, tmp_path, started_by, says, level,
                                                                       caplog):
    server[1]["started_by"] = started_by  # the app returned that command instead of a new one
    instance = driver(server)
    with caplog.at_level("INFO"):
        assert zipfile.is_zipfile(instance.backup(tmp_path))
    assert getattr(instance, "made_copy", None) is None
    assert getattr(instance, "late_copy", None) is None
    assert [r.levelname for r in caplog.records if r.getMessage() == f"radarr: {says}"] == [level]
    # Said before the download, so it claims nothing about the upload.
    assert "uploads" not in caplog.text


@pytest.mark.parametrize("command", [None, {}, {"body": None}, {"body": "x"}, {"body": {}},
                                     {"body": {"clientUserAgent": None}}])
def test_a_command_that_doesnt_say_who_started_it_isnt_this_runs(server, tmp_path, monkeypatch, command, caplog):
    instance = driver(server)

    def trigger(**kwargs):
        server[1]["requests"].append(("POST", "/arr/api/v3/command", {}, b""))  # the fake lists a backup after one
        return command

    monkeypatch.setattr(instance, "trigger_backup", trigger)
    with caplog.at_level("INFO"):
        assert zipfile.is_zipfile(instance.backup(tmp_path))
    assert getattr(instance, "made_copy", None) is None
    assert f"radarr: {NO_STARTER}" in caplog.text


@pytest.mark.parametrize("started_by", ["Mozilla/5.0 (X11; Linux x86_64)", None])
def test_nothing_new_from_a_backup_that_was_already_running_says_to_run_it_again(server, tmp_path, monkeypatch,
                                                                                 started_by):
    """The backup the app was already making finished just before the
    first list, which holds it already, and Backuparr's request joined it."""
    instance = driver(server)
    users = {"id": 1, "type": "manual", "path": "/backup/manual/users.zip", "time": "2026-12-01T03:00:00Z", "size": 9}
    monkeypatch.setattr(instance, "list_backups", lambda: [dict(users)])

    def trigger(**kwargs):
        instance.backup_started = True
        return {"id": 7, "status": "completed", "body": {"clientUserAgent": started_by}}

    monkeypatch.setattr(instance, "trigger_backup", trigger)
    with pytest.raises(ServarrError) as error:
        instance.backup(tmp_path)
    assert str(error.value) == ("radarr: Radarr finished a backup that was already running just as Backuparr asked "
                                "for one: run it again")
    assert getattr(instance, "made_copy", None) is None and getattr(instance, "late_copy", None) is None
    assert not server[1]["deleted"] and not list(tmp_path.iterdir())


def test_no_new_backup_fails_and_points_to_the_log(server, tmp_path, monkeypatch):
    instance = driver(server)
    users = {"id": 1, "type": "manual", "path": "/backup/manual/users.zip", "time": "2026-12-01T03:00:00Z", "size": 9}
    monkeypatch.setattr(instance, "list_backups", lambda: [dict(users)])
    monkeypatch.setattr(instance, "trigger_backup", ours(instance))
    with pytest.raises(ServarrError) as error:
        instance.backup(tmp_path)
    assert str(error.value) == ("radarr: Radarr didn't make a backup: see its log, and check its backup folder "
                                "setting")
    assert getattr(instance, "made_copy", None) is None and getattr(instance, "late_copy", None) is None
    assert not server[1]["deleted"] and not list(tmp_path.iterdir())


def test_more_than_one_new_backup_uploads_and_deletes_none(server, tmp_path, monkeypatch, caplog):
    from apps.servarr import MoreThanOneBackupError
    instance = driver(server)
    users = {"id": 1, "type": "manual", "path": "/backup/manual/users.zip", "time": "2026-12-01T03:00:00Z"}
    a = {"id": 8, "type": "manual", "path": "/backup/manual/a.zip", "time": "2026-12-02T03:00:00Z"}
    b = {"id": 9, "type": "manual", "path": "/backup/manual/b.zip", "time": "2026-12-02T03:00:01Z"}
    scheduled = {"id": 10, "type": "scheduled", "path": "/backup/scheduled/c.zip", "time": "2026-12-02T03:00:02Z"}
    lists = iter([[users], [users, a, b, scheduled]])
    monkeypatch.setattr(instance, "list_backups", lambda: next(lists))
    monkeypatch.setattr(instance, "trigger_backup", ours(instance))
    with pytest.raises(MoreThanOneBackupError) as error:
        instance.backup(tmp_path)
    assert str(error.value) == "radarr: Radarr made more than one backup during this run: run it again"
    assert "new backups in Radarr: a.zip, b.zip" in caplog.text
    assert getattr(instance, "made_copy", None) is None and getattr(instance, "late_copy", None) is None
    assert not list(tmp_path.iterdir())
    assert not any(r[1].startswith("/arr/backup/") for r in server[1]["requests"])


def test_a_new_scheduled_backup_isnt_counted(server, tmp_path, monkeypatch):
    instance = driver(server)
    new = {"id": 8, "type": "manual", "path": "/backup/manual/current.zip", "time": "2026-12-02T03:00:00Z"}
    scheduled = {"id": 10, "type": "scheduled", "path": "/backup/scheduled/c.zip", "time": "2026-12-02T03:00:02Z"}
    lists = iter([[], [new, scheduled]])
    monkeypatch.setattr(instance, "list_backups", lambda: next(lists))
    monkeypatch.setattr(instance, "trigger_backup", ours(instance))
    assert instance.backup(tmp_path).endswith("current.zip") and instance.made_copy["id"] == 8


@pytest.mark.parametrize("changed", ["time", "size", None])
def test_a_backup_that_took_the_place_of_one_with_the_same_name(server, tmp_path, monkeypatch, changed, caplog):
    """Backups started in the same second share a name, and the newer one
    replaces the other. It counts as new when its time or size changed, and
    stays in the app; with neither, there's nothing to tell it by."""
    instance = driver(server)
    before = {"id": 8, "type": "manual", "path": "/backup/manual/current.zip", "time": "2026-12-02T03:00:00Z",
              "size": 100}
    after = {**before, **({changed: {"time": "2026-12-02T03:00:01Z", "size": 101}[changed]} if changed else {})}
    lists = iter([[before], [after]])
    monkeypatch.setattr(instance, "list_backups", lambda: next(lists))
    monkeypatch.setattr(instance, "trigger_backup", ours(instance))
    if changed is None:
        with pytest.raises(ServarrError, match="Radarr didn't make a backup"):
            instance.backup(tmp_path)
        assert not list(tmp_path.iterdir())
    else:
        with caplog.at_level("INFO"):
            assert instance.backup(tmp_path).endswith("current.zip")
        assert "Radarr saved this backup in place of one with the same name" in caplog.text
    assert getattr(instance, "made_copy", None) is None and not server[1]["deleted"]


@pytest.mark.parametrize("status, says", [
    # A backup folder the app can't write to fails the command (the lab, all five apps).
    ("failed", "Radarr's backup failed: see its log, and check its backup folder setting"),
    ("aborted", "Radarr's backup was stopped: see its log"),
])
def test_a_failed_command_points_to_the_apps_log(server, tmp_path, status, says):
    from apps.servarr import CommandFailedError
    server[1]["status"] = status
    instance = driver(server)
    with pytest.raises(CommandFailedError) as error:
        instance.backup(tmp_path)
    assert str(error.value) == f"radarr: {says}"
    assert getattr(instance, "late_copy", None) is None


@pytest.mark.parametrize("status, says", [
    ("started", "Radarr was still making its backup after 15 minutes: see its log"),
    # A status that isn't text (a broken proxy's answer) is just not finished.
    ({"x": 1}, "Radarr was still making its backup after 15 minutes: see its log"),
    # Still queued: busy command threads, or cancelled in System > Tasks, which
    # leaves it listed as queued (Radarr, reproduced).
    ("queued", "Radarr didn't start its backup in 15 minutes - it may have been cancelled: see System > Tasks"),
])
def test_a_backup_over_15_minutes_says_why_and_logs_while_it_waits(server, tmp_path, monkeypatch, caplog, status,
                                                                   says):
    import apps.servarr
    from apps.servarr import StillRunningError
    server[1]["status"] = status
    waits = []

    def poll_until(check, timeout_s, interval, on_wait=None):
        waits.append(timeout_s)
        assert check() is None  # still running
        on_wait(10)
        return None

    monkeypatch.setattr(apps.servarr, "poll_until", poll_until)
    instance = driver(server)
    with caplog.at_level("INFO"), pytest.raises(StillRunningError) as error:
        instance.backup(tmp_path)
    assert waits == [15 * 60]
    assert str(error.value) == f"radarr: {says}"
    assert "radarr: waiting for Radarr's backup (10s)..." in caplog.text
    assert instance.late_copy == {"before": []}


@pytest.mark.parametrize("started_by, late", [
    ("LabUser/1", False),  # someone else's command: what it makes isn't Backuparr's
    ("", True),  # no starter named: it could be Backuparr's
    (None, True),  # this run's own (the fake records the marker)
])
def test_a_timeout_on_someone_elses_command_leaves_no_late_note(server, tmp_path, monkeypatch, started_by, late):
    import apps.servarr
    from apps.servarr import StillRunningError
    server[1]["status"] = "started"
    server[1]["started_by"] = started_by

    def poll_until(check, timeout_s, interval, on_wait=None):
        assert check() is None
        return None

    monkeypatch.setattr(apps.servarr, "poll_until", poll_until)
    instance = driver(server)
    with pytest.raises(StillRunningError):
        instance.backup(tmp_path)
    assert (getattr(instance, "late_copy", None) is not None) == late


@pytest.mark.parametrize("failure, late", [
    ("post-read-timeout", True), ("poll-dropped", True), ("list-fails", True),
    ("command-failed", False), ("post-refused", False),
])
def test_a_backup_this_run_cant_identify_is_noted_as_late_only_when_the_app_may_have_made_it(server, tmp_path,
                                                                                             monkeypatch, failure, late):
    import requests
    from urllib3.exceptions import MaxRetryError, NewConnectionError, ProtocolError
    from apps.servarr import CommandFailedError
    instance = driver(server)
    real_list = instance.list_backups

    def trigger(**kwargs):
        if failure == "post-read-timeout":
            raise requests.ReadTimeout("read timed out")
        if failure == "post-refused":
            raise requests.ConnectionError(MaxRetryError(None, "/", reason=NewConnectionError(None, "refused")))
        instance.backup_started = True
        if failure == "poll-dropped":
            raise requests.ConnectionError(ProtocolError("Connection aborted.", ConnectionResetError()))
        if failure == "command-failed":
            raise CommandFailedError("radarr: backup command failed")

    calls = []

    def listing():
        calls.append(1)
        if failure == "list-fails" and len(calls) > 1:
            raise requests.ReadTimeout("read timed out")
        return real_list()

    monkeypatch.setattr(instance, "trigger_backup", trigger)
    monkeypatch.setattr(instance, "list_backups", listing)
    with pytest.raises(Exception):
        instance.backup(tmp_path)
    assert (getattr(instance, "late_copy", None) is not None) == late
