"""Google Drive, OneDrive and Dropbox connection routes."""
import json
import time
import urllib.parse

import pytest
import requests

from destinations import dropbox_oauth, gdrive_oauth, onedrive_oauth, rclone_token
from conftest import PASSWORD, sign_in


def gdrive(webui):
    return webui.settings.load_config()["destinations"]["gdrive"]


def with_google_client(client, secret="client-secret"):
    assert client.post("/api/config", json={"destinations": {"gdrive": {"client_id": "client-id", "client_secret": secret}}}).status_code == 200


def query(location):
    return urllib.parse.parse_qs(urllib.parse.urlsplit(location).query)


# --- Google Drive: starting ---------------------------------------------------

def test_connecting_needs_a_client_id_and_secret_first(authed_client):
    response = authed_client.get("/api/destinations/gdrive/oauth/start")
    assert response.status_code == 302
    assert query(response.headers["Location"])["gdrive_error"] == ["Save a Client ID and Client Secret first"]
    authed_client.post("/api/config", json={"destinations": {"gdrive": {"client_id": "only-id"}}})
    assert "gdrive_error" in response.headers["Location"]


@pytest.fixture
def own_name(monkeypatch):
    """The proxy's name, listed in BACKUPARR_ALLOWED_HOSTS: first-run setup
    only answers at an address Backuparr knows (webui/hosts.py)."""
    from webui import hosts
    monkeypatch.setattr(hosts, "_allowed", frozenset({"backup.example.com"}))


@pytest.mark.parametrize("base_url", ["http://localhost", "http://backup.example.com", "https://backup.example.com:8991"])
def test_the_setup_guide_shows_the_redirect_uri_connect_sends(isolated_webui, own_name, base_url):
    """#330: the guide showed the browser's address, while Connect sends the
    one Backuparr sees: http:// behind an HTTPS proxy without
    BACKUPARR_FORCE_HTTPS. The page now carries the one Connect sends, and
    app.js warns when it isn't the browser's."""
    from test_webui_settings import ui_meta
    client = isolated_webui.app.test_client()
    at = {"base_url": base_url}
    assert client.post("/api/setup", json={"username": "admin", "password": PASSWORD}, **at).status_code == 200
    assert client.post("/api/config", json={"destinations": {"gdrive": {"client_id": "id", "client_secret": "s"}}},
                       **at).status_code == 200
    shown = ui_meta(client, **at)["gdrive_redirect_uri"]
    sent = query(client.get("/api/destinations/gdrive/oauth/start", **at).headers["Location"])["redirect_uri"]
    assert [shown] == sent == [f"{base_url}/api/destinations/gdrive/oauth/callback"]


@pytest.mark.parametrize("enabled, trusted_proxy, remote, expected, state", [
    (False, "", "172.18.0.5", "http://backuparr:8990", "off"),
    (True, "", "172.18.0.5", "https://backup.example.com", "used"),
    (True, "172.18.0.5", "172.18.0.5", "https://backup.example.com", "used"),
    (True, "10.9.9.9", "172.18.0.5", "http://backuparr:8990", "ignored"),
])
def test_behind_a_proxy_the_guide_and_connect_use_one_address(isolated_webui, own_name, monkeypatch,
                                                               enabled, trusted_proxy, remote, expected, state):
    """#330, through the proxy-header middleware serve.py puts in front of
    the app: whatever it makes of an HTTPS proxy's headers, the page's
    redirect URI is the one Connect sends, and the page knows why it isn't
    https:// (no BACKUPARR_FORCE_HTTPS, or not from BACKUPARR_TRUSTED_PROXY)."""
    from webui.forwarded import ForwardedHeaders
    from test_webui_settings import ui_meta
    # Both come from BACKUPARR_FORCE_HTTPS in the image.
    monkeypatch.setattr(isolated_webui.cookies, "BEHIND_HTTPS_PROXY", enabled)
    monkeypatch.setattr(isolated_webui.app, "wsgi_app",
                        ForwardedHeaders(isolated_webui.app.wsgi_app, enabled=enabled, trusted_proxy=trusted_proxy))
    client = isolated_webui.app.test_client()
    # A proxy that reaches Backuparr by its container name and passes the
    # browser's address on only in X-Forwarded-Proto and X-Forwarded-Host.
    proxied = {"base_url": "http://backuparr:8990", "environ_base": {"REMOTE_ADDR": remote},
               "headers": {"X-Forwarded-Proto": "https", "X-Forwarded-Host": "backup.example.com"}}
    assert client.post("/api/setup", json={"username": "admin", "password": PASSWORD}, **proxied).status_code == 200
    assert client.post("/api/config", json={"destinations": {"gdrive": {"client_id": "id", "client_secret": "s"}}},
                       **proxied).status_code == 200
    meta = ui_meta(client, **proxied)
    sent = query(client.get("/api/destinations/gdrive/oauth/start", **proxied).headers["Location"])["redirect_uri"]
    assert [meta["gdrive_redirect_uri"]] == sent == [f"{expected}/api/destinations/gdrive/oauth/callback"]
    assert meta["proxy_headers"] == state


