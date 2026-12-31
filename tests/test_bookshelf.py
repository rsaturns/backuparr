"""Bookshelf (#286) on the shared Servarr driver, against API v1: what it
refuses, its backup run, and its restore's key check."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import threading
from urllib.parse import urlsplit
import zipfile

import pytest

import time

from apps import bookshelf, servarr
from apps.bookshelf import BookshelfApp, BookshelfError
from apps.lidarr import LidarrApp
from apps.servarr import ServarrError
from backups import backup, manifest_backfill, restore_actions, restore_version
from core import config_store

BACKUP = "/backup/manual/readarr_backup_v0.4.21.182_2026.12.03_15.27.23.zip"
OLD_START, NEW_START = "2026-12-03T15:26:34Z", "2026-12-03T15:28:03Z"


@pytest.fixture
def server(monkeypatch):
    """A Bookshelf that, like 0.4.21.182 in the lab, keeps the key it started
    with until it restarts: the restored config.xml's key ("backup-key")
    takes over only then. old_answers: status replies the old process still
    gives after the restart request; down: replies the restart takes (None
    = never back)."""
    monkeypatch.setattr(bookshelf, "_POLL_S", 0)
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as output:
        output.writestr("config.xml", "<Config><ApiKey>backup-key</ApiKey></Config>")
        output.writestr("readarr.db", b"SQLite format 3\x00")
        output.writestr("INFO", "v0.4.21.182\n2026-12-03 15:27:23\n")
    state = {"requests": [], "archive": archive.getvalue(), "keys": {"card-key"}, "restored_keys": {"backup-key"},
             "status": {"appName": "Readarr", "version": "0.4.21.182", "databaseType": "sqLite"},
             "start": OLD_START, "restarting": False, "old_answers": 1, "down": 2, "host_method": "forms",
             "login": False}
    lock = threading.Lock()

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
            state["requests"].append((self.command, urlsplit(self.path).path, self.headers.get("X-Api-Key"), body,
                                      self.headers.get("User-Agent")))

        def status(self):
            with lock:
                if state["restarting"]:
                    if state["old_answers"]:
                        state["old_answers"] -= 1
                    elif state["down"] is None or state["down"] > 0:
                        if state["down"]:
                            state["down"] -= 1
                        self.close_connection = True
                        return None
                    else:
                        state.update(restarting=False, start=NEW_START, keys=state["restored_keys"],
                                     base=state.get("restored_base", state.get("base", "")))
            if self.headers.get("X-Api-Key") == state.get("unavailable_to"):
                return self.reply(503)
            if "status_raw" in state:
                return self.reply(200, state["status_raw"])
            if self.headers.get("X-Api-Key") not in state["keys"]:
                return self.reply(401)
            if state.get("base") and not self.under_base:
                return self.reply(307, Location=state["base"] + "/api/v1/system/status")
            return self.reply(200, json.dumps({**state["status"], "startTime": state["start"]}).encode())

        def do_GET(self):
            self.record()
            path = urlsplit(self.path).path
            base = state.get("base", "")
            self.under_base = bool(base) and path.startswith(base + "/")
            if self.under_base:
                path = path[len(base):]
            if path == "/api/v1/system/status":
                return self.status()
            if self.headers.get("X-Api-Key") not in state["keys"]:
                return self.reply(401)
            if path == "/":
                return self.reply(302, Location="/login") if state["login"] else self.reply(200, b"<html/>")
            if path == "/api/v1/config/host":
                return self.reply(200, json.dumps({"authenticationMethod": state["host_method"]}).encode())
            if path == "/api/v1/command/12":
                return self.reply(200, json.dumps({"id": 12, "status": "completed",
                                                   "body": {"clientUserAgent": state.get("agent")}}).encode())
            if path == "/api/v1/system/backup":
                commanded = any(r[0] == "POST" and r[1] == "/api/v1/command" for r in state["requests"])
                return self.reply(200, json.dumps([
                    {"id": 3, "type": "scheduled", "path": "/backup/scheduled/old.zip", "time": "2026-11-01T00:00:00Z"},
                    {"id": 4, "type": "manual", "path": BACKUP, "time": "2026-12-03T15:27:23Z", "size": 10168},
                ][:2 if commanded else 1]).encode())
            if path == BACKUP:
                return self.reply(302, Location="/login") if state["login"] else self.reply(200, state["archive"])
            return self.reply(404)

        def do_POST(self):
            body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            self.record(body)
            path = urlsplit(self.path).path
            if self.headers.get("X-Api-Key") not in state["keys"]:
                return self.reply(401)
            if path == "/api/v1/command":
                # Bookshelf records who started a command from User-Agent, like Prowlarr.
                state["agent"] = self.headers.get("User-Agent")
                return self.reply(201, b'{"id":12}')
            if path == "/api/v1/system/backup/restore/upload":
                if state.get("user_restarts"):  # the user restarts its container (#325)
                    state["restarting"] = True
                return self.reply(200, b'{"restartRequired":true}')
            if path == "/api/v1/system/restart":
                state["restarting"] = not state.get("ignore_restart")
                time.sleep(state.get("restart_reply_s", 0))  # a busy host answering late
                return self.reply(200, b'{"restarting":true}')
            return self.reply(404)

        def do_DELETE(self):
            self.record()
            return self.reply(200 if urlsplit(self.path).path == "/api/v1/system/backup/4" else 404, b"{}")

    http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=http.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{http.server_port}", state
    http.shutdown()
    http.server_close()
    thread.join()


def calls(state):
    return [(method, path) for method, path, *_rest in state["requests"]]


def app(url, key="card-key", **login):
    return backup.build_app("bookshelf", {"url": url, "api_key": key, **login})


def test_bookshelf_is_an_always_encrypted_multi_instance_app_with_its_own_restore():
    meta = config_store.app_meta("bookshelf-audio")
    assert meta["id"] == "bookshelf" and meta["multi_instance"] is True and meta["category"] == "media-management"
    assert meta["always_encrypted"] is True and meta["discoverable"] is False
    assert config_store.key_required("bookshelf") is True
    assert config_store.encrypts({"apps": {"bookshelf": {"encrypt": False}}}, "bookshelf") is True
    assert "bookshelf" in config_store.PASSWORD_APPS
    assert config_store.restore_supported("bookshelf-audio") is True and "manual_restore" not in meta
    assert "bookshelf" not in restore_actions.UPLOAD_RESTORE_APPS and "bookshelf" in restore_actions.RESTORES
    warning = meta["restore_warning"]
    assert "softcover or hardcover" in warning["text"] and warning["text"].count(". ") == 0
    assert config_store.docs_page("bookshelf") == "bookshelf"


def test_build_app_makes_a_bookshelf_for_each_instance():
    for name in ("bookshelf", "bookshelf-audio"):
        made = backup.build_app(name, {"url": "http://bookshelf:8787/", "api_key": "k"})
        assert isinstance(made, BookshelfApp) and made.name == "bookshelf" and made.url == "http://bookshelf:8787"
        assert made.label == "Bookshelf"


@pytest.mark.parametrize("version", ["0.4.19.39", "0.4.19.85", "0.4.21.182", "0.5.0.1", "1.0", "0.4.20.1999"])
def test_connection_accepts_bookshelf_from_0_4_19_39(server, version):
    url, state = server
    state["status"]["version"] = version
    assert app(url).test_connection() == f"bookshelf {version} reachable"


@pytest.mark.parametrize("status, says", [
    ({"version": "0.4.19.30"}, "update to Bookshelf 0.4.19.39 or newer, as Readarr itself isn't supported."),
    ({"version": "0.4.18.2805"}, "update to Bookshelf 0.4.19.39 or newer, as Readarr itself isn't supported."),
    # Readarr's last nightlies (linuxserver/readarr:nightly-0.4.19.2811-ls400 reports "Readarr" too).
    ({"version": "0.4.19.2811"}, "update to Bookshelf 0.4.19.39 or newer, as Readarr itself isn't supported."),
    ({"version": "0.4.19.2000"}, "update to Bookshelf 0.4.19.39"),
    ({"version": "0.4.21.182-beta"}, "update to Bookshelf 0.4.19.39"),
    ({"version": "0.4.21.\u00b2"}, "update to Bookshelf 0.4.19.39"),  # a digit int() can't read
    ({"version": "0.4.21.182 "}, None),
    ({"version": None}, "update to Bookshelf 0.4.19.39"),
    ({"appName": "Lidarr", "version": "3.1.6.5079"}, "this URL is Lidarr, not Bookshelf - check it"),
    ({"appName": None}, "this URL is another app, not Bookshelf"),
    ({"appName": "Lidarr\n2026-12-03 ERROR fake line" + "x" * 200},
     "this URL is Lidarr20261203 ERROR fake linexxxxxxxxxx, not Bookshelf - check it"),
])
def test_test_connection_and_each_run_refuse_what_it_cant_back_up(server, tmp_path, status, says):
    url, state = server
    state["status"].update(status)
    if says is None:  # surrounding spaces are fine
        assert app(url).test_connection().startswith("bookshelf 0.4.21.182")
        return
    with pytest.raises(BookshelfError, match=f"^bookshelf: {says}".replace(".", r"\.").replace("?", r"\?")):
        app(url).test_connection()
    with pytest.raises(BookshelfError, match=says.replace(".", r"\.")):
        app(url).backup(str(tmp_path))
    assert calls(state) == [("GET", "/api/v1/system/status")] * 2  # nothing asked of it after that
    assert not list(tmp_path.iterdir())


def test_a_run_makes_a_backup_downloads_it_and_notes_its_copy(server, tmp_path):
    url, state = server
    made = app(url)
    path = made.backup(str(tmp_path))
    with zipfile.ZipFile(path) as archive:
        assert sorted(archive.namelist()) == ["INFO", "config.xml", "readarr.db"]
    # Bookshelf reads who started the command from User-Agent: the run's own marker (#302).
    post = next(r for r in state["requests"] if r[:2] == ("POST", "/api/v1/command"))
    assert post[4].startswith("Backuparr/") and json.loads(post[3]) == {"name": "Backup"}
    assert made.made_copy["name"] == BACKUP.rsplit("/", 1)[1] and made.made_copy["id"] == 4
    made.delete_copy(made.made_copy)  # once Backuparr's own backup is confirmed good (#304)
    assert calls(state) == [
        ("GET", "/api/v1/system/status"),
        ("GET", "/api/v1/system/backup"),
        ("POST", "/api/v1/command"),
        ("GET", "/api/v1/command/12"),
        ("GET", "/api/v1/system/backup"),
        ("GET", BACKUP),
        ("DELETE", "/api/v1/system/backup/4"),
    ]
    assert all(key == "card-key" for _method, _path, key, *_rest in state["requests"])


def test_the_version_recorded_comes_from_the_api_and_old_backups_from_info(server, tmp_path):
    url, state = server
    assert app(url).app_version() == "0.4.21.182"
    archive = tmp_path / "bookshelf.zip"
    archive.write_bytes(state["archive"])
    assert manifest_backfill.read_version("bookshelf", str(archive)) == "v0.4.21.182"


def test_a_login_it_cant_use_points_to_forms_or_basic_not_local_addresses(server, tmp_path):
    url, state = server
    state.update(login=True, host_method="external")
    with pytest.raises(ServarrError, match="its external login can't be used by Backuparr") as error:
        app(url, username="admin", password="s3cret").backup(str(tmp_path))
    assert "set Settings > General > Security > Authentication to Forms or Basic" in str(error.value)
    assert "Local Addresses" not in str(error.value)


def backup_archive(state):
    """The fixture's backup, its config.xml holding the key Bookshelf takes
    once restarted (the restore compares it with the card's, #325)."""
    keys = state["restored_keys"]
    backup_key = next(iter(keys)) if len(keys) == 1 else "backup-key"
    archive = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(state["archive"])) as source, zipfile.ZipFile(archive, "w") as output:
        for name in source.namelist():
            data = source.read(name)
            output.writestr(name, f"<Config><ApiKey>{backup_key}</ApiKey></Config>" if name == "config.xml" else data)
    return archive.getvalue()


