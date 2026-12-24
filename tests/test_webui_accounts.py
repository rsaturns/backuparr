"""Account routes: first-run setup, login, lockout, logout, the public reset
route and the auth gate in front of every other route."""
import errno
import os
import subprocess
import time

import pytest

from core import auth_store
from destinations import rclone_util

PASSWORD = "test-password"
REAL_RUN = rclone_util._run  # isolated_webui stubs it out


def creds(username="admin", password=PASSWORD):
    return {"username": username, "password": password}


@pytest.fixture
def anonymous(isolated_webui):
    """An account exists, but this client is not logged in."""
    auth_store.set_credentials("admin", PASSWORD)
    return isolated_webui.app.test_client()


# --- first-run setup -------------------------------------------------------

def test_a_fresh_install_sends_every_page_and_api_call_to_setup(isolated_webui):
    client = isolated_webui.app.test_client()
    for path in ("/", "/login", "/api/config", "/api/history/local"):
        response = client.get(path)
        assert response.status_code == 302 and response.headers["Location"] == "/setup", path
    assert client.get("/setup").status_code == 200
    assert client.post("/api/login", json=creds()).status_code == 400


@pytest.mark.parametrize("body, message", [
    ({}, "required"),
    ({"username": "", "password": PASSWORD}, "required"),
    ({"username": "   ", "password": PASSWORD}, "required"),
    ({"username": "admin", "password": ""}, "required"),
    ({"username": "admin", "password": "short"}, "at least 8"),
])
def test_setup_validates_the_account(isolated_webui, body, message):
    response = isolated_webui.app.test_client().post("/api/setup", json=body)
    assert response.status_code == 400 and message in response.get_json()["error"]
    assert not auth_store.has_credentials()


def test_setup_creates_the_account_logs_in_and_can_only_run_once(isolated_webui):
    client = isolated_webui.app.test_client()
    assert client.post("/api/setup", json=creds("  admin  ")).status_code == 200
    assert auth_store.has_credentials()
    assert client.get("/api/restore/status").status_code == 200

    assert client.post("/api/setup", json=creds("other")).status_code == 403
    assert client.get("/setup").headers["Location"] == "/login"
    assert auth_store.verify_password("admin", PASSWORD)  # the username was trimmed
    assert not auth_store.verify_password("other", PASSWORD)


def test_the_password_is_not_stored_in_plaintext(isolated_webui):
    isolated_webui.app.test_client().post("/api/setup", json=creds())
    stored = open(auth_store.AUTH_PATH).read()
    assert PASSWORD not in stored and "argon2" in stored


# --- login / logout --------------------------------------------------------

def test_login_accepts_the_right_password_and_rejects_the_wrong_one(anonymous):
    assert anonymous.post("/api/login", json=creds(password="wrong-password")).status_code == 401
    assert anonymous.get("/api/restore/status").status_code == 401
    assert anonymous.post("/api/login", json=creds()).status_code == 200
    assert anonymous.get("/api/restore/status").status_code == 200


def test_login_trims_the_username_and_ignores_a_missing_body(anonymous):
    assert anonymous.post("/api/login", json=creds(" admin ")).status_code == 200
    assert anonymous.post("/api/logout", json={}).status_code == 200
    assert anonymous.post("/api/login", data="garbage", content_type="application/json").status_code == 401


def test_an_already_logged_in_visitor_skips_the_login_page(anonymous):
    assert anonymous.get("/login").status_code == 200
    anonymous.post("/api/login", json=creds())
    assert anonymous.get("/login").headers["Location"] == "/"


def test_logout_ends_the_session(anonymous):
    anonymous.post("/api/login", json=creds())
    assert anonymous.post("/api/logout", json={}).status_code == 200
    assert anonymous.get("/api/restore/status").status_code == 401
    assert anonymous.get("/").headers["Location"] == "/login"


def test_logout_works_without_a_session(anonymous):
    assert anonymous.post("/api/logout", json={}).status_code == 200


def test_sessions_are_permanent_cookies_that_script_cannot_read(anonymous):
    response = anonymous.post("/api/login", json=creds())
    cookie = response.headers["Set-Cookie"]
    assert "HttpOnly" in cookie and "SameSite=Lax" in cookie and "Expires=" in cookie


# --- lockout ---------------------------------------------------------------

