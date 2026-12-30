"""Fixtures for exercising webui/app.py against a throwaway config."""
import errno
import importlib
import io
import logging
import os
import socket
import sqlite3
import sys
import tempfile
import threading

import pytest
import requests

from backups import app_copies, archive_check, backup, manifest, restore_version, runlog, self_backup
from core import auth_store, config_store, secrets_crypto
from destinations import destination_util, rclone_util

PASSWORD = "test-password"


@pytest.fixture(autouse=True)
def manifest_in_tmp(tmp_path, monkeypatch):
    """Every test's manifest.json, run_logs.json and app_copies.json live
    in its own tmp_path, never beside a real config.json."""
    path = str(tmp_path / "manifest.json")
    monkeypatch.setattr(manifest, "path", lambda: path)
    run_logs = str(tmp_path / "run_logs.json")
    monkeypatch.setattr(runlog, "path", lambda: run_logs)
    monkeypatch.setattr(runlog, "_unsaved", {})
    copies = str(tmp_path / "app_copies.json")
    monkeypatch.setattr(app_copies, "path", lambda: copies)
    return path


@pytest.fixture(autouse=True)
def rclone_conf_synced_afresh(monkeypatch):
    """No test skips a sync because another one's files looked the same."""
    from destinations import destination_util
    monkeypatch.setattr(destination_util, "_synced", None)


@pytest.fixture(autouse=True)
def no_restore_waiting_for_a_restart(monkeypatch):
    """No backup is held for a restore another test left waiting for its
    container restart (#325): the record is by URL, and a later test's fake
    app can get the same port and start time."""
    from apps import servarr
    monkeypatch.setattr(servarr, "_NOT_RESTARTED", {})


@pytest.fixture(autouse=True)
def secrets_key_in_tmp(tmp_path, monkeypatch):
    """Every test has its own encryption key in tmp_path - backups are
    encrypted by default (#147), so run_backup needs one - and never the
    real /config one."""
    monkeypatch.delenv("BACKUPARR_SECRETS_KEY", raising=False)
    monkeypatch.setattr(secrets_crypto, "KEY_PATH", str(tmp_path / "secrets.key"))
    monkeypatch.setattr(secrets_crypto, "_fernet", None)
    monkeypatch.setattr(secrets_crypto, "_key", None)


@pytest.fixture(autouse=True)
def sessions_in_tmp(tmp_path, monkeypatch):
    """Every test's list of signed-in sessions lives in its own tmp_path."""
    from core import session_store
    monkeypatch.setattr(session_store, "SESSIONS_PATH", str(tmp_path / "sessions.json"))
    monkeypatch.setattr(session_store, "_sessions", None)
    monkeypatch.setattr(session_store, "_behind", False)


@pytest.fixture(autouse=True)
def temp_files_in_tmp(tmp_path_factory, monkeypatch):
    """Every temporary file or folder the code makes (tempfile) goes in a
    folder of the test's own under pytest's temporary root, not the
    machine's /tmp: a download a test starts and never fetches, say, would
    otherwise be left there. Beside tmp_path, not in it, so a test listing
    tmp_path sees only what it made."""
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path_factory.mktemp("tempfile")))


@pytest.fixture(autouse=True)
def logs_at_info():
    """Backuparr logs at INFO in every test, as it does in the container by
    default (LOG_LEVEL), whatever an earlier test set: a run log keeps those
    lines, and with the suite split across workers no test may rely on
    another having set the level first."""
    logger = logging.getLogger("backuparr")
    level = logger.level
    logger.setLevel(logging.INFO)
    yield
    logger.setLevel(level)


def sign_in(session):
    """Marks a test client's session (from session_transaction()) signed in,
    as a real login does: authed, with an id the server lists."""
    from core import session_store
    session["authed"] = True
    session["sid"] = session_store.start()


