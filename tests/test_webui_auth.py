"""Authentication modes: default local login vs BACKUPARR_DISABLE_AUTH."""
from pathlib import Path

import pytest

from core import auth_store, config_store, secrets_crypto
from destinations import destination_util
from conftest import io_error_once, load_webui


def _load_webui():
    return load_webui()


@pytest.fixture
def webui(tmp_path, monkeypatch, request):
    value = getattr(request, "param", None)
    if value is None:
        monkeypatch.delenv("BACKUPARR_DISABLE_AUTH", raising=False)
    else:
        monkeypatch.setenv("BACKUPARR_DISABLE_AUTH", value)
    monkeypatch.delenv("BACKUPARR_FORCE_HTTPS", raising=False)
    monkeypatch.delenv("BACKUPARR_SECRETS_KEY", raising=False)
    monkeypatch.setenv("BACKUPARR_SECRET_KEY_PATH", str(tmp_path / "secret_key"))
    monkeypatch.setenv("RCLONE_CONFIG", str(tmp_path / "rclone.conf"))
    monkeypatch.setenv("RCLONE_CONFIG_PASS_FILE", str(tmp_path / "rclone.pass"))
    monkeypatch.setattr(auth_store, "AUTH_PATH", str(tmp_path / "auth.json"))
    monkeypatch.setattr(config_store, "CONFIG_PATH", str(tmp_path / "config.json"))
    monkeypatch.setattr(secrets_crypto, "KEY_PATH", str(tmp_path / "secrets.key"))
    monkeypatch.setattr(secrets_crypto, "_fernet", None)
    monkeypatch.setattr(destination_util, "DEFAULT_LOCAL_DIR", str(tmp_path / "backups"))
    yield _load_webui()
    monkeypatch.setattr(secrets_crypto, "_fernet", None)


@pytest.mark.parametrize("webui", [None, "", "false", "0", "tru", " true "], indirect=True)
def test_auth_enabled_by_default_and_non_opt_in_values(webui):
    client = webui.app.test_client()
    assert client.get("/").headers["Location"] == "/setup"

    assert client.post("/api/setup", json={"username": "admin", "password": "test-password"}).status_code == 200
    assert auth_store.has_credentials()
    page = client.get("/").get_data(as_text=True)
    assert 'data-auth-disabled="false"' in page
    assert 'id="logout-btn"' in page

    assert client.post("/api/logout", json={}).status_code == 200
    assert client.get("/").headers["Location"] == "/login"
    assert client.get("/api/restore/status").status_code == 401
    assert client.post("/api/login", json={"username": "admin", "password": "wrong-password"}).status_code == 401
    assert client.post("/api/login", json={"username": "admin", "password": "test-password"}).status_code == 200
    assert client.get("/api/restore/status").status_code == 200


@pytest.mark.parametrize("webui", ["true", "TRUE", "1", "yes"], indirect=True)
def test_disabled_auth_fresh_install(webui, monkeypatch):
    # Saving config syncs rclone remotes; CI runners have no rclone binary.
    monkeypatch.setattr(destination_util, "sync", lambda *a, **k: None)
    client = webui.app.test_client()
    page = client.get("/")
    body = page.get_data(as_text=True)
    assert page.status_code == 200
    assert 'data-auth-disabled="true"' in body
    assert 'id="logout-btn"' not in body
    assert client.get("/api/restore/status").status_code == 200
    assert client.post("/api/config", json={"retention_days": 30}).status_code == 200
    assert client.get("/api/config").json["retention_days"] == 30
    assert not auth_store.has_credentials()

    for path in ("/setup", "/login"):
        assert client.get(path).headers["Location"] == "/"
        # Docker's wget healthcheck follows the /login redirect.
        assert client.get(path, follow_redirects=True).status_code == 200


@pytest.mark.parametrize("webui", ["true"], indirect=True)
@pytest.mark.parametrize("existing_account", [False, True])
def test_disabled_auth_blocks_auth_apis_and_preserves_files(webui, existing_account, tmp_path):
    if existing_account:
        auth_store.set_credentials("admin", "test-password")
    (tmp_path / "backups").mkdir(exist_ok=True)
    (tmp_path / "backups" / "backup.zip").write_bytes(b"backup-sentinel")
    before = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}

    client = webui.app.test_client()
    for path in ("/api/setup", "/api/login", "/api/logout", "/api/reset"):
        payload = {"confirm": webui.auth.RESET_CONFIRM_PHRASE} if path == "/api/reset" else {}
        response = client.post(path, json=payload)
        assert response.status_code == 403
        assert response.is_json

    assert {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()} == before
    assert auth_store.has_credentials() == existing_account


