"""Operational failures (an unreachable app, a full disk, a wrong key, ...)
are configuration problems, not crashes: the log gets one readable line and
the UI a matching message. Real bugs keep their traceback."""
import errno
import logging
import os
import pathlib
import socket
import subprocess
import sys
import zipfile

import pytest
import requests

from backups import backup
from core import config_store
from destinations import destination_util, rclone_util
from apps.plex import PlexError
from apps.servarr import ServarrError, UnsafeRedirectError, UnsendableError

KEY = "SECRET-APP-KEY"
URL = f"http://sonarr-gone:8989/api/v3/command?apikey={KEY}"


def caught_from(call):
    with pytest.raises(Exception) as caught:
        call()
    return caught.value


def http_error(status):
    response = requests.Response()
    response.status_code = status
    return requests.exceptions.HTTPError(f"{status} Error for url: {URL}", response=response)


# --- classifying ------------------------------------------------------------

def test_a_failed_lookup_is_recognised_through_the_requests_wrapping(dns_down):
    assert backup.is_dns_failure(caught_from(lambda: requests.get(URL, timeout=2)))
    assert backup.is_dns_failure(socket.gaierror(-2, "Name does not resolve"))


def test_a_refused_connection_names_the_host_and_port():
    error = caught_from(lambda: requests.get("http://127.0.0.1:1/?apikey=" + KEY, timeout=2))
    message = backup.describe_failure(error, "http://127.0.0.1:1/?apikey=" + KEY)
    assert message.startswith("couldn't connect - connection refused by 127.0.0.1:1")
    assert KEY not in message


@pytest.mark.parametrize("error, expected", [
    (requests.exceptions.ReadTimeout(f"timed out: {URL}"), "couldn't connect - timed out waiting for sonarr-gone:8989"),
    (requests.exceptions.ConnectTimeout(f"timed out: {URL}"), "couldn't connect - timed out waiting for sonarr-gone:8989"),
    (requests.exceptions.SSLError(f"bad handshake: {URL}"), "TLS/SSL error talking to sonarr-gone:8989"),
    (requests.exceptions.ConnectionError(f"reset: {URL}"), "couldn't connect - check the URL and that it's reachable from this container"),
    (requests.exceptions.MissingSchema(f"No scheme: {URL}"), "that doesn't look like a valid URL"),
    (requests.exceptions.JSONDecodeError("Expecting value", "<html>", 0), "sonarr-gone:8989 didn't answer with API data"),
    (requests.exceptions.ChunkedEncodingError(f"cut: {URL}"), "request to sonarr-gone:8989 failed (ChunkedEncodingError)"),
    (http_error(401), "sonarr-gone:8989 refused the API key (HTTP 401)"),
    (http_error(404), "sonarr-gone:8989 answered HTTP 404 - check the URL, including any base path"),
    (http_error(503), "sonarr-gone:8989 had an internal error (HTTP 503)"),
])
def test_request_failures_get_a_readable_line_without_the_url_or_key(error, expected):
    message = backup.describe_failure(error, URL)
    assert message.startswith(expected)
    assert KEY not in message and "apikey" not in message


@pytest.mark.parametrize("error, expected", [
    (OSError(errno.ENOSPC, "No space left on device", "/config/backuparr/backups/radarr/a.zip"), "no space left on the device (/config/backuparr/backups/radarr/a.zip)"),
    (PermissionError(errno.EACCES, "Permission denied", "/config/backuparr/config.json"), "permission denied - Backuparr runs as PUID:PGID"),
    (OSError(errno.EROFS, "Read-only file system", "/config/x"), "the filesystem is read-only (/config/x)"),
    (OSError(errno.EDQUOT, "Disk quota exceeded"), "disk quota exceeded"),
    (zipfile.BadZipFile("File is not a zip file"), "the backup file isn't a valid zip"),
    (FileNotFoundError("No backups found at /x/radarr/"), "No backups found at /x/radarr/"),
    (config_store.ConfigError("config.json isn't valid JSON"), "config.json isn't valid JSON"),
    (ServarrError("sonarr: unauthorized - check the API key"), "sonarr: unauthorized - check the API key"),
    (UnsafeRedirectError("refusing to follow a redirect"), "refusing to follow a redirect"),
    (UnsendableError("the key has a character that can't be sent"), "the key has a character that can't be sent"),
    (destination_util.DestinationError("Dropbox is not connected"), "Dropbox is not connected"),
    (rclone_util.RcloneError("rclone copyto failed: boom"), "rclone copyto failed: boom"),
])
def test_other_expected_failures_are_described(error, expected):
    assert backup.describe_failure(error).startswith(expected)


