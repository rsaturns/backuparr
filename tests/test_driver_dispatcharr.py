"""Dispatcharr (#292): the driver against a fake Dispatcharr API that keeps
its backups folder, background tasks, uploads and restores the way v0.34.1
does (apps/backups/ at 7448c4ad4e39)."""
import io
import json
import os
import re
import sqlite3
import stat
import time
import types
import zipfile

import pytest
import requests

from apps import base, dispatcharr, mounted, postgres
from apps.dispatcharr import DispatcharrApp, DispatcharrError
from backups import backup, restore_actions
from core.config_store import always_encrypted, app_meta, restore_supported

KEY = "dispatcharr-admin-key"
MINUTE = 1_000_000_020  # a whole minute since the epoch
OLD = "dispatcharr-backup-2026.12.09.03.00.01.zip"


def sqlite_db(tmp_path, rows=("channel 1",), name="db.sqlite3"):
    path = tmp_path / name
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE IF NOT EXISTS t (v TEXT)")
    db.executemany("INSERT INTO t VALUES (?)", [(row,) for row in rows])
    db.commit()
    db.close()
    data = path.read_bytes()
    path.unlink()
    return data


def dispatcharr_zip(database, kind="sqlite", fmt="dispatcharr-backup"):
    """A backup as Dispatcharr's services.create_backup() writes it."""
    name = "database.sqlite3" if kind == "sqlite" else "database.dump"
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(name, database)
        zf.writestr("metadata.json", json.dumps({"format": fmt, "version": 2, "database_type": kind,
                                                 "database_file": name, "created_at": "2026-12-10T11:00:15+00:00"}))
    return out.getvalue()


class FakeDispatcharr:
    def __init__(self, tmp_path):
        self.sent = []
        self.version = "0.34.1"
        self.keys = {KEY}
        self.admin_level = True
        self.rate_limited = False
        self.admin_exists = True
        self.admin_errors = 0  # answers of error 500 before the admin check answers
        self.database = sqlite_db(tmp_path)
        self.files = {OLD: dispatcharr_zip(self.database)}
        self.clock = ["2026.12.10.11.00.15", "2026.12.10.11.05.15", "2026.12.10.11.10.15"]
        self.tasks = {}
        self.backup_states = ["pending", "completed"]
        self.backup_error = None  # a failed backup's error text
        self.backup_name = None  # a name to report in place of a new one (two in one second)
        self.restore_states = ["pending", "completed"]
        self.restore_error = None
        self.restored = []
        self.keys_after_restore = None  # the restored database's keys
        self.upload_changes = False  # stores something other than what was sent
        self.logos = [{"id": 1, "url": "/data/logos/a.png"}, {"id": 2, "url": "https://example.com/b.png"}]
        self.m3us = [{"id": 1, "file_path": "/data/uploads/m3us/list.m3u"}, {"id": 2, "file_path": None}]
        self.epgs = [{"id": 1, "file_path": "/app/media/cached_epg/1.xml"}]

    def handle(self, request):
        path = request.path_url.split("?")[0]
        query = dict(re.findall(r"[?&]([^=&]+)=([^&]*)", request.path_url))
        method = request.method
        if path == "/api/core/version/":
            return 200, {"version": self.version, "timestamp": "abc"}
        if path == "/api/accounts/initialize-superuser/" and method == "GET":
            if self.admin_errors:
                self.admin_errors -= 1
                return 500, b"<h1>Server Error (500)</h1>"
            return 200, {"superuser_exists": self.admin_exists}
        task_status = re.fullmatch(r"/api/backups/status/([\w-]+)/", path)
        if task_status and "token" in query:
            task = self.tasks.get(task_status.group(1))
            if task is None or query["token"] != f"tok-{task_status.group(1)}":
                return 403, {"detail": "Invalid task token"}
            return 200, self._state(task)
        if self.rate_limited:
            return 429, {"detail": "Request was throttled."}
        if request.headers.get("X-API-Key") not in self.keys:
            return 401, {"detail": "Invalid API key"}
        if not self.admin_level:
            return 403, {"detail": "You do not have permission to perform this action."}
        return self._route(method, path, query, request)

    def _state(self, task):
        state = task["states"].pop(0) if len(task["states"]) > 1 else task["states"][0]
        if state == "completed" and task["kind"] == "backup":
            return {"state": "completed", "result": {"status": "completed", "filename": task["name"],
                                                     "size": len(self.files.get(task["name"], b""))}}
        if state == "completed" and task["kind"] == "restore":
            if not task.get("applied"):
                task["applied"] = True
                self.restored.append(task["name"])
                if self.keys_after_restore is not None:
                    self.keys = set(self.keys_after_restore)
            return {"state": "completed", "result": {"status": "completed", "filename": task["name"]}}
        if state == "failed":
            return {"state": "failed", "error": task["error"]}
        return {"state": state}

    def _new_task(self, kind, **fields):
        task_id = f"{kind}-{len(self.tasks) + 1}"
        self.tasks[task_id] = {"kind": kind, **fields}
        return 202, {"detail": "started", "task_id": task_id, "task_token": f"tok-{task_id}"}

    def _route(self, method, path, query, request):
        if (method, path) == ("GET", "/api/backups/"):
            return 200, [{"name": n, "size": len(d), "created": "2026-12-10T11:00:15+00:00"}
                         for n, d in sorted(self.files.items(), reverse=True)]
        if (method, path) == ("POST", "/api/backups/create/"):
            if self.backup_error:
                return self._new_task("backup", states=["pending", "failed"], error=self.backup_error)
            name = self.backup_name or f"dispatcharr-backup-{self.clock.pop(0)}.zip"
            self.files[name] = dispatcharr_zip(self.database)
            return self._new_task("backup", states=list(self.backup_states), name=name)
        task_status = re.fullmatch(r"/api/backups/status/([\w-]+)/", path)
        if task_status and method == "GET":
            task = self.tasks.get(task_status.group(1))
            return (200, self._state(task)) if task else (200, {"state": "pending"})
        if (method, path) == ("POST", "/api/backups/upload/"):
            name, data = _multipart(request)
            if self.upload_changes:
                data += b"x"
            used, counter = name, 1
            while used in self.files:
                used = name.replace(".zip", f"-{counter}.zip")
                counter += 1
            self.files[used] = data
            return 201, {"detail": "Backup uploaded successfully", "filename": used}
        action = re.fullmatch(r"/api/backups/([^/]+)/(download|delete|restore)/", path)
        if action:
            name, verb = action.groups()
            if name not in self.files:
                return 404, {"detail": "Not found."}
            if verb == "download" and method == "GET":
                return 200, self.files[name]
            if verb == "delete" and method == "DELETE":
                del self.files[name]
                return 204, b""
            if verb == "restore" and method == "POST":
                error = self.restore_error
                states = ["pending", "failed"] if error else list(self.restore_states)
                return self._new_task("restore", states=states, name=name, error=error)
        if (method, path) == ("GET", "/api/channels/logos/"):
            page, size = int(query.get("page", 1)), int(query.get("page_size", 50))
            chunk = self.logos[(page - 1) * size:page * size]
            more = page * size < len(self.logos)
            return 200, {"count": len(self.logos), "next": f"http://other/?page={page + 1}" if more else None,
                         "previous": None, "results": chunk}
        if (method, path) == ("GET", "/api/m3u/accounts/"):
            return 200, self.m3us
        if (method, path) == ("GET", "/api/epg/sources/"):
            return 200, self.epgs
        if (method, path) == ("POST", "/api/plugins/plugins/reload/"):
            return 200, {"success": True}
        return 404, {"detail": "Not found."}


