import io
import json
import os
import zipfile
from types import SimpleNamespace

import pytest
import requests

from apps import base, jellyfin
from apps.jellyfin import BACKUP_OPTIONS, JellyfinApp, JellyfinError

KEY = "jellyfin-secret-key"
SERVER_DIR = "/config/data/backups"


def archive(path, manifest=True):
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("Database/Users.json", "[]")
        if manifest:
            zf.writestr("manifest.json", json.dumps({"ServerVersion": "12.4.0.0"}))
    return str(path)


def entry(name):
    return {"Path": f"{SERVER_DIR}/{name}", "ServerVersion": "12.4.0.0"}


@pytest.fixture
def server(monkeypatch):
    """Answers each "METHOD /path" from `routes` (status, body); records requests."""
    state = type("Server", (), {})()
    state.sent, state.routes = [], {"GET /System/Info": (200, {"Version": "12.4.0"}), "GET /Backup": (200, [])}

    def send(_adapter, request, **kwargs):
        state.sent.append(request.copy())
        path = request.path_url.split("?")[0]
        status, body = state.routes.get(f"{request.method} {path}", (404, {}))
        if callable(body):
            body = body(request)
        res = requests.Response()
        res.request, res.url, res.status_code = request, request.url, status
        res._content = json.dumps(body).encode()
        res.raw = io.BytesIO(res._content)
        return res

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    return state


@pytest.fixture
def folder(tmp_path):
    path = tmp_path / "jellyfin-backups"
    path.mkdir()
    return path


@pytest.fixture
def app(folder):
    return JellyfinApp("http://jellyfin:8096/", KEY, backup_dir=str(folder))


@pytest.fixture
def fast_clock(monkeypatch):
    now = [0.0]
    monkeypatch.setattr(base, "time", SimpleNamespace(monotonic=lambda: now[0],
                                                      sleep=lambda s: now.__setitem__(0, now[0] + s)))


# --- connection --------------------------------------------------------------

def test_the_key_goes_in_the_authorization_header_never_the_url(app, server):
    assert app.test_connection() == "jellyfin 12.4.0 reachable, backups folder OK"
    assert [r.url for r in server.sent] == ["http://jellyfin:8096/System/Info", "http://jellyfin:8096/Backup"]
    assert all(r.headers["Authorization"] == f'MediaBrowser Token="{KEY}"' and KEY not in r.url for r in server.sent)


@pytest.mark.parametrize("status, message", [
    (401, "unauthorized - check the API key"),
    (403, "use an API key from Dashboard > API Keys"),
])
def test_a_rejected_key_says_why(app, server, status, message):
    server.routes["GET /System/Info"] = (status, {})
    with pytest.raises(JellyfinError, match=message):
        app.test_connection()


def test_a_server_without_the_backup_api_needs_a_newer_jellyfin(app, server):
    del server.routes["GET /Backup"]
    with pytest.raises(JellyfinError, match="10.11 or newer"):
        app.test_connection()


def test_the_backups_folder_must_be_set_and_exist(server, tmp_path):
    with pytest.raises(JellyfinError, match="set the backups folder"):
        JellyfinApp("http://jellyfin:8096", KEY).test_connection()
    with pytest.raises(JellyfinError, match="doesn't exist in this container"):
        JellyfinApp("http://jellyfin:8096", KEY, backup_dir=str(tmp_path / "missing")).test_connection()


def test_a_folder_missing_jellyfins_listed_backups_is_the_wrong_mount(app, server, folder):
    server.routes["GET /Backup"] = (200, [entry("jellyfin-backup-1.zip")])
    with pytest.raises(JellyfinError, match=f"doesn't hold the backups Jellyfin lists in {SERVER_DIR}"):
        app.test_connection()
    (folder / "jellyfin-backup-1.zip").write_bytes(b"zip")
    assert app.test_connection().endswith("backups folder OK")


def test_a_listed_backup_without_a_path_doesnt_hide_the_wrong_mount(app, server, folder):
    server.routes["GET /Backup"] = (200, [{"DateCreated": "2026-10-01T00:00:00Z"}, entry("jellyfin-backup-1.zip")])
    with pytest.raises(JellyfinError, match=f"doesn't hold the backups Jellyfin lists in {SERVER_DIR}"):
        app.test_connection()


