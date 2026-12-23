"""Audiobookshelf (#284): the driver against a fake Audiobookshelf on
localhost that answers as 2.26.0, 2.39.0 and 3.0.1 did in the lab
(BackupController and BackupManager at v3.0.1): backups named by the
server's minute, one of the same minute replaced, its oldest dropped past
"Number of backups to keep", and an apply whose failures mostly stop the
server without an answer."""
import base64
import json
import logging
import re
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import requests
from audiobookshelf_backup import CREATED, ID, database, details, make_backup

from apps import audiobookshelf, cert_pin
from apps.audiobookshelf import AudiobookshelfApp, AudiobookshelfError, read_details
from apps.servarr import SameHostSession
from backups import app_copies, archive_check, backup, manifest_backfill, restore_actions, restore_version
from core import config_store
from core.config_store import always_encrypted, app_meta, restore_supported

KEY = "eyJhbGciOiJIUzI1NiJ9.eyJrZXlJZCI6ImNhcmQiLCJ0eXBlIjoiYXBpIn0.card-signature"
ONE_OFF = "eyJhbGciOiJIUzI1NiJ9.eyJrZXlJZCI6Im9uZSIsInR5cGUiOiJhcGkifQ.one-off-signature"
READER = "eyJhbGciOiJIUzI1NiJ9.eyJrZXlJZCI6InJlYWRlciIsInR5cGUiOiJhcGkifQ.reader-signature"
OWN = "2026-12-22T0130"  # Audiobookshelf's own, from its schedule
FAILED = "Audiobookshelf couldn't make a backup: see its log, or raise Maximum backup size in Settings > Backups."
RESTART = "Restart Audiobookshelf so it loads the restored keys, then Test connection."
NEW_KEY = ("audiobookshelf restore complete, but the saved API key isn't a working one in this backup. Restart Audiobookshelf, "
           "make a new key there, then enter it in Settings and Test connection.")
DROP = "drop"  # closes the connection without an answer, as a crash does


class FakeAudiobookshelf:
    def __init__(self, tmp_path):
        self.tmp_path = tmp_path
        self.sent = []  # (method, path, Authorization)
        self.version = "3.0.1"
        self.status = None  # forces /status's (status, body)
        self.keys = {KEY: True, ONE_OFF: True, READER: False}  # key: an admin's
        self.base = "/audiobookshelf"
        self.keep = 2
        self.clock = [ID, "2026-12-22T0301", "2026-12-22T0302"]
        self.now = CREATED
        self.backups = []  # {"id", "name", "created", "data"}, oldest first
        self.add(OWN, CREATED - 5400000)
        self.create_answer = None  # forces an answer; the backup is made anyway unless it's a 500
        self.also = []  # ids of more backups that appear during a run
        self.download_answer = None
        self.delete_fails = False
        self.upload_answer = None
        self.uploads = []  # (file name, bytes)
        self.apply_answer = None
        self.applied = []  # ids
        self.keys_after_apply = None
        self.redirect = None  # sends every request there

    def add(self, backup_id, created, data=None):
        path = make_backup(self.tmp_path / f"made-{created}.zip", backup_id, created, self.version)
        with open(path, "rb") as f:
            entry = {"id": backup_id, "name": f"{backup_id}.audiobookshelf", "created": created, "data": data or f.read()}
        self.backups = [b for b in self.backups if b["id"] != backup_id] + [entry]
        return entry

    def listing(self):
        return {"backups": [{"id": b["id"], "key": "sqlite", "backupDirPath": "/metadata/backups",
                             "fullPath": f"/metadata/backups/{b['name']}", "path": f"backups/{b['name']}",
                             "filename": b["name"], "fileSize": len(b["data"]), "createdAt": b["created"],
                             "serverVersion": self.version} for b in self.backups]}

    def names(self):
        return [b["name"] for b in self.backups]

    def handle(self, method, path, key, body, headers):
        self.sent.append((method, path, headers.get("Authorization")))
        if self.redirect:
            return 301, "", {"Location": self.redirect + path}
        path = path.removeprefix(self.base)
        if path == "/status":
            return self.status or (200, {"app": "audiobookshelf", "serverVersion": self.version, "isInit": True})
        if not path.startswith("/api/backups"):
            return 404, "<!DOCTYPE html><title>Audiobookshelf</title>"
        if key not in self.keys:
            return 401, "Unauthorized"
        if not self.keys[key]:
            return 403, "Forbidden"
        if path == "/api/backups" and method == "GET":
            return 200, {**self.listing(), "backupLocation": "/metadata/backups", "backupPathEnvSet": False}
        if path == "/api/backups" and method == "POST":
            if self.create_answer and self.create_answer[0] == 500:
                return self.create_answer
            for extra in self.also:
                self.now += 1000
                self.add(extra, self.now)
            self.now += 1000
            self.add(self.clock.pop(0), self.now)
            if len(self.backups) > self.keep:
                self.backups.sort(key=lambda b: b["created"])
                self.backups.pop(0)
            return self.create_answer or (200, self.listing())
        if path == "/api/backups/upload" and method == "POST":
            name = re.search(rb'name="file"; filename="([^"]+)"', body).group(1).decode()
            data = body.partition(b"\r\n\r\n")[2].rpartition(b"\r\n--")[0]
            self.uploads.append((name, data))
            if self.upload_answer:
                return self.upload_answer
            self.add(*self.read(data), data=data)
            return 200, self.listing()
        backup_id, _, action = path.removeprefix("/api/backups/").partition("/")
        entry = next((b for b in self.backups if b["id"] == backup_id), None)
        if entry is None:
            return 404, "Not Found"
        if method == "DELETE":
            if not self.delete_fails:
                self.backups.remove(entry)
            return 200, self.listing()
        if action == "download":
            return self.download_answer or (200, entry["data"])
        if action == "apply" and method == "GET":
            self.applied.append(backup_id)
            if self.apply_answer:
                return self.apply_answer
            if self.keys_after_apply is not None:
                self.keys = self.keys_after_apply
            return 200, "OK"
        return 404, "Not Found"

    def read(self, data):
        path = self.tmp_path / "uploaded.zip"
        path.write_bytes(data)
        found = read_details(str(path))
        return found["id"], found["created"]