@pytest.mark.parametrize("error", [KeyError("x"), ValueError("bug"), TypeError("bug"), OSError(errno.EIO, "I/O error"), RuntimeError("?")])
def test_anything_else_is_a_bug_and_keeps_its_traceback(error):
    assert backup.describe_failure(error) is None
    assert backup.humanize_error(error) == str(error)


def test_the_message_names_the_host_but_never_the_url():
    message = backup.dns_failure_message(URL)
    assert "couldn't resolve hostname 'sonarr-gone'" in message
    assert KEY not in message and "8989" not in message
    assert "the hostname in the URL" in backup.dns_failure_message("")


def test_log_failure_writes_one_line_or_the_full_stack(caplog):
    logger = logging.getLogger("backuparr.test")
    with caplog.at_level(logging.INFO, logger="backuparr.test"):
        backup.log_failure(logger, "radarr: backup failed", OSError(errno.ENOSPC, "No space left on device"))
        try:
            {}["missing"]
        except KeyError as exc:
            backup.log_failure(logger, "radarr: backup failed", exc)
    clean, bug = caplog.records
    assert clean.exc_info is None and clean.getMessage() == "radarr: backup failed - no space left on the device"
    assert bug.exc_info and bug.getMessage() == "radarr: backup failed"


# --- a whole run ------------------------------------------------------------

@pytest.fixture
def one_app_run(tmp_path, monkeypatch):
    def run(app_url, key=KEY, app_name="sonarr", others=None):
        """others: apps backed up before it, as {id: its settings}."""
        others = others or {}
        monkeypatch.setattr(backup, "enabled_apps", lambda cfg: [*others, app_name])
        monkeypatch.setattr(backup, "enabled_destinations", lambda cfg: ["local"])
        monkeypatch.setattr(destination_util, "sync", lambda cfg: None)
        monkeypatch.setattr(destination_util, "remote_root", lambda dest_id, cfg: str(tmp_path))
        monkeypatch.setattr(backup, "apply_retention", lambda *args, **kwargs: None)
        cfg = {"retention_days": 7, "apps": {**others, app_name: {"url": app_url, "api_key": key}}, "destinations": {"local": {}}}
        return backup.run_backup(cfg)

    return run


def failure_records(caplog, needle="backup failed"):
    return [r for r in caplog.records if needle in r.getMessage()]


def test_a_backup_that_cannot_resolve_the_host_logs_one_clean_line(one_app_run, dns_down, caplog):
    with caplog.at_level(logging.INFO):
        ok, failed = one_app_run("http://sonarr-gone:8989")

    assert not ok
    assert failed == ["sonarr: couldn't resolve hostname 'sonarr-gone' - check the URL and that this container can look it up (same Docker network, or working DNS)"]
    (record,) = failure_records(caplog)
    assert record.exc_info is None
    assert record.getMessage().startswith("sonarr: backup failed - couldn't resolve hostname 'sonarr-gone'")
    assert "Traceback" not in caplog.text and KEY not in caplog.text


def test_a_refused_connection_during_a_backup_is_one_clean_line(one_app_run, caplog):
    with caplog.at_level(logging.INFO):
        ok, failed = one_app_run("http://127.0.0.1:1")
    assert failed == ["sonarr: couldn't connect - connection refused by 127.0.0.1:1; is the app running, and is the port right?"]
    (record,) = failure_records(caplog)
    assert record.exc_info is None and "Traceback" not in caplog.text


def test_a_full_disk_while_packaging_a_backup_is_one_clean_line(one_app_run, monkeypatch, caplog):
    def disk_full(self, work_dir):
        raise OSError(errno.ENOSPC, "No space left on device", work_dir + "/sonarr.db")

    monkeypatch.setattr(backup.SonarrApp, "backup", disk_full)
    with caplog.at_level(logging.INFO):
        ok, failed = one_app_run("http://sonarr:8989")
    assert not ok and len(failed) == 1 and failed[0].startswith("sonarr: no space left on the device (")
    (record,) = failure_records(caplog)
    assert record.exc_info is None and "Traceback" not in caplog.text