@pytest.mark.parametrize("webui", ["true"], indirect=True)
def test_auth_api_paths_cover_every_auth_route(webui):
    auth_rules = {
        rule.rule for rule in webui.app.url_map.iter_rules()
        if rule.endpoint in ("auth.api_setup", "auth.api_setup_restore", "auth.api_login", "auth.api_logout", "auth.api_reset",
                             "auth.api_change_password")
    }
    assert auth_rules == webui.auth._AUTH_API_PATHS


@pytest.mark.parametrize("webui", ["true"], indirect=True)
def test_reenabling_auth_reuses_existing_account(webui, monkeypatch):
    auth_store.set_credentials("admin", "test-password")
    original_auth = Path(auth_store.AUTH_PATH).read_bytes()
    assert webui.app.test_client().get("/api/restore/status").status_code == 200

    monkeypatch.setenv("BACKUPARR_DISABLE_AUTH", "false")
    client = _load_webui().app.test_client()
    assert client.get("/api/restore/status").status_code == 401
    assert client.post("/api/login", json={"username": "admin", "password": "test-password"}).status_code == 200
    assert client.get("/api/restore/status").status_code == 200
    assert Path(auth_store.AUTH_PATH).read_bytes() == original_auth


def test_non_ascii_username_can_log_in(webui):
    client = webui.app.test_client()
    assert client.post("/api/setup", json={"username": "Tím", "password": "test-password"}).status_code == 200
    client.post("/api/logout", json={})
    assert client.post("/api/login", json={"username": "Tim", "password": "test-password"}).status_code == 401
    assert client.post("/api/login", json={"username": "日本", "password": "test-password"}).status_code == 401
    assert client.post("/api/login", json={"username": "Tím", "password": "test-password"}).status_code == 200


@pytest.mark.parametrize("body", [
    {"username": 7, "password": "test-password"},
    {"username": "admin", "password": 12345678},
    ["admin", "test-password"],
    "admin",
])
def test_non_string_credentials_are_rejected_not_500(webui, body):
    client = webui.app.test_client()
    assert client.post("/api/setup", json=body).status_code == 400
    assert client.post("/api/setup", json={"username": "admin", "password": "test-password"}).status_code == 200
    client.post("/api/logout", json={})
    assert client.post("/api/login", json=body).status_code == 401


def test_only_a_few_password_checks_run_at_once(tmp_path, monkeypatch):
    """Each Argon2 hash takes 64 MiB: sign-ins sent together are hashed a
    couple at a time, the others waiting their turn, not all at once (#228)."""
    import threading
    import time
    monkeypatch.setattr(auth_store, "AUTH_PATH", str(tmp_path / "auth.json"))
    auth_store.set_credentials("admin", "correct horse battery")
    real, running, most = auth_store._hasher.verify, [0], [0]
    lock = threading.Lock()

    def counted(hash_, password):
        with lock:
            running[0] += 1
            most[0] = max(most[0], running[0])
        time.sleep(0.05)
        try:
            return real(hash_, password)
        finally:
            with lock:
                running[0] -= 1

    class Counted:
        verify = staticmethod(counted)
    monkeypatch.setattr(auth_store, "_hasher", Counted())
    results = []
    threads = [threading.Thread(target=lambda i=i: results.append(
        auth_store.verify_password("admin", "correct horse battery" if i == 0 else "wrong"))) for i in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)
    assert sorted(results) == [False] * 7 + [True]
    assert most[0] == auth_store.MAX_HASHING == 2


def test_a_session_key_that_cant_be_read_for_a_moment_isnt_replaced(isolated_webui, monkeypatch):
    # A new one would sign every browser out.
    key = isolated_webui.auth._load_or_create_secret_key()
    with monkeypatch.context() as patch:
        io_error_once(patch, isolated_webui.auth.SECRET_KEY_PATH)
        with pytest.raises(OSError):
            isolated_webui.auth._load_or_create_secret_key()
    assert isolated_webui.auth._load_or_create_secret_key() == key