@pytest.fixture
def server(tmp_path):
    fake = FakeAudiobookshelf(tmp_path)

    class Handler(BaseHTTPRequestHandler):
        def answer(self):
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            key = (self.headers.get("Authorization") or "").removeprefix("Bearer ")
            answer = fake.handle(self.command, self.path, key, body, self.headers)
            if answer == DROP:
                self.connection.shutdown(socket.SHUT_RDWR)
                self.close_connection = True
                return
            status, body, *extra = answer
            data = body if isinstance(body, bytes) else (body if isinstance(body, str) else json.dumps(body)).encode()
            self.send_response(status)
            for name, value in (extra[0] if extra else {}).items():
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        do_GET = do_POST = do_DELETE = answer

        def log_message(self, *args):
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, args=(0.01,), daemon=True).start()
    fake.url = f"http://127.0.0.1:{httpd.server_port}"
    yield fake
    httpd.shutdown()
    httpd.server_close()


def app(server, key=KEY, path="", **extra):
    return AudiobookshelfApp(server.url + path, key, **extra)


def refused(call, *args, **kwargs):
    """The error's text: always the app's own, and never with the URL or a key."""
    with pytest.raises(AudiobookshelfError) as error:
        call(*args, **kwargs)
    text = str(error.value)
    assert text.startswith("audiobookshelf: ") and "127.0.0.1" not in text and "eyJ" not in text
    return text


def calls(server, method, path=""):
    return [sent for sent in server.sent if sent[:2] == (method, f"/api/backups{path}")]


# Test connection --------------------------------------------------------

@pytest.mark.parametrize("path", ["", "/", "/audiobookshelf", "/audiobookshelf/"])
def test_connection_reads_the_version_and_checks_the_key_changing_nothing(server, path):
    assert app(server, path=path).test_connection() == (
        "audiobookshelf 3.0.1 reachable, the API key is an admin's, 1 backup in Audiobookshelf")
    assert [method for method, _path, _key in server.sent] == ["GET", "GET"]
    # /status is public: the key isn't sent there.
    assert [key for _method, _path, key in server.sent] == [None, f"Bearer {KEY}"]


@pytest.mark.parametrize("version", ["2.25.1", "2.9.0", "1.7.2"])
def test_an_older_audiobookshelf_is_told_to_update_before_the_key_is_sent(server, version):
    server.version = version
    with pytest.raises(AudiobookshelfError, match=f"Audiobookshelf {version} is too old - update it to 2.26.0 or newer") as e:
        app(server).test_connection()
    assert e.value.refusal is True
    assert all(key is None for _method, _path, key in server.sent)


def test_the_minimum_version_works(server):
    server.version = "2.26.0"
    assert app(server).test_connection().startswith("audiobookshelf 2.26.0 reachable")