def test_the_page_has_no_redirect_uri_for_a_host_backuparr_cant_use(authed_client):
    """#330: Werkzeug leaves a Host with an underscore (a container name a
    proxy passed on) empty. The guide then says so, instead of showing
    http:/api/... (which a browser reads as the address http://api)."""
    from test_webui_settings import ui_meta
    assert ui_meta(authed_client, headers={"Host": "back_up:8990"})["gdrive_redirect_uri"] is None


def test_start_sends_the_user_to_google_with_a_fresh_state(authed_client, isolated_webui):
    with_google_client(authed_client)
    response = authed_client.get("/api/destinations/gdrive/oauth/start")
    location = response.headers["Location"]
    assert location.startswith("https://accounts.google.com/")
    params = query(location)
    assert params["client_id"] == ["client-id"] and params["access_type"] == ["offline"]
    assert params["redirect_uri"] == ["http://localhost/api/destinations/gdrive/oauth/callback"]
    assert params["scope"] == [gdrive_oauth.SCOPE] and params["response_type"] == ["code"]
    state = params["state"][0]
    assert len(state) >= 24 and state in isolated_webui.destinations._OAUTH_STATE
    again = query(authed_client.get("/api/destinations/gdrive/oauth/start").headers["Location"])["state"][0]
    assert again != state


# --- Google Drive: callback -----------------------------------------------------

def start_flow(client, webui):
    with_google_client(client)
    return query(client.get("/api/destinations/gdrive/oauth/start").headers["Location"])["state"][0]


def callback(client, **params):
    response = client.get("/api/destinations/gdrive/oauth/callback", query_string=params)
    assert response.status_code == 302
    return response.headers["Location"]


def test_google_can_report_that_the_user_declined(authed_client):
    assert query(callback(authed_client, error="access_denied"))["gdrive_error"] == ["access_denied"]


@pytest.mark.parametrize("params", [{}, {"code": "abc"}, {"state": "forged", "code": "abc"}, {"state": "forged"}])
def test_a_callback_without_a_valid_state_and_code_is_rejected(authed_client, isolated_webui, monkeypatch, params):
    exchanged = []
    monkeypatch.setattr(gdrive_oauth, "exchange_code", lambda *a: exchanged.append(a))
    assert "invalid or expired" in query(callback(authed_client, **params))["gdrive_error"][0]
    assert exchanged == []


def test_a_successful_callback_stores_the_refresh_token_and_enables_drive(authed_client, isolated_webui, monkeypatch):
    synced = []
    monkeypatch.setattr(isolated_webui.destinations.destination_util, "sync", lambda cfg: synced.append(cfg))
    monkeypatch.setattr(gdrive_oauth, "exchange_code", lambda cid, secret, redirect, code: {"refresh_token": f"rt-for-{code}", "client": (cid, secret)})
    state = start_flow(authed_client, isolated_webui)
    synced.clear()
    assert callback(authed_client, state=state, code="auth-code") == "/?gdrive=connected"
    cfg = gdrive(isolated_webui)
    assert cfg["refresh_token"] == "rt-for-auth-code" and cfg["enabled"] is True
    assert "rt-for-auth-code" not in open(isolated_webui.auth.CONFIG_PATH).read()  # encrypted at rest
    assert len(synced) == 1