def restore(url, tmp_path, state, key="card-key", card_key="card-key"):
    archive = tmp_path / "bookshelf_20261203_152723.zip"
    archive.write_bytes(backup_archive(state))
    options = {} if card_key is None else {"card_key": card_key}
    result = restore_actions.restore_app("bookshelf-audio", {"url": url, "api_key": key}, str(tmp_path),
                                         str(archive), **options)
    return result, restore_actions.restore_message("bookshelf-audio", result)


def test_a_restore_waits_for_the_restart_and_finds_the_card_key_still_works(server, tmp_path):
    url, state = server
    state["restored_keys"] = {"card-key"}  # the backup has the key the card has
    result, message = restore(url, tmp_path, state)
    assert result == {"kind": "bookshelf", "container": False, "back": True, "staged": False, "moved": False,
                      "key_ok": True, "key_refused": False, "key_changed": False, "elsewhere": False, "attention": False}
    assert message == "bookshelf-audio restore complete, Bookshelf restarted with the restored backup"
    assert state["start"] == NEW_START  # it waited past the old process's answer and the restart
    # Its checks, then whether the URL is already redirected (no: so a redirect after it means it moved).
    # Not in a container (#325), so Bookshelf is asked to restart.
    assert calls(state)[:4] == [("GET", "/api/v1/system/status"), ("GET", "/api/v1/system/status"),
                                ("POST", "/api/v1/system/backup/restore/upload"), ("POST", "/api/v1/system/restart")]
    assert b'filename="bookshelf_20261203_152723.zip"' in state["requests"][2][3]


