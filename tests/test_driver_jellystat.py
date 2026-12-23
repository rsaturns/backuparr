"""Jellystat (#291): the driver against a fake Jellystat on localhost that
answers as 2.0.0 and 2.0.3 did in the lab: one queue for every task, each
followed through its log; a restored backup's own log left without a result;
every open log marked failed when a restore adds a media server."""
import json
import logging
import re
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import pytest
import requests
from jellystat_backup import make_backup

from apps import cert_pin, jellystat
from apps.jellystat import JellystatApp, JellystatError, check_backup
from apps.servarr import SameHostSession
from backups import app_copies, archive_check, backup, restore_actions, restore_version
from core import config_store
from core.config_store import always_encrypted, app_meta, restore_supported

KEY, VIEW, ONE_OFF = "js_admin", "js_readonly", "js_oneoff"
OWN = "jellystat-backup-20261222013000000.bac"  # Jellystat's own, from its schedule
DROP = "drop"  # closes the connection without an answer
START = datetime(2026, 12, 22, 3, 0, tzinfo=timezone.utc)
TASKS = "Settings > Background Tasks in Jellystat"
EXPORTED = ["Activity Table Exported Successfully", "Backup Task Complete"]


@pytest.fixture(autouse=True)
def quick(monkeypatch):
    for name, seconds in (("_POLL_S", 0.002), ("_GRACE_S", 0.06), ("_MARKED_S", 0.12), ("_DELETE_S", 0.02), ("_QUEUE_WAIT_S", 5), ("_RUN_WAIT_S", 5), ("_UNSURE_WAIT_S", 0.05)):
        monkeypatch.setattr(jellystat, name, seconds)


class FakeJellystat:
    """Each read of the task logs moves the running task one step on, so a
    task lasts as many polls as its generator has steps."""

    def __init__(self, tmp_path):
        self.tmp_path = tmp_path
        self.sent = []  # (method, path, query, x-api-token)
        self.info = None  # forces /System/Info's (status, body)
        self.version, self.state = "2.0.3.0", "Configured"
        self.v1 = None
        self.keys = {KEY: True, ONE_OFF: True, VIEW: False}  # key: full admin
        self.accounts = [{"id": "u1", "username": "admin", "password": ""}]
        self.now = START
        self.logs = []
        self.files = {OWN: b"own"}
        self.log("Backup", ["Starting backup task", f"Creating Backup: /app/backups/{OWN}", *EXPORTED], True)
        self.queue, self.running = [], None
        self.backup_task, self.restore_task = self.make_backup, self.restore
        self.answers = {}  # path: a forced answer
        self.act_anyway = True  # a lost answer's task still goes in the queue
        self.uploads = []
        self.redirect = None
        self.data = open(make_backup(tmp_path / "made.bac"), "rb").read()

    def log(self, task, messages=(), success=None):
        self.now += timedelta(seconds=1)
        entry = {"id": f"log-{len(self.logs)}", "serverId": None, "task": task, "dateCreated":
                 self.now.isoformat(timespec="microseconds").replace("+00:00", "Z"), "duration": 0, "messages": list(messages),
                 "success": success}
        self.logs.append(entry)
        return entry

    def make_backup(self):
        entry = self.log("Backup")
        yield
        name = f"jellystat-backup-{self.now:%Y%m%d%H%M%S}000.bac"
        self.files[name] = self.data
        for old in sorted(name for name in self.files if name.startswith("jellystat-backup-"))[:-5]:
            del self.files[old]
        entry.update(messages=["Starting backup task", f"Creating Backup: /app/backups/{name}", *EXPORTED], success=True)

    def restore(self, name):
        entry, opened = self.log("Restore"), name in self.files
        yield
        entry["messages"] = ["Starting restore task", f"File: {name}"]
        yield
        if not opened:
            entry.update(messages=[*entry["messages"], "Error during restore, rolling back changes: SQLite Error 1: 'no such "
                                                       "table: LocalUsers'."], success=False)
            return
        entry.update(messages=[*entry["messages"], "Logs Table Restored Successfully", "Restore Task Complete"], success=True)

    def tick(self):
        if self.running is None and self.queue:
            self.running = self.queue.pop(0)
        if self.running is not None and next(self.running, "done") == "done":
            self.running = None

    def handle(self, method, path, query, key, body):
        self.sent.append((method, path, query, key))
        if self.redirect:
            return 301, "", {"Location": self.redirect + path}
        if path == "/System/Info":
            return self.info or (200, {"state": self.state, "version": self.version, "uiTag": "8ca8911"})
        if path == "/auth/isConfigured":
            return self.v1 or (404, "")
        if key not in self.keys:
            return 401, ""
        if not self.keys[key]:
            return 403, ""
        forced = self.answers.get(path if method != "DELETE" else "DELETE")
        if forced and path not in ("/Tasks/StartTask", "/Tasks/RestoreTask"):
            return forced
        if path == "/Api/LocalUsers":
            return 200, {"count": len(self.accounts), "data": self.accounts}
        if path == "/Api/Backups" and method == "GET":
            return 200, [{"fileName": name, "date": "2026-12-22T03:00:00+00:00", "size": len(data)}
                         for name, data in sorted(self.files.items(), reverse=True)]
        if path == "/Api/Backups":
            return (200, "") if self.files.pop(query["FileName"], None) is not None else (404, "Backup file not found")
        if path == "/Api/Logs":
            self.tick()
            task = query["filter"].removeprefix("task=")
            found = sorted((log for log in self.logs if log["task"] == task), key=lambda log: log["dateCreated"], reverse=True)
            return 200, {"count": len(found), "data": found[:int(query["pageSize"])]}
        if path == "/Tasks/StartTask":
            if not query.get("ServerId"):
                return 400, {"errors": {"ServerId": ["The ServerId field is required."]}}
            if not forced or self.act_anyway:
                self.queue.append(self.backup_task())
            return forced or (200, "")
        if path == "/Tasks/RestoreTask":
            if query["FileName"] not in self.files:
                return 404, "Backup file not found"
            if not forced or self.act_anyway:
                self.queue.append(self.restore_task(query["FileName"]))
            return forced or (200, "")
        if path == "/Tasks/DownloadBackup":
            data = self.files.get(query["FileName"])
            return (200, data) if data is not None else (404, "Backup file not found")
        if path == "/Tasks/UploadBackup":
            name = re.search(rb'name="file"; filename="([^"]+)"', body).group(1).decode()
            self.files[name] = body.partition(b"\r\n\r\n")[2].rpartition(b"\r\n--")[0]
            self.uploads.append((name, self.files[name]))
            return 200, {"fileName": name, "filePath": f"/app/backups/{name}"}
        return 404, ""