@pytest.mark.parametrize("status", [
    (404, "<!DOCTYPE html>"), (200, "<!DOCTYPE html><title>Sign in</title>"), (200, {"status": "ok"}), (200, ["list"]),
    (200, {"app": "something-else", "serverVersion": "3.0.1"}), (200, {"app": "audiobookshelf"}),
    (200, {"app": "audiobookshelf", "serverVersion": 3}), (200, {"app": "audiobookshelf", "serverVersion": "9" * 5000})])
def test_a_url_without_audiobookshelf_is_refused_before_the_key_is_sent(server, status):
    server.status = status
    assert "no Audiobookshelf at this URL" in refused(app(server).test_connection)
    assert len(server.sent) == 1


def test_a_refused_key_and_a_user_who_isnt_an_admin(server):
    assert "the API key was refused - check that it's enabled and hasn't expired" in refused(app(server, "x").test_connection)
    with pytest.raises(AudiobookshelfError, match="the API key's user isn't an admin") as error:
        app(server, READER).test_connection()
    assert error.value.refusal is True


def test_a_redirect_is_never_followed(server):
    """A 301 would turn the POST that makes a backup into a GET, which only
    lists them."""
    server.redirect = server.url + "/elsewhere"
    assert "this URL redirects to another address" in refused(app(server).test_connection)
    assert "this URL redirects to another address" in refused(app(server)._make_backup, {})
    assert "this URL redirects to another address" in refused(app(server).copies_now)
    assert len(server.sent) == 3


def test_every_request_goes_through_the_session_that_keeps_the_key_on_its_host(server):
    assert isinstance(app(server).session, SameHostSession)


def test_its_certificate_is_pinned():
    driver = AudiobookshelfApp("https://abs.lab", KEY, trusted_cert={"sha256": "a" * 64, "subject": "abs", "not_after": ""})
    adapter = driver.session.get_adapter("https://abs.lab/status")
    assert isinstance(adapter, cert_pin.PinnedAdapter) and adapter.trusted["sha256"] == "a" * 64
    assert "Audiobookshelf's certificate isn't trusted" in str(cert_pin.CertificateUntrusted("audiobookshelf", None))


# Backup -----------------------------------------------------------------

@pytest.mark.archive_check
def test_a_backup_is_audiobookshelfs_own_file_with_its_version_and_its_copy_noted(server, tmp_path):
    driver = app(server)
    path = driver.backup(str(tmp_path / "work"))
    made = server.backups[-1]
    with open(path, "rb") as f:
        assert f.read() == made["data"]
    assert backup.archive_suffix(path) == ".zip"
    archive_check.check("audiobookshelf-family", path, own_file=True)
    assert driver.made_copy == {"name": f"{ID}.audiobookshelf", "id": ID, "created": made["created"],
                                "size": len(made["data"])}
    assert [sent[:2] for sent in server.sent] == [
        ("GET", "/status"), ("GET", "/api/backups"), ("POST", "/api/backups"), ("GET", f"/api/backups/{ID}/download")]
    # The version recorded is the backup's own, without asking again.
    server.version = "9.9.9"
    assert driver.app_version() == "3.0.1" and len(server.sent) == 4


def test_a_failed_backup_names_the_log_and_the_size_limit(server, tmp_path):
    server.create_answer = (500, "Internal Server Error")
    driver = app(server)
    assert refused(driver.backup, str(tmp_path)) == f"audiobookshelf: {FAILED}"
    assert not hasattr(driver, "made_copy") and not hasattr(driver, "late_copy")


def test_downloads_handed_to_a_proxy_are_told_to_use_its_url(server, tmp_path):
    server.download_answer = (204, "", {"X-Accel-Redirect": "/protected/metadata/backups/x.audiobookshelf"})
    driver = app(server)
    assert refused(driver.backup, str(tmp_path)) == (
        "audiobookshelf: Audiobookshelf hands its downloads to a proxy (USE_X_ACCEL): use the proxy's URL.")
    # The copy it made is known all the same, so it isn't left untracked.
    assert driver.made_copy["id"] == ID


def test_a_backup_that_replaced_audiobookshelfs_own_is_never_noted_for_deletion(server, tmp_path, caplog):
    own = server.add(ID, CREATED)
    driver = app(server)
    with caplog.at_level(logging.WARNING, logger="backuparr"):
        path = driver.backup(str(tmp_path / "work"))
    assert read_details(path)["created"] != own["created"]  # it did replace it
    assert not hasattr(driver, "made_copy")
    assert f"this backup replaced {ID}.audiobookshelf, already there from the same minute" in caplog.text