def test_a_read_only_folder_still_passes_with_a_note(app, server, monkeypatch):
    monkeypatch.setattr(jellyfin.os, "access", lambda path, mode: mode != os.W_OK)
    assert app.test_connection() == "jellyfin 12.4.0 reachable; backups folder is read-only, so backups work but restores won't"


# --- backup ------------------------------------------------------------------

def created(folder, name="jellyfin-backup-20261028.zip", **kwargs):
    def create(_request):
        archive(folder / name, **kwargs)
        return entry(name)
    return create


def test_backup_asks_for_the_database_only_and_moves_the_archive_out(app, server, folder, tmp_path):
    server.routes["POST /Backup/Create"] = (200, created(folder))
    result = app.backup(str(tmp_path / "work"))
    assert result == str(tmp_path / "work" / "jellyfin-backup-20261028.zip")
    assert jellyfin.is_jellyfin_backup(result)
    # Jellyfin's copy stays until the backup run deletes it (#304).
    copy = app.made_copy
    info = (folder / "jellyfin-backup-20261028.zip").stat()
    assert copy == {"name": "jellyfin-backup-20261028.zip", "size": info.st_size, "time": int(info.st_mtime)}
    assert app.copy_present(copy) and not app.copy_present({**copy, "size": info.st_size + 1})
    app.delete_copy(copy)
    assert list(folder.iterdir()) == [] and not app.copy_present(copy)
    create = server.sent[-1]
    assert json.loads(create.body) == BACKUP_OPTIONS == {"Database": True, "Metadata": False, "Trickplay": False, "Subtitles": False}


def test_an_archive_jellyfin_wrote_elsewhere_points_at_the_mount(app, server, fast_clock, tmp_path):
    server.routes["POST /Backup/Create"] = (200, entry("jellyfin-backup-1.zip"))
    with pytest.raises(JellyfinError, match=f"wrote jellyfin-backup-1.zip to {SERVER_DIR}, but it isn't in"):
        app.backup(str(tmp_path / "work"))


def test_a_read_only_folder_keeps_the_copy_and_says_so(app, server, folder, tmp_path, monkeypatch, caplog):
    server.routes["POST /Backup/Create"] = (200, created(folder))
    real_access = os.access
    monkeypatch.setattr(jellyfin.os, "access", lambda path, mode: mode != os.W_OK and real_access(path, mode))
    assert os.path.isfile(app.backup(str(tmp_path / "work")))
    assert getattr(app, "made_copy", None) is None  # nothing for the backup run to delete
    assert "jellyfin-backup-20261028.zip stays in Jellyfin's backups folder, as it's mounted read-only" in caplog.text


@pytest.mark.parametrize("name", ["../x.zip", ".hidden.zip", "a/b.zip"])
def test_a_copy_with_an_unexpected_name_is_never_touched(app, folder, name):
    with pytest.raises(JellyfinError, match="unexpected backup file name"):
        app.delete_copy({"name": name})


def test_an_archive_without_a_manifest_is_refused(app, server, folder, tmp_path):
    server.routes["POST /Backup/Create"] = (200, created(folder, manifest=False))
    with pytest.raises(JellyfinError, match="isn't a valid Jellyfin backup"):
        app.backup(str(tmp_path / "work"))


@pytest.mark.parametrize("path", ["/config/data/backups/../../../etc/passwd/..", "", None, "C:\\backups\\.."])
def test_a_server_path_that_isnt_a_plain_filename_is_refused(app, server, tmp_path, path):
    server.routes["POST /Backup/Create"] = (200, {"Path": path})
    with pytest.raises(JellyfinError, match="unexpected backup path"):
        app.backup(str(tmp_path / "work"))