@pytest.fixture
def server(tmp_path):
    fake = FakeJellystat(tmp_path)

    class Handler(BaseHTTPRequestHandler):
        def answer(self):
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            url = urlsplit(self.path)
            query = {name: values[0] for name, values in parse_qs(url.query).items()}
            answer = fake.handle(self.command, url.path, query, self.headers.get("x-api-token"), body)
            if answer == DROP:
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


def app(server, key=KEY, **extra):
    return JellystatApp(server.url + "/", key, **extra)


def refused(call, *args, **kwargs):
    """The error's text: always the app's own, and never with the URL or a key."""
    with pytest.raises(JellystatError) as error:
        call(*args, **kwargs)
    text = str(error.value)
    assert text.startswith("jellystat: ") and "127.0.0.1" not in text and "js_" not in text
    return text


def calls(server, path, method="GET"):
    return [sent for sent in server.sent if sent[:2] == (method, path)]


def uploads_left(server):
    return [name for name in server.files if not name.startswith("jellystat-backup-")]


# Test connection --------------------------------------------------------

def test_connection_reads_the_version_and_checks_the_key_changing_nothing(server):
    assert app(server).test_connection() == (
        "jellystat 2.0.3 reachable, the API key has full admin access, 1 backup in Jellystat")
    # /System/Info is public: the key isn't sent there.
    assert [sent[:2] + sent[3:] for sent in server.sent] == [("GET", "/System/Info", None), ("GET", "/Api/Backups", KEY)]


@pytest.mark.parametrize("raw, shown", [("2.0.0.0", "2.0.0"), ("2.0.3.0", "2.0.3"), ("2.10.0.0", "2.10.0"), ("2.0.3.1", "2.0.3.1"),
                                        ("2.1.0", "2.1.0"), ("3.0.0.0", "3.0.0")])
def test_the_version_is_the_releases_own(server, raw, shown):
    server.version = raw
    assert app(server).app_version() == shown


@pytest.mark.parametrize("state", ["Unconfigured", "FirstUserCreated"])
def test_a_jellystat_that_isnt_set_up_is_told_so_before_the_key_is_sent(server, tmp_path, state):
    server.state = state
    for call in (app(server).test_connection, app(server).check_restore_target, lambda: app(server).backup(str(tmp_path)),
                 lambda: app(server).restore_from_file(make_backup(tmp_path / "b.bac"))):
        assert "Jellystat isn't set up yet - finish its setup first" in refused(call)
    assert all(key is None for *_rest, key in server.sent)


def test_jellystat_1_is_told_to_move_to_2_and_never_gets_the_key(server):
    server.info = (200, "<!DOCTYPE html><html></html>")
    server.v1 = (200, {"state": 0, "version": "1.1.12"})
    with pytest.raises(JellystatError, match="this is Jellystat 1.1.12, and Backuparr needs Jellystat 2") as error:
        app(server).test_connection()
    assert error.value.refusal is True
    assert [sent[1] for sent in server.sent] == ["/System/Info", "/auth/isConfigured"]
    assert all(key is None for *_rest, key in server.sent)


@pytest.mark.parametrize("info", [
    (404, "<!DOCTYPE html>"), (200, "<!DOCTYPE html><title>Sign in</title>"), (200, {"status": "ok"}), (200, ["list"]),
    (200, {"version": "2.0.3.0"}), (200, {"state": "Configured", "version": 2}), (200, {"state": "Configured", "version": "9" * 5000})])
def test_a_url_without_jellystat_is_refused_before_the_key_is_sent(server, info):
    server.info = info
    assert "no Jellystat at this URL" in refused(app(server).test_connection)
    assert all(key is None for *_rest, key in server.sent)


def test_a_wrong_key_and_a_read_only_one(server):
    assert "the API key was refused - check it, or make a new one with Full admin access" in refused(
        app(server, "x").test_connection)
    with pytest.raises(JellystatError, match="the API key is read-only - make one with Full admin access") as error:
        app(server, VIEW).test_connection()
    assert error.value.refusal is True


def test_the_restore_check_tells_a_new_install_to_use_a_key_of_its_own(server):
    app(server).check_restore_target()
    assert "for a new install, make a key with Full admin access on it" in refused(app(server, "x").check_restore_target)
    assert "read-only" in refused(app(server, VIEW).check_restore_target)