def _multipart(request):
    body = request.body if isinstance(request.body, bytes) else request.body.read()
    boundary = re.search(r"boundary=([^;]+)", request.headers["Content-Type"]).group(1).encode()
    part = body.split(b"--" + boundary)[1]
    headers, _, data = part.partition(b"\r\n\r\n")
    return re.search(rb'filename="([^"]+)"', headers).group(1).decode(), data[:-2]


@pytest.fixture
def server(monkeypatch, tmp_path):
    fake = FakeDispatcharr(tmp_path)

    def send(_adapter, request, **kwargs):
        fake.sent.append(request)
        status, body = fake.handle(request)
        res = requests.Response()
        res.request, res.url, res.status_code = request, request.url, status
        res.raw = io.BytesIO(body if isinstance(body, bytes) else json.dumps(body).encode())
        res.headers["Content-Type"] = "application/json"
        return res

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    return fake


@pytest.fixture
def clock(monkeypatch):
    """Time that only moves when the driver sleeps: the waits take no time.
    Starts 30 s into a minute."""
    now = [MINUTE + 30.0]
    slept = []

    def sleep(seconds):
        slept.append(seconds)
        now[0] += seconds

    fake = types.SimpleNamespace(time=lambda: now[0], monotonic=lambda: now[0], sleep=sleep, localtime=time.localtime)
    monkeypatch.setattr(dispatcharr, "time", fake)
    monkeypatch.setattr(base, "time", fake)
    return types.SimpleNamespace(now=now, slept=slept)


@pytest.fixture
def data(tmp_path):
    """Dispatcharr's /data folder, as mounted into Backuparr."""
    root = tmp_path / "dispatcharr-data"
    for folder in ("logos", "m3us", "epgs", "uploads/m3us", "uploads/epgs", "plugins/_data/epg-helper", "scripts",
                   "backups", "jwt", "recordings"):
        (root / folder).mkdir(parents=True)
    (root / "logos/a.png").write_bytes(b"\x89PNG logo")
    (root / "uploads/m3us/list.m3u").write_text("#EXTM3U\n")
    (root / "scripts/notify.sh").write_text("#!/bin/sh\necho hi\n")
    (root / "scripts/notify.sh").chmod(0o755)
    (root / "plugins/epg-helper.py").write_text("print('plugin')\n")
    (root / "plugins/.reload_token").write_text("")
    (root / "plugins/.plugin-reload-abc.lock").write_text("")
    db = sqlite3.connect(root / "plugins/_data/epg-helper/kv.db")
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("CREATE TABLE kv (k TEXT, v TEXT)")
    db.execute("INSERT INTO kv VALUES ('token', 'abc')")
    db.commit()
    db.close()
    (root / "jwt/secret").write_text("never copied")
    (root / "recordings/show.ts").write_bytes(b"never copied")
    return root


@pytest.fixture
def app(server, clock):
    return DispatcharrApp("http://dispatcharr:9191/", KEY)


def paths(server):
    return [f"{r.method} {r.path_url}" for r in server.sent]


# ----------------------------------------------------------------- card --

def test_the_card_is_an_always_encrypted_multi_instance_media_server_with_an_optional_data_folder():
    built = backup.build_app("dispatcharr-2", {"url": "http://dispatcharr:9191", "api_key": KEY})
    assert isinstance(built, DispatcharrApp) and built.url == "http://dispatcharr:9191" and built.data_dir is None
    meta = app_meta("dispatcharr")
    assert meta["category"] == "media-servers" and meta["multi_instance"] and meta["pins_certificate"]
    assert [(f["name"], f.get("required")) for f in meta["extra_fields"]] == [("data_dir", None)]
    assert always_encrypted("dispatcharr") and restore_supported("dispatcharr")
    assert meta["icon_dark"] == "dispatcharr-light.svg"


def test_names_a_restore_would_write_and_files_never_copied():
    assert dispatcharr._data_name("data/scripts/notify.sh") == "scripts/notify.sh"
    assert dispatcharr._data_name("data/plugins/_data/x/kv.db") == "plugins/_data/x/kv.db"
    for name in ("data/jwt/secret", "data/db/base", "data/../x", "data/logos/../../x", "data/logos", "logos/a.png",
                 "data/plugins/.reload_token", "data/plugins/.plugin-reload-1.lock", "data/logos/a\\b", "data/logos//a"):
        assert dispatcharr._data_name(name) is None, name
    assert dispatcharr._data_name("data/plugins/x/.reload_token") == "plugins/x/.reload_token"  # only Dispatcharr's own