def test_the_backup_audiobookshelf_deletes_for_this_one_is_named(server, tmp_path, caplog):
    """Its POST drops its oldest past "Number of backups to keep", whoever
    made that one."""
    server.add("2026-12-21T0130", CREATED - 90000000)
    with caplog.at_level(logging.WARNING, logger="backuparr"):
        app(server).backup(str(tmp_path / "work"))
    assert server.names() == [f"{OWN}.audiobookshelf", f"{ID}.audiobookshelf"]
    assert ("Audiobookshelf deleted 2026-12-21T0130.audiobookshelf to make room for this backup - raise its Number of "
            "backups to keep by one") in caplog.text


def test_with_room_for_this_backup_nothing_is_said(server, tmp_path, caplog):
    with caplog.at_level(logging.WARNING, logger="backuparr"):
        app(server).backup(str(tmp_path / "work"))
    assert not caplog.records


def test_two_new_backups_in_one_run_leave_both_alone(server, tmp_path):
    server.keep = 9
    server.also = ["2026-12-22T0259"]
    driver = app(server)
    text = refused(driver.backup, str(tmp_path))
    assert "can't tell which is its own (2026-12-22T0259.audiobookshelf, 2026-12-22T0300.audiobookshelf)" in text
    assert not hasattr(driver, "made_copy") and not calls(server, "DELETE", f"/{ID}")


def test_an_answer_without_a_new_backup_fails_the_run(server, tmp_path):
    server.create_answer = (200, server.listing())
    assert "didn't list a new backup: see its log" in refused(app(server).backup, str(tmp_path))


@pytest.mark.parametrize("answer, cause", [
    (DROP, "the connection to Audiobookshelf dropped"), ((504, "<html>"), "gave up waiting (HTTP 504)"),
    ((502, ""), "gave up waiting (HTTP 502)"), ((520, ""), "gave up waiting (HTTP 520)"),
    ((524, "<html>"), "gave up waiting (HTTP 524)")])
def test_a_backup_cut_off_is_looked_for_by_the_next_run(server, tmp_path, answer, cause):
    server.create_answer = answer
    driver = app(server)
    assert cause in refused(driver.backup, str(tmp_path))
    assert driver.late_copy == {"before": [f"{OWN}.audiobookshelf"]}
    assert {entry["id"] for entry in driver.copies_now()} == {OWN, ID}


def test_a_backup_waits_up_to_an_hour(server, monkeypatch):
    waits = []
    server.backups.clear()
    real = requests.Session.send
    monkeypatch.setattr(requests.Session, "send", lambda self, request, **kwargs: (
        waits.append((request.method, kwargs["timeout"])), real(self, request, **kwargs))[1])
    app(server)._make_backup({})
    assert waits == [("POST", (60, 3600))]


def test_audiobookshelf_that_never_got_the_request_leaves_nothing_to_look_for(tmp_path):
    driver = AudiobookshelfApp("http://127.0.0.1:9", KEY)
    with pytest.raises(requests.ConnectionError):
        driver._make_backup({})
    assert not hasattr(driver, "late_copy")


@pytest.mark.parametrize("data, problem", [
    (b"<html>Sign in</html>", "damaged or not a zip"), (b"", "damaged or not a zip")])
def test_a_download_that_isnt_a_backup_is_refused(server, tmp_path, data, problem):
    server.download_answer = (200, data)
    driver = app(server)
    assert problem in refused(driver.backup, str(tmp_path))
    assert driver.made_copy["id"] == ID


# Its copy in Audiobookshelf (#304) --------------------------------------

def _made(server, tmp_path):
    server.keep = 9
    driver = app(server)
    driver.backup(str(tmp_path / "work"))
    return driver


def test_the_copy_is_deleted_once_the_backup_is_confirmed_good(server, tmp_path, monkeypatch):
    monkeypatch.setattr(config_store, "CONFIG_PATH", str(tmp_path / "config.json"))
    driver = _made(server, tmp_path)
    assert driver.copy_present(driver.made_copy)
    app_copies.confirmed(driver, "audiobookshelf", "Audiobookshelf", driver.made_copy, str)
    assert server.names() == [f"{OWN}.audiobookshelf"] and app_copies.kept("audiobookshelf") is None


def test_one_copy_stays_after_a_failed_run_until_one_works(server, tmp_path, monkeypatch):
    monkeypatch.setattr(config_store, "CONFIG_PATH", str(tmp_path / "config.json"))
    first = _made(server, tmp_path)
    app_copies.failed(first, "audiobookshelf", "Audiobookshelf", first.made_copy, True, str)
    assert app_copies.kept("audiobookshelf")["copy"] == first.made_copy and len(server.backups) == 2
    second = _made(server, tmp_path)
    app_copies.confirmed(second, "audiobookshelf", "Audiobookshelf", second.made_copy, str)
    assert server.names() == [f"{OWN}.audiobookshelf"]