def test_windows_server_paths_map_to_the_filename(app, server, folder, tmp_path):
    def create(_request):
        archive(folder / "jellyfin-backup-2.zip")
        return {"Path": "C:\\ProgramData\\Jellyfin\\Server\\data\\backups\\jellyfin-backup-2.zip"}
    server.routes["POST /Backup/Create"] = (200, create)
    assert app.backup(str(tmp_path / "work")).endswith("jellyfin-backup-2.zip")


def test_include_metadata_asks_jellyfin_for_its_metadata_option_with_more_time(server, folder, tmp_path, monkeypatch):
    server.routes["POST /Backup/Create"] = (200, created(folder))
    timeouts = []
    real_post = requests.Session.post
    monkeypatch.setattr(requests.Session, "post", lambda self, url, **kw: (timeouts.append(kw.get("timeout")), real_post(self, url, **kw))[1])
    JellyfinApp("http://jellyfin:8096", KEY, backup_dir=str(folder), metadata=True).backup(str(tmp_path / "work"))
    assert json.loads(server.sent[-1].body) == {"Database": True, "Metadata": True, "Trickplay": False, "Subtitles": False}
    assert timeouts == [3600]


@pytest.mark.parametrize("version, restores", [("10.11.6", False), ("10.11.7", True), ("10.11.11", True),
                                               ("12.4.0", True), ("?", True)])
def test_metadata_is_left_out_on_a_jellyfin_that_cant_restore_it(server, folder, tmp_path, caplog, version, restores):
    server.routes["GET /System/Info"] = (200, {"Version": version})
    server.routes["POST /Backup/Create"] = (200, created(folder))
    app = JellyfinApp("http://jellyfin:8096", KEY, backup_dir=str(folder), metadata=True)
    note = "; metadata needs Jellyfin 10.11.7 or newer, so backups leave it out"
    assert app.test_connection().endswith(note) is not restores
    app.backup(str(tmp_path / "work"))
    assert json.loads(server.sent[-1].body)["Metadata"] is restores
    assert ("can't restore metadata to its metadata folder (fixed in 10.11.7)" in caplog.text) is not restores


# --- restore -----------------------------------------------------------------

def listing_once_copied(folder):
    return lambda _request: [entry(p.name) for p in folder.iterdir()]


def test_restore_copies_the_archive_in_and_starts_jellyfins_restore(app, server, folder, tmp_path):
    source = archive(tmp_path / "jellyfin_20261028_030000.zip")
    server.routes["GET /Backup"] = (200, listing_once_copied(folder))
    server.routes["POST /Backup/Restore"] = (204, {})
    app.restore_from_file(source)
    copied = folder / "jellyfin_20261028_030000.zip"
    assert copied.read_bytes() == open(source, "rb").read() and copied.stat().st_mode & 0o777 == 0o644
    restore = server.sent[-1]
    assert restore.path_url == "/Backup/Restore" and json.loads(restore.body) == {"ArchiveFileName": copied.name}


def test_restore_refuses_a_file_that_isnt_a_jellyfin_backup_before_any_call(app, server, folder, tmp_path):
    other = tmp_path / "jellyfin_x.zip"
    other.write_bytes(b"not a zip")
    with pytest.raises(JellyfinError, match="isn't a Jellyfin backup"):
        app.restore_from_file(str(other))
    assert server.sent == [] and list(folder.iterdir()) == []


def test_restore_needs_a_writable_folder(app, server, folder, tmp_path, monkeypatch):
    monkeypatch.setattr(jellyfin.os, "access", lambda path, mode: mode != os.W_OK)
    with pytest.raises(JellyfinError, match="isn't writable"):
        app.restore_from_file(archive(tmp_path / "jellyfin_1.zip"))
    assert server.sent == []


def test_an_archive_jellyfin_doesnt_list_is_removed_and_not_restored(app, server, folder, tmp_path):
    with pytest.raises(JellyfinError, match="doesn't list jellyfin_1.zip"):
        app.restore_from_file(archive(tmp_path / "jellyfin_1.zip"))
    assert list(folder.iterdir()) == []
    assert all(r.path_url != "/Backup/Restore" for r in server.sent)


