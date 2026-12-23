"""Restores only go onto the app version a backup came from (#108): the
check, the Restore tab's check endpoint, and the gate and checksum
verification in the restore itself."""
import hashlib
import http.server
import logging
import socket
import threading

import pytest
import requests
from urllib3.exceptions import MaxRetryError, NewConnectionError

from apps.base import AppError
from backups import manifest, restore_actions
from backups import restore_version as rv

pytestmark = pytest.mark.version_check


# What requests raises when nothing listens at the app's URL.
REFUSED = requests.exceptions.ConnectionError(MaxRetryError(None, "/", NewConnectionError(None, "Connection refused")))


def http_error(status):
    response = requests.Response()
    response.status_code = status
    return requests.exceptions.HTTPError(response=response)


class FakeApp:
    def __init__(self, version):
        self.version = version

    def app_version(self):
        if isinstance(self.version, Exception):
            raise self.version
        return self.version


@pytest.fixture
def installed(monkeypatch):
    """Sets what each app reports as its installed version."""
    versions = {}
    monkeypatch.setattr(rv, "build_app", lambda app, app_cfg: FakeApp(versions.get(app, REFUSED)))
    return versions


DOWNLOAD = b"backup"  # what the fake download below writes


def record(app, file, version, sha256=hashlib.sha256(DOWNLOAD).hexdigest()):
    manifest.record(app, file, ["local"], app_version=version, sha256=sha256, size=1, backuparr_version="2.5.0")


# ---------------------------------------------------------------- check ----

def test_a_postgresql_backup_without_a_recorded_version_is_refused(installed):
    """#332's review: its version is the only check the dump suits the app's
    schema, so "unknown" isn't enough for one."""
    installed["radarr"] = "6.4.4.10685"
    manifest.record("radarr", "radarr_1.zip", ["local"], app_version=None, sha256="a", size=1,
                    backuparr_version="3.5.0", postgresql=True)
    with pytest.raises(rv.RestoreVersionError) as exc:
        rv.check("radarr", "radarr_1.zip", {"url": "http://radarr:7878"})
    assert str(exc.value) == ("radarr: this backup holds a PostgreSQL database and its record doesn't say which "
                              "Radarr version made it, so it isn't restored.")


class TargetApp(FakeApp):
    """An app whose driver checks the folder and database a restore will
    replace (Seerr, #301)."""

    def __init__(self, version, problem=None):
        super().__init__(version)
        self.problem, self.checked = problem, 0

    def check_restore_target(self):
        self.checked += 1
        if self.problem:
            raise self.problem


def test_an_apps_restore_target_is_checked_while_it_runs(monkeypatch):
    record("seerr", "seerr_1.zip", "3.5.2")
    app = TargetApp("3.5.2")
    monkeypatch.setattr(rv, "build_app", lambda name, app_cfg: app)
    assert rv.check("seerr", "seerr_1.zip", {"url": "http://seerr:5055"})["status"] == "match"
    assert app.checked == 1
    from apps.seerr import SeerrError
    app.problem = SeerrError("seerr: db/db.sqlite3 in /mnt/seerr isn't the database this Seerr uses now: if Seerr "
                             "uses PostgreSQL, turn on Uses PostgreSQL and add its database login.")
    with pytest.raises(rv.RestoreVersionError) as exc:
        rv.check("seerr", "seerr_1.zip", {"url": "http://seerr:5055"})
    assert str(exc.value) == ("seerr: db/db.sqlite3 in /mnt/seerr isn't the database this Seerr uses now: if Seerr "
                              "uses PostgreSQL, turn on Uses PostgreSQL and add its database login.")

class BackupCheckingApp(TargetApp):
    """An app whose driver also checks the backup picked (#294: AdGuard Home's
    two kinds of backup)."""

    def __init__(self, version, refuse=None):
        super().__init__(version)
        self.refuse, self.asked = refuse, []

    def check_restore_backup(self, file, details):
        self.asked.append((file, details))
        if self.refuse:
            raise self.refuse


