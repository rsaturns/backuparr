"""What works without a login only answers at an address Backuparr knows
(webui/hosts.py): an IP address, a local name or BACKUPARR_ALLOWED_HOSTS."""
import logging
import os

import pytest

from core import auth_store
from webui import hosts
from webui.forwarded import ForwardedHeaders

PASSWORD = "test-password"
RESET = {"confirm": "i-want-to-reset-and-delete-files"}
CREDS = {"username": "admin", "password": PASSWORD}
UNKNOWN = "backups.example.com"

KNOWN = ["192.168.1.10", "192.168.1.10:8990", "127.0.0.1", "[::1]:8990", "[fd00::5]", "localhost", "LOCALHOST:8990",
         "backuparr:8990", "tower", "my_backuparr:8990", "tower.local", "nas.lan:8990", "nas.home", "nas.home.arpa",
         "nas.internal", "nas.localdomain", "x.localhost", "tower.lan."]
NOT_KNOWN = [UNKNOWN, f"{UNKNOWN}:8990", f"{UNKNOWN}.", "lan.example.com", "nas.lan.example.com", "nas.local.example.com:8990", "192.168.1.10.example.com",
             "evil.test", "", " ", ":8990", "a b.lan", "user@nas.lan", "nas.lan,evil.test",
             "[::1", "[::1].evil.test", "[evil.test]", "nas.lan/evil.test", "nas..lan", ".lan", "évil.lan", "nas.lan:80x"]


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    monkeypatch.delenv("BACKUPARR_ALLOWED_HOSTS", raising=False)
    monkeypatch.delenv("WEBUI_HOST", raising=False)
    monkeypatch.setattr(hosts, "_allowed", frozenset())
    monkeypatch.setattr(hosts, "_logged", set())


@pytest.fixture
def allow(monkeypatch):
    def setting(value):
        monkeypatch.setenv("BACKUPARR_ALLOWED_HOSTS", value)
        hosts.load()
    return setting


def at(host, **headers):
    return {"headers": {"Host": host, **{k.replace("_", "-"): v for k, v in headers.items()}}}


# --- names -----------------------------------------------------------------

@pytest.mark.parametrize("host", KNOWN)
def test_ip_addresses_and_local_names_are_known(host):
    assert hosts.known({"HTTP_HOST": host})


@pytest.mark.parametrize("host", NOT_KNOWN)
def test_other_names_and_malformed_ones_are_not(host):
    assert not hosts.known({"HTTP_HOST": host})


def test_a_request_without_a_host_is_not_known():
    assert not hosts.known({})


@pytest.mark.parametrize("setting", [
    UNKNOWN, UNKNOWN.upper(), f"other.example.org, {UNKNOWN}", f"other.example.org {UNKNOWN}",
    f"https://{UNKNOWN}/", f"{UNKNOWN}:443", f"{UNKNOWN}.", f",{UNKNOWN},"])
def test_listed_names_are_known_however_they_are_written(allow, setting):
    allow(setting)
    assert hosts.known({"HTTP_HOST": f"{UNKNOWN}:8990"})
    assert not hosts.known({"HTTP_HOST": f"sub.{UNKNOWN}"})
    assert not hosts.known({"HTTP_HOST": f"x{UNKNOWN}"})


@pytest.mark.parametrize("setting", ["*", "*.example.com"])
def test_a_wildcard_is_ignored_and_logged(allow, caplog, setting):
    with caplog.at_level(logging.WARNING):
        allow(setting)
    assert "wildcards don't work" in caplog.text
    assert not hosts.known({"HTTP_HOST": UNKNOWN})


def test_the_bind_address_is_known_for_the_health_check(monkeypatch):
    monkeypatch.setenv("WEBUI_HOST", UNKNOWN)
    hosts.load()
    assert hosts.known({"HTTP_HOST": f"{UNKNOWN}:8990"})


def test_every_forwarded_name_must_be_known_too(allow):
    environ = {"HTTP_HOST": "backuparr:8990", "HTTP_X_FORWARDED_HOST": UNKNOWN}
    assert not hosts.known(environ)
    assert not hosts.known({**environ, "HTTP_X_FORWARDED_HOST": f"{UNKNOWN}, nas.lan"})
    assert not hosts.known({**environ, "HTTP_X_FORWARDED_HOST": f"nas.lan, {UNKNOWN}"})
    allow(UNKNOWN)
    assert hosts.known(environ)