def test_five_failures_lock_the_address_out_even_for_the_right_password(anonymous):
    for _ in range(5):
        assert anonymous.post("/api/login", json=creds(password="nope-nope")).status_code == 401
    locked = anonymous.post("/api/login", json=creds())
    assert locked.status_code == 429 and "try again in" in locked.get_json()["error"]


def test_a_successful_login_clears_earlier_failures(anonymous, isolated_webui):
    for _ in range(4):
        anonymous.post("/api/login", json=creds(password="nope-nope"))
    assert anonymous.post("/api/login", json=creds()).status_code == 200
    assert "127.0.0.1" not in isolated_webui.auth._LOGIN_FAILURES


def test_lockout_grows_with_each_failure_then_caps(isolated_webui):
    now = time.monotonic()
    remaining = isolated_webui.auth._login_lockout_remaining
    cases = {4: 0, 5: 5, 6: 10, 7: 20, 9: 80, 11: 300, 40: 300}
    for failures, expected in cases.items():
        isolated_webui.auth._LOGIN_FAILURES["10.0.0.1"] = (failures, now)
        assert remaining("10.0.0.1") == pytest.approx(expected, abs=1), failures


def test_lockout_expires_and_old_records_are_forgotten(isolated_webui):
    failures = isolated_webui.auth._LOGIN_FAILURES
    failures["10.0.0.1"] = (5, time.monotonic() - 6)  # a 5s lockout, 6s ago
    failures["10.0.0.2"] = (50, time.monotonic() - isolated_webui.auth._LOGIN_FAILURE_TTL - 1)
    assert isolated_webui.auth._login_lockout_remaining("10.0.0.1") == 0
    assert "10.0.0.2" not in failures


def test_lockout_is_tracked_per_address(isolated_webui):
    isolated_webui.auth._LOGIN_FAILURES["10.0.0.1"] = (9, time.monotonic())
    assert isolated_webui.auth._login_lockout_remaining("10.0.0.1") > 0
    assert isolated_webui.auth._login_lockout_remaining("10.0.0.2") == 0


# --- the auth gate ---------------------------------------------------------

PROTECTED = [
    ("GET", "/api/config"), ("POST", "/api/config"),
    ("POST", "/api/test/radarr"), ("POST", "/api/trust-certificate/radarr"), ("POST", "/api/test-notify"), ("POST", "/api/test-destination/local"),
    ("POST", "/api/discovery/prowlarr"), ("GET", "/api/discovery/prowlarr/x"),
    ("POST", "/api/plex/auth"), ("GET", "/api/plex/auth/x"), ("DELETE", "/api/plex/auth/x"),
    ("POST", "/api/backup/run"), ("POST", "/api/backup/cancel"), ("GET", "/api/backup/status"),
    ("GET", "/api/history/local"), ("DELETE", "/api/history/local/radarr/a.zip"),
    ("GET", "/api/history/local/radarr/a.zip/download"),
    ("GET", "/api/storage"), ("POST", "/api/storage/estimate"), ("GET", "/api/storage/local/space"),
    ("GET", "/api/restore/status"), ("GET", "/api/restore/local/radarr/backups"),
    ("POST", "/api/restore/local/sabnzbd/preview"), ("POST", "/api/restore/local/radarr"), ("POST", "/api/restore/local/radarr/check"),
    ("GET", "/api/runlogs"), ("GET", "/api/secrets-key"), ("POST", "/api/backuparr/restore"), ("POST", "/api/password"), ("POST", "/api/secrets-key/acknowledge"), ("GET", "/api/runlogs/radarr/radarr_20261101_030000"),
    ("GET", "/api/encryption-notice"), ("POST", "/api/encryption-notice/acknowledge"),
    ("POST", "/api/history/local/delete"), ("POST", "/api/history/local/download"),
    ("GET", "/api/history/local/download/x"), ("GET", "/api/history/local/download/x/file"),
    ("GET", "/api/destinations/gdrive/oauth/start"), ("GET", "/api/destinations/gdrive/oauth/callback"),
    ("POST", "/api/destinations/gdrive/access-token"), ("POST", "/api/destinations/gdrive/folder"),
    ("POST", "/api/destinations/gdrive/disconnect"), ("POST", "/api/destinations/onedrive/connect"),
    ("POST", "/api/destinations/onedrive/disconnect"),
    ("POST", "/api/destinations/dropbox/connect"), ("POST", "/api/destinations/dropbox/disconnect"),
    ("POST", "/api/destinations/local/disconnect"),
    ("POST", "/api/destinations/proton/connect"), ("GET", "/api/destinations/proton/connect"),
    ("POST", "/api/destinations/proton/connect/cancel"), ("POST", "/api/destinations/proton/disconnect"),
    ("POST", "/api/ha/token"), ("POST", "/api/ha/disable"),
    ("GET", "/api/https"), ("POST", "/api/https/only"),
]