def test_a_redirect_is_never_followed(server):
    server.redirect = server.url + "/elsewhere"
    for call in (app(server).test_connection, app(server).copies_now, lambda: app(server)._make_backup([])):
        assert "this URL redirects to another address" in refused(call)
    assert len(server.sent) == 3


def test_every_request_goes_through_the_session_that_keeps_the_key_on_its_host(server):
    assert isinstance(app(server).session, SameHostSession)


def test_its_certificate_is_pinned():
    driver = JellystatApp("https://js.lab", KEY, trusted_cert={"sha256": "a" * 64, "subject": "js", "not_after": ""})
    adapter = driver.session.get_adapter("https://js.lab/System/Info")
    assert isinstance(adapter, cert_pin.PinnedAdapter) and adapter.trusted["sha256"] == "a" * 64
    assert "Jellystat's certificate isn't trusted" in str(cert_pin.CertificateUntrusted("jellystat", None))


# Backup -----------------------------------------------------------------

@pytest.mark.archive_check
def test_a_backup_is_jellystats_own_file_with_its_version_and_its_copy_noted(server, tmp_path):
    driver = app(server)
    path = driver.backup(str(tmp_path / "work"))
    name = max(server.files)
    with open(path, "rb") as f:
        assert f.read() == server.files[name]
    assert name != OWN and backup.archive_suffix(path) == ".bac"
    archive_check.check("jellystat-family", path, own_file=True)
    assert driver.made_copy == {"name": name, "size": len(server.data)}
    # The version recorded is the one that made it, without asking again.
    server.version, asked = "9.9.9.0", len(server.sent)
    assert driver.app_version() == "2.0.3" and len(server.sent) == asked


def test_a_backup_is_asked_for_once_and_with_a_server_id(server, tmp_path):
    """Without one, StartTask answers 400, though it isn't used."""
    app(server).backup(str(tmp_path))
    [(_method, _path, query, _key)] = calls(server, "/Tasks/StartTask")
    assert query["Task"] == "Backup" and query["ServerId"]


def test_a_restored_backups_unfinished_log_never_blocks_the_next_backup(server, tmp_path):
    """A restore puts back the backup's own log as it was exported: without a
    result, though nothing runs (seen on 2.0.0 and 2.0.3)."""
    server.logs[-1].update(success=None, messages=[])
    driver = app(server)
    driver.backup(str(tmp_path))
    assert driver.made_copy["name"] != OWN


def _idle(server, steps):
    """Another task holds the queue for that many polls."""
    def task():
        for _ in range(steps):
            yield
    server.queue.append(task())


def test_a_backup_waits_behind_the_tasks_already_queued(server, tmp_path):
    _idle(server, 20)
    driver = app(server)
    driver.backup(str(tmp_path))
    assert driver.made_copy["name"] in server.files


def test_jellystats_own_backup_already_queued_is_taken_and_the_other_stays(server, tmp_path):
    server.queue.append(server.make_backup())
    driver = app(server)
    driver.backup(str(tmp_path))
    first = driver.made_copy["name"]
    while server.queue or server.running:
        server.tick()
    driver.delete_copy(driver.made_copy)
    assert first not in server.files and len(server.files) == 2  # Jellystat's old one, and the one asked for


def test_a_backup_someone_asks_for_as_this_one_ends_is_never_taken(server, tmp_path):
    real = server.make_backup

    def then_theirs():
        yield from real()
        theirs = server.log("Backup")
        for _ in range(5):
            yield
        server.files["jellystat-backup-20261222040000000.bac"] = b"theirs"
        theirs.update(messages=["Creating Backup: /app/backups/jellystat-backup-20261222040000000.bac"], success=True)
    server.backup_task = then_theirs
    driver = app(server)
    driver.backup(str(tmp_path))
    assert driver.made_copy == {"name": "jellystat-backup-20261222030002000.bac", "size": len(server.data)}


def test_old_logs_a_restore_brought_in_meanwhile_arent_this_runs_backup(server, tmp_path):
    real = server.make_backup

    def after_a_restore():
        old = server.log("Backup", [f"Creating Backup: /app/backups/{OWN}", *EXPORTED], True)
        old["dateCreated"] = "2026-12-01T03:00:00.5Z"
        # And that backup's own log, which never gets a result.
        server.log("Backup")["dateCreated"] = "2026-12-01T04:00:00Z"
        yield
        yield
        yield from real()
    server.backup_task = after_a_restore
    driver = app(server)
    driver.backup(str(tmp_path))
    assert driver.made_copy["name"] != OWN


def test_an_earlier_failed_backup_isnt_taken_for_this_one(server, tmp_path):
    server.log("Backup", ["Starting backup task", "Error during backup: disk full."], False)
    _idle(server, 5)
    driver = app(server)
    driver.backup(str(tmp_path))
    assert driver.made_copy["name"] in server.files


def test_a_log_dated_in_the_future_never_hides_the_new_one(server, tmp_path):
    """From when a clock was wrong, or with a restore from another machine."""
    server.logs[0]["dateCreated"] = "2027-01-22T03:00:00Z"
    driver = app(server)
    driver.backup(str(tmp_path))
    assert driver.made_copy["name"] in server.files


def test_a_windows_path_in_the_log_names_the_backup_too(server, tmp_path):
    def on_windows():
        entry = server.log("Backup")
        yield
        name = "jellystat-backup-20261222030100123.bac"
        server.files[name] = server.data
        entry.update(messages=[f"Creating Backup: C:\\Program Files\\Jellystat\\backups\\{name}"], success=True)
    server.backup_task = on_windows
    driver = app(server)
    driver.backup(str(tmp_path))
    assert driver.made_copy["name"] == "jellystat-backup-20261222030100123.bac"