def test_the_driver_is_asked_about_the_backup_before_its_target(monkeypatch):
    manifest.record("seerr", "seerr_1.zip", ["local"], app_version="3.5.2", sha256="a", size=1,
                    backuparr_version="3.5.0", details={"method": "folders"})
    app = BackupCheckingApp("3.5.2")
    monkeypatch.setattr(rv, "build_app", lambda name, app_cfg: app)
    assert rv.check("seerr", "seerr_1.zip", {"url": "http://seerr:5055"})["status"] == "match"
    assert app.asked == [("seerr_1.zip", {"method": "folders"})] and app.checked == 1
    from apps.seerr import SeerrError
    app.refuse = SeerrError("seerr: this backup was made another way.")
    with pytest.raises(rv.RestoreVersionError, match="^seerr: this backup was made another way.$"):
        rv.check("seerr", "seerr_1.zip", {"url": "http://seerr:5055"})
    assert app.checked == 1  # the target isn't checked for a backup the driver refused


def test_an_unrecorded_backup_points_to_manual_restore_only_where_its_steps_are_shown(monkeypatch):
    """#294: an app's Manual restore can be for some of its backups only."""
    from core import config_store
    meta = dict(config_store.app_meta("portainer"))
    meta["manual_restore"] = {**meta["manual_restore"], "files": r"\.zip(?:\.enc)?$"}
    monkeypatch.setattr(config_store, "app_meta", lambda name: meta)
    assert rv._not_recorded("portainer", "Portainer", "portainer_1.zip.enc").endswith("use Manual restore below.")
    assert rv._not_recorded("portainer", "Portainer", "portainer_1.json.enc") == (
        "portainer: this backup wasn't recorded when Backuparr made it, so it isn't restored: restore it by hand in "
        "Portainer (see its page in the docs).")


def test_an_app_can_be_restored_stopped_for_only_some_of_its_backups(monkeypatch):
    """#294: AdGuard Home's folder backups (zips) are restored while it's
    stopped, its API backups while it runs."""
    import re
    monkeypatch.setattr(rv, "STOPPED_FOR_RESTORE_FILES", {"radarr": re.compile(r"\.zip(?:\.enc)?$")})
    assert rv.stopped_for_restore("radarr-4k", "radarr-4k_20261216_030000.zip.enc")
    assert rv.stopped_for_restore("radarr", "radarr_20261216_030000.zip")
    assert not rv.stopped_for_restore("radarr", "radarr_20261216_030000.json.enc")
    assert not rv.stopped_for_restore("sonarr", "sonarr_20261216_030000.zip")


def test_matching_versions_pass(installed):
    installed["radarr"] = "6.4.4.10685"
    record("radarr", "radarr_1.zip", "6.4.4.10685")
    result = rv.check("radarr", "radarr_1.zip", {"url": "http://radarr:7878"})
    assert result == {"status": "match", "backup_version": "6.4.4.10685", "installed_version": "6.4.4.10685",
                      "message": "This backup is from Radarr 6.4.4.10685, the installed version.", "metadata": None,
                      "postgresql": False, "stays_stopped": False, "database": None, "notices": [], "asks": []}


@pytest.mark.parametrize("app, stays", [("radarr", False), ("bazarr", False), ("seerr", True), ("vaultwarden", True)])
def test_the_check_says_which_app_stays_stopped_until_a_database_restore_is_done(installed, monkeypatch, app, stays):
    # Radarr is started while the restore waits for it; Seerr's files are only written while it's stopped.
    installed[app] = "1.0"
    monkeypatch.setattr(rv, "_database", lambda *args: "postgresql")
    monkeypatch.setattr(rv, "_check_target", lambda *args: None)
    manifest.record(app, f"{app}_1.zip", ["local"], app_version="1.0", sha256="a", size=1, backuparr_version="3.5.0", postgresql=True)
    assert rv.check(app, f"{app}_1.zip", {"url": "http://app"})["stays_stopped"] is stays


def test_the_check_says_whether_a_media_servers_backup_holds_metadata(installed):
    installed["emby"] = "4.10.2.0"
    manifest.record("emby", "emby_1.zip", ["local"], app_version="4.10.2.0", sha256="a", size=1,
                    backuparr_version="3.0.0", metadata=True)
    manifest.record("emby", "emby_2.zip", ["local"], app_version="4.10.2.0", sha256="b", size=1,
                    backuparr_version="3.0.0", metadata=False)
    assert rv.check("emby", "emby_1.zip", {})["metadata"] is True
    assert rv.check("emby", "emby_2.zip", {})["metadata"] is False
    assert rv.check("emby", "emby_3.zip", {})["metadata"] is None  # not read yet
    manifest.record("emby", "emby_4.zip", ["local"], app_version="4.10.2.0", sha256="c", size=1,
                    backuparr_version="3.0.0-beta")  # recorded before the switch existed
    assert rv.check("emby", "emby_4.zip", {})["metadata"] is False