def test_a_backup_audiobookshelf_made_over_the_copy_since_is_never_deleted(server, tmp_path):
    driver = _made(server, tmp_path)
    own = server.add(ID, server.now + 5000)
    assert not driver.copy_present(driver.made_copy)
    assert "no longer lists 2026-12-22T0300.audiobookshelf as Backuparr's backup" in refused(driver.delete_copy, driver.made_copy)
    assert own in server.backups


def test_a_delete_audiobookshelf_couldnt_do_isnt_taken_for_done(server, tmp_path):
    """Its DELETE answers 200 with the list whatever happened."""
    driver = _made(server, tmp_path)
    server.delete_fails = True
    assert "couldn't delete it: see its log" in refused(driver.delete_copy, driver.made_copy)


# The backup file --------------------------------------------------------

def test_details_gives_the_id_time_and_version(tmp_path):
    path = make_backup(tmp_path / "a.zip", version="2.26.0")
    assert read_details(path) == {"id": ID, "created": CREATED, "version": "2.26.0"}
    assert manifest_backfill.read_version("audiobookshelf", path) == "2.26.0"


@pytest.mark.parametrize("text", [
    b"", b"2026-12-22T0300\nsqlite\n1797908400123", details(backup_id="../../etc/x"), details(created="soon"),
    details(version=""), details(version="latest"), details(version="3.0.1 <b>"),
    details(created="9" * 5000), details() + b"\n" + b"x" * (1024 * 1024)])
def test_details_audiobookshelf_wouldnt_write_are_refused(tmp_path, text):
    path = make_backup(tmp_path / "a.zip", members={"details": text})
    assert "details in the backup isn't what Audiobookshelf writes" in refused(read_details, path)
    assert manifest_backfill.read_version("audiobookshelf", path) is None


@pytest.mark.archive_check
@pytest.mark.parametrize("members, problem", [
    ({"details": None}, "details is missing from it"), ({"absdatabase.sqlite": None}, "absdatabase.sqlite is missing from it"),
    ({"absdatabase.sqlite": database()[:5000]}, "absdatabase.sqlite in it failed SQLite's quick check")])
def test_the_upload_check_needs_the_database_and_details(tmp_path, members, problem):
    path = make_backup(tmp_path / "a.zip", members=members)
    with pytest.raises(archive_check.ArchiveCheckError, match=problem):
        archive_check.check("audiobookshelf", path, own_file=True)