def test_the_backup_jellystat_deletes_for_this_one_is_named(server, tmp_path, caplog):
    for day in range(18, 22):
        server.files[f"jellystat-backup-202612{day}013000000.bac"] = b"own"
    with caplog.at_level(logging.INFO, logger="backuparr"):
        app(server).backup(str(tmp_path))
    assert "keeps its newest 5 backups, so it deleted jellystat-backup-20261218013000000.bac to make room" in caplog.text


def _failing(server, messages, success=False):
    def task():
        entry = server.log("Backup")
        yield
        entry.update(messages=messages, success=success)
    return task


@pytest.mark.parametrize("message, reason", [
    ("Error during backup: could not create the backup file in '/app/backups'.", "could not create the backup file in '/app/backups'"),
    ("Backup task has been cancelled", "Backup task has been cancelled")])
def test_a_failed_backup_gives_jellystats_reason_and_names_its_log(server, tmp_path, message, reason):
    server.backup_task = _failing(server, ["Starting backup task", message, "Could not delete the incomplete backup x: y"])
    driver = app(server)
    assert refused(driver.backup, str(tmp_path)) == (
        f"jellystat: Jellystat couldn't make a backup ({reason}): see its task log ({TASKS})")
    assert not hasattr(driver, "made_copy") and not hasattr(driver, "late_copy")


def test_a_failure_is_reported_beside_a_log_that_never_ends(server, tmp_path):
    """One a restore brought in meanwhile, from that backup itself."""
    def task():
        server.log("Backup")["dateCreated"] = "2026-12-01T04:00:00Z"
        yield
        yield from _failing(server, ["Error during backup: disk full."])()
    server.backup_task = task
    assert "Jellystat couldn't make a backup (disk full)" in refused(app(server).backup, str(tmp_path))


def test_a_backup_marked_failed_while_it_runs_still_counts_once_it_ends_well(server, tmp_path):
    """Adding a media server, or saving its schedule, marks every open log."""
    def marked():
        entry = server.log("Backup")
        yield
        entry["success"] = False
        yield
        yield from server.make_backup()
        entry.update(server.logs.pop(), id=entry["id"])
    server.backup_task = marked
    driver = app(server)
    driver.backup(str(tmp_path))
    assert driver.made_copy["name"] in server.files


def test_a_backup_marked_failed_isnt_cut_off_while_its_log_goes_on(server, tmp_path):
    def marked():
        entry = server.log("Backup")
        entry["success"] = False
        for table in range(8):
            until = time.monotonic() + jellystat._MARKED_S / 3
            while time.monotonic() < until:
                yield
            entry["messages"].append(f"Table {table} Exported Successfully")
        yield from server.make_backup()
        entry.update(server.logs.pop(), id=entry["id"])
    server.backup_task = marked
    driver = app(server)
    driver.backup(str(tmp_path))
    assert driver.made_copy["name"] in server.files


def test_being_marked_failed_now_and_then_never_adds_up(server, tmp_path):
    """Its next message puts the log right again."""
    def marked():
        entry = server.log("Backup")
        for success in (False, None) * 4:
            entry["success"] = success
            until = time.monotonic() + jellystat._MARKED_S / 2
            while time.monotonic() < until:
                yield
        yield from server.make_backup()
        entry.update(server.logs.pop(), id=entry["id"])
    server.backup_task = marked
    driver = app(server)
    driver.backup(str(tmp_path))
    assert driver.made_copy["name"] in server.files


def test_a_backup_cut_off_by_a_restart_fails_and_is_looked_for_by_the_next_run(server, tmp_path):
    server.backup_task = _failing(server, [])
    driver = app(server)
    assert "Jellystat's backup was cut off, as when Jellystat restarts: run it again" in refused(driver.backup, str(tmp_path))
    assert driver.late_copy == {"before": [OWN]}


def test_a_backup_that_never_starts_names_the_queue(server, tmp_path, monkeypatch):
    monkeypatch.setattr(jellystat, "_QUEUE_WAIT_S", 0.05)

    def stuck():
        while True:
            yield
    server.queue.append(stuck())
    driver = app(server)
    text = refused(driver.backup, str(tmp_path))
    assert "didn't start the backup" in text and "a sync with a media server that's offline" in text
    assert driver.late_copy == {"before": [OWN]}


def test_a_backup_that_never_ends(server, tmp_path, monkeypatch):
    monkeypatch.setattr(jellystat, "_RUN_WAIT_S", 0.05)

    def endless():
        server.log("Backup")
        while True:
            yield
    server.backup_task = endless
    driver = app(server)
    assert "Jellystat's backup was still running after" in refused(driver.backup, str(tmp_path))
    assert driver.late_copy == {"before": [OWN]}


def test_the_waits_are_an_hour_to_start_and_an_hour_to_end(monkeypatch):
    monkeypatch.undo()
    assert (jellystat._MARKED_S, jellystat._DELETE_S) == (900, 120)
    assert (jellystat._QUEUE_WAIT_S, jellystat._RUN_WAIT_S, jellystat._TRANSFER_S) == (3600, 3600, 3600)


@pytest.mark.parametrize("answer", [DROP, (502, "<html>"), (504, ""), (524, "")])
def test_a_lost_answer_isnt_a_lost_backup(server, tmp_path, answer):
    server.answers["/Tasks/StartTask"] = answer
    driver = app(server)
    driver.backup(str(tmp_path))
    assert driver.made_copy["name"] in server.files and len(calls(server, "/Tasks/StartTask")) == 1