def test_versions_are_compared_normalised(installed):
    installed["tautulli"] = "v2.18.2"
    installed["jellyfin"] = "12.4.0"
    record("tautulli", "tautulli_1.zip", "2.18.2")
    record("jellyfin", "jellyfin_1.zip", "12.4.0")
    assert rv.check("tautulli", "tautulli_1.zip", {})["status"] == "match"
    assert rv.check("jellyfin", "jellyfin_1.zip", {})["status"] == "match"


@pytest.mark.parametrize("backup, now", [("6.4.4.10685", "6.5.0.10700"), ("6.5.0.10700", "6.4.4.10685")])
def test_any_other_version_is_refused_and_names_the_one_to_install(installed, backup, now):
    installed["radarr-4k"] = now
    record("radarr-4k", "radarr-4k_1.zip", backup)
    with pytest.raises(rv.RestoreVersionError) as raised:
        rv.check("radarr-4k", "radarr-4k_1.zip", {})
    assert str(raised.value) == (f"radarr-4k: this backup is from Radarr {backup} and Radarr {now} is installed. "
                                 f"Install Radarr {backup}, then restore.")


def test_lazylibrarian_names_the_image_tag_to_install(installed):
    installed["lazylibrarian"] = "943d297e"
    record("lazylibrarian", "lazylibrarian_1.tgz", "228abd29")
    with pytest.raises(rv.RestoreVersionError, match="Install the LazyLibrarian Docker image whose tag starts with 228abd29, then restore"):
        rv.check("lazylibrarian", "lazylibrarian_1.tgz", {})


def test_lazylibrarian_commits_of_different_lengths_match(installed):
    installed["lazylibrarian"] = "228abd29"
    record("lazylibrarian", "lazylibrarian_1.tgz", "228abd293b7e")
    assert rv.check("lazylibrarian", "lazylibrarian_1.tgz", {})["status"] == "match"


def test_a_backup_without_a_version_is_allowed_with_a_warning(installed):
    installed["sabnzbd"] = "5.1.3"
    record("sabnzbd", "sabnzbd_1.zip", None)
    result = rv.check("sabnzbd", "sabnzbd_1.zip", {})
    assert result["status"] == "unknown"
    assert result["message"] == "This backup doesn't record SABnzbd's version, so it can't be checked against the installed SABnzbd 5.1.3."


def test_a_backup_not_read_yet_is_allowed_with_a_warning(installed):
    installed["tdarr"] = "2.94.03"
    result = rv.check("tdarr", "tdarr_1.zip", {})
    assert result["status"] == "unknown" and result["message"].startswith("This backup's version hasn't been read yet")


def test_an_app_that_cannot_be_asked_stops_the_check(installed):
    record("plex", "plex_1.zip", "1.43")
    with pytest.raises(rv.RestoreVersionError, match="couldn't ask Plex for its version.*Plex must be running for the check"):
        rv.check("plex", "plex_1.zip", {"url": "http://plex:32400"})


@pytest.mark.parametrize("failure, says", [
    (requests.exceptions.Timeout(), "is the app overloaded, or a firewall dropping the traffic? Plex must be"),
    (requests.exceptions.ConnectionError("down"), "reachable from this container. Plex must be"),
])
def test_the_reason_keeps_its_own_ending(installed, failure, says):
    """One full stop after a reason without one, and none after a question."""
    record("plex", "plex_1.zip", "1.43")
    installed["plex"] = failure
    with pytest.raises(rv.RestoreVersionError) as refused:
        rv.check("plex", "plex_1.zip", {"url": "http://plex:32400"})
    assert says in str(refused.value) and "?." not in str(refused.value)


def test_the_checksum_is_verified(tmp_path):
    archive = tmp_path / "radarr_1.zip"
    archive.write_bytes(b"backup")
    assert rv.verify_checksum("radarr", "radarr_1.zip", str(archive)) is False  # nothing recorded
    record("radarr", "radarr_1.zip", "6.4", sha256=manifest.file_sha256(archive))
    assert rv.verify_checksum("radarr", "radarr_1.zip", str(archive)) is True
    archive.write_bytes(b"backup, changed")
    with pytest.raises(rv.RestoreVersionError, match="doesn't match the checksum"):
        rv.verify_checksum("radarr", "radarr_1.zip", str(archive))


# --------------------------------------------------------------- web UI ----