# ---------------------------------------------------------------- test --

def test_connection_reads_the_version_and_checks_the_key_changing_nothing(app, server):
    assert app.test_connection() == ("dispatcharr 0.34.1 reachable, the API key can back up and restore, 1 backup in "
                                     "Dispatcharr")
    assert [p for p in paths(server)] == ["GET /api/core/version/", "GET /api/backups/"]
    assert server.files.keys() == {OLD} and not server.tasks
    assert not server.sent[0].headers.get("X-API-Key") and server.sent[1].headers["X-API-Key"] == KEY


@pytest.mark.parametrize("change, says", [
    (lambda s: s.keys.clear(), "the API key was refused - check it (the API & XC tab of an Admin-level user in "
                               "Dispatcharr)"),
    (lambda s: setattr(s, "admin_level", False), "the API key's user isn't an admin - use a key of a user at the "
                                                 "Admin level"),
    (lambda s: setattr(s, "rate_limited", True), "Dispatcharr is refusing Backuparr's address after too many wrong "
                                                 "API keys - try again in a minute"),
    (lambda s: setattr(s, "version", "0.19.2"), "Dispatcharr 0.19.2 is too old - update it to 0.20.0 or newer, the "
                                                "first with API keys"),
])
def test_connection_says_what_to_fix(app, server, change, says):
    change(server)
    with pytest.raises(DispatcharrError) as error:
        app.test_connection()
    assert str(error.value) == f"dispatcharr: {says}"


def test_something_else_at_the_url_is_named(app, server, monkeypatch):
    monkeypatch.setattr(server, "handle", lambda request: (404, b"<html>Not Found</html>"))
    with pytest.raises(DispatcharrError, match="no Dispatcharr 0.20.0 or newer at this URL"):
        app.test_connection()


def test_connection_checks_every_listed_file_is_in_the_data_folder(server, clock, data):
    server.logos += [{"id": n, "url": f"https://example.com/{n}.png"} for n in range(3, 2500)]
    app = DispatcharrApp("http://dispatcharr:9191", KEY, data_dir=str(data))
    assert app.test_connection().endswith(", data folder OK (2 listed files found)")
    assert sum("/api/channels/logos/" in p for p in paths(server)) == 3  # 2501 logos, 1000 a page



def test_listed_files_that_arent_there_are_named_but_dont_stop_backups(server, clock, data, tmp_path, caplog):
    """Dispatcharr keeps a logo whose watched file was deleted: its watcher
    never removes one."""
    server.logos.append({"id": 9, "url": "/data/logos/deleted.png"})
    app = DispatcharrApp("http://dispatcharr:9191", KEY, data_dir=str(data))
    assert app.test_connection().endswith(
        f", data folder OK (2 listed files found); Dispatcharr lists logos/deleted.png, which isn't in {data}, so it "
        "isn't backed up")
    caplog.set_level("WARNING", logger="backuparr.apps.dispatcharr")
    app.backup(str(tmp_path / "work"))
    assert (f"Dispatcharr lists logos/deleted.png, which isn't in {data}, so it isn't backed up - deleted since, or a "
            "link, which Backuparr doesn't follow: delete it in Dispatcharr if it's gone") in caplog.text
    server.logos += [{"id": n, "url": f"/data/logos/gone{n}.png"} for n in range(3)]
    assert app.test_connection().endswith("Dispatcharr lists logos/deleted.png, logos/gone0.png, logos/gone1.png and 1 "
                                          f"more, which aren't in {data}, so they aren't backed up")


def test_none_of_the_listed_files_there_is_the_wrong_folder(server, clock, data):
    (data / "logos/a.png").unlink()
    (data / "uploads/m3us/list.m3u").unlink()
    with pytest.raises(DispatcharrError) as error:
        DispatcharrApp("http://dispatcharr:9191", KEY, data_dir=str(data)).test_connection()
    assert str(error.value) == (f"dispatcharr: none of the 2 files Dispatcharr lists (such as logos/a.png) is a file in "
                                f"{data} - mount the folder Dispatcharr has at /data")


def test_a_folder_that_isnt_dispatcharrs_data_is_refused(server, clock, tmp_path):
    (tmp_path / "other").mkdir()
    app = DispatcharrApp("http://dispatcharr:9191", KEY, data_dir=str(tmp_path / "other"))
    with pytest.raises(DispatcharrError, match=r"doesn't look like Dispatcharr's /data folder \(no logos, m3us, epgs "
                                               r"folder\) - mount the folder Dispatcharr has at /data"):
        app.test_connection()


def test_a_read_only_data_folder_backs_up_but_says_restores_wont_write(server, clock, data, monkeypatch):
    real_access = os.access
    monkeypatch.setattr(dispatcharr.os, "access", lambda path, mode: False if str(path).startswith(str(data)) and
                        mode == os.W_OK else real_access(path, mode))  # mounted read-only
    message = DispatcharrApp("http://dispatcharr:9191", KEY, data_dir=str(data)).test_connection()
    assert message.endswith("; Backuparr can't write logos there, so backups work but restores won't write the files "
                            "back (mount it read-write, with Dispatcharr's files Backuparr's user's, to restore)")


def test_a_root_owned_uploads_folder_doesnt_stop_restores(server, clock, data, monkeypatch):
    """Dispatcharr's image leaves /data/uploads to root, and its m3us and
    epgs folders to its user: restores write only into those."""
    real_access = os.access
    monkeypatch.setattr(dispatcharr.os, "access", lambda path, mode: False if str(path) == str(data / "uploads")
                        else real_access(path, mode))
    message = DispatcharrApp("http://dispatcharr:9191", KEY, data_dir=str(data)).test_connection()
    assert message.endswith(", data folder OK (2 listed files found)")
    monkeypatch.setattr(dispatcharr.os, "access", lambda path, mode: False if str(path) == str(data / "uploads/epgs")
                        else real_access(path, mode))
    assert "Backuparr can't write uploads/epgs there" in DispatcharrApp("http://dispatcharr:9191", KEY,
                                                                        data_dir=str(data)).test_connection()
    # Never Dispatcharr's own reload files, which a restore never writes.
    monkeypatch.setattr(dispatcharr.os, "access", lambda path, mode: False if ".reload" in str(path) or
                        ".plugin-reload-" in str(path) else real_access(path, mode))
    assert DispatcharrApp("http://dispatcharr:9191", KEY, data_dir=str(data)).test_connection().endswith("found)")
    # Dispatcharr's modular setup: its root workers' plugin data.
    monkeypatch.setattr(dispatcharr.os, "access", lambda path, mode: False if str(path).endswith("epg-helper/kv.db")
                        else real_access(path, mode))
    assert "Backuparr can't write plugins/_data/epg-helper/kv.db there" in DispatcharrApp(
        "http://dispatcharr:9191", KEY, data_dir=str(data)).test_connection()