def test_a_work_folder_that_cannot_be_created_fails_that_app_only(one_app_run, monkeypatch, caplog):
    def read_only(path, *args, **kwargs):
        raise PermissionError(errno.EACCES, "Permission denied", path)

    monkeypatch.setattr(backup.os, "makedirs", read_only)
    with caplog.at_level(logging.INFO):
        ok, failed = one_app_run("http://sonarr:8989")
    assert not ok and failed[0].startswith("sonarr: permission denied - Backuparr runs as PUID:PGID")
    assert failure_records(caplog)[0].exc_info is None


@pytest.mark.parametrize("url", ["http://[fd00::10:7878", "http://radarr\uff1a7878"])
def test_an_app_url_that_cant_be_read_fails_that_app_only(one_app_run, monkeypatch, url):
    # An IPv6 address without its "]", and a full-width colon.
    monkeypatch.setattr(backup.SonarrApp, "backup", lambda self, work_dir: write_archive(work_dir))
    monkeypatch.setattr(backup.SonarrApp, "app_version", lambda self: "4.0.15.2941")
    monkeypatch.setattr(rclone_util, "copyto", lambda src, dst: None)
    ok, failed = one_app_run("http://sonarr:8989", others={"radarr": {"url": url, "api_key": KEY}})
    assert ok == ["sonarr"]
    assert failed == ["radarr: that doesn't look like a valid URL - it should start with http:// or https://"]


@pytest.mark.parametrize("app_name, driver, error", [
    ("sonarr", backup.SonarrApp, ServarrError("sonarr: unauthorized - check the API key")),
    ("plex", backup.PlexApp, PlexError("plex: access denied; use the server owner's Plex token")),
])
def test_a_rejected_api_key_is_one_clean_line(one_app_run, monkeypatch, caplog, app_name, driver, error):
    def unauthorized(self, work_dir):
        raise error

    monkeypatch.setattr(driver, "backup", unauthorized)
    with caplog.at_level(logging.INFO):
        ok, failed = one_app_run(f"http://{app_name}:8989", app_name=app_name)
    assert failed == [str(error)]
    (record,) = failure_records(caplog)
    detail = str(error).removeprefix(f"{app_name}: ")
    assert record.exc_info is None and record.getMessage() == f"{app_name}: backup failed - {detail}"


def test_an_unexpected_error_still_logs_its_traceback(one_app_run, monkeypatch, caplog):
    def bug(self, work_dir):
        raise KeyError("surprise")

    monkeypatch.setattr(backup.SonarrApp, "backup", bug)
    with caplog.at_level(logging.INFO):
        ok, failed = one_app_run("http://sonarr:8989")
    assert not ok and failed == ["sonarr: 'surprise'"]
    (record,) = failure_records(caplog)
    assert record.exc_info and record.exc_info[0] is KeyError


def write_archive(work_dir):
    folder = pathlib.Path(work_dir) / "backup"
    folder.mkdir()
    (folder / "sonarr.db").write_text("x")
    return str(folder)


def test_an_upload_failure_shows_the_cause_not_the_whole_rclone_command(one_app_run, monkeypatch, caplog):
    def refuse(local_path, remote_path):
        raise rclone_util.RcloneError(
            f"rclone copyto {local_path} {remote_path} failed: Failed to copyto: mkdir /ro/sonarr: read-only file system (the destination is read-only)",
            "Failed to copyto: mkdir /ro/sonarr: read-only file system (the destination is read-only)",
        )

    monkeypatch.setattr(backup.SonarrApp, "backup", lambda self, work_dir: write_archive(work_dir))
    # No real request to sonarr:8989 (it waited 10 s for the name to fail).
    monkeypatch.setattr(backup.SonarrApp, "app_version", lambda self: "4.0.15.2941")
    monkeypatch.setattr(rclone_util, "copyto", refuse)
    with caplog.at_level(logging.INFO):
        ok, failed = one_app_run("http://sonarr:8989")
    assert failed == ["sonarr: failed on local: Failed to copyto: mkdir /ro/sonarr: read-only file system (the destination is read-only)"]
    (line,) = [r for r in caplog.records if "upload to local failed" in r.getMessage()]
    assert "rclone copyto" not in line.getMessage() and line.exc_info is None


def test_rclone_errors_describe_themselves_by_their_cause():
    error = rclone_util.RcloneError("rclone copyto a b failed: boom (hint)", "boom (hint)")
    assert backup.describe_failure(error) == "boom (hint)"
    assert str(error).startswith("rclone copyto a b failed")
    assert rclone_util.RcloneError("just this").detail == "just this"