def test_a_restore_that_brings_back_another_key_says_to_enter_it(server, tmp_path):
    url, state = server
    result, message = restore(url, tmp_path, state)
    assert (result["back"], result["key_ok"], result["attention"]) == (True, False, True)
    assert message == ("bookshelf-audio restore complete, but the API key in Settings no longer works, as the backup "
                       "brought back the API key it was made with: enter that one in Settings")


@pytest.mark.parametrize("restored, works", [({"backup-key"}, False), ({"backup-key", "card-key"}, True)])
def test_a_one_off_key_at_the_cards_url_checks_the_cards_own_key(server, tmp_path, restored, works):
    """Restoring onto a new install at the same URL: its key for this
    restore only, and the card's key is the one checked."""
    url, state = server
    state.update(keys={"new-install-key"}, restored_keys=restored)
    result, message = restore(url, tmp_path, state, key="new-install-key", card_key="card-key")
    assert (result["back"], result["key_ok"], result["key_changed"]) == (True, works, True)
    assert result["attention"] is not works
    sent = [key for _method, path, key, *_rest in state["requests"] if path == "/api/v1/system/status"]
    assert sent[-1] == "card-key" and "card-key" not in sent[:-1]  # only once Bookshelf restarted


@pytest.mark.parametrize("restored, says", [
    ({"backup-key"}, "bookshelf-audio restore complete, Bookshelf restarted with the API key from the backup"),
    ({"other-url-key"}, "bookshelf-audio restore complete, Bookshelf restarted with the restored backup"),
])
def test_a_restore_to_another_url_never_checks_the_cards_key(server, tmp_path, restored, says):
    url, state = server
    state.update(keys={"other-url-key"}, restored_keys=restored)
    result, message = restore(url, tmp_path, state, key="other-url-key", card_key=None)
    assert (result["back"], result["key_ok"], result["elsewhere"], result["attention"]) == (True, None, True, False)
    assert message == says
    assert {key for _method, _path, key, *_rest in state["requests"]} == {"other-url-key"}