@pytest.mark.parametrize("method, path", PROTECTED)
def test_every_api_route_requires_a_login(anonymous, method, path):
    response = anonymous.open(path, method=method, json={})
    assert response.status_code == 401
    assert response.get_json() == {"error": "authentication required"}


def test_the_dashboard_redirects_visitors_to_the_login_page(anonymous):
    assert anonymous.get("/").headers["Location"] == "/login"


def test_static_files_need_no_login(anonymous):
    assert anonymous.get("/static/style.css").status_code == 200


def test_every_registered_api_route_is_covered_by_the_gate_list(isolated_webui):
    public = {"/api/logout", "/api/reset", "/api/setup", "/api/setup/restore", "/api/login",
              # Home Assistant's: a bearer token of their own (test_webui_ha.py).
              "/api/ha/status", "/api/ha/status/<app_id>"}
    routes = {rule.rule for rule in isolated_webui.app.url_map.iter_rules() if rule.rule.startswith("/api/")}
    listed = {path for _, path in PROTECTED}

    def normalise(rule):
        return rule.replace("<job_id>", "x").replace("<dest_id>", "local").replace("<app_name>", "radarr").replace("<filename>", "a.zip").replace("<run_id>", "radarr_20261101_030000")

    uncovered = {normalise(rule) for rule in routes - public} - listed - {"/api/restore/local/sabnzbd/backups"}
    assert not uncovered, f"add these routes to PROTECTED: {sorted(uncovered)}"


# --- reset (deliberately reachable without a session) -----------------------

def seed_state(webui, client):
    client.post("/api/config", json={"apps": {"radarr": {"enabled": True, "url": "http://r", "api_key": "k"}}})
    backups = os.path.join(webui.destinations.destination_util.DEFAULT_LOCAL_DIR)
    os.makedirs(os.path.join(backups, "radarr"))
    open(os.path.join(backups, "radarr", "radarr_20261001_030000.zip"), "w").write("data")
    for path in (os.environ["RCLONE_CONFIG"], os.environ["RCLONE_CONFIG_PASS_FILE"]):
        open(path, "w").write("x")
    return backups


@pytest.mark.parametrize("body", [{}, {"confirm": ""}, {"confirm": "yes"}, {"confirm": "I-WANT-TO-RESET-AND-DELETE-FILES"}])
def test_reset_needs_the_exact_phrase_and_deletes_nothing_without_it(isolated_webui, authed_client, body):
    backups = seed_state(isolated_webui, authed_client)
    response = authed_client.post("/api/reset", json=body)
    assert response.status_code == 400
    assert os.path.exists(auth_store.AUTH_PATH) and os.path.exists(backups) and os.path.exists(isolated_webui.auth.CONFIG_PATH)


def test_reset_forgets_the_old_installs_last_run(isolated_webui, authed_client):
    # Home Assistant's status would go on naming its problem.
    seed_state(isolated_webui, authed_client)
    isolated_webui.runs.RUN_STATE["problems"] = ["destination gdrive: isn't connected"]
    authed_client.post("/api/reset", json={"confirm": isolated_webui.auth.RESET_CONFIRM_PHRASE})
    assert isolated_webui.runs.RUN_STATE["problems"] == []