def test_a_lost_answer_whose_backup_never_starts_fails_sooner(server, tmp_path):
    server.answers["/Tasks/StartTask"] = (502, "")
    server.act_anyway = False
    driver = app(server)
    started = time.monotonic()
    assert "the connection to Jellystat dropped while Backuparr asked for a backup" in refused(driver.backup, str(tmp_path))
    assert time.monotonic() - started < jellystat._QUEUE_WAIT_S / 2
    assert driver.late_copy == {"before": [OWN]}


def _blips(server, polls):
    """The task logs' next polls get no answer."""
    real, left = server.handle, [polls]

    def handle(method, path, query, key, body):
        if path == "/Api/Logs" and server.queue and left[0] != 0:
            left[0] -= 1
            return 503, ""
        return real(method, path, query, key, body)
    server.handle = handle


def test_a_few_polls_without_an_answer_are_ridden_out(server, tmp_path):
    _blips(server, 3)
    driver = app(server)
    driver.backup(str(tmp_path))
    assert driver.made_copy


def test_jellystat_that_stops_answering_fails_the_run(server, tmp_path):
    _blips(server, -1)
    driver = app(server)
    assert "Jellystat stopped answering while Backuparr waited for its backup" in refused(driver.backup, str(tmp_path))
    assert driver.late_copy == {"before": [OWN]}


def test_jellystat_that_never_got_the_request_leaves_nothing_to_look_for(server, tmp_path, monkeypatch):
    driver = app(server)
    real = driver._request

    def request(method, path, **kwargs):
        if path == "/Tasks/StartTask":
            driver.url = "http://127.0.0.1:9"
        return real(method, path, **kwargs)
    monkeypatch.setattr(driver, "_request", request)
    with pytest.raises(requests.ConnectionError):
        driver.backup(str(tmp_path))
    assert not hasattr(driver, "late_copy")


@pytest.mark.parametrize("messages, problem", [
    (["Backup Task Complete"], "doesn't name the backup it made"),
    (["Creating Backup: /app/backups/jellystat-backup-20261222030100999.bac"], "doesn't list jellystat-backup-20261222030100999.bac")])
def test_a_backup_that_cant_be_found_fails_the_run(server, tmp_path, messages, problem):
    server.backup_task = _failing(server, messages, success=True)
    driver = app(server)
    assert problem in refused(driver.backup, str(tmp_path))
    assert driver.late_copy == {"before": [OWN]}  # the next run names what's new since


def test_a_finished_backup_is_tracked_even_when_it_cant_be_listed(server, tmp_path):
    real = server.handle

    def handle(method, path, query, key, body):
        if path == "/Api/Backups" and len(server.files) > 1:
            return 502, ""
        return real(method, path, query, key, body)
    server.handle = handle
    driver = app(server)
    with pytest.raises(requests.HTTPError):
        driver.backup(str(tmp_path))
    server.handle = real
    assert driver.made_copy["name"] == max(server.files) != OWN and driver.copy_present(driver.made_copy)


def test_a_download_of_another_size_or_none_is_refused_with_the_copy_known(server, tmp_path):
    for answer, problem in (((200, b"SQLite"), "Jellystat sent 6 of"), ((404, "Backup file not found"),
                                                                       "(HTTP 404 (Backup file not found))")):
        server.answers["/Tasks/DownloadBackup"] = answer
        driver = app(server)
        assert problem in refused(driver.backup, str(tmp_path))
        assert driver.made_copy["name"] in server.files


def test_logs_that_arent_jellystats_fail_the_run(server, tmp_path):
    for body in ({"data": [{"id": "x"}]}, {"count": 0}, "<html>", {"data": [{"id": "x", "dateCreated": "soon", "messages": [],
                                                                            "success": None}]}):
        server.answers["/Api/Logs"] = (200, body)
        assert "the task logs didn't come back as expected" in refused(app(server).backup, str(tmp_path))
    assert not calls(server, "/Tasks/StartTask")


# Its copy in Jellystat (#304) -------------------------------------------

def test_the_copy_is_deleted_once_the_backup_is_confirmed_good(server, tmp_path, monkeypatch):
    monkeypatch.setattr(config_store, "CONFIG_PATH", str(tmp_path / "config.json"))
    driver = app(server)
    driver.backup(str(tmp_path))
    assert driver.copy_present(driver.made_copy)
    app_copies.confirmed(driver, "jellystat", "Jellystat", driver.made_copy, str)
    assert list(server.files) == [OWN] and app_copies.kept("jellystat") is None


def test_one_copy_stays_after_a_failed_run_until_one_works(server, tmp_path, monkeypatch):
    monkeypatch.setattr(config_store, "CONFIG_PATH", str(tmp_path / "config.json"))
    first, second = app(server), app(server)
    first.backup(str(tmp_path))
    app_copies.failed(first, "jellystat", "Jellystat", first.made_copy, True, str)
    assert app_copies.kept("jellystat")["copy"] == first.made_copy and len(server.files) == 2
    second.backup(str(tmp_path))
    app_copies.confirmed(second, "jellystat", "Jellystat", second.made_copy, str)
    assert list(server.files) == [OWN]


def test_a_copy_jellystat_no_longer_lists_as_it_was_is_never_deleted(server, tmp_path):
    driver = app(server)
    driver.backup(str(tmp_path))
    server.files[driver.made_copy["name"]] = b"changed"
    assert "as Backuparr's backup, so it's left as it is" in refused(driver.delete_copy, driver.made_copy)
    assert not calls(server, "/Api/Backups", "DELETE")