@pytest.fixture
def restores(inline, authed_client, monkeypatch, tmp_path, installed, caplog):
    """Fake downloads and restores, with the real version gate."""
    caplog.set_level(logging.INFO, logger="backuparr")
    calls = []
    work = tmp_path / "work"

    def fetch(root, app, filename=None, wait=None):
        work.mkdir(exist_ok=True)
        path = work / filename
        path.write_bytes(DOWNLOAD)
        calls.append(("fetch", app, filename))
        return str(work), str(path), filename

    monkeypatch.setattr(restore_actions, "fetch_backup", fetch)
    monkeypatch.setattr(restore_actions, "list_backups", lambda root, app, wait=None: [f"{app}_2.zip"])
    monkeypatch.setattr(restore_actions, "restore_app", lambda app, *a, **kw: calls.append(("restore", app)) or {})
    apps = {name: {"enabled": True, "url": f"http://{name}:1", "api_key": f"{name}-key"} for name in ("radarr", "sabnzbd")}
    apps["plex"] = {"enabled": True, "url": "http://plex:1", "api_key": "plex-key", "data_dir": "/mnt/plex"}
    assert authed_client.post("/api/config", json={"apps": apps}).status_code == 200
    return calls


def restore_result(client, app, **body):
    response = client.post(f"/api/restore/local/{app}", json={"confirm": True, **body})
    assert response.status_code == 200
    return client.get("/api/restore/status").get_json()


def test_the_restore_tab_check_reports_the_result(authed_client, restores, installed):
    installed["radarr"] = "6.4"
    record("radarr", "radarr_1.zip", "6.4")
    response = authed_client.post("/api/restore/local/radarr/check", json={"file": "radarr_1.zip"})
    assert response.status_code == 200 and response.get_json()["status"] == "match"
    installed["radarr"] = "6.5"
    response = authed_client.post("/api/restore/local/radarr/check", json={"file": "radarr_1.zip"})
    assert response.status_code == 200
    assert response.get_json() == {"status": "refused", "message": "this backup is from Radarr 6.4 and Radarr 6.5 is installed. Install Radarr 6.4, then restore."}


def test_the_check_refuses_a_bad_filename(authed_client, restores):
    response = authed_client.post("/api/restore/local/radarr/check", json={"file": "../config.json"})
    assert response.status_code == 400


def test_a_mismatched_restore_fails_before_anything_is_downloaded(authed_client, restores, installed):
    installed["radarr"] = "6.5"
    record("radarr", "radarr_1.zip", "6.4")
    state = restore_result(authed_client, "radarr", file="radarr_1.zip")
    assert state["ok"] is False and "Install Radarr 6.4, then restore" in state["error"]
    assert restores == []


def test_a_matching_restore_verifies_the_download_and_runs(authed_client, restores, installed):
    installed["radarr"] = "6.4"
    record("radarr", "radarr_1.zip", "6.4")
    state = restore_result(authed_client, "radarr", file="radarr_1.zip")
    assert state["ok"] is True and restores == [("fetch", "radarr", "radarr_1.zip"), ("restore", "radarr")]
    log = "\n".join(state["log"])
    assert "This backup is from Radarr 6.4, the installed version." in log
    assert "the download matches the backup's checksum" in log


def test_a_download_that_does_not_match_its_checksum_is_not_restored(authed_client, restores, installed):
    installed["radarr"] = "6.4"
    record("radarr", "radarr_1.zip", "6.4", sha256="0" * 64)
    state = restore_result(authed_client, "radarr", file="radarr_1.zip")
    assert state["ok"] is False and "doesn't match the checksum" in state["error"]
    assert restores == [("fetch", "radarr", "radarr_1.zip")]


def test_without_a_file_the_newest_backup_is_checked_and_restored(authed_client, restores, installed):
    installed["sabnzbd"] = "5.1.3"
    state = restore_result(authed_client, "sabnzbd")
    assert state["ok"] is True and state["file"] == "sabnzbd_2.zip"
    assert any("hasn't been read yet" in line for line in state["log"])


def test_a_stopped_app_restores_after_the_tab_checked_it_while_running(authed_client, restores, installed):
    record("plex", "plex_1.zip", "1.43")
    installed["plex"] = "1.43"
    assert authed_client.post("/api/restore/local/plex/check", json={"file": "plex_1.zip"}).status_code == 200
    del installed["plex"]  # stopped for the restore
    state = restore_result(authed_client, "plex", file="plex_1.zip")
    assert state["ok"] is True and ("restore", "plex") in restores