def test_reset_wipes_all_local_state_and_returns_to_setup(isolated_webui, authed_client):
    backups = seed_state(isolated_webui, authed_client)
    anonymous = isolated_webui.app.test_client()  # reset is the forgot-password path: no login needed
    warning = anonymous.get("/login").get_data(as_text=True)
    assert "Your cloud destination connections, including Cloud Storage keys" in warning
    assert "Backups already uploaded to a cloud destination stay there after reset." in warning

    response = anonymous.post("/api/reset", json={"confirm": isolated_webui.auth.RESET_CONFIRM_PHRASE})
    assert response.status_code == 200 and response.get_json() == {"ok": True, "warnings": []}

    assert os.listdir(backups) == []  # Backuparr's archives and their app folder are gone
    for path in (isolated_webui.auth.CONFIG_PATH, auth_store.AUTH_PATH, os.environ["RCLONE_CONFIG"],
                 os.environ["RCLONE_CONFIG_PASS_FILE"], os.environ["BACKUPARR_SECRET_KEY_PATH"],
                 isolated_webui.auth.secrets_crypto.KEY_PATH):
        assert not os.path.exists(path), path
    assert anonymous.get("/").headers["Location"] == "/setup"


@pytest.fixture
def rclone(monkeypatch):
    """The commands run on rclone.conf: (arguments, what was typed in, the
    password in the environment, whether rclone.conf was gone by then)."""
    calls = []

    def run(command, **kwargs):
        calls.append((command[1:], kwargs.get("input"), os.environ["RCLONE_CONFIG_PASS"], not os.path.exists(os.environ["RCLONE_CONFIG"])))
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(rclone_util, "_run", REAL_RUN)
    monkeypatch.setattr(rclone_util.subprocess, "run", run)
    return calls


def password_from_file(monkeypatch, path, password="generated-at-the-first-start"):
    """As the entrypoint leaves it when the password is from a file."""
    monkeypatch.setenv("RCLONE_CONFIG_PASS", password)
    for name in ("RCLONE_CONFIG_PASS_FILE", "BACKUPARR_RCLONE_PASS_FILE"):
        monkeypatch.setenv(name, str(path))


@pytest.mark.parametrize("file", ["there", "deleted meanwhile"])
def test_reset_starts_rclone_conf_over_encrypted_with_a_new_password(isolated_webui, authed_client, monkeypatch, rclone, file):
    # rclone keeps a file as it finds it: without one, the next destination
    # connected would be stored in plain text until a restart.
    seed_state(isolated_webui, authed_client)
    password_file = os.environ["RCLONE_CONFIG_PASS_FILE"]
    if file != "there":
        os.remove(password_file)
    password_from_file(monkeypatch, password_file)
    authed_client.post("/api/reset", json={"confirm": isolated_webui.auth.RESET_CONFIRM_PHRASE})
    password = open(password_file).read().strip()
    assert len(password) == 44 and password != "generated-at-the-first-start"  # the next start reads this one
    assert rclone == [(["config", "encryption", "set"], f"{password}\n{password}\n", password, True)]
    assert os.stat(password_file).st_mode & 0o777 == 0o600


def test_reset_keeps_a_password_of_the_users_own_for_rclone_conf(isolated_webui, authed_client, monkeypatch, rclone):
    seed_state(isolated_webui, authed_client)  # with an old rclone.pass that isn't used
    monkeypatch.setenv("RCLONE_CONFIG_PASS", "from-a-docker-secret")
    authed_client.post("/api/reset", json={"confirm": isolated_webui.auth.RESET_CONFIRM_PHRASE})
    assert [call[1:3] for call in rclone] == [("from-a-docker-secret\nfrom-a-docker-secret\n", "from-a-docker-secret")]
    assert not os.path.exists(os.environ["RCLONE_CONFIG_PASS_FILE"])


def test_a_setup_in_another_tab_during_the_reset_gets_the_new_key(isolated_webui, authed_client, monkeypatch):
    # rclone can take minutes, and the setup doesn't wait for it: the old key
    # is the one the user would save, and it opens nothing any more.
    seed_state(isolated_webui, authed_client)
    monkeypatch.setenv("RCLONE_CONFIG_PASS", "from-a-docker-secret")
    old_key = isolated_webui.auth.secrets_crypto.current_key()
    other_tab, shown = isolated_webui.app.test_client(), []

    def run(command, **kwargs):
        assert other_tab.post("/api/setup", json={"username": "new", "password": "a-new-password"}).status_code == 200
        shown.append(other_tab.get("/api/secrets-key").get_json().get("key"))
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(rclone_util, "_run", REAL_RUN)
    monkeypatch.setattr(rclone_util.subprocess, "run", run)
    assert authed_client.post("/api/reset", json={"confirm": isolated_webui.auth.RESET_CONFIRM_PHRASE}).status_code == 200
    assert shown == [isolated_webui.auth.secrets_crypto.current_key()] and shown != [old_key]