def test_the_redirect_uri_sent_to_google_matches_the_one_used_to_exchange(authed_client, isolated_webui, monkeypatch):
    seen = []
    monkeypatch.setattr(gdrive_oauth, "exchange_code", lambda cid, secret, redirect, code: seen.append(redirect) or {"refresh_token": "rt"})
    state = start_flow(authed_client, isolated_webui)
    sent_to_google = query(authed_client.get("/api/destinations/gdrive/oauth/start").headers["Location"])["redirect_uri"]
    callback(authed_client, state=state, code="c")
    assert seen == sent_to_google


def test_a_state_only_works_in_the_browser_that_started_the_sign_in(authed_client, isolated_webui, monkeypatch):
    monkeypatch.setattr(gdrive_oauth, "exchange_code", lambda *a: pytest.fail("must not exchange"))
    state = start_flow(authed_client, isolated_webui)
    other = isolated_webui.app.test_client()  # another signed-in browser
    with other.session_transaction() as session:
        sign_in(session)
    assert "invalid or expired" in query(callback(other, state=state, code="c"))["gdrive_error"][0]


def test_a_state_can_only_be_used_once(authed_client, isolated_webui, monkeypatch):
    calls = []
    monkeypatch.setattr(gdrive_oauth, "exchange_code", lambda *a: calls.append(a) or {"refresh_token": "rt"})
    state = start_flow(authed_client, isolated_webui)
    assert callback(authed_client, state=state, code="c") == "/?gdrive=connected"
    assert "invalid or expired" in query(callback(authed_client, state=state, code="c"))["gdrive_error"][0]
    assert len(calls) == 1


def test_an_old_state_expires(authed_client, isolated_webui, monkeypatch):
    monkeypatch.setattr(gdrive_oauth, "exchange_code", lambda *a: pytest.fail("must not exchange"))
    state = start_flow(authed_client, isolated_webui)
    isolated_webui.destinations._OAUTH_STATE[state] = time.monotonic() - isolated_webui.destinations._OAUTH_STATE_TTL - 1
    assert "invalid or expired" in query(callback(authed_client, state=state, code="c"))["gdrive_error"][0]
    assert state not in isolated_webui.destinations._OAUTH_STATE


def test_a_failed_exchange_is_reported_without_leaking_and_connects_nothing(authed_client, isolated_webui, monkeypatch):
    def fail(*args):
        raise requests.exceptions.ConnectionError("https://oauth2.googleapis.com/token?client_secret=client-secret refused")

    monkeypatch.setattr(gdrive_oauth, "exchange_code", fail)
    state = start_flow(authed_client, isolated_webui)
    error = query(callback(authed_client, state=state, code="c"))["gdrive_error"][0]
    assert "couldn't connect" in error and "client-secret" not in error
    assert gdrive(isolated_webui)["refresh_token"] == "" and gdrive(isolated_webui)["enabled"] is False


def test_google_refusing_the_code_shows_googles_reason(authed_client, isolated_webui, monkeypatch):
    def refuse(*args):
        raise gdrive_oauth.GDriveOAuthError("Google didn't return a refresh token")

    monkeypatch.setattr(gdrive_oauth, "exchange_code", refuse)
    state = start_flow(authed_client, isolated_webui)
    assert "refresh token" in query(callback(authed_client, state=state, code="c"))["gdrive_error"][0]


def test_expired_states_are_swept_when_a_new_one_is_made(isolated_webui):
    isolated_webui.destinations._OAUTH_STATE["old"] = time.monotonic() - isolated_webui.destinations._OAUTH_STATE_TTL - 5
    isolated_webui.destinations._OAUTH_STATE["recent"] = time.monotonic()
    with isolated_webui.app.test_request_context():
        fresh = isolated_webui.destinations._oauth_state_new()
    assert set(isolated_webui.destinations._OAUTH_STATE) == {"recent", fresh}