@pytest.mark.archive_check
def test_the_upload_check_finds_a_damaged_file(tmp_path):
    path = make_backup(tmp_path / "a.zip")
    data = bytearray((tmp_path / "a.zip").read_bytes())
    data[len(data) // 3] ^= 0xFF
    (tmp_path / "a.zip").write_bytes(data)
    with pytest.raises(archive_check.ArchiveCheckError, match="damaged"):
        archive_check.check("audiobookshelf", path, own_file=True)


# Restore ----------------------------------------------------------------

def token_with(key_id):
    """An API key as Audiobookshelf signs it, naming key_id."""
    payload = base64.urlsafe_b64encode(json.dumps({"keyId": key_id, "type": "api"}).encode()).decode().rstrip("=")
    return f"eyJhbGciOiJIUzI1NiJ9.{payload}.signature"


def _backup(tmp_path, **kwargs):
    return make_backup(tmp_path / "restore.zip", **kwargs)


def test_a_restore_uploads_the_backup_then_applies_it_and_checks_the_cards_key(server, tmp_path):
    path = _backup(tmp_path)
    result = app(server).restore_from_file(path, card_key=KEY)
    assert result == {"uploaded": f"{ID}.audiobookshelf", "key_ok": True, "key_lost": False}
    with open(path, "rb") as f:
        assert server.uploads == [(f"{ID}.audiobookshelf", f.read())]
    assert server.applied == [ID]
    # The uploaded copy stays in Audiobookshelf's own backups (#284).
    assert f"{ID}.audiobookshelf" in server.names() and not calls(server, "DELETE", f"/{ID}")
    assert restore_actions.restore_message("audiobookshelf-family", result) == (
        "audiobookshelf-family restore complete, Audiobookshelf has the backup's data")


def test_a_one_off_key_restores_and_the_cards_key_is_only_checked(server, tmp_path):
    """Onto a new install at the card's URL: its keys aren't loaded until
    Audiobookshelf restarts."""
    server.keys = {ONE_OFF: True}
    result = app(server, ONE_OFF).restore_from_file(_backup(tmp_path), card_key=KEY)
    assert result["key_ok"] is False and server.applied == [ID]
    assert [sent[:2] for sent in server.sent if sent[2] == f"Bearer {KEY}"] == [("GET", "/api/backups")]
    assert server.sent[-1] == ("GET", "/api/backups", f"Bearer {KEY}")


def test_a_restore_to_another_url_never_sends_the_cards_key(server, tmp_path):
    result = app(server, ONE_OFF).restore_from_file(_backup(tmp_path), card_key=None)
    assert result["key_ok"] is None and server.applied == [ID]
    assert {key for _method, _path, key in server.sent} == {f"Bearer {ONE_OFF}"}


def _run(server, tmp_path, **options):
    return restore_actions.restore_app("audiobookshelf", {"url": server.url, "api_key": ONE_OFF}, str(tmp_path),
                                       _backup(tmp_path), **options)


def test_the_finished_message_asks_for_a_restart_when_the_key_doesnt_work(server, tmp_path):
    server.keys_after_apply = {ONE_OFF: True}
    result = _run(server, tmp_path, card_key=KEY)
    assert result["attention"] is True
    message = restore_actions.restore_message("audiobookshelf", result)
    assert message == f"audiobookshelf restore complete. {RESTART}"


def test_the_finished_message_for_another_url_asks_for_a_restart_there(server, tmp_path):
    result = _run(server, tmp_path, card_key=None)
    assert result["attention"] is True
    assert "Restart the restored Audiobookshelf" in restore_actions.restore_message("audiobookshelf", result)


def test_a_restore_that_worked_needs_no_attention(server, tmp_path):
    assert _run(server, tmp_path, card_key=KEY)["attention"] is False


def test_an_audiobookshelf_gone_after_the_restore_counts_as_a_key_that_doesnt_work(server, tmp_path, monkeypatch):
    driver = app(server)
    real = driver._apply
    monkeypatch.setattr(driver, "_apply", lambda backup_id: (real(backup_id), setattr(driver, "url", "http://127.0.0.1:9")))
    assert driver.restore_from_file(_backup(tmp_path), card_key=KEY)["key_ok"] is False


@pytest.mark.parametrize("key", ["pasted-with-an-ellipsis\u2026", token_with(10 ** 30)])
def test_a_saved_key_that_cant_be_sent_or_read_never_fails_a_restore_that_worked(server, tmp_path, caplog, key):
    result = app(server, ONE_OFF).restore_from_file(_backup(tmp_path), card_key=key)
    assert server.applied == [ID] and (result["key_ok"], result["key_lost"]) == (False, False)
    assert "couldn't check the saved API key" in caplog.text and key not in caplog.text


def test_another_backup_of_the_same_minute_is_never_replaced(server, tmp_path):
    """An upload takes the place of a listed backup with its id, whichever
    install made it."""
    own = server.add(ID, CREATED + 7)
    text = refused(app(server).restore_from_file, _backup(tmp_path), card_key=KEY)
    assert f"has another backup named {ID}.audiobookshelf" in text and "nothing was restored" in text
    assert own in server.backups and not server.uploads and not server.applied


def test_a_renamed_backup_with_the_same_file_name_is_never_replaced(server, tmp_path):
    """Audiobookshelf writes the upload over a file of its name before it
    reads the id in it."""
    own = server.add("2026-11-01T0130", CREATED - 4400000000)
    own["name"] = f"{ID}.audiobookshelf"
    text = refused(app(server).restore_from_file, _backup(tmp_path), card_key=KEY)
    assert f"has another backup named {ID}.audiobookshelf" in text and "nothing was restored" in text
    assert not server.uploads and not server.applied


def test_a_backup_with_the_same_id_in_a_renamed_file_is_never_replaced(server, tmp_path):
    """Audiobookshelf's list keeps one backup per id, whatever its file is
    called: the upload would take this one's place there."""
    own = server.add(ID, CREATED + 7)
    own["name"] = "before-the-upgrade.audiobookshelf"
    text = refused(app(server).restore_from_file, _backup(tmp_path), card_key=KEY)
    assert "has another backup" in text and "nothing was restored" in text
    assert own in server.backups and not server.uploads and not server.applied


@pytest.mark.parametrize("changes", [
    "DELETE FROM apiKeys", "UPDATE apiKeys SET isActive = 0", "UPDATE apiKeys SET userId = 'u3'",
    "UPDATE users SET isActive = 0 WHERE id = 'u2'", "DELETE FROM users WHERE id = 'u2'"])
def test_a_card_key_the_backup_doesnt_have_isnt_taken_for_a_working_one(server, tmp_path, changes):
    """Audiobookshelf keeps the keys it has used in memory, so one that isn't
    in the restored data still works, until it restarts."""
    path = _backup(tmp_path, members={"absdatabase.sqlite": database(changes)})
    result = restore_actions.restore_app("audiobookshelf", {"url": server.url, "api_key": KEY}, str(tmp_path), path,
                                         card_key=KEY)
    assert server.applied == [ID] and (result["key_ok"], result["key_lost"], result["attention"]) == (False, True, True)
    assert restore_actions.restore_message("audiobookshelf", result) == NEW_KEY
    assert [entry.name for entry in tmp_path.iterdir() if entry.name.startswith("database-")] == []


@pytest.mark.parametrize("key, changes", [(KEY, "DROP TABLE apiKeys"), ("not-a-token", ""), ("a.b.c", ""), ("a.W10.c", "")])
def test_a_key_that_cant_be_looked_for_is_tried_instead(server, tmp_path, key, changes):
    server.keys[key] = True
    path = _backup(tmp_path, members={"absdatabase.sqlite": database(changes)})
    result = app(server).restore_from_file(path, card_key=key)
    assert (result["key_ok"], result["key_lost"]) == (True, False)
    assert server.sent[-1] == ("GET", "/api/backups", f"Bearer {key}")


def test_the_same_backup_already_listed_is_restored(server, tmp_path):
    path = _backup(tmp_path)
    app(server).restore_from_file(path, card_key=KEY)
    app(server).restore_from_file(path, card_key=KEY)
    assert server.applied == [ID, ID] and server.names().count(f"{ID}.audiobookshelf") == 1


@pytest.mark.parametrize("answer, said", [
    ((400, "Failed to read backup file - backup might not be a valid .zip file"),
     "HTTP 400 (Failed to read backup file - backup might not be a valid .zip file), so nothing was restored"),
    ((500, "Failed to move backup file into backups directory"), "HTTP 500 (Failed to move backup file into backups "
                                                                 "directory), so nothing was restored"),
    ((413, "<html>413 Request Entity Too Large</html>"), "too large for a proxy in front of Audiobookshelf, so nothing "
                                                        "was restored"),
    ((401, "Unauthorized"), "the API key was refused"), ((403, "Forbidden"), "isn't an admin"),
    ((502, "<html>Bad Gateway</html>"), "HTTP 502, so nothing was restored"),
    (DROP, "couldn't send the backup to Audiobookshelf (ConnectionError), so nothing was restored")])
def test_a_refused_upload_restores_nothing_and_says_so(server, tmp_path, answer, said):
    server.upload_answer = answer
    text = refused(app(server).restore_from_file, _backup(tmp_path), card_key=KEY)
    assert said in text and "nothing was restored" in text
    assert server.applied == []


def test_an_upload_audiobookshelf_didnt_list_isnt_applied(server, tmp_path):
    """Its list has another backup, not the one it was sent."""
    server.upload_answer = (200, server.listing())
    text = refused(app(server).restore_from_file, _backup(tmp_path), card_key=KEY)
    assert "didn't list the backup it was sent, so nothing was restored" in text
    assert server.applied == []


@pytest.mark.parametrize("answer, said", [
    ((500, "Failed to extract sqlite db from backup"), "(Failed to extract sqlite db from backup)"),
    ((500, "Failed to overwrite sqlite db: EBUSY: resource busy or locked"), "(Failed to overwrite sqlite db: EBUSY"),
    ((500, "Invalid backup file. Does not include absdatabase.sqlite."), "(Invalid backup file."),
    ((404, "Not Found"), "(Not Found)")])
def test_a_restore_audiobookshelf_gave_up_before_it_changed_anything(server, tmp_path, answer, said):
    server.apply_answer = answer
    text = refused(app(server).restore_from_file, _backup(tmp_path), card_key=KEY)
    assert said in text and "so its data wasn't changed" in text


@pytest.mark.parametrize("answer, said", [
    (DROP, "the connection to Audiobookshelf dropped during the restore"), ((504, "<html>"), "gave up waiting (HTTP 504)"),
    ((500, "Internal Server Error"), "HTTP 500"), ((500, ""), "HTTP 500"), ((204, ""), "HTTP 204"),
    ((200, "<!DOCTYPE html><title>Sign in</title>"), "didn't say it restored the backup (HTTP 200)")])
def test_a_restore_that_stopped_partway_is_never_reported_as_done(server, tmp_path, answer, said):
    server.apply_answer = answer
    text = refused(app(server).restore_from_file, _backup(tmp_path), card_key=KEY)
    assert said in text
    assert "it may have its old data, the backup's or only part of it" in text and "nothing was restored" not in text.lower()


@pytest.mark.parametrize("answer", [(401, "Unauthorized"), (403, "Forbidden"), (301, "", {"Location": "https://abs.lab/"})])
def test_a_restore_refused_at_the_door_says_nothing_was_restored(server, tmp_path, answer):
    server.apply_answer = answer
    assert "Nothing was restored" in refused(app(server).restore_from_file, _backup(tmp_path), card_key=KEY)


def test_a_restore_that_never_reached_audiobookshelf_changed_nothing():
    text = refused(AudiobookshelfApp("http://127.0.0.1:9", KEY)._apply, ID)
    assert "couldn't reach Audiobookshelf (ConnectionError), so nothing was restored" in text


def test_a_restore_is_sent_once_and_waits_up_to_an_hour(server, tmp_path, monkeypatch):
    """Apply is a GET: it must never be tried again by itself."""
    waits = {}
    real = requests.Session.send

    def send(self, request, **kwargs):
        waits[request.path_url] = kwargs["timeout"]
        assert self.get_adapter(request.url).max_retries.total == 0
        return real(self, request, **kwargs)
    monkeypatch.setattr(requests.Session, "send", send)
    app(server).restore_from_file(_backup(tmp_path), card_key=KEY)
    assert waits["/api/backups/upload"] == waits[f"/api/backups/{ID}/apply"] == (60, 3600)
    assert server.applied == [ID]


def test_the_restore_tab_checks_the_key_given_for_this_restore(server):
    app(server, ONE_OFF).check_restore_target()
    assert "isn't an admin" in refused(app(server, READER).check_restore_target)
    # A new install doesn't know the card's key.
    assert "for a new install, make an admin user's key on it and enter that under Restore to a different target" in (
        refused(app(server, "made-elsewhere").check_restore_target))


@pytest.mark.version_check
def test_the_restore_tab_says_to_close_audiobookshelf_first(server, monkeypatch):
    from backups import manifest
    monkeypatch.setattr(manifest, "get", lambda app, file: {"app_version": "3.0.1", "backuparr_version": "3.5.0"})
    result = restore_version.check("audiobookshelf", "audiobookshelf_20261222_030000.zip.enc",
                                   {"url": server.url, "api_key": KEY})
    assert result["status"] == "match" and result["notices"] == [
        "Close Audiobookshelf's web pages and apps first: using it during the restore can stop it partway."]


# Registration -----------------------------------------------------------

def test_it_is_registered_as_an_always_encrypted_media_server():
    meta = app_meta("audiobookshelf")
    assert meta["label"] == "Audiobookshelf" and meta["category"] == "media-servers"
    assert always_encrypted("audiobookshelf") and meta["pins_certificate"] and meta["multi_instance"]
    assert restore_supported("audiobookshelf") and "audiobookshelf" in restore_actions.RESTORES
    assert backup.DRIVERS["audiobookshelf"] is AudiobookshelfApp
    warning = meta["restore_warning"]
    assert f"{warning['lead']} {warning['text']}" == (
        "Restore onto the same installation method and operating system: Audiobookshelf can't move a backup between them.")
    assert restore_version.recorded_only("audiobookshelf") and restore_version.recorded_only("audiobookshelf-family")
    assert not restore_version.stopped_for_restore("audiobookshelf", "audiobookshelf_20261222_030000.zip.enc")
    assert audiobookshelf.MIN_VERSION == (2, 26, 0)


@pytest.mark.version_check
def test_a_backup_without_its_record_isnt_restored(monkeypatch):
    from backups import manifest
    monkeypatch.setattr(manifest, "get", lambda app, file: None)
    monkeypatch.setattr(restore_version, "installed_version", lambda *a: pytest.fail("Audiobookshelf was asked"))
    with pytest.raises(restore_version.BackupRefused, match="restore it by hand in Audiobookshelf"):
        restore_version.check("audiobookshelf", "audiobookshelf_20261222_030000.zip.enc", {"url": "http://abs"})


@pytest.mark.version_check
@pytest.mark.parametrize("installed, made_with", [("3.0.1", "2.39.0"), ("2.39.0", "3.0.1")])
def test_a_backup_from_an_older_or_newer_version_is_refused(server, monkeypatch, installed, made_with):
    from backups import manifest
    server.version = installed
    monkeypatch.setattr(manifest, "get", lambda app, file: {"app_version": made_with, "backuparr_version": "3.5.0"})
    with pytest.raises(restore_version.RestoreVersionError, match=f"Install Audiobookshelf {made_with}, then restore"):
        restore_version.check("audiobookshelf", "audiobookshelf_20261222_030000.zip.enc", {"url": server.url, "api_key": KEY})