@pytest.fixture(autouse=True)
def tls_in_tmp(tmp_path, monkeypatch):
    """Every test's HTTPS key and certificate live in its own tmp_path (#177),
    with no certificate of the user's, HTTPS only unset, and no server
    listening for certificate changes."""
    from core import tls
    for name in ("BACKUPARR_TLS_CERT", "BACKUPARR_TLS_KEY", "BACKUPARR_HTTPS_ONLY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(tls, "TLS_DIR", str(tmp_path / "tls"))
    monkeypatch.setattr(tls, "CERT_PATH", str(tmp_path / "tls" / "cert.pem"))
    monkeypatch.setattr(tls, "KEY_PATH", str(tmp_path / "tls" / "key.pem"))
    monkeypatch.setattr(tls, "_listeners", [])
    monkeypatch.setattr(tls, "_refused", {})
    monkeypatch.setattr(tls, "_logged", {"error": None, "expired": None})


@pytest.fixture(autouse=True)
def skip_archive_check(request, monkeypatch):
    """Most run_backup tests use fake drivers whose placeholder archives
    aren't real backups; tests marked archive_check run the real check."""
    if request.node.get_closest_marker("archive_check") is None:
        monkeypatch.setattr(archive_check, "check", lambda app, path, own_file=False: None)


@pytest.fixture(autouse=True)
def skip_version_check(request, monkeypatch):
    """Restore tests use fake apps that can't report a version; tests
    marked version_check run the real check."""
    if request.node.get_closest_marker("version_check") is None:
        monkeypatch.setattr(restore_version, "check", lambda app, file, app_cfg: {
            "status": "match", "backup_version": "1", "installed_version": "1", "message": "versions match"})


def record_made(app, file, path, **fields):
    """Records the sample backup at path as one Backuparr made itself: a
    restore takes no other (#386)."""
    manifest.record(app, file, ["local"], **{"app_version": "1", "size": os.path.getsize(path), "backuparr_version": "3.5.0",
                                             "sha256": manifest.file_sha256(path), **fields})


@pytest.fixture(autouse=True)
def skip_self_backup(request, monkeypatch):
    """run_backup tests are about the apps, so a run skips Backuparr's own
    backup step; tests marked self_backup make it for real."""
    if request.node.get_closest_marker("self_backup") is None:
        monkeypatch.setattr(self_backup, "run", lambda dest_roots, timestamp: None)
        monkeypatch.setattr(backup, "_self_backup_step", lambda *args, **kwargs: None)


@pytest.fixture(autouse=True)
def skip_storage_wait(request, monkeypatch):
    """run_backup tests use made-up destination roots ("local:"), so the
    wait before each write would create them; tests marked storage_wait
    run the real one."""
    if request.node.get_closest_marker("storage_wait") is None:
        monkeypatch.setattr(destination_util, "wait_for_storage", lambda dest_id, root: None)


@pytest.fixture(autouse=True)
def key_already_saved(request, monkeypatch):
    """The encryption key counts as saved, so the web UI isn't held at its
    prompt; tests marked key_prompt start with it unsaved."""
    monkeypatch.setattr(config_store, "_key_acknowledged", request.node.get_closest_marker("key_prompt") is None)


def load_webui():
    """webui.app freshly reloaded, so its module-level settings read the
    environment again, with the session key create_app() would load - but no
    scheduler thread and no log file."""
    # Dependencies first, so each module binds the fresh state of the next.
    for name in ("webui.cookies", "webui.settings", "webui.services", "webui.auth", "webui.destinations", "webui.runs",
                 "webui.backups", "webui.ha", "webui.https", "webui.app"):
        module = importlib.reload(sys.modules[name]) if name in sys.modules else importlib.import_module(name)
    module.app.secret_key = module.auth._load_or_create_secret_key()
    module.app.config.update(TESTING=True)
    return module


@pytest.fixture
def headers_encoded(monkeypatch):
    """For a fake that replaces HTTPAdapter.send, whose own fixture has to
    come first: encodes each header as http.client does before it sends any,
    so a key it can't send fails as it would for real."""
    fake = requests.adapters.HTTPAdapter.send

    def send(adapter, request, **kwargs):
        for value in request.headers.values():
            if isinstance(value, str):
                value.encode("latin-1")
        return fake(adapter, request, **kwargs)
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)