# --- Google Drive: token, folder, disconnect -------------------------------------

def connect_drive(webui):
    cfg = webui.settings.load_config()
    cfg["destinations"]["gdrive"].update(client_id="id", client_secret="secret", refresh_token="rt", enabled=True)
    webui.settings.save_config(cfg)


def test_the_picker_gets_a_short_lived_token_never_the_refresh_token(authed_client, isolated_webui, monkeypatch):
    connect_drive(isolated_webui)
    monkeypatch.setattr(gdrive_oauth, "refresh_access_token", lambda cid, secret, rt: {"access_token": f"access-from-{rt}"})
    response = authed_client.post("/api/destinations/gdrive/access-token", json={})
    assert response.get_json() == {"access_token": "access-from-rt"} and "rt\"" not in response.get_data(as_text=True).replace("access-from-rt", "")


def test_the_picker_token_fails_cleanly_when_not_connected_or_rejected(authed_client, isolated_webui, monkeypatch):
    unconnected = authed_client.post("/api/destinations/gdrive/access-token", json={})
    assert unconnected.status_code == 400 and "not connected" in unconnected.get_json()["error"]
    connect_drive(isolated_webui)

    def revoked(*args):
        raise requests.exceptions.ConnectionError("refused")

    monkeypatch.setattr(gdrive_oauth, "refresh_access_token", revoked)
    assert authed_client.post("/api/destinations/gdrive/access-token", json={}).status_code == 400


def test_choosing_a_drive_folder(authed_client, isolated_webui):
    assert authed_client.post("/api/destinations/gdrive/folder", json={"folder_name": "x"}).status_code == 400
    not_connected = authed_client.post("/api/destinations/gdrive/folder", json={"folder_id": "f1", "folder_name": "Backups"})
    assert not_connected.status_code == 400 and "not connected" in not_connected.get_json()["error"]
    connect_drive(isolated_webui)
    assert authed_client.post("/api/destinations/gdrive/folder", json={"folder_id": "f1", "folder_name": "Backups"}).get_json() == {"ok": True}
    assert (gdrive(isolated_webui)["folder_id"], gdrive(isolated_webui)["folder_name"]) == ("f1", "Backups")


def test_disconnecting_drive_forgets_the_account_but_keeps_the_client(authed_client, isolated_webui):
    connect_drive(isolated_webui)
    authed_client.post("/api/destinations/gdrive/folder", json={"folder_id": "f1", "folder_name": "Backups"})
    assert authed_client.post("/api/destinations/gdrive/disconnect", json={}).get_json() == {"ok": True}
    cfg = gdrive(isolated_webui)
    assert (cfg["enabled"], cfg["refresh_token"], cfg["folder_id"], cfg["folder_name"]) == (False, "", "", "")
    assert (cfg["client_id"], cfg["client_secret"]) == ("id", "secret")


# --- OneDrive ----------------------------------------------------------------------

APPROOT = {"id": "item-1", "parentReference": {"driveId": "drive-1", "driveType": "personal"}}


def onedrive(webui):
    return webui.settings.load_config()["destinations"]["onedrive"]


def test_connecting_onedrive_stores_the_token_and_the_app_folder(authed_client, isolated_webui, monkeypatch):
    synced = []
    monkeypatch.setattr(rclone_token, "parse_token_blob", lambda blob, backend: ('{"access_token":"a","refresh_token":"r"}', "a"))
    monkeypatch.setattr(onedrive_oauth, "approot_metadata", lambda access: APPROOT if access == "a" else pytest.fail("wrong token"))
    monkeypatch.setattr(onedrive_oauth, "sync_rclone_remote", lambda cfg, force=False: synced.append((cfg["drive_id"], force)))
    response = authed_client.post("/api/destinations/onedrive/connect", json={"token_blob": "pasted"})
    assert response.get_json() == {"ok": True}
    cfg = onedrive(isolated_webui)
    assert (cfg["drive_id"], cfg["drive_type"], cfg["item_id"], cfg["enabled"]) == ("drive-1", "personal", "item-1", True)
    assert json.loads(cfg["token"])["refresh_token"] == "r"
    assert synced == [("drive-1", True)]  # a freshly pasted token must replace the stored one