def test_a_self_signed_certificate_is_named_as_dispatcharrs():
    from apps import cert_pin
    error = cert_pin.CertificateUntrusted("dispatcharr", {"sha256": "ab" * 32, "subject": "x", "not_after": "y"})
    assert str(error) == ("dispatcharr: Dispatcharr's certificate isn't trusted. Check it and trust it in Settings to "
                          "back it up.")


# -------------------------------------------------------------- backup --

def test_a_backup_holds_dispatcharrs_zip_as_it_made_it(app, server, tmp_path):
    path = app.backup(str(tmp_path / "work"))
    name = "dispatcharr-backup-2026.12.10.11.00.15.zip"
    with zipfile.ZipFile(path) as zf:
        assert sorted(zf.namelist()) == [dispatcharr.MANIFEST, name]
        assert zf.read(name) == server.files[name]
        assert json.loads(zf.read(dispatcharr.MANIFEST)) == {"dispatcharr_version": "0.34.1", "backup": name,
                                                             "data_folder": False, "files": 0}
        assert zf.getinfo(name).compress_type == zipfile.ZIP_STORED
    assert app.made_copy == {"name": name, "size": len(server.files[name])}
    assert app.app_version() == "0.34.1" and paths(server).count("GET /api/core/version/") == 1
    dispatcharr.check_backup(path)
    assert "POST /api/backups/create/" in paths(server)


def test_a_backup_never_starts_in_a_minutes_first_15_seconds(app, server, tmp_path, clock, caplog):
    caplog.set_level("INFO", logger="backuparr.apps.dispatcharr")
    clock.now[0] = MINUTE + 3.0
    app.backup(str(tmp_path / "work"))
    assert clock.slept[0] == pytest.approx(12.0)
    assert "waiting until 15 seconds past the minute" in caplog.text


def test_a_backup_with_a_data_folder_adds_its_files_and_plugin_databases(server, clock, data, tmp_path):
    app = DispatcharrApp("http://dispatcharr:9191", KEY, data_dir=str(data))
    path = app.backup(str(tmp_path / "work"))
    with zipfile.ZipFile(path) as zf:
        files = sorted(n for n in zf.namelist() if n.startswith("data/"))
        assert files == ["data/logos/a.png", "data/plugins/_data/epg-helper/kv.db", "data/plugins/epg-helper.py",
                         "data/scripts/notify.sh", "data/uploads/m3us/list.m3u"]
        assert dispatcharr._restored_mode(zf.getinfo("data/scripts/notify.sh")) == 0o755
        assert dispatcharr._restored_mode(zf.getinfo("data/logos/a.png")) == 0o644
        copy = tmp_path / "kv.db"
        copy.write_bytes(zf.read("data/plugins/_data/epg-helper/kv.db"))
        assert json.loads(zf.read(dispatcharr.MANIFEST))["files"] == 5
    assert sqlite3.connect(copy).execute("SELECT v FROM kv").fetchall() == [("abc",)]
    dispatcharr.check_backup(path)


def test_a_failed_backup_says_where_to_look_never_pg_dumps_own_words(app, server, tmp_path):
    server.backup_error = ('pg_dump: error: aborting because of server version mismatch\npg_dump: detail: server '
                           'version: 18.1; pg_dump version: 17.7 (host db.internal user dispatch)')
    with pytest.raises(DispatcharrError) as error:
        app.backup(str(tmp_path / "work"))
    assert str(error.value) == ("dispatcharr: Dispatcharr couldn't make its backup - its log says why; its PostgreSQL "
                                "is newer than the pg_dump in Dispatcharr's image (version 17): use PostgreSQL 17 "
                                "for Dispatcharr's database")
    assert getattr(app, "made_copy", None) is None and getattr(app, "late_copy", None) is None
    server.backup_error = 'connection to server at "10.0.0.5", port 5432 failed: FATAL:  password authentication failed'
    with pytest.raises(DispatcharrError, match="it couldn't sign in to its database") as error:
        app.backup(str(tmp_path / "work"))
    assert "10.0.0.5" not in str(error.value)


def test_a_backup_saved_over_one_already_there_fails_and_leaves_it(app, server, tmp_path):
    """Two backups started in the same second end up in one file: it isn't
    this run's, so it's never noted for deleting."""
    server.backup_name = OLD
    with pytest.raises(DispatcharrError, match=f"Dispatcharr saved this backup over {OLD}, which it already had"):
        app.backup(str(tmp_path / "work"))
    assert getattr(app, "made_copy", None) is None and OLD in server.files


def test_a_backup_that_never_finishes_is_left_for_the_next_run_to_name(app, server, tmp_path, monkeypatch):
    server.backup_states = ["pending"]
    with pytest.raises(DispatcharrError, match="didn't finish within 1 hour - check its background workers"):
        app.backup(str(tmp_path / "work"))
    assert app.late_copy == {"before": [OLD]}


def test_copies_are_dispatcharrs_own_backups_and_delete_through_its_api(app, server):
    server.files["uploaded.zip"] = b"x"
    assert [c["name"] for c in app.copies_now()] == [OLD]
    assert app.copy_present({"name": OLD, "size": len(server.files[OLD])})
    assert not app.copy_present({"name": OLD, "size": 1})
    app.delete_copy({"name": OLD})
    assert OLD not in server.files and paths(server)[-1] == f"DELETE /api/backups/{OLD}/delete/"