def forgotten(webui):
    """Whether a reset dropped what's in memory too."""
    return webui.auth.secrets_crypto._fernet is None and not os.path.exists(auth_store.AUTH_PATH)


def test_reset_keeps_a_password_file_that_cant_be_changed(isolated_webui, authed_client, monkeypatch, rclone, tmp_path, caplog):
    # Such as a Docker secret: the next start reads the same password again.
    seed_state(isolated_webui, authed_client)
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    (secrets / "rclone").write_text("the-users-own\n")
    password_from_file(monkeypatch, secrets / "rclone", "the-users-own")
    secrets.chmod(0o500)
    try:
        response = authed_client.post("/api/reset", json={"confirm": isolated_webui.auth.RESET_CONFIRM_PHRASE})
    finally:
        secrets.chmod(0o700)
    assert response.status_code == 200 and forgotten(isolated_webui)
    assert [call[1:3] for call in rclone] == [("the-users-own\nthe-users-own\n", "the-users-own")]
    assert (secrets / "rclone").read_text() == "the-users-own\n"
    assert f"rclone.conf keeps the password in {secrets / 'rclone'}, which can't be changed (Permission denied)" in caplog.text


def test_reset_locks_rclone_conf_with_the_password_the_next_start_reads(isolated_webui, authed_client, monkeypatch, rclone):
    # A disk that fails once the new password is in place.
    seed_state(isolated_webui, authed_client)
    password_file = os.environ["RCLONE_CONFIG_PASS_FILE"]
    password_from_file(monkeypatch, password_file)
    write = rclone_util.atomic_file.write_private

    def fails_late(path, data):
        write(path, data)
        if path == password_file:
            raise OSError(5, "Input/output error")

    monkeypatch.setattr(rclone_util.atomic_file, "write_private", fails_late)
    authed_client.post("/api/reset", json={"confirm": isolated_webui.auth.RESET_CONFIRM_PHRASE})
    assert [call[2] for call in rclone] == [open(password_file).read().strip()]


def test_reset_never_locks_rclone_conf_with_a_password_thats_gone(isolated_webui, authed_client, monkeypatch, rclone, tmp_path, caplog):
    # The next start couldn't read rclone.conf, so it wouldn't start.
    seed_state(isolated_webui, authed_client)
    secrets = tmp_path / "secrets"
    secrets.mkdir(mode=0o500)  # its password file is gone, and a new one can't be made
    password_from_file(monkeypatch, secrets / "rclone")
    response = authed_client.post("/api/reset", json={"confirm": isolated_webui.auth.RESET_CONFIRM_PHRASE})
    assert response.status_code == 200 and forgotten(isolated_webui)
    assert rclone == [] and not os.path.exists(os.environ["RCLONE_CONFIG"])
    left = (f"couldn't make a new rclone.conf (no password could be saved in {secrets / 'rclone'}: Permission denied): "
            "restart Backuparr before connecting a cloud destination")
    assert left in caplog.text and response.get_json()["warnings"] == [left]


def test_reset_goes_on_when_rclone_conf_cant_be_deleted(isolated_webui, authed_client, monkeypatch, rclone, tmp_path, caplog):
    seed_state(isolated_webui, authed_client)
    password_file = os.environ["RCLONE_CONFIG_PASS_FILE"]
    open(password_file, "w").write("generated-at-the-first-start\n")
    password_from_file(monkeypatch, password_file)
    folder = tmp_path / "rclone"
    folder.mkdir()
    (folder / "rclone.conf").write_text("RCLONE_ENCRYPT_V0:")
    monkeypatch.setenv("RCLONE_CONFIG", str(folder / "rclone.conf"))
    folder.chmod(0o500)
    try:
        response = authed_client.post("/api/reset", json={"confirm": isolated_webui.auth.RESET_CONFIRM_PHRASE})
    finally:
        folder.chmod(0o700)
    assert response.status_code == 200 and forgotten(isolated_webui)
    # It still needs its password.
    assert rclone == [] and open(password_file).read() == "generated-at-the-first-start\n"
    left = (f"couldn't delete {folder / 'rclone.conf'} (Permission denied), which can hold your cloud destinations' logins - "
            "delete it by hand")
    assert left in caplog.text and response.get_json()["warnings"] == [left]