def test_the_apps_own_prefix_is_not_repeated_after_its_label():
    error = ServarrError("sonarr: unauthorized - check the API key")
    assert backup.humanize_error(error) == "Sonarr: unauthorized - check the API key"
    assert backup.humanize_error(error, app="sonarr") == "unauthorized - check the API key"
    assert backup.humanize_error(error, app="radarr") == "Sonarr: unauthorized - check the API key"
    assert backup.humanize_error(KeyError("k"), app="sonarr") == "'k'"


def test_an_app_id_at_the_start_of_a_message_becomes_the_apps_own_name():
    """#191: the web UI shows each product's own capitalisation."""
    assert backup.branded("opnsense: the firewall's certificate isn't trusted") == \
        "OPNsense: the firewall's certificate isn't trusted"
    assert backup.branded("pfsense 2.7.2 reachable, signed in") == "pfSense 2.7.2 reachable, signed in"
    assert backup.branded("sabnzbd reachable, API key OK") == "SABnzbd reachable, API key OK"
    assert backup.branded("homeassistant: couldn't connect") == "Home Assistant: couldn't connect"
    assert backup.branded("pihole-secondary restore complete") == "Pi-hole (secondary) restore complete"
    assert backup.branded("pihole-secondary restore complete", {"name": "Secondary"}) == \
        "Pi-hole (Secondary) restore complete"
    # Anything else is left as it is.
    for message in ("couldn't connect - check the URL", "radarr", "plexus: no", "Restored. Make a new token.", ""):
        assert backup.branded(message) == message


def test_an_instances_label_drops_its_drivers_app_prefix(caplog):
    error = ServarrError("radarr: unauthorized - check the API key")
    assert backup.humanize_error(error, app="radarr-4k") == "unauthorized - check the API key"
    assert backup.humanize_error(error, app="sonarr-anime") == "Radarr: unauthorized - check the API key"
    backup.log_failure(backup.log, "radarr-4k: backup failed", error, app="radarr-4k")
    assert "radarr-4k: backup failed - unauthorized - check the API key" in caplog.text


def test_every_driver_error_is_a_clean_message():
    import importlib
    import pkgutil

    import apps
    from apps.base import AppError
    errors = [obj for info in pkgutil.iter_modules(apps.__path__)
              for obj in vars(importlib.import_module(f"apps.{info.name}")).values()
              if isinstance(obj, type) and issubclass(obj, Exception) and obj.__name__.endswith("Error")
              and obj.__module__ == f"apps.{info.name}"]
    assert len(errors) > 10
    for error in errors:
        if error.__name__ not in ("RequestHeadersError", "UnsafeRedirectError", "UnsendableError", "AppError"):
            assert issubclass(error, AppError), error
        assert backup.describe_failure(error("app: says what to do")) == "app: says what to do"


def test_a_notify_url_that_cant_be_read_is_one_log_line(caplog):
    backup.notify("http://[fd00::10:8080/topic", "the run's results")
    assert [r.getMessage() for r in caplog.records] == ["notify: failed to reach NOTIFY_URL"]


# --- how much is logged -----------------------------------------------------

_LOG_SCRIPT = """
import http.server, logging, threading, requests
from backups import backup

class App(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
    def log_message(self, *args):
        pass

backup.configure_logging()
log = logging.getLogger("backuparr.apps.tautulli")
for level in ("debug", "info", "warning"):
    getattr(log, level)("Backuparr's own %s line", level)
app = http.server.HTTPServer(("127.0.0.1", 0), App)
threading.Thread(target=app.handle_request, daemon=True).start()
requests.get(f"http://127.0.0.1:{app.server_port}/api/v2", params={"apikey": "THE-APP-KEY"}, timeout=5)
"""


@pytest.mark.parametrize("level, shown", [("DEBUG", {"debug", "info", "warning"}), ("", {"info", "warning"}),
                                          ("nonsense", {"info", "warning"}), ("warning", {"warning"})])
def test_log_level_is_for_backuparrs_own_lines(tmp_path, level, shown):
    """Other libraries never log below INFO: at DEBUG, urllib3 writes each
    request's address, and some apps take their API key in it."""
    done = subprocess.run([sys.executable, "-c", _LOG_SCRIPT], capture_output=True, text=True, timeout=30, check=True,
                          env={**os.environ, "LOG_LEVEL": level, "BACKUPARR_LOG_DIR": str(tmp_path), "PYTHONPATH": os.getcwd()})
    output = done.stdout + done.stderr
    assert {name for name in ("debug", "info", "warning") if f"Backuparr's own {name} line" in output} == shown
    assert "THE-APP-KEY" not in output