def test_a_restore_that_doesnt_come_back_says_to_check_it_is_running(server, tmp_path, monkeypatch):
    url, state = server
    monkeypatch.setattr(bookshelf, "BACK_UP_S", 0.3)
    state["down"] = None
    result, message = restore(url, tmp_path, state)
    assert (result["back"], result["key_ok"], result["attention"]) == (False, None, True)
    assert (result["staged"], result["attention"]) == (False, True)
    # The backup brings back another key (#325's review).
    assert message == ("bookshelf-audio restore uploaded, but Bookshelf didn't come back from its restart within 5 minutes "
                       "- check it's running, and whether the backup moved it to another port or URL base, then enter "
                       "the API key the backup was made with in Settings, as its settings bring that one back")


def test_a_saved_key_that_cant_be_sent_never_fails_a_restore_that_worked(server, tmp_path):
    url, state = server
    state.update(keys={"new-install-key"}, restored_keys={"backup-key"})
    result, message = restore(url, tmp_path, state, key="new-install-key", card_key="pasted-with-an-ellipsis\u2026")
    assert (result["back"], result["key_ok"], result["attention"]) == (True, False, True)
    assert "the API key in Settings no longer works" in message


def test_a_card_key_check_that_gets_no_answer_says_so(server, tmp_path, monkeypatch):
    url, state = server
    monkeypatch.setattr(bookshelf, "_KEY_CHECK_S", 0.3)
    state.update(keys={"new-install-key"}, restored_keys={"new-install-key"}, unavailable_to="card-key")
    result, message = restore(url, tmp_path, state, key="new-install-key", card_key="card-key")
    assert (result["back"], result["key_ok"], result["attention"]) == (True, None, True)
    assert message == ("bookshelf-audio restore complete, but Bookshelf didn't answer when Backuparr checked the API key in "
                       "Settings - test the connection there")