def test_reset_works_when_rclone_conf_cant_be_started_over(isolated_webui, authed_client, monkeypatch, rclone, caplog):
    seed_state(isolated_webui, authed_client)
    monkeypatch.setenv("RCLONE_CONFIG_PASS", "from-a-docker-secret")
    monkeypatch.setattr(rclone_util.subprocess, "run", lambda command, **kwargs: subprocess.CompletedProcess(command, 1, "", "no room"))
    response = authed_client.post("/api/reset", json={"confirm": isolated_webui.auth.RESET_CONFIRM_PHRASE})
    assert response.status_code == 200
    left = "couldn't make a new rclone.conf (no room): restart Backuparr before connecting a cloud destination"
    assert left in caplog.text and "from-a-docker-secret" not in caplog.text and response.get_json()["warnings"] == [left]


# The files a reset deletes: the first two, or it hasn't worked; the others.
OWN_FILES = {
    "settings": lambda webui: webui.auth.CONFIG_PATH, "login": lambda webui: auth_store.AUTH_PATH,
    "session key": lambda webui: webui.auth.SECRET_KEY_PATH, "encryption key": lambda webui: webui.auth.secrets_crypto.KEY_PATH,
    "signed in": lambda webui: webui.auth.session_store.SESSIONS_PATH, "backup record": lambda webui: webui.auth.manifest.path(),
    "run logs": lambda webui: webui.auth.runlog.path(), "app copies": lambda webui: webui.auth.app_copies.path()}


@pytest.fixture
def undeletable(isolated_webui, authed_client, monkeypatch, rclone):
    """undeletable(what): a reset while that file can't be deleted, as one
    mounted on its own. Its path, and the reset's answer."""
    seed_state(isolated_webui, authed_client)
    monkeypatch.setenv("RCLONE_CONFIG_PASS", "from-a-docker-secret")
    for path in OWN_FILES.values():
        if not os.path.exists(path(isolated_webui)):
            open(path(isolated_webui), "w").write("{}")

    def reset(what):
        kept, remove = OWN_FILES[what](isolated_webui), os.remove

        def busy(path, *args, **kwargs):
            if path == kept:
                raise OSError(errno.EBUSY, "Device or resource busy", path)
            return remove(path, *args, **kwargs)
        with monkeypatch.context() as patch:
            patch.setattr(os, "remove", busy)
            return kept, authed_client.post("/api/reset", json={"confirm": isolated_webui.auth.RESET_CONFIRM_PHRASE})
    return reset


@pytest.mark.parametrize("what", list(OWN_FILES)[2:])
def test_reset_goes_on_past_a_file_it_cant_delete(isolated_webui, undeletable, rclone, what):
    """Once the login is gone, so is the login page with the reset on it: the
    cloud destinations' logins, deleted last, would stay for good."""
    kept, response = undeletable(what)
    then = ", so the encryption key stays the same" if what == "encryption key" else " - delete it by hand"
    assert response.status_code == 200 and response.get_json()["warnings"] == [f"couldn't delete {kept} (Device or resource busy){then}"]
    assert [path(isolated_webui) for path in OWN_FILES.values() if os.path.exists(path(isolated_webui))] == [kept]
    assert [call[3] for call in rclone] == [True] and not os.path.exists(os.environ["RCLONE_CONFIG"])
    if what == "encryption key":
        assert isolated_webui.auth.secrets_crypto.current_key() == open(kept).read().strip()  # not one that's only in memory


@pytest.mark.parametrize("what", list(OWN_FILES)[:2])
def test_a_reset_that_cant_delete_the_settings_or_the_login_fails_and_can_be_tried_again(isolated_webui, authed_client, undeletable, rclone, what):
    kept, response = undeletable(what)
    assert response.status_code == 500 and kept in response.get_json()["error"]
    for other in ("login", "encryption key", "session key"):  # the login page is still there, and what's left can be read
        assert os.path.exists(OWN_FILES[other](isolated_webui)), other
    assert rclone == [] and isolated_webui.app.test_client().get("/login").status_code == 200
    again = authed_client.post("/api/reset", json={"confirm": isolated_webui.auth.RESET_CONFIRM_PHRASE})
    assert again.get_json() == {"ok": True, "warnings": []}
    assert not any(os.path.exists(path(isolated_webui)) for path in OWN_FILES.values())