# ----------------------------------------------------------- the check --

def make_archive(tmp_path, inner, members=None, manifest=None, name="dispatcharr-backup-2026.12.10.11.00.15.zip"):
    path = tmp_path / "dispatcharr_20261210_110016.zip"
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr(name, inner)
        for member, (body, mode) in (members or {}).items():
            info = zipfile.ZipInfo(member)
            info.external_attr = (stat.S_IFREG | mode) << 16
            zf.writestr(info, body)
        zf.writestr(dispatcharr.MANIFEST, json.dumps(manifest or {"dispatcharr_version": "0.34.1", "backup": name,
                                                                   "data_folder": bool(members),
                                                                   "files": len(members or {})}))
    return str(path)


@pytest.mark.parametrize("build, says", [
    (lambda t, db: make_archive(t, dispatcharr_zip(db), manifest={"backup": "other.zip"}),
     "backuparr-dispatcharr.json in it doesn't name Dispatcharr's backup"),
    (lambda t, db: make_archive(t, dispatcharr_zip(db), {"data/jwt/secret": (b"x", 0o600)}),
     "data/jwt/secret in it isn't a file Backuparr backs up"),
    (lambda t, db: make_archive(t, dispatcharr_zip(db, fmt="something-else")),
     "this isn't a Dispatcharr backup (metadata.json says otherwise)"),
    (lambda t, db: make_archive(t, dispatcharr_zip(db[:2048])), "its SQLite database"),
    (lambda t, db: make_archive(t, b"not a zip"), "Dispatcharr's backup isn't a zip it can read"),
])
def test_the_check_refuses_what_a_restore_couldnt_use(tmp_path, build, says):
    with pytest.raises(DispatcharrError, match=re.escape(says)):
        dispatcharr.check_backup(build(tmp_path, sqlite_db(tmp_path)))


def test_a_plugin_database_in_the_backup_must_pass_sqlites_check(tmp_path):
    db = sqlite_db(tmp_path)
    path = make_archive(tmp_path, dispatcharr_zip(db), {"data/plugins/_data/x/kv.db": (db[:4096] + b"\0" * 4096, 0o644)})
    with pytest.raises(DispatcharrError, match="data/plugins/_data/x/kv.db in it failed SQLite's quick check"):
        dispatcharr.check_backup(path)


def test_a_postgresql_dump_is_read_whole_with_its_own_pg_dumps_client(tmp_path, monkeypatch):
    checked = []
    made_by = ["17.7"]
    monkeypatch.setattr(postgres, "dump_contents", lambda label, settings, major, path: types.SimpleNamespace(
        client_version=made_by[0]))
    monkeypatch.setattr(postgres, "check_dump", lambda label, settings, major, path: checked.append(major))
    path = make_archive(tmp_path, dispatcharr_zip(b"PGDMP dump", kind="postgresql"))
    dispatcharr.check_backup(path)
    made_by[0] = "21.0"
    dispatcharr.check_backup(path)
    assert checked == [17, postgres.NEWEST]

    def damaged(label, settings, major, path):
        raise postgres.PostgresError("dispatcharr: pg_restore: error: could not read from input file: end of file.")
    monkeypatch.setattr(postgres, "check_dump", damaged)
    with pytest.raises(DispatcharrError) as error:
        dispatcharr.check_backup(path)
    assert str(error.value) == ("dispatcharr: its database dump failed PostgreSQL's check (pg_restore: error: could "
                                "not read from input file: end of file)")


# ------------------------------------------------------------- restore --

@pytest.fixture
def archive(tmp_path):
    db = sqlite_db(tmp_path, rows=("restored channel",))
    return make_archive(tmp_path, dispatcharr_zip(db), {
        "data/logos/a.png": (b"\x89PNG restored", 0o644),
        "data/scripts/notify.sh": (b"#!/bin/sh\necho restored\n", 0o755),
        "data/plugins/_data/epg-helper/kv.db": (sqlite_db(tmp_path, rows=("kv",), name="kv"), 0o600),
    })


def test_a_restore_makes_a_backup_first_uploads_checks_restores_then_writes_the_files(server, clock, data, archive):
    (data / "logos/kept.png").write_bytes(b"added since")
    app = DispatcharrApp("http://dispatcharr:9191", KEY, data_dir=str(data))
    result = app.restore_from_file(archive)
    upload = "dispatcharr-backup-2026.12.10.11.00.15.zip"
    safety = "dispatcharr-backup-2026.12.10.11.00.15.zip"
    assert result["safety"] == safety and result["uploaded"] == f"{upload.removesuffix('.zip')}-1.zip"
    assert server.restored == [result["uploaded"]]
    assert result["key_ok"] and result["cleaned"] and result["uploaded"] not in server.files
    assert safety in server.files  # kept
    assert result["files"] == 3 and not result["files_failed"] and not result["files_unmoded"]
    assert (data / "scripts/notify.sh").read_text() == "#!/bin/sh\necho restored\n"
    assert stat.S_IMODE((data / "scripts/notify.sh").stat().st_mode) == 0o755
    assert stat.S_IMODE((data / "logos/a.png").stat().st_mode) == 0o644
    assert stat.S_IMODE((data / "plugins/_data/epg-helper/kv.db").stat().st_mode) == 0o644  # never kept 0600
    assert (data / "logos/kept.png").read_bytes() == b"added since"
    # Its status read with the task's token, never the key it replaces.
    status = [r for r in server.sent if "/api/backups/status/restore-" in r.path_url]
    assert status and all("X-API-Key" not in r.headers and "token=" in r.path_url for r in status)
    sent = paths(server)
    assert sent.index("POST /api/backups/create/") < sent.index("POST /api/backups/upload/")
    assert sent.index(f"GET /api/backups/{result['uploaded']}/download/") < sent.index(
        f"POST /api/backups/{result['uploaded']}/restore/")
    assert sent.index("GET /api/accounts/initialize-superuser/") < sent.index(
        f"DELETE /api/backups/{result['uploaded']}/delete/")
    # Its web process lists restored plugins as missing until it reloads them.
    assert result["plugins_loaded"] and sent[-2] == "POST /api/plugins/plugins/reload/"