@pytest.mark.parametrize("status, says", [
    ({"databaseType": "postgreSQL"}, "this backup holds a SQLite database and Bookshelf now uses PostgreSQL."),
    ({"version": "0.4.18.2805"}, "update to Bookshelf 0.4.19.39 or newer, as Readarr itself isn't supported."),
    ({"version": "0.4.19.2811"}, "update to Bookshelf 0.4.19.39 or newer, as Readarr itself isn't supported."),
])
def test_a_restore_refuses_postgresql_and_old_versions_before_uploading(server, tmp_path, status, says):
    url, state = server
    state["status"].update(status)
    with pytest.raises(BookshelfError, match=says.replace(".", r"\.")):
        restore(url, tmp_path, state)
    assert calls(state) == [("GET", "/api/v1/system/status")]


@pytest.mark.parametrize("make", [BookshelfApp, LidarrApp])
def test_a_restart_request_answered_late_doesnt_fail_the_restore(server, tmp_path, monkeypatch, make):
    """The app had the backup staged when it was asked to restart: a late
    answer means it's busy restarting (shared by every Servarr app)."""
    url, state = server
    monkeypatch.setattr(servarr, "RESTART_TIMEOUT_S", 0.2)
    state.update(restart_reply_s=1, restored_keys={"card-key"})
    archive = tmp_path / "bookshelf_20261203_152723.zip"
    archive.write_bytes(backup_archive(state))
    made = make(url, "card-key")
    if make is BookshelfApp:
        assert made.restore_upload(str(archive), card_key="card-key") == {
            "container": False, "back": True, "staged": False, "moved": False, "key_ok": True, "key_refused": False,
            "key_changed": False}
    else:
        assert made.restore_upload(str(archive), card_key="card-key") == {
            "container": False, "restart_unanswered": True, "unfinished": None, "key_changed": False}
        # The other Servarr apps don't check afterwards: the restore says so (review round 3).
        state.update(restarting=False, old_answers=1, down=2)  # back from that restart
        result = restore_actions.restore_app("lidarr-flac", {"url": url, "api_key": "card-key"}, str(tmp_path),
                                             str(archive))
        assert result == {"kind": "upload", "restart_unanswered": True, "attention": True}
        assert restore_actions.restore_message("lidarr-flac", result) == (
            "lidarr-flac restore uploaded, but the app didn't answer its restart request in time: if it doesn't "
            "restart by itself, restart it to finish the restore")


@pytest.mark.version_check
@pytest.mark.parametrize("status, says", [
    ({"appName": "Lidarr", "version": "3.1.6.5079"}, "this URL is Lidarr, not Bookshelf - check it"),
    ({"version": "0.4.19.2811"}, "update to Bookshelf 0.4.19.39 or newer, as Readarr itself isn't supported."),
])
def test_the_restore_tabs_version_check_names_the_wrong_app(server, monkeypatch, status, says):
    url, state = server
    state["status"].update(status)
    monkeypatch.setattr(restore_version.manifest, "get", lambda app, file: {"app_version": "0.4.21.182", "backuparr_version": "3.5.0"})
    with pytest.raises(restore_version.RestoreVersionError) as refused:
        restore_version.check("bookshelf-audio", "bookshelf-audio_20261203_152723.zip.enc",
                              {"url": url, "api_key": "card-key"})
    # Bookshelf answered: the reason on its own, not "couldn't ask ... must be running".
    assert str(refused.value) == f"bookshelf-audio: {says}"