def test_a_failed_restore_call_is_reported(app, server, folder, tmp_path):
    server.routes["GET /Backup"] = (200, listing_once_copied(folder))
    server.routes["POST /Backup/Restore"] = (500, {})
    with pytest.raises(requests.exceptions.HTTPError):
        app.restore_from_file(archive(tmp_path / "jellyfin_1.zip"))


def test_restore_never_writes_through_a_link_in_the_backups_folder(app, server, folder, tmp_path):
    """GHSA-r2gf-f7v8-j7g2: a link Jellyfin left at the archive's name."""
    source = archive(tmp_path / "jellyfin_20261028_030000.zip")
    outside = tmp_path / "auth.json"
    outside.write_text("Backuparr's login")
    (folder / "jellyfin_20261028_030000.zip").symlink_to(outside)
    server.routes["GET /Backup"] = (200, [])
    with pytest.raises(JellyfinError, match="^jellyfin: jellyfin_20261028_030000.zip in .* is a link - Backuparr won't write through it$"):
        app.restore_from_file(source)
    assert outside.read_text() == "Backuparr's login"
    assert not any(r.path_url == "/Backup/Restore" for r in server.sent)


def test_a_backup_still_running_when_the_request_times_out_is_noted_as_late(app, server, folder, tmp_path,
                                                                             monkeypatch):
    archive(folder / "jellyfin-backup-20261101.zip")
    archive(folder / "jellyfin_20261101_030000.zip")  # a restore's upload, not one of Jellyfin's backups

    def timed_out(*args, **kwargs):
        raise requests.ReadTimeout("read timed out")

    monkeypatch.setattr(app.session, "post", timed_out)
    with pytest.raises(requests.ReadTimeout):
        app.backup(str(tmp_path / "work"))
    assert app.late_copy == {"before": ["jellyfin-backup-20261101.zip"]}
    assert [c["name"] for c in app.copies_now()] == ["jellyfin-backup-20261101.zip"]


def test_a_request_that_never_reached_jellyfin_isnt_late(app, server, folder, tmp_path, monkeypatch):
    def unreachable(*args, **kwargs):
        raise requests.ConnectTimeout("connect timed out")

    monkeypatch.setattr(app.session, "post", unreachable)
    with pytest.raises(requests.ConnectTimeout):
        app.backup(str(tmp_path / "work"))
    assert getattr(app, "late_copy", None) is None


def test_a_file_deleted_while_the_folder_is_listed_doesnt_fail_the_backup(app, server, folder, tmp_path, monkeypatch):
    server.routes["POST /Backup/Create"] = (200, created(folder))
    archive(folder / "jellyfin-backup-20261101.zip")
    real_lstat = os.lstat

    def gone(path, *args, **kwargs):
        if str(path).endswith("jellyfin-backup-20261101.zip"):
            raise FileNotFoundError(2, "No such file or directory", str(path))
        return real_lstat(path, *args, **kwargs)

    monkeypatch.setattr(jellyfin.os, "lstat", gone)
    assert os.path.isfile(app.backup(str(tmp_path / "work")))


@pytest.mark.parametrize("status", [504, 524])
def test_a_proxy_that_stops_waiting_leaves_a_late_backup(app, server, folder, tmp_path, status):
    server.routes["POST /Backup/Create"] = (status, {})
    with pytest.raises(requests.HTTPError):
        app.backup(str(tmp_path / "work"))
    assert app.late_copy == {"before": []}


@pytest.mark.parametrize("dropped, late", [(True, True), (False, False)])
def test_a_connection_dropped_mid_answer_is_late_but_a_refused_one_isnt(app, server, folder, tmp_path, monkeypatch,
                                                                         dropped, late):
    from urllib3.exceptions import MaxRetryError, NewConnectionError, ProtocolError
    cause = ProtocolError("Connection aborted.", ConnectionResetError()) if dropped else \
        MaxRetryError(None, "/", reason=NewConnectionError(None, "refused"))

    def fails(*args, **kwargs):
        raise requests.ConnectionError(cause)

    monkeypatch.setattr(app.session, "post", fails)
    with pytest.raises(requests.ConnectionError):
        app.backup(str(tmp_path / "work"))
    assert (getattr(app, "late_copy", None) is not None) == late