def test_restore_message_says_what_was_written_and_what_needs_doing(server, clock, data, archive, tmp_path):
    result = restore_actions.restore_app("dispatcharr", {"url": "http://dispatcharr:9191", "api_key": KEY,
                                                         "data_dir": str(data)}, str(tmp_path), archive)
    assert not result["attention"]
    assert restore_actions.restore_message("dispatcharr", result) == (
        "dispatcharr restore complete, with 3 files written back into its Data folder")


def test_without_a_data_folder_the_database_is_restored_and_the_files_named_as_left(server, clock, archive, tmp_path):
    server.keys_after_restore = {"key from the backup"}
    result = restore_actions.restore_app("dispatcharr", {"url": "http://dispatcharr:9191", "api_key": KEY},
                                         str(tmp_path), archive)
    assert result["attention"] and result["files_left"] and not result["key_ok"]
    assert result["uploaded"] in server.files  # the key it'd delete it with is gone
    assert restore_actions.restore_message("dispatcharr", result) == (
        "dispatcharr restore complete: its Data folder files weren't written back, as no Data folder was given; the "
        "API key it used no longer works, as the restored database has the keys it was backed up with: add one from "
        f"the restored Dispatcharr, and delete {result['uploaded']} on its Backup & Restore page")


def test_an_upload_that_isnt_what_was_sent_is_never_restored(app, server, archive):
    server.upload_changes = True
    with pytest.raises(DispatcharrError, match="the backup Dispatcharr saved isn't the one Backuparr sent, so nothing "
                                               "was restored"):
        app.restore_from_file(archive)
    assert not server.restored and not any(n.endswith("-1.zip") for n in server.files)


def test_no_admin_after_the_restore_is_a_failure_naming_the_backup_made_first(server, clock, data, archive):
    """Checked whatever Dispatcharr's restore reports."""
    server.restore_states = ["completed"]
    server.admin_exists = False
    app = DispatcharrApp("http://dispatcharr:9191", KEY, data_dir=str(data))
    with pytest.raises(DispatcharrError) as error:
        app.restore_from_file(archive)
    assert str(error.value) == (
        "dispatcharr: after the restore, Dispatcharr has no admin: open it now and, if it shows its setup page, set it "
        "up straight away, then restore dispatcharr-backup-2026.12.10.11.00.15.zip, the backup it made first, on its "
        "Backup & Restore page")
    assert (data / "scripts/notify.sh").read_text() == "#!/bin/sh\necho hi\n"  # files not written


def test_an_admin_check_that_never_answers_clearly_is_a_failure_too(app, server, archive):
    server.admin_errors = 99
    with pytest.raises(DispatcharrError, match="Dispatcharr doesn't answer whether it has an admin"):
        app.restore_from_file(archive)


def test_a_restore_onto_the_other_database_type_is_dispatcharrs_own_refusal(app, server, archive):
    server.restore_error = "Database type mismatch: backup is sqlite, but current database is postgresql"
    with pytest.raises(DispatcharrError) as error:
        app.restore_from_file(archive)
    assert str(error.value) == ("dispatcharr: this backup is of a Dispatcharr on SQLite and this one uses PostgreSQL: "
                                "Dispatcharr refused it, and nothing changed")


def test_a_failed_restore_names_the_backup_made_first_never_dispatcharrs_error(app, server, archive):
    server.restore_error = "pg_restore: error: connection to server at 10.0.0.5 failed"
    with pytest.raises(DispatcharrError) as error:
        app.restore_from_file(archive)
    assert "10.0.0.5" not in str(error.value)
    assert str(error.value).startswith("dispatcharr: Dispatcharr's restore failed - its log says why. If its data "
                                       "isn't as it was, restore dispatcharr-backup-2026.12.10.11.00.15.zip")


def test_nothing_is_restored_when_the_backup_made_first_fails(app, server, archive):
    server.backup_error = "disk full"
    with pytest.raises(DispatcharrError, match="couldn't make its backup"):
        app.restore_from_file(archive)
    assert "POST /api/backups/upload/" not in paths(server)


def test_a_read_only_data_folder_is_refused_before_anything_changes(server, clock, data, archive, monkeypatch):
    real_access = os.access
    monkeypatch.setattr(mounted.os, "access", lambda path, mode: False if str(path).startswith(str(data)) and
                        mode == os.W_OK else real_access(path, mode))  # mounted read-only
    with pytest.raises(DispatcharrError, match="can't write logos/a.png in .* - run Backuparr with Dispatcharr's "
                                               "PUID:PGID, or give it write access to Dispatcharr's files"):
        DispatcharrApp("http://dispatcharr:9191", KEY, data_dir=str(data)).restore_from_file(archive)
    assert "POST /api/backups/create/" not in paths(server)


def test_a_link_in_the_data_folder_is_refused_before_anything_changes(server, clock, data, archive, tmp_path):
    (tmp_path / "elsewhere").mkdir()
    for child in (data / "scripts").iterdir():
        child.unlink()
    (data / "scripts").rmdir()
    (data / "scripts").symlink_to(tmp_path / "elsewhere", target_is_directory=True)
    with pytest.raises(DispatcharrError, match="scripts in .* is a link - Backuparr won't write through it"):
        DispatcharrApp("http://dispatcharr:9191", KEY, data_dir=str(data)).restore_from_file(archive)
    assert "POST /api/backups/create/" not in paths(server) and not os.listdir(tmp_path / "elsewhere")


# -------------------------------------------------------------- web UI --