def test_a_restart_that_never_happens_says_the_restore_is_staged(server, tmp_path, monkeypatch):
    """Bookshelf kept answering as before: the backup waits, staged, for its
    next start, so the message says to restart it (review round 2)."""
    url, state = server
    monkeypatch.setattr(bookshelf, "BACK_UP_S", 0.3)
    state["ignore_restart"] = True
    result, message = restore(url, tmp_path, state)
    assert (result["back"], result["staged"], result["attention"]) == (False, True, True)
    assert message == ("bookshelf-audio restore staged, but Bookshelf didn't restart: restart it to finish the restore, "
                       "then enter the API key the backup was made with in Settings, as its settings bring that one back")


@pytest.mark.parametrize("make", [BookshelfApp, LidarrApp])
def test_a_restart_request_that_never_reaches_the_app_says_to_restart_it(make):
    """Refused or never connected: the restore is staged, not restarting
    (every Servarr app)."""
    import socket
    with socket.socket() as probe:  # a port nothing listens on
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    made = make(f"http://127.0.0.1:{port}", "k")
    label = made.label
    with pytest.raises(ServarrError) as failed:
        made.restart()
    assert str(failed.value) == (f"{made.name}: the backup was uploaded, but the restart request didn't reach {label}: "
                                 "restart it to finish the restore")


@pytest.mark.parametrize("raw", [b"[]", b'"Readarr"', b"null", b"7"])
def test_a_status_that_isnt_an_object_is_another_app(server, raw):
    url, state = server
    state["status_raw"] = raw
    with pytest.raises(BookshelfError, match="^bookshelf: this URL is another app, not Bookshelf - check it$"):
        app(url).test_connection()


@pytest.fixture
def container(server, monkeypatch):
    """Bookshelf in its image (#325): its own restart would loop, so the
    restore waits for the user to restart the container."""
    monkeypatch.setattr(servarr, "START_WAIT_S", 0.5)
    monkeypatch.setattr(servarr, "_START_POLL_S", 0)
    url, state = server
    state["status"].update(isDocker=True, packageUpdateMechanism="docker")
    return url, state


@pytest.mark.parametrize("signal", [{"isDocker": True}, {"isDocker": False, "packageUpdateMechanism": "docker"}])
def test_in_a_container_the_restore_waits_for_its_restart_instead_of_asking(server, tmp_path, caplog, monkeypatch,
                                                                              signal):
    """Podman's isDocker is false; the image still says it's updated through Docker."""
    monkeypatch.setattr(servarr, "START_WAIT_S", 5)
    monkeypatch.setattr(servarr, "_START_POLL_S", 0)
    url, state = server
    state["status"].update(signal)
    state.update(user_restarts=True, restored_keys={"card-key"})
    with caplog.at_level("INFO", logger="backuparr.apps.servarr"):
        result, message = restore(url, tmp_path, state)
    assert ("POST", "/api/v1/system/restart") not in calls(state)
    assert (result["container"], result["back"], result["key_ok"], result["attention"]) == (True, True, True, False)
    assert message == "bookshelf-audio restore complete, Bookshelf restarted with the restored backup"
    said = [r.getMessage() for r in caplog.records]
    assert ("bookshelf: restart Bookshelf's container now to finish the restore, as its own restart would loop there: "
            "Backuparr waits up to 0 minutes") in said
    assert not any("address already in use" in line for line in said)  # the loop warning is gone