@pytest.fixture
def isolated_webui(tmp_path, monkeypatch):
    """webui.app reloaded with every state path under tmp_path, auth enabled,
    the scheduler thread never started and rclone syncing stubbed out."""
    for name in ("BACKUPARR_DISABLE_AUTH", "BACKUPARR_FORCE_HTTPS", "BACKUPARR_SECRETS_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("BACKUPARR_SECRET_KEY_PATH", str(tmp_path / "secret_key"))
    monkeypatch.setenv("BACKUPARR_LOG_DIR", str(tmp_path / "logs"))
    monkeypatch.setenv("RCLONE_CONFIG", str(tmp_path / "rclone.conf"))
    monkeypatch.setenv("RCLONE_CONFIG_PASS_FILE", str(tmp_path / "rclone.pass"))
    monkeypatch.setattr(auth_store, "AUTH_PATH", str(tmp_path / "auth.json"))
    monkeypatch.setattr(backup, "LOG_FILE", str(tmp_path / "logs" / "backup.log"))
    monkeypatch.setattr(config_store, "CONFIG_PATH", str(tmp_path / "config.json"))
    monkeypatch.setattr(secrets_crypto, "KEY_PATH", str(tmp_path / "secrets.key"))
    monkeypatch.setattr(secrets_crypto, "_fernet", None)
    monkeypatch.setattr(destination_util, "DEFAULT_LOCAL_DIR", str(tmp_path / "backups"))
    monkeypatch.setattr(destination_util, "sync", lambda *args, **kwargs: None)

    def no_real_rclone(*args, **kwargs):
        raise AssertionError("this test ran the real rclone; stub the rclone_util function it needs (CI has no rclone binary)")

    monkeypatch.setattr(rclone_util, "_run", no_real_rclone)
    module = load_webui()
    yield module
    monkeypatch.setattr(secrets_crypto, "_fernet", None)


@pytest.fixture
def authed_client(isolated_webui):
    """A test client with the admin account created and logged in."""
    client = isolated_webui.app.test_client()
    response = client.post("/api/setup", json={"username": "admin", "password": PASSWORD})
    assert response.status_code == 200
    return client


@pytest.fixture
def read_only(monkeypatch):
    """read_only(paths): those files can be neither written nor removed."""
    from core import atomic_file

    def files(*paths):
        def refused(real):
            def call(path, *args, **kwargs):
                if path in paths:
                    raise OSError(errno.EROFS, "Read-only file system", path)
                return real(path, *args, **kwargs)
            return call
        monkeypatch.setattr(atomic_file, "write_private", refused(atomic_file.write_private))
        monkeypatch.setattr(os, "remove", refused(os.remove))
    return files


def io_error_once(monkeypatch, path):
    """The next look at path fails, as on a network share that drops out for a
    moment; it works again right after."""
    left = [1]

    def failing(real):
        def call(target, *args, **kwargs):
            if left and str(target) == str(path):
                left.clear()
                raise OSError(errno.EIO, "Input/output error", str(path))
            return real(target, *args, **kwargs)
        return call

    monkeypatch.setattr(os, "stat", failing(os.stat))
    monkeypatch.setattr("builtins.open", failing(open))


class InlineThread:
    """Stands in for threading.Thread: start() runs the work right away, so a
    request that starts a background run returns after the run is finished."""

    def __init__(self, target=None, args=(), kwargs=None, daemon=None, **extra):
        self.target, self.args, self.kwargs = target, args, kwargs or {}

    def start(self):
        self.target(*self.args, **self.kwargs)


@pytest.fixture
def inline(isolated_webui, monkeypatch):
    monkeypatch.setattr(threading, "Thread", InlineThread)
    return isolated_webui


@pytest.fixture
def disk_fills_up(monkeypatch):
    """Call it for the disk of an app's folder to be full from a restore's
    first write there on."""
    from apps import mounted

    def full(*args, **kwargs):
        raise OSError(errno.ENOSPC, "No space left on device")

    return lambda: monkeypatch.setattr(mounted, "write_in_place", full)


@pytest.fixture
def another_apps_database():
    """Puts a sound database of some other app at path, as in a folder
    mounted by mistake; returns the bytes of the file."""
    def put(path):
        path.unlink()
        db = sqlite3.connect(path)
        db.execute("CREATE TABLE theirs (id INTEGER)")
        db.commit()
        db.close()
        return path.read_bytes()
    return put


@pytest.fixture
def restored_again(monkeypatch):
    """restored_again(restore, *folders): for each file restore() writes into
    the app's folders, fills the disk before its first block, then halfway
    through it, and restores again each time, which has to end as a whole
    restore does. Returns their names, in the order they're written."""
    from apps import mounted
    from apps.base import AppError
    real, written, stop = mounted.write_in_place, [], {}

    def write(src, root, name, *args, **kwargs):
        written.append(name)
        if len(written) != stop["at"]:
            return real(src, root, name, *args, **kwargs)
        data = src.read()  # a disk fills up by the block
        real(io.BytesIO(data[:int(len(data) * stop["part"]) // 4096 * 4096]), root, name, *args, **kwargs)
        raise OSError(errno.ENOSPC, "No space left on device")

    def once(restore, at=0, part=0):
        written.clear()
        stop.update(at=at, part=part)
        restore()

    def check(restore, *folders):
        def content():
            return {str(p): p.read_bytes() for folder in folders for p in sorted(folder.rglob("*")) if p.is_file()}
        monkeypatch.setattr(mounted, "write_in_place", write)
        once(restore)
        whole, names = content(), list(written)
        for number, name in enumerate(names, 1):
            for part in (0, 0.5):
                with pytest.raises(AppError, match="the restore stopped partway .* - restore again before starting"):
                    once(restore, number, part)
                assert content() != whole, name
                once(restore)
                assert content() == whole, name
        return names
    return check


@pytest.fixture
def no_room(monkeypatch):
    """Call it for the disk of an app's folder to have nothing free."""
    from apps import mounted, sqlite_snapshot
    disk = type("Disk", (), {"f_blocks": 1000, "f_bavail": 0, "f_frsize": 4096})

    def full():
        monkeypatch.setattr(mounted.os, "statvfs", lambda path: disk)
        monkeypatch.setattr(sqlite_snapshot, "filesystem_type", lambda path: "ext4")
    return full


@pytest.fixture
def dns_down(monkeypatch):
    """Every hostname lookup fails, as for a container that isn't on the
    caller's Docker network - the real requests/urllib3 error chain, no
    network needed."""
    def refuse(*args, **kwargs):
        raise socket.gaierror(-2, "Name does not resolve")

    monkeypatch.setattr(socket, "getaddrinfo", refuse)