def test_test_connection_refuses_a_data_folder_another_instance_uses(authed_client, data):
    apps = {"dispatcharr": {"enabled": True, "url": "http://dispatcharr:9191", "api_key": KEY, "data_dir": str(data)},
            "dispatcharr-kids": {"enabled": True, "url": "http://kids:9191", "api_key": KEY, "name": "Kids"}}
    assert authed_client.post("/api/config", json={"apps": apps}).status_code == 200
    for folder in (str(data), str(data / "logos"), str(data) + "/"):
        answer = authed_client.post("/api/test/dispatcharr-kids", json={"url": "http://kids:9191", "api_key": KEY,
                                                                         "data_dir": folder}).get_json()
        assert answer == {"ok": False, "message": f"dispatcharr-kids: {folder} is Dispatcharr's Data folder too - "
                                                  "give each instance its own"}


def test_restore_to_a_different_target_needs_no_data_folder(authed_client, monkeypatch, data):
    apps = {"dispatcharr": {"enabled": True, "url": "http://dispatcharr:9191", "api_key": KEY, "data_dir": str(data)}}
    assert authed_client.post("/api/config", json={"apps": apps}).status_code == 200
    from webui import backups as webui_backups
    seen = {}
    monkeypatch.setattr(webui_backups, "_start_restore_run",
                        lambda app, root, app_cfg, *args: seen.update(app_cfg) or True)
    answer = authed_client.post("/api/restore/local/dispatcharr", json={
        "confirm": True, "file": "dispatcharr_20261210_110016.zip",
        "override": {"url": "http://new-dispatcharr:9191", "api_key": "one-off"}})
    assert answer.status_code == 200, answer.get_json()
    assert seen["url"] == "http://new-dispatcharr:9191" and seen["api_key"] == "one-off" and not seen["data_dir"]


def test_restored_plugins_need_a_restart_when_the_key_no_longer_works(server, clock, data, archive, tmp_path):
    server.keys_after_restore = {"key from the backup"}
    result = restore_actions.restore_app("dispatcharr", {"url": "http://dispatcharr:9191", "api_key": KEY,
                                                         "data_dir": str(data)}, str(tmp_path), archive)
    assert result["plugins_loaded"] is False and result["attention"]
    assert "POST /api/plugins/plugins/reload/" not in paths(server)
    assert "restart Dispatcharr if it lists the plugins written back as missing; the API key it used no longer works" in \
        restore_actions.restore_message("dispatcharr", result)


def test_a_plugin_database_held_open_is_restored_through_sqlite(server, clock, data, archive):
    """A plugin can hold its database open in WAL: written as a plain file,
    its -wal would be replayed over the restored database (seen on Unraid)."""
    live = sqlite3.connect(data / "plugins/_data/epg-helper/kv.db")
    live.execute("PRAGMA wal_autocheckpoint=0")
    live.execute("INSERT INTO kv VALUES ('added', 'since the backup')")
    live.commit()
    try:
        result = DispatcharrApp("http://dispatcharr:9191", KEY, data_dir=str(data)).restore_from_file(archive)
        assert result["files"] == 3 and not result["files_failed"]
        check = sqlite3.connect(data / "plugins/_data/epg-helper/kv.db")
        assert check.execute("SELECT v FROM t").fetchall() == [("kv",)]
        assert check.execute("SELECT name FROM sqlite_master WHERE name = 'kv'").fetchall() == []
        check.close()
    finally:
        live.close()


# ------------------------------------------------- #292's review fixes --

def test_1_a_data_file_over_the_zip64_limit_is_backed_up(server, clock, data, tmp_path, monkeypatch):
    monkeypatch.setattr(zipfile, "ZIP64_LIMIT", 4096)  # stands in for 2 GiB
    big = os.urandom(8192)
    (data / "uploads/epgs/big.xml").write_bytes(big)
    path = DispatcharrApp("http://dispatcharr:9191", KEY, data_dir=str(data)).backup(str(tmp_path / "work"))
    with zipfile.ZipFile(path) as zf:
        assert zf.read("data/uploads/epgs/big.xml") == big


def test_3_settings_and_restores_refuse_a_data_folder_another_instance_uses(authed_client, data, monkeypatch):
    apps = {"dispatcharr": {"enabled": True, "url": "http://a:9191", "api_key": KEY, "data_dir": str(data)}}
    assert authed_client.post("/api/config", json={"apps": apps}).status_code == 200
    second = {"dispatcharr-b": {"enabled": True, "url": "http://b:9191", "api_key": KEY, "name": "B",
                                "data_dir": str(data / "plugins")}}
    answer = authed_client.post("/api/config", json={"apps": second})
    assert answer.status_code == 400 and answer.get_json()["error"] == (
        f"dispatcharr-b: {data / 'plugins'} is Dispatcharr's Data folder too - give each instance its own")
    second["dispatcharr-b"]["data_dir"] = ""
    assert authed_client.post("/api/config", json={"apps": second}).status_code == 200
    from webui import backups as webui_backups
    monkeypatch.setattr(webui_backups, "_start_restore_run", lambda *args: True)
    answer = authed_client.post("/api/restore/local/dispatcharr-b", json={
        "confirm": True, "file": "dispatcharr-b_20261210_110016.zip",
        "override": {"url": "http://c:9191", "api_key": "one-off", "data_dir": str(data)}})
    assert answer.status_code == 400 and "is Dispatcharr's Data folder too" in answer.get_json()["error"]


@pytest.mark.parametrize("backed_up, restored", [(0o600, 0o600), (0o644, 0o644), (0o755, 0o755), (0o666, 0o644),
                                                 (0o777, 0o755), (0o4755, 0o755), (0, 0o644)])
def test_4_files_go_back_with_their_backed_up_mode_never_group_or_world_writable(backed_up, restored):
    info = zipfile.ZipInfo("data/plugins/_data/x/creds.json")
    info.external_attr = (stat.S_IFREG | backed_up) << 16 if backed_up else 0
    assert dispatcharr._restored_mode(info) == restored


def test_4_a_private_file_stays_private_after_a_restore(server, clock, data, tmp_path):
    (data / "plugins/_data/epg-helper/creds.json").write_text("{}")
    (data / "plugins/_data/epg-helper/creds.json").chmod(0o644)
    path = make_archive(tmp_path, dispatcharr_zip(sqlite_db(tmp_path)),
                        {"data/plugins/_data/epg-helper/creds.json": (b'{"password": "x"}', 0o600)})
    DispatcharrApp("http://dispatcharr:9191", KEY, data_dir=str(data)).restore_from_file(path)
    assert stat.S_IMODE((data / "plugins/_data/epg-helper/creds.json").stat().st_mode) == 0o600