def test_an_in_process_restart_is_asked_for_in_a_container_too(server, tmp_path, monkeypatch):
    """A Bookshelf that gets the in-process restart says so with
    isContainerized: then it restarts itself, as Radarr does."""
    monkeypatch.setattr(servarr, "START_WAIT_S", 0.5)  # a wait would be the bug
    url, state = server
    state["status"].update(isDocker=True, packageUpdateMechanism="docker", isContainerized=True)
    state["restored_keys"] = {"card-key"}
    result, message = restore(url, tmp_path, state)
    assert ("POST", "/api/v1/system/restart") in calls(state)
    assert (result["container"], result["back"], result["attention"]) == (False, True, False)


@pytest.mark.parametrize("restored, says", [
    ({"card-key"}, "bookshelf-audio restore uploaded: restart Bookshelf's container to finish the restore"),
    ({"backup-key"}, "bookshelf-audio restore uploaded: restart Bookshelf's container to finish the restore, then "
                     "enter the API key the backup was made with in Settings, as its settings bring that one back"),
])
def test_a_container_not_restarted_in_time_says_to_restart_it_and_holds_backups(container, tmp_path, restored, says):
    url, state = container
    state["restored_keys"] = restored
    result, message = restore(url, tmp_path, state)
    assert (result["back"], result["staged"], result["attention"]) == (False, True, True)
    assert message == says
    # Its backup would pair the restored config.xml with the old database.
    with pytest.raises(ServarrError, match="^bookshelf: restart Bookshelf's container to finish its restore first$"):
        app(url).backup(str(tmp_path))
    assert not any(path == "/api/v1/command" for _method, path in calls(state))
    state["start"] = NEW_START  # the container was restarted
    app(url).backup(str(tmp_path))
    assert servarr._NOT_RESTARTED == {}


def test_a_container_that_doesnt_answer_says_to_check_it(container, tmp_path):
    url, state = container
    state.update(user_restarts=True, down=None, restored_keys={"card-key"})
    result, message = restore(url, tmp_path, state)
    assert (result["back"], result["staged"], result["attention"]) == (False, False, True)
    assert message == ("bookshelf-audio restore uploaded, but Bookshelf didn't answer within 15 minutes: check its "
                       "container is running, and whether the backup moved it to another port or URL base")


@pytest.mark.parametrize("key, keys", [
    ("card-key", {"card-key"}),  # the card's key, still the one
    ("new-install-key", {"new-install-key"}),  # a new install's one-off key: the card's is checked after
])
def test_a_restore_that_moves_bookshelf_to_another_url_base_says_so(server, tmp_path, key, keys):
    """The backup's config.xml brought a URL base back: Test connection
    would follow the redirect, but a backup's download doesn't (reproduced
    on 0.4.21.182: "restore complete", then "redirected (HTTP 307) outside
    the app's /backup/ route")."""
    url, state = server
    state.update(keys=keys, restored_keys={"card-key"}, restored_base="/bookshelf")
    result, message = restore(url, tmp_path, state, key=key, card_key="card-key")
    assert (result["back"], result["moved"], result["key_ok"], result["attention"]) == (True, True, True, True)
    assert message == ("bookshelf-audio restore complete, but the backup gave Bookshelf another URL base: use its "
                       "new URL from now on")


def test_a_url_already_redirected_before_the_restore_is_followed_as_before(server, tmp_path):
    """Its redirect then says nothing new, so the wait follows it to the
    new startTime instead of taking the old one's redirect for a restart."""
    url, state = server
    state.update(base="/bookshelf", restored_keys={"card-key"})
    result, message = restore(url, tmp_path, state)
    assert (result["back"], result["moved"], result["key_ok"], result["attention"]) == (True, False, True, False)
    assert state["start"] == NEW_START
    assert message == "bookshelf-audio restore complete, Bookshelf restarted with the restored backup"


def test_on_postgresql_test_connection_and_each_run_ask_for_the_database_login(server, tmp_path):
    from apps.servarr import DatabaseLoginRequiredError
    url, state = server
    state["status"].update({"databaseType": "postgreSQL"})
    for attempt in (lambda: app(url).test_connection(), lambda: app(url).backup(str(tmp_path))):
        with pytest.raises(DatabaseLoginRequiredError) as exc:
            attempt()
        assert str(exc.value) == "bookshelf: Bookshelf uses PostgreSQL: add its database login."
        assert exc.value.needs_database