def test_the_restore_tab_opened_again_keeps_the_check_of_an_app_stopped_since(authed_client, restores, installed):
    """Also after a restore that stopped partway, which says to restore again
    before the app is started."""
    record("plex", "plex_1.zip", "1.43")
    record("plex", "plex_2.zip", "1.43")

    def check(file):
        return authed_client.post("/api/restore/local/plex/check", json={"file": file}).get_json()
    installed["plex"] = "1.43"
    while_running = check("plex_1.zip")
    del installed["plex"]
    assert while_running["status"] == "match" and check("plex_1.zip") == while_running
    assert check("plex_2.zip")["status"] == "refused"  # another backup wasn't checked
    # A proxy in front of it says so, or drops its route, as Traefik does.
    for gone in (requests.exceptions.ConnectTimeout(), http_error(502), http_error(404)):
        installed["plex"] = gone
        assert check("plex_1.zip") == while_running
    # It answers, or may still run: what's wrong is said, not hidden.
    for running in ("1.44", http_error(401), http_error(429), requests.exceptions.ReadTimeout(),
                    AppError("plex: access denied"), requests.exceptions.SSLError("bad certificate")):
        installed["plex"] = running
        assert check("plex_1.zip")["status"] == "refused", running


@pytest.fixture(scope="module")
def ports():
    """{what's there: its port}: nothing, as for an app that's stopped, a
    proxy in front of a stopped one, one that has dropped its route, one that
    limits requests, a page of something else, and an app that refuses the
    key."""
    def server(status):
        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(status)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")
            do_POST = do_GET

            def log_message(self, *args):
                pass
        httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        return httpd
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        nothing = free.getsockname()[1]
    servers = {"proxy": server(502), "no route": server(404), "limits": server(429), "something else": server(200), "refuses": server(401)}
    yield {"nothing": nothing, **{name: httpd.server_port for name, httpd in servers.items()}}
    for httpd in servers.values():
        httpd.shutdown()
        httpd.server_close()


@pytest.mark.parametrize("app", sorted({*rv.STOPPED_FOR_RESTORE, *rv.STOPPED_FOR_RESTORE_FILES, "radarr", "bazarr"}))
def test_an_app_that_stopped_is_told_from_one_that_refuses(ports, app):
    for what, port in ports.items():
        cfg = {"url": f"http://127.0.0.1:{port}", "api_key": "k" * 32, "data_dir": "/nonexistent", "username": "u", "password": "p"}
        with pytest.raises(rv.RestoreVersionError) as raised:
            rv.installed_version(app, cfg)
        assert isinstance(raised.value, rv.NoAnswer) == (what in ("nothing", "proxy", "no route")), what


def test_a_stopped_app_that_was_never_checked_is_refused(authed_client, restores, installed):
    record("plex", "plex_1.zip", "1.43")
    state = restore_result(authed_client, "plex", file="plex_1.zip")
    assert state["ok"] is False
    assert "Start Plex, pick the backup on the Restore tab so its version is checked, then stop Plex and restore" in state["error"]
    assert restores == []


def test_a_refused_check_does_not_let_a_stopped_app_restore(authed_client, restores, installed):
    record("plex", "plex_1.zip", "1.43")
    installed["plex"] = "1.44"
    assert authed_client.post("/api/restore/local/plex/check", json={"file": "plex_1.zip"}).get_json()["status"] == "refused"
    del installed["plex"]
    assert restore_result(authed_client, "plex", file="plex_1.zip")["ok"] is False
    assert restores == []


def test_a_check_for_another_backup_does_not_count(authed_client, restores, installed):
    record("plex", "plex_1.zip", "1.43")
    record("plex", "plex_2.zip", "1.43")
    installed["plex"] = "1.43"
    authed_client.post("/api/restore/local/plex/check", json={"file": "plex_2.zip"})
    del installed["plex"]
    assert restore_result(authed_client, "plex", file="plex_1.zip")["ok"] is False


def test_a_stopped_app_hears_why_a_backup_without_a_version_isnt_restored(authed_client, restores, installed):
    """#332's second review: not "pick it on the Restore tab", which then
    refuses it anyway, but the reason, at once."""
    manifest.record("radarr", "radarr_1.zip", ["local"], app_version=None, sha256="a", size=1,
                    backuparr_version="3.5.0", postgresql=True)
    state = restore_result(authed_client, "radarr", file="radarr_1.zip")  # Radarr stopped: it doesn't answer
    assert state["ok"] is False and restores == []
    assert state["error"] == ("Radarr: this backup holds a PostgreSQL database and its record doesn't say which Radarr "
                              "version made it, so it isn't restored.")