@pytest.mark.parametrize("state", ["RUN_STATE", "RESTORE_RUN_STATE"])
def test_reset_waits_for_a_running_backup_or_restore(isolated_webui, authed_client, monkeypatch, state):
    """A run going on through a reset would write its record and logs back,
    and back up the reset install as Backuparr's own (#224)."""
    backups = seed_state(isolated_webui, authed_client)
    monkeypatch.setitem(getattr(isolated_webui.runs, state), "running", True)
    response = isolated_webui.app.test_client().post("/api/reset", json={"confirm": isolated_webui.auth.RESET_CONFIRM_PHRASE})
    assert response.status_code == 409
    assert response.get_json() == {"error": "A backup or restore is running - reset when it finishes"}
    assert os.path.exists(auth_store.AUTH_PATH) and os.listdir(backups) and os.path.exists(isolated_webui.auth.CONFIG_PATH)
    assert authed_client.get("/api/config").status_code == 200  # still signed in


def test_reset_removes_only_backuparrs_archives_from_a_custom_local_folder(isolated_webui, authed_client, tmp_path):
    # A custom path may be a share that holds other files: only Backuparr's
    # own <app>/<app>_<timestamp> archives (and app folders left empty) go.
    custom = tmp_path / "nas"
    (custom / "radarr").mkdir(parents=True)
    (custom / "radarr" / "radarr_20261001_030000.zip").write_text("backup")
    (custom / "sonarr").mkdir()
    (custom / "sonarr" / "sonarr_20261001_030000.zip").write_text("backup")
    (custom / "sonarr" / "notes.txt").write_text("mine")
    (custom / "photos").mkdir()
    (custom / "photos" / "holiday.jpg").write_text("mine")
    (custom / "radarr_20261001_030000.zip").write_text("not in an app folder")
    # An extra instance's folder too, even one no longer configured.
    (custom / "radarr-4k").mkdir()
    (custom / "radarr-4k" / "radarr-4k_20261001_030000.zip").write_text("backup")
    (custom / "plex-2").mkdir()
    (custom / "plex-2" / "plex-2_20261001_030000.zip").write_text("not an instance")
    authed_client.post("/api/config", json={"destinations": {"local": {"path": str(custom)}}})
    authed_client.post("/api/reset", json={"confirm": isolated_webui.auth.RESET_CONFIRM_PHRASE})
    assert sorted(p.relative_to(custom).as_posix() for p in custom.rglob("*")) == [
        "photos", "photos/holiday.jpg", "plex-2", "plex-2/plex-2_20261001_030000.zip",
        "radarr_20261001_030000.zip", "sonarr", "sonarr/notes.txt",
    ]


def test_reset_signs_out_the_caller_and_tolerates_missing_files(isolated_webui, authed_client):
    assert authed_client.post("/api/reset", json={"confirm": isolated_webui.auth.RESET_CONFIRM_PHRASE}).status_code == 200
    again = authed_client.post("/api/reset", json={"confirm": isolated_webui.auth.RESET_CONFIRM_PHRASE})
    assert again.status_code == 200
    assert authed_client.get("/api/restore/status").status_code == 302  # nothing left, so back to setup


@pytest.mark.parametrize("error", [PermissionError(13, "Permission denied"), OSError(5, "Input/output error")])
def test_reset_still_resets_when_the_backup_folder_cant_be_cleared(isolated_webui, authed_client, monkeypatch, caplog, error):
    seed_state(isolated_webui, authed_client)

    def unreadable(path):
        raise error
    monkeypatch.setattr(isolated_webui.auth.os, "listdir", unreadable)
    response = authed_client.post("/api/reset", json={"confirm": isolated_webui.auth.RESET_CONFIRM_PHRASE})
    assert response.status_code == 200
    assert not os.path.exists(auth_store.AUTH_PATH) and not os.path.exists(isolated_webui.auth.CONFIG_PATH)
    [left] = response.get_json()["warnings"]
    assert left.startswith("couldn't remove the local backups in ") and left in caplog.text


def test_failed_logins_from_concurrent_requests_all_count(isolated_webui):
    import threading
    threads = [threading.Thread(target=lambda: [isolated_webui.auth._login_record_failure("10.0.0.9") for _ in range(200)])
               for _ in range(6)]  # several request threads at once
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert isolated_webui.auth._LOGIN_FAILURES["10.0.0.9"][0] == 1200