@pytest.mark.parametrize("blob", ["", "not a token", "   "])
def test_a_bad_onedrive_token_is_refused_and_changes_nothing(authed_client, isolated_webui, blob):
    response = authed_client.post("/api/destinations/onedrive/connect", json={"token_blob": blob})
    assert response.status_code == 400 and response.get_json()["error"]
    assert onedrive(isolated_webui)["token"] == "" and onedrive(isolated_webui)["enabled"] is False


def test_microsoft_rejecting_the_token_is_reported(authed_client, isolated_webui, monkeypatch):
    monkeypatch.setattr(rclone_token, "parse_token_blob", lambda blob, backend: ("{}", "a"))

    def refuse(access):
        raise onedrive_oauth.OneDriveOAuthError("could not read the app folder: 401")

    monkeypatch.setattr(onedrive_oauth, "approot_metadata", refuse)
    response = authed_client.post("/api/destinations/onedrive/connect", json={"token_blob": "x"})
    assert response.status_code == 400 and "app folder" in response.get_json()["error"]
    assert onedrive(isolated_webui)["token"] == ""


def test_disconnecting_onedrive_clears_the_connection(authed_client, isolated_webui, monkeypatch):
    monkeypatch.setattr(rclone_token, "parse_token_blob", lambda blob, backend: ("{}", "a"))
    monkeypatch.setattr(onedrive_oauth, "approot_metadata", lambda access: APPROOT)
    monkeypatch.setattr(onedrive_oauth, "sync_rclone_remote", lambda cfg, force=False: None)
    authed_client.post("/api/destinations/onedrive/connect", json={"token_blob": "x"})
    assert authed_client.post("/api/destinations/onedrive/disconnect", json={}).get_json() == {"ok": True}
    cfg = onedrive(isolated_webui)
    assert (cfg["enabled"], cfg["token"], cfg["drive_id"], cfg["drive_type"], cfg["item_id"]) == (False, "", "", "", "")


# --- Dropbox -----------------------------------------------------------------------

def dropbox(webui):
    return webui.settings.load_config()["destinations"]["dropbox"]


def test_connecting_dropbox_verifies_then_stores_the_token(authed_client, isolated_webui, monkeypatch):
    synced, verified = [], []
    monkeypatch.setattr(rclone_token, "parse_token_blob", lambda blob, backend: ('{"access_token":"a","refresh_token":"r"}', "a"))
    monkeypatch.setattr(dropbox_oauth, "verify_access_token", verified.append)
    monkeypatch.setattr(dropbox_oauth, "sync_rclone_remote", lambda cfg, force=False: synced.append(force))
    response = authed_client.post("/api/destinations/dropbox/connect", json={"token_blob": "pasted"})
    assert response.get_json() == {"ok": True}
    cfg = dropbox(isolated_webui)
    assert cfg["enabled"] is True and json.loads(cfg["token"])["refresh_token"] == "r"
    assert verified == ["a"]
    assert synced == [True]  # a freshly pasted token must replace the stored one


@pytest.mark.parametrize("blob", ["", "not a token", "   "])
def test_a_bad_dropbox_token_is_refused_and_changes_nothing(authed_client, isolated_webui, blob):
    response = authed_client.post("/api/destinations/dropbox/connect", json={"token_blob": blob})
    assert response.status_code == 400 and "rclone authorize dropbox" in response.get_json()["error"]
    assert dropbox(isolated_webui)["token"] == "" and dropbox(isolated_webui)["enabled"] is False