def test_a_check_of_another_folder_at_the_same_url_does_not_count(authed_client, restores, installed):
    """#332's review: Seerr's check proves the folder and database are the
    app's at that URL, so it stands only for that folder and database."""
    record("plex", "plex_1.zip", "1.43")
    installed["plex"] = "1.43"
    checked = {"file": "plex_1.zip", "override": {"url": "", "data_dir": "/mnt/plex-a"}}
    assert authed_client.post("/api/restore/local/plex/check", json=checked).get_json()["status"] == "match"
    del installed["plex"]
    assert restore_result(authed_client, "plex", file="plex_1.zip", override={"data_dir": "/mnt/plex-b"})["ok"] is False
    assert restores == []
    assert restore_result(authed_client, "plex", file="plex_1.zip", override={"data_dir": "/mnt/plex-a"})["ok"] is True


def test_a_stopped_app_still_running_with_another_version_is_refused(authed_client, restores, installed):
    record("plex", "plex_1.zip", "1.43")
    installed["plex"] = "1.43"
    authed_client.post("/api/restore/local/plex/check", json={"file": "plex_1.zip"})
    installed["plex"] = "1.44"  # upgraded since the check, and still answering
    state = restore_result(authed_client, "plex", file="plex_1.zip")
    assert state["ok"] is False and "Install Plex 1.43, then restore" in state["error"]


# ------------------------------------------------------- recorded only ----

@pytest.fixture
def recorded_only(monkeypatch):
    """Radarr as an app whose backups are restored only when recorded as
    they were made (RECORDED_ONLY: Dispatcharr's rule, #292)."""
    monkeypatch.setattr(rv, "RECORDED_ONLY", {"radarr"})


def test_a_recorded_only_apps_backup_needs_its_record_and_version(installed, recorded_only):
    installed["radarr"] = "6.4"
    manifest.add_found("radarr", "radarr_1.zip", "local", app_version="6.4", sha256="a" * 64, size=1,
                       expected_generation=manifest.generation())
    with pytest.raises(rv.BackupRefused) as exc:
        rv.check("radarr", "radarr_1.zip", {"url": "http://radarr:7878"})  # found on a destination at startup
    assert str(exc.value) == ("radarr: this backup wasn't recorded when Backuparr made it, so it isn't restored: "
                              "restore it by hand in Radarr (see its page in the docs).")
    with pytest.raises(rv.BackupRefused):
        rv.check("radarr", "radarr_9.zip", {"url": "http://radarr:7878"})  # no record at all
    record("radarr", "radarr_2.zip", None)
    with pytest.raises(rv.BackupRefused) as exc:
        rv.check("radarr", "radarr_2.zip", {"url": "http://radarr:7878"})
    assert str(exc.value) == "radarr: this backup's record doesn't say which Radarr version made it, so it isn't restored."
    record("radarr", "radarr_3.zip", "6.4")
    assert rv.check("radarr", "radarr_3.zip", {"url": "http://radarr:7878"})["status"] == "match"


def test_a_recorded_only_backup_without_its_checksum_isnt_restored(authed_client, restores, installed, recorded_only):
    installed["radarr"] = "6.4"
    record("radarr", "radarr_1.zip", "6.4", sha256=None)
    state = restore_result(authed_client, "radarr", file="radarr_1.zip")
    assert state["ok"] is False and "wasn't recorded when Backuparr made it" in state["error"]
    assert restores == [("fetch", "radarr", "radarr_1.zip")]
    record("radarr", "radarr_2.zip", "6.4")
    state = restore_result(authed_client, "radarr", file="radarr_2.zip")
    assert state["ok"] is True and restores[-1] == ("restore", "radarr")


def test_require_recorded_without_a_dump_holds_the_same_record_version_and_checksum(recorded_only):
    record("radarr", "radarr_1.zip", "6.4")
    rv.require_recorded("radarr", "radarr_1.zip", True, postgresql=False)
    with pytest.raises(rv.RestoreVersionError, match="wasn't recorded when Backuparr made it"):
        rv.require_recorded("radarr", "radarr_1.zip", False, postgresql=False)
    record("radarr", "radarr_2.zip", None)
    with pytest.raises(rv.BackupRefused, match="doesn't say which Radarr version made it"):
        rv.require_recorded("radarr", "radarr_2.zip", True, postgresql=False)