def test_5_a_plugin_databases_unwritable_shm_is_refused_before_anything_changes(server, clock, data, archive,
                                                                                 monkeypatch):
    """Dispatcharr's modular setup runs its workers as root: a plugin
    database's -wal and -shm can be root's, and SQLite needs them to
    restore into it."""
    shm = data / "plugins/_data/epg-helper/kv.db-shm"
    shm.write_bytes(b"")
    real_access = os.access
    monkeypatch.setattr(mounted.os, "access", lambda path, mode: False if str(path) == str(shm) and mode == os.W_OK
                        else real_access(path, mode))
    with pytest.raises(DispatcharrError, match="can't write plugins/_data/epg-helper/kv.db-shm in "):
        DispatcharrApp("http://dispatcharr:9191", KEY, data_dir=str(data)).restore_from_file(archive)
    assert "POST /api/backups/create/" not in paths(server)


def test_6_an_upload_backuparr_couldnt_delete_is_in_the_message(server, clock, archive, tmp_path, monkeypatch):
    real = server._route
    monkeypatch.setattr(server, "_route", lambda method, path, query, request: (500, b"oops") if method == "DELETE"
                        else real(method, path, query, request))
    result = restore_actions.restore_app("dispatcharr", {"url": "http://dispatcharr:9191", "api_key": KEY},
                                         str(tmp_path), archive)
    assert result["key_ok"] and result["cleaned"] is False and result["attention"]
    assert (f"Backuparr couldn't delete {result['uploaded']} from Dispatcharr: delete it on its Backup & Restore page"
            in restore_actions.restore_message("dispatcharr", result))


def test_7_a_data_folder_that_isnt_text_is_no_error_500(authed_client):
    answer = authed_client.post("/api/test/dispatcharr-b", json={"url": "http://b:9191", "api_key": KEY,
                                                                 "data_dir": 5})
    assert answer.status_code == 200


def test_9_the_archive_check_reads_the_real_database_whatever_its_folder(tmp_path):
    folder = tmp_path / "run#1?x%20"
    folder.mkdir()
    damaged = sqlite_db(tmp_path)
    damaged = damaged[:2048] + b"\xff" * 2048 + damaged[4096:]
    with pytest.raises(DispatcharrError, match="its SQLite database"):
        dispatcharr.check_backup(make_archive(folder, dispatcharr_zip(damaged)))
    dispatcharr.check_backup(make_archive(folder, dispatcharr_zip(sqlite_db(tmp_path))))


# ---------------------------------------- #292's focused review fixes --

@pytest.mark.parametrize("name, shown", [(b"a\\b.png", "logos/a\\b.png"), (b"caf\xe9.png", "logos/caf\\udce9.png")])
def test_a_file_name_a_backup_cant_keep_is_left_out_and_named(server, clock, data, tmp_path, caplog, name, shown):
    with open(os.path.join(os.fsencode(data / "logos"), name), "wb") as f:
        f.write(b"png")
    caplog.set_level("WARNING", logger="backuparr.apps.dispatcharr")
    path = DispatcharrApp("http://dispatcharr:9191", KEY, data_dir=str(data)).backup(str(tmp_path / "work"))
    dispatcharr.check_backup(path)
    with zipfile.ZipFile(path) as zf:
        assert "data/logos/a.png" in zf.namelist() and not any("caf" in n or "\\" in n for n in zf.namelist())
    assert f"dispatcharr: left out {shown} - " in caplog.text and "rename it to back it up" in caplog.text


def test_a_restore_start_that_may_have_reached_dispatcharr_names_both_backups(server, clock, archive, monkeypatch):
    real = server._route

    def route(method, path, query, request):
        if path.endswith("/restore/") and method == "POST":
            real(method, path, query, request)
            raise requests.ReadTimeout("read timed out")
        return real(method, path, query, request)
    monkeypatch.setattr(server, "_route", route)
    with pytest.raises(DispatcharrError) as error:
        DispatcharrApp("http://dispatcharr:9191", KEY).restore_from_file(archive)
    assert str(error.value) == (
        "dispatcharr: Dispatcharr didn't answer when asked to restore dispatcharr-backup-2026.12.10.11.00.15-1.zip, so "
        "it may still restore it: check Dispatcharr, and if its data isn't as you want it, restore "
        "dispatcharr-backup-2026.12.10.11.00.15.zip, the backup it made first, on its Backup & Restore page")


def test_a_restore_waits_for_a_clear_answer_about_the_admin(server, clock, data, archive):
    server.admin_errors = 30  # a minute of error 500s from its web process
    result = DispatcharrApp("http://dispatcharr:9191", KEY, data_dir=str(data)).restore_from_file(archive)
    assert result["files"] == 3 and result["key_ok"]


@pytest.mark.parametrize("status, says", [
    (504, "Dispatcharr didn't answer when asked to restore dispatcharr-backup-2026.12.10.11.00.15-1.zip, so it may "
          "still restore it"),
    (404, "couldn't ask Dispatcharr to restore dispatcharr-backup-2026.12.10.11.00.15-1.zip, so nothing was restored"),
])
def test_an_error_answer_to_the_restore_start_says_whether_it_may_still_run(server, clock, archive, monkeypatch,
                                                                            status, says):
    """A 5xx (a proxy's 504) may come after Dispatcharr queued the restore."""
    real = server._route

    def route(method, path, query, request):
        if path.endswith("/restore/") and method == "POST":
            if status >= 500:
                real(method, path, query, request)
            return status, b"<html>error</html>"
        return real(method, path, query, request)
    monkeypatch.setattr(server, "_route", route)
    with pytest.raises(DispatcharrError, match=re.escape(says)):
        DispatcharrApp("http://dispatcharr:9191", KEY).restore_from_file(archive)