@pytest.mark.parametrize("enabled, trusted", [(False, ""), (True, ""), (True, "10.0.0.5"), (True, "10.0.0.9"), (True, "*")])
def test_a_forwarded_name_never_hides_the_one_the_request_came_with(enabled, trusted):
    seen = []
    app = ForwardedHeaders(lambda environ, start: seen.append(hosts.known(environ)), enabled=enabled, trusted_proxy=trusted)
    app({"REMOTE_ADDR": "10.0.0.5", "HTTP_HOST": UNKNOWN, "HTTP_X_FORWARDED_HOST": "192.168.1.10"}, None)
    app({"REMOTE_ADDR": "10.0.0.5", "HTTP_HOST": "192.168.1.10", "HTTP_X_FORWARDED_HOST": UNKNOWN}, None)
    app({"REMOTE_ADDR": "10.0.0.5", "HTTP_HOST": "192.168.1.10", "HTTP_X_FORWARDED_HOST": "nas.lan"}, None)
    assert seen == [False, False, True]


def test_a_refused_name_is_logged_once_and_safely(caplog):
    with caplog.at_level(logging.WARNING):
        for _ in range(3):
            hosts.known({"HTTP_HOST": "a\nb.example.com"})
    assert caplog.text.count("refused a request") == 1 and r"a\nb.example.com" in caplog.text


# --- with the login on -----------------------------------------------------

def test_the_reset_is_refused_at_an_unknown_address_and_deletes_nothing(isolated_webui):
    auth_store.set_credentials("admin", PASSWORD)
    client = isolated_webui.app.test_client()
    response = client.post("/api/reset", json=RESET, **at(UNKNOWN))
    assert response.status_code == 403 and "BACKUPARR_ALLOWED_HOSTS" in response.get_json()["error"]
    assert auth_store.verify_password("admin", PASSWORD)
    assert client.post("/api/reset", json=RESET, **at("192.168.1.10:8990")).status_code == 200
    assert not os.path.exists(auth_store.AUTH_PATH)


@pytest.mark.parametrize("path", ["/api/setup", "/api/setup/restore"])
def test_first_run_setup_is_refused_at_an_unknown_address(isolated_webui, path):
    client = isolated_webui.app.test_client()
    response = client.post(path, json=CREDS, **at(UNKNOWN))
    assert response.status_code == 403 and "BACKUPARR_ALLOWED_HOSTS" in response.get_json()["error"]
    assert not auth_store.has_credentials()


def test_a_listed_name_can_set_up_and_reset(isolated_webui, allow):
    allow(UNKNOWN)
    client = isolated_webui.app.test_client()
    assert client.post("/api/setup", json=CREDS, **at(UNKNOWN)).status_code == 200
    assert client.post("/api/reset", json=RESET, **at(UNKNOWN)).status_code == 200


def test_signing_in_and_using_backuparr_work_at_any_address(isolated_webui):
    auth_store.set_credentials("admin", PASSWORD)
    client = isolated_webui.app.test_client()
    base = {"base_url": f"http://{UNKNOWN}"}
    assert client.get("/login", **base).status_code == 200
    assert client.post("/api/login", json=CREDS, **base).status_code == 200
    assert client.get("/", **base).status_code == 200
    assert client.get("/api/config", **base).status_code == 200
    assert client.post("/api/logout", json={}, **base).status_code == 200


def test_every_change_that_needs_no_login_is_checked(isolated_webui):
    """A new route that answers without a session belongs in the check too."""
    public = isolated_webui.auth._PUBLIC_PATHS | {"/api/setup", "/api/setup/restore"}
    assert public - isolated_webui.auth._CHANGES_WITHOUT_LOGIN == {"/api/logout"}


# --- with BACKUPARR_DISABLE_AUTH -------------------------------------------

@pytest.fixture
def no_login(isolated_webui, monkeypatch):
    monkeypatch.setattr(isolated_webui.auth, "_AUTH_DISABLED", True)
    return isolated_webui.app.test_client()


def test_without_a_login_everything_is_checked(no_login, allow):
    for path in ("/", "/login", "/api/config", "/api/secrets-key", "/api/backup/status"):
        response = no_login.get(path, **at(UNKNOWN))
        assert response.status_code == 403 and "BACKUPARR_ALLOWED_HOSTS" in response.get_data(as_text=True), path
    assert no_login.post("/api/config", json={}, **at(UNKNOWN)).status_code == 403
    assert no_login.get("/", **at("192.168.1.10")).status_code == 200
    allow(UNKNOWN)
    assert no_login.get("/", **at(UNKNOWN)).status_code == 200
    assert no_login.get("/api/config", **at(UNKNOWN)).status_code == 200


def test_static_files_and_home_assistants_status_answer_anywhere(no_login):
    assert no_login.get("/static/style.css", **at(UNKNOWN)).status_code == 200
    assert no_login.get("/api/ha/status", **at(UNKNOWN)).status_code == 404  # the integration is off: its own answer


def test_the_health_check_still_gets_its_answer(no_login):
    assert no_login.get("/login", **at("127.0.0.1:8990")).status_code == 302