def test_dropbox_rejecting_the_token_is_reported_and_nothing_is_saved(authed_client, isolated_webui, monkeypatch):
    monkeypatch.setattr(rclone_token, "parse_token_blob", lambda blob, backend: ("{}", "a"))

    def refuse(access):
        raise dropbox_oauth.DropboxOAuthError("Dropbox rejected that token: invalid_access_token")

    monkeypatch.setattr(dropbox_oauth, "verify_access_token", refuse)
    response = authed_client.post("/api/destinations/dropbox/connect", json={"token_blob": "x"})
    assert response.status_code == 400 and "rejected" in response.get_json()["error"]
    assert dropbox(isolated_webui)["token"] == ""


def test_disconnecting_dropbox_clears_the_connection(authed_client, isolated_webui, monkeypatch):
    monkeypatch.setattr(rclone_token, "parse_token_blob", lambda blob, backend: ("{}", "a"))
    monkeypatch.setattr(dropbox_oauth, "verify_access_token", lambda access: None)
    monkeypatch.setattr(dropbox_oauth, "sync_rclone_remote", lambda cfg, force=False: None)
    authed_client.post("/api/destinations/dropbox/connect", json={"token_blob": "x"})
    assert authed_client.post("/api/destinations/dropbox/disconnect", json={}).get_json() == {"ok": True}
    cfg = dropbox(isolated_webui)
    assert (cfg["enabled"], cfg["token"]) == (False, "")


def test_the_dropbox_token_is_encrypted_in_config_json(authed_client, isolated_webui, monkeypatch):
    secret = '{"access_token":"plain-access","refresh_token":"plain-refresh"}'
    monkeypatch.setattr(rclone_token, "parse_token_blob", lambda blob, backend: (secret, "a"))
    monkeypatch.setattr(dropbox_oauth, "verify_access_token", lambda access: None)
    monkeypatch.setattr(dropbox_oauth, "sync_rclone_remote", lambda cfg, force=False: None)
    authed_client.post("/api/destinations/dropbox/connect", json={"token_blob": "x"})
    with open(isolated_webui.auth.CONFIG_PATH) as f:
        on_disk = f.read()
    assert "plain-refresh" not in on_disk and "plain-access" not in on_disk
    assert dropbox(isolated_webui)["token"] == secret


@pytest.mark.parametrize("dest_id, connected, kept", [
    ("onedrive", {"token": "{}", "drive_id": "d", "drive_type": "personal", "item_id": "i"}, {}),
    ("dropbox", {"token": "{}"}, {}),
])
def test_disconnecting_a_pasted_token_destination_forgets_it(authed_client, isolated_webui, monkeypatch, dest_id, connected, kept):
    monkeypatch.setattr(isolated_webui.destinations.destination_util, "sync", lambda cfg: None)
    cfg = isolated_webui.settings.load_config()
    cfg["destinations"][dest_id].update(connected, enabled=True)
    isolated_webui.settings.save_config(cfg)
    assert authed_client.post(f"/api/destinations/{dest_id}/disconnect", json={}).get_json() == {"ok": True}
    assert isolated_webui.settings.load_config()["destinations"][dest_id] == isolated_webui.destinations.DEFAULT_DEST[dest_id] | {"enabled": False}


def test_only_connected_destinations_can_be_disconnected(authed_client):
    assert authed_client.post("/api/destinations/local/disconnect", json={}).status_code == 404
    assert authed_client.post("/api/destinations/nope/disconnect", json={}).status_code == 404


@pytest.mark.parametrize("dest_id", ["onedrive", "dropbox", "gdrive"])
def test_disconnecting_keeps_the_destinations_own_retention(authed_client, isolated_webui, monkeypatch, dest_id):
    monkeypatch.setattr(isolated_webui.destinations.destination_util, "sync", lambda cfg: None)
    cfg = isolated_webui.settings.load_config()
    cfg["destinations"][dest_id].update(enabled=True, retention_days=28)
    isolated_webui.settings.save_config(cfg)
    assert authed_client.post(f"/api/destinations/{dest_id}/disconnect", json={}).get_json() == {"ok": True}
    assert isolated_webui.settings.load_config()["destinations"][dest_id]["retention_days"] == 28