def test_a_delete_that_didnt_happen_isnt_taken_for_done(server, tmp_path):
    driver = app(server)
    driver.backup(str(tmp_path))
    for answer in ((200, ""), (500, "")):
        server.answers["DELETE"] = answer
        with pytest.raises((JellystatError, requests.HTTPError)):
            driver.delete_copy(driver.made_copy)
    server.answers["DELETE"] = (302, "", {"Location": "https://sso.lab/login"})
    assert "redirects to another address" in refused(driver.delete_copy, driver.made_copy)


# The backup file --------------------------------------------------------

@pytest.mark.archive_check
@pytest.mark.parametrize("damage, problem", [
    (lambda data: b"<html>Sign in</html>", "it isn't the SQLite file Jellystat makes"),
    (lambda data: b"", "it isn't the SQLite file Jellystat makes"),
    (lambda data: data[:len(data) // 2], "it can't be read as SQLite|integrity check"),
    (lambda data: data[:8192] + b"\xff" * 4096 + data[12288:], "it can't be read as SQLite|integrity check")])
def test_a_damaged_backup_fails_its_check(tmp_path, damage, problem):
    path = tmp_path / "b.bac"
    path.write_bytes(damage(open(make_backup(tmp_path / "good.bac", plays=500), "rb").read()))
    with pytest.raises(archive_check.ArchiveCheckError, match=f"jellystat: the backup failed its check.*({problem})"):
        archive_check.check("jellystat", str(path), own_file=True)


@pytest.mark.parametrize("table", jellystat.TABLES)
def test_a_backup_without_one_of_jellystats_tables_fails_its_check(tmp_path, table):
    path = make_backup(tmp_path / "b.bac", changes=f'DROP TABLE "{table}";')
    assert f"{table} missing from it" in refused(check_backup, path)


def test_an_index_that_doesnt_match_its_table_fails_the_check(tmp_path):
    """quick_check passes it, but Jellystat reads the rows back in index order."""
    path = make_backup(tmp_path / "b.bac", plays=5)
    db = sqlite3.connect(path)
    db.execute("CREATE INDEX extra ON Activity (Name)")
    db.execute("PRAGMA writable_schema=ON")
    db.execute("UPDATE sqlite_master SET sql = 'CREATE INDEX extra ON Activity (Client)' WHERE name = 'extra'")
    db.commit()
    db.close()
    assert "it failed SQLite's integrity check" in refused(check_backup, path)


# Restore ----------------------------------------------------------------

def test_a_restore_uploads_restores_once_and_deletes_its_upload(server, tmp_path):
    path = make_backup(tmp_path / "b.bac")
    assert app(server).restore_from_file(path, card_key=KEY) == {"key_ok": True, "keys_needed": None}
    [(name, data)] = server.uploads
    # Never named like Jellystat's own, which its cleanup counts and deletes.
    assert re.fullmatch(r"backuparr-restore-\d{14}-[0-9a-f]{6}\.bac", name) and data == open(path, "rb").read()
    assert [sent[2]["FileName"] for sent in calls(server, "/Tasks/RestoreTask")] == [name]
    assert list(server.files) == [OWN]


def test_a_new_install_with_an_account_of_the_same_name_is_refused_first(server, tmp_path):
    """Restored, both would be there, and only one could sign in."""
    server.accounts = [{"id": "other", "username": "admin"}, {"id": "u2", "username": "Admin"}]
    path = make_backup(tmp_path / "b.bac", accounts=[("u1", "admin"), ("u2", "viewer")])
    text = refused(app(server).restore_from_file, path)
    assert "Jellystat has its own account named admin, and so does the backup" in text and "nothing was restored" in text
    assert not server.uploads and not calls(server, "/Tasks/RestoreTask")


@pytest.mark.parametrize("accounts", [
    [{"id": "u1", "username": "admin"}],  # the same account
    [{"id": "u1", "username": "renamed since"}], [{"id": "new", "username": "someone"}],
    [{"id": "u2", "username": "admin"}, {"id": "u1", "username": "viewer"}]])  # swapped names, which the restore swaps back
def test_accounts_that_dont_end_up_with_one_name_twice_are_fine(server, tmp_path, accounts):
    server.accounts = accounts
    app(server).restore_from_file(make_backup(tmp_path / "b.bac", accounts=[("u1", "admin"), ("u2", "viewer")]))
    assert len(server.uploads) == 1


def test_media_servers_that_need_their_key_again_are_named(server, tmp_path):
    real = server.restore

    def restore(name):
        yield from real(name)
        server.logs[-1]["messages"].insert(3, "Backups don't include API keys. Re-enter the API key in Settings > Servers for: Attic, "
                                              "Beach {name}")
    server.restore_task = restore
    result = app(server).restore_from_file(make_backup(tmp_path / "b.bac"), card_key=KEY)
    assert result == {"key_ok": True, "keys_needed": "Attic, Beach {name}"}


def test_a_restore_that_adds_a_media_server_is_marked_failed_on_the_way(server, tmp_path):
    def restore(name):
        entry = server.log("Restore")
        yield
        entry.update(messages=[f"File: {name}", "Logs Table Restored Successfully"], success=False)
        yield
        yield
        entry.update(messages=[*entry["messages"], "Restore Task Complete"], success=True)
    server.restore_task = restore
    assert app(server).restore_from_file(make_backup(tmp_path / "b.bac"))["key_ok"] is None


def test_restore_logs_from_the_backup_itself_are_never_taken_for_this_one(server, tmp_path):
    """A new install gets the backup's old logs with the restore."""
    def restore(name):
        for n, (messages, success) in enumerate((([], False), ([], None), (["File: old.bac"], True))):
            server.log("Restore", messages, success)["dateCreated"] = f"2026-12-0{n + 1}T03:00:00Z"
        entry = server.log("Restore")
        until = time.monotonic() + 3 * jellystat._GRACE_S
        while time.monotonic() < until:
            yield
        entry.update(messages=[f"File: {name}", "Error during restore, rolling back changes: disk full."], success=False)
    server.restore_task = restore
    assert "Jellystat couldn't restore the backup (disk full) and undid it, so its data wasn't changed" in refused(
        app(server).restore_from_file, make_backup(tmp_path / "b.bac"))
    assert not uploads_left(server)


def test_someone_elses_restore_queued_first_isnt_taken_for_this_one(server, tmp_path):
    def theirs():
        yield  # it starts after this one was asked for
        entry = server.log("Restore", ["File: theirs.bac"])
        yield
        yield
        entry.update(messages=[*entry["messages"], "Error during restore, rolling back changes: disk full."], success=False)
    server.queue.append(theirs())
    assert app(server).restore_from_file(make_backup(tmp_path / "b.bac"), card_key=KEY)["key_ok"] is True


@pytest.mark.parametrize("answer, problem", [
    ((413, ""), "the backup is too large for a proxy in front of Jellystat, so nothing was restored"),
    ((400, "No file was uploaded"), "refused the backup with HTTP 400 (No file was uploaded), so nothing was restored"),
    ((500, "<html>"), "refused the backup with HTTP 500, so nothing was restored"),
    ((200, {}), "Jellystat didn't list the backup it was sent, so nothing was restored"),
    ((403, ""), "Full admin access (Settings > Integrations in Jellystat), so nothing was restored"),
    (DROP, "couldn't send the backup to Jellystat (ConnectionError), so nothing was restored")])
def test_a_refused_upload_restores_nothing(server, tmp_path, answer, problem):
    server.answers["/Tasks/UploadBackup"] = answer
    assert problem in refused(app(server).restore_from_file, make_backup(tmp_path / "b.bac"))
    assert not calls(server, "/Tasks/RestoreTask")


@pytest.mark.parametrize("answer", [(413, ""), DROP])
def test_a_backup_over_jellystats_limit_is_sent_and_its_refusal_named(server, tmp_path, monkeypatch, answer):
    monkeypatch.setattr(jellystat, "_UPLOAD_LIMIT", 1000)
    server.answers["/Tasks/UploadBackup"] = answer
    assert "the backup is over the 500 MB Jellystat takes, so nothing was restored" in refused(
        app(server).restore_from_file, make_backup(tmp_path / "b.bac"))
    assert calls(server, "/Tasks/UploadBackup", "POST")


def _stuck(server):
    def stuck():
        while True:
            yield
    server.queue.append(stuck())


def test_a_restore_that_never_starts_is_called_off(server, tmp_path, monkeypatch):
    monkeypatch.setattr(jellystat, "_QUEUE_WAIT_S", 0.05)
    _stuck(server)
    text = refused(app(server).restore_from_file, make_backup(tmp_path / "b.bac"))
    assert "didn't start the restore, so nothing was restored" in text and "media server that's offline" in text
    # Once the queue moves on, the restore finds no file and changes nothing.
    assert not uploads_left(server)
    server.running = None
    for _ in range(5):
        server.tick()
    assert server.logs[-1]["success"] is False and "no such table" in server.logs[-1]["messages"][-1]


def test_a_restore_that_cant_be_called_off_says_it_may_come_later(server, tmp_path, monkeypatch):
    monkeypatch.setattr(jellystat, "_QUEUE_WAIT_S", 0.05)
    _stuck(server)
    server.answers["DELETE"] = (500, "")
    text = refused(app(server).restore_from_file, make_backup(tmp_path / "b.bac"))
    assert "may still do so later: delete backuparr-restore-" in text


def _silent_after_asking(server, seconds=60):
    """No answers for so long once the restore was asked for."""
    real, asked = server.handle, []

    def handle(method, path, query, key, body):
        if asked and time.monotonic() < asked[0] + seconds:
            return 503, ""
        if path == "/Tasks/RestoreTask":
            asked.append(time.monotonic())
        return real(method, path, query, key, body)
    server.handle = handle


def test_a_queued_restore_isnt_forgotten_when_jellystat_goes_silent(server, tmp_path):
    """It would still run once the queue moves on, and can't be undone."""
    _stuck(server)
    _silent_after_asking(server)
    text = refused(app(server).restore_from_file, make_backup(tmp_path / "b.bac"))
    assert "hasn't started the restore, and may still do so later: delete backuparr-restore-" in text


def test_a_queued_restore_is_called_off_once_jellystat_answers_again(server, tmp_path, monkeypatch):
    monkeypatch.setattr(jellystat, "_UNSURE_WAIT_S", 5)
    _stuck(server)
    _silent_after_asking(server, seconds=4 * jellystat._GRACE_S)
    assert "didn't start the restore, so nothing was restored" in refused(
        app(server).restore_from_file, make_backup(tmp_path / "b.bac"))
    assert not uploads_left(server)


def test_a_restore_that_starts_as_its_called_off_is_followed_to_its_end(server, tmp_path, monkeypatch):
    monkeypatch.setattr(jellystat, "_QUEUE_WAIT_S", 0.05)
    _stuck(server)
    real = server.handle

    def handle(method, path, query, key, body):
        if method == "DELETE" and server.queue:
            server.running = server.queue.pop(0)
            server.tick()  # it has opened the file, which can go now
        return real(method, path, query, key, body)
    server.handle = handle
    assert app(server).restore_from_file(make_backup(tmp_path / "b.bac"), card_key=KEY)["key_ok"] is True


@pytest.mark.parametrize("answer", [DROP, (504, "")])
def test_a_restore_whose_answer_is_lost_is_still_followed_and_never_asked_for_twice(server, tmp_path, answer):
    server.answers["/Tasks/RestoreTask"] = answer
    app(server).restore_from_file(make_backup(tmp_path / "b.bac"))
    assert len(calls(server, "/Tasks/RestoreTask")) == 1 and not uploads_left(server)


def test_a_restore_jellystat_refuses_to_start(server, tmp_path):
    server.answers["/Tasks/RestoreTask"] = (500, "boom")
    server.act_anyway = False
    assert "Jellystat refused to start it (HTTP 500 (boom)), so nothing was restored" in refused(
        app(server).restore_from_file, make_backup(tmp_path / "b.bac"))
    assert not uploads_left(server)


def test_a_restore_cut_off_or_never_ending_says_it_cant_tell(server, tmp_path, monkeypatch):
    monkeypatch.setattr(jellystat, "_RUN_WAIT_S", 0.3)

    def cut_off(name):
        server.log("Restore")["success"] = False
        yield

    def endless(name):
        server.log("Restore", [f"File: {name}"])
        while True:
            yield
    for task, cause in ((cut_off, "was cut off, as when Jellystat restarts"), (endless, "was still running after")):
        server.restore_task, server.running = task, None
        text = refused(app(server).restore_from_file, make_backup(tmp_path / "b.bac"))
        assert cause in text and "can't tell whether the backup was restored" in text
        assert not uploads_left(server)


def test_jellystat_that_stops_answering_during_a_restore(server, tmp_path):
    real = server.handle

    def handle(method, path, query, key, body):
        started = any(log["task"] == "Restore" for log in server.logs)
        return (503, "") if started and path == "/Api/Logs" else real(method, path, query, key, body)

    server.handle = handle
    text = refused(app(server).restore_from_file, make_backup(tmp_path / "b.bac"))
    assert "Jellystat stopped answering during the restore, so Backuparr can't tell" in text
    assert len(calls(server, "/Api/Backups", "DELETE")) == 1  # it had started: nothing to call off


@pytest.mark.parametrize("answer", [(500, ""), (302, "", {"Location": "https://sso.lab/login"}), (200, "<html>Sign in</html>")])
def test_an_upload_that_isnt_really_deleted_is_named_and_the_restore_still_worked(server, tmp_path, caplog, answer):
    """A proxy's sign-in page isn't Jellystat's answer."""
    server.answers["DELETE"] = answer
    with caplog.at_level(logging.WARNING, logger="backuparr"):
        assert app(server).restore_from_file(make_backup(tmp_path / "b.bac"), card_key=KEY)["key_ok"] is True
    assert "couldn't delete backuparr-restore-" in caplog.text and uploads_left(server)


def test_an_upload_jellystat_still_has_open_is_deleted_a_little_later(server, tmp_path, monkeypatch, caplog):
    """As on Windows, which won't delete an open file."""
    monkeypatch.setattr(jellystat, "_DELETE_S", 5)
    real, busy = server.handle, [3]

    def handle(method, path, query, key, body):
        if method == "DELETE" and busy[0]:
            busy[0] -= 1
            return 500, ""
        return real(method, path, query, key, body)
    server.handle = handle
    app(server).restore_from_file(make_backup(tmp_path / "b.bac"))
    assert not uploads_left(server) and "couldn't delete" not in caplog.text


@pytest.mark.parametrize("card_key, works", [(KEY, True), ("js_revoked", False), ("js_bad\u2019", False), (None, None)])
def test_the_cards_key_is_checked_afterwards_and_never_fails_the_restore(server, tmp_path, card_key, works):
    result = app(server, ONE_OFF).restore_from_file(make_backup(tmp_path / "b.bac"), card_key=card_key)
    assert result["key_ok"] is works


@pytest.mark.parametrize("result, attention, text", [
    ({"key_ok": True, "keys_needed": None}, False, "jellystat restore complete, Jellystat has the backup's data"),
    ({"key_ok": None, "keys_needed": None}, False, "jellystat restore complete, Jellystat has the backup's data"),
    ({"key_ok": False, "keys_needed": None}, True, "the saved API key didn't work afterwards: run Test connection"),
    ({"key_ok": True, "keys_needed": "Attic, {x}"}, True,
     "enter the API key of these media servers in Jellystat again (Settings > Servers & Users): Attic, {x}")])
def test_what_the_restore_tab_says_afterwards(tmp_path, result, attention, text):
    class Driver:
        def restore_from_file(self, path, card_key=None):
            return result
    done = restore_actions.RESTORES["jellystat"].run(Driver(), str(tmp_path), "b.bac", {"card_key": KEY})
    assert done["attention"] is attention
    assert text in restore_actions.RESTORES["jellystat"].done(done).replace("{name}", "jellystat")


# The card ---------------------------------------------------------------

def test_the_card():
    meta = app_meta("jellystat")
    assert always_encrypted("jellystat") and restore_supported("jellystat") and meta["pins_certificate"] and meta["multi_instance"]
    assert restore_version.recorded_only("jellystat-family") and not restore_version.stopped_for_restore("jellystat", "x.bac")
    assert config_store.instance_type("jellystat-family") == "jellystat"
