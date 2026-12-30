"""Exercise real requests preparation/redirects and the app entry points."""
import copy
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
from pathlib import Path
import threading
from types import SimpleNamespace
from urllib.parse import urlsplit
import zipfile

import pytest
import requests

from backups import backup, restore_actions
from core import config_store
from apps.emby import EmbyError
from apps.lazylibrarian import LazyLibrarianError
from apps.seerr import SeerrError
from apps.nzbget import NzbgetError
from apps.plex import PlexError
from apps.http_headers import REFUSAL_HINT, RequestHeadersError, configure_app_headers, validate_request_headers
from destinations import rclone_util


SECRET = "Basic c2VydmljZTpmaXh0dXJlLXBhc3N3b3Jk"
HEADERS = [{"name": "Proxy-Authorization", "value": SECRET}, {"name": "X-Proxy-Token", "value": "private-fixture-token"}]


def reply(request, data=None, *, status=200, location=None, content=None):
    result = requests.Response()
    result.request, result.url, result.status_code = request, request.url, status
    result._content = content if content is not None else json.dumps(data or {}).encode()
    result.raw = io.BytesIO(result._content)
    if location:
        result.headers["Location"] = location
    return result


class Transport(requests.adapters.BaseAdapter):
    def __init__(self, redirect=None, status=302):
        self.sent, self.redirect, self.status = [], redirect, status

    def send(self, request, **kwargs):
        self.sent.append(request.copy())
        return reply(request, status=self.status if self.redirect and len(self.sent) == 1 else 200,
                     location=self.redirect if len(self.sent) == 1 else None)

    def close(self):
        pass


def client(redirect=None, status=302, rows=None):
    app = SimpleNamespace(url="https://app.example", session=requests.Session())
    app.session.trust_env = False
    transport = Transport(redirect, status)
    app.session.mount("http://", transport)
    app.session.mount("https://", transport)
    configure_app_headers(app, HEADERS if rows is None else rows)
    return app, transport


@pytest.mark.parametrize("rows", [
    {}, None, "secret", [{"name": "X-Test"}],
    [{"name": "X-Test", "value": 42}],
    [{"name": "X-Test\r\nInjected", "value": SECRET}],
    [{"name": "X-Test", "value": SECRET + "\r\nInjected: value"}],
    [{"name": "X-Test", "value": " leading"}],
    [{"name": "X-Test", "value": "\x00"}],
    [{"name": "X-Test", "value": "emoji \U0001f600"}],
    [{"name": "Host", "value": SECRET}],
    [{"name": "Content-Length", "value": "0"}],
    [{"name": "Transfer-Encoding", "value": "chunked"}],
    [{"name": "X-Test", "value": SECRET}, {"name": "x-test", "value": SECRET}],
    [{"name": "X-Test", "value": "x" * 16384}],
])
def test_invalid_headers_fail_without_echoing_values(rows):
    with pytest.raises(RequestHeadersError) as error:
        validate_request_headers(rows)
    assert SECRET not in str(error.value)


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
@pytest.mark.parametrize("target", ["https://login.example/path?secret=hidden", "http://app.example/path", "https://app.example:8443/path"])
def test_redirects_cannot_exfiltrate_any_global_header(status, target):
    app, transport = client(target, status, rows=HEADERS + [{"name": "Cookie", "value": "auth_session=fixture"}])
    with pytest.raises(RequestHeadersError) as error:
        app.session.post(app.url + "/restore", files={"backup": ("backup.zip", b"private archive")})
    assert len(transport.sent) == 1
    assert transport.sent[0].headers["Proxy-Authorization"] == SECRET
    assert transport.sent[0].headers["Cookie"] == "auth_session=fixture"
    assert SECRET not in str(error.value) and "hidden" not in str(error.value)


def test_proxy_header_survives_requests_same_origin_redirect_rebuilding():
    app, transport = client("/backup/final.zip")
    app.session.get(app.url + "/backup/start.zip")
    assert len(transport.sent) == 2
    assert all(r.headers["Proxy-Authorization"] == SECRET for r in transport.sent)


def test_app_auth_and_upload_content_type_win_case_insensitively():
    app, transport = client(rows=HEADERS + [{"name": "authorization", "value": "Basic global"},
                                           {"name": "x-api-key", "value": "global-key"},
                                           {"name": "content-type", "value": "text/plain"}])
    app.session.headers["X-Api-Key"] = "native-key"
    app.session.post(app.url + "/restore", auth=("native", "password"), files={"file": ("backup.zip", b"data")})
    headers = transport.sent[0].headers
    assert headers["Authorization"] == requests.auth._basic_auth_str("native", "password")
    assert headers["X-Api-Key"] == "native-key"
    assert headers["Content-Type"].startswith("multipart/form-data;")
    assert headers["Proxy-Authorization"] == SECRET


@pytest.mark.parametrize("existing, expected", [
    ("routing=backend1", 'routing=backend1; auth_session=fixture; preference="dark=mode"; empty='),
    ("auth_session=renewed; empty=", 'auth_session=renewed; empty=; preference="dark=mode"'),
    ("Auth_session=native", 'Auth_session=native; auth_session=fixture; preference="dark=mode"; empty='),
])
def test_configured_cookies_fill_missing_names_without_replacing_app_cookies(existing, expected):
    app, transport = client(rows=[{"name": "cOoKiE", "value": 'auth_session=fixture; preference="dark=mode"; empty='}])
    app.session.get(app.url, headers={"Cookie": existing})
    assert transport.sent[0].headers["Cookie"] == expected


@pytest.mark.parametrize("server_cookie", ["routing=backend1", "auth_session=renewed"])
def test_cookie_auth_survives_set_cookie_during_backup_restore_and_redirects(tmp_path, server_cookie):
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as output:
        output.writestr("config.xml", "<Config />")
    zip_bytes, sent, agent = archive.getvalue(), [], []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def handle_request(self):
            body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            cookies = SimpleCookie(self.headers.get("Cookie", ""))
            sent.append((self.command, self.path, cookies, body))
            authenticated = cookies.get("auth_session") and cookies["auth_session"].value in {"fixture", "renewed"}
            data = {}
            location = None
            if self.path == "/redirect":
                location = "/api/v3/system/status"
            elif self.path == "/backup/manual/config.zip":
                location = "/backup/manual/final.zip"
            elif self.path == "/api/v3/system/status":
                data = {"version": "fixture"}
            elif self.path == "/api/v3/command":
                data = {"id": 1}
                agent.append(self.headers.get("UserAgent"))
            elif self.path == "/api/v3/command/1":
                data = {"status": "completed", "body": {"clientUserAgent": agent[-1]}}  # who started it (#302)
            elif self.path == "/api/v3/system/backup":
                # Listed only once a Backup command was sent, as a real app's new backup is (#304's guard).
                commanded = any(c == "POST" and p.endswith("/command") for c, p, *_ in sent)
                data = [{"id": 1, "type": "manual", "path": "/backup/manual/config.zip"}] if commanded else []
            content = zip_bytes if self.path == "/backup/manual/final.zip" else json.dumps(data).encode()
            self.send_response((302 if location else 200) if authenticated else 401)
            self.send_header("Set-Cookie", server_cookie + "; Path=/")
            if location:
                self.send_header("Location", location)
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)

        do_GET = do_POST = do_DELETE = handle_request

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    def new_app():
        app = backup.build_app("radarr", {"url": f"http://127.0.0.1:{server.server_port}", "api_key": "native-key",
                                         "request_headers": [{"name": "Cookie", "value": "auth_session=fixture"}]})
        app.session.trust_env = False
        return app

    try:
        assert new_app().test_connection() == "radarr fixture reachable"
        app = new_app()
        local_zip = app.backup(tmp_path)
        assert Path(local_zip).read_bytes() == zip_bytes
        app.delete_copy(app.made_copy)  # as the backup run does once it's confirmed good (#304)
        assert any(method == "DELETE" for method, *_ in sent)
        app.session.get(app.url + "/redirect").raise_for_status()
        new_app().restore_upload(local_zip)
        assert any(path.endswith("/restore/upload") and b"config.xml" in body for _, path, _, body in sent)
        assert sent[-1][1].endswith("/system/restart")
        assert all("auth_session" in cookies for _, _, cookies, _ in sent)
        name, value = server_cookie.split("=", 1)
        for _, path, cookies, _ in sent:
            if path.endswith(("/command/1", "/final.zip", "/system/restart")):
                assert cookies[name].value == value
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def test_clients_without_settings_have_no_headers_or_new_redirect_restrictions():
    app, transport = client("https://other.example/", rows=[])
    app.session.get(app.url)
    assert len(transport.sent) == 2
    assert all("Proxy-Authorization" not in r.headers for r in transport.sent)
    assert "Proxy-Authorization" not in requests.Session().headers


def test_legacy_cross_host_opt_out_cannot_override_global_credential_protection(monkeypatch):
    from apps.prowlarr import ProwlarrApp
    monkeypatch.setenv("BACKUPARR_ALLOW_CROSS_HOST_REDIRECTS", "true")
    app = ProwlarrApp("https://app.example", "native-key")
    transport = Transport("https://other.example/")
    app.session.mount("https://", transport)
    configure_app_headers(app, HEADERS)
    with pytest.raises(RequestHeadersError):
        app.session.get(app.url)
    assert len(transport.sent) == 1


@pytest.fixture
def wire(monkeypatch):
    sent = []

    def send(_adapter, request, **kwargs):
        sent.append(request.copy())
        if request.url.endswith("/api/v2/cruddb"):
            return reply(request, content=b"[]")  # Tdarr: a collection's documents
        return reply(request, {"version": "test", "config": {}, "response": {"result": "success"}})

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    return sent


@pytest.mark.parametrize("name", ["radarr", "sonarr", "lidarr", "whisparr", "prowlarr", "profilarr", "bazarr", "tdarr", "sabnzbd", "tautulli"])
def test_every_available_app_sends_headers_without_losing_its_key(name, wire):
    app = backup.build_app(name, {"url": "https://app.example", "api_key": "native-key", "request_headers": HEADERS})
    app.test_connection()
    request = wire[-1]
    assert request.headers["Proxy-Authorization"] == SECRET
    if name in {"radarr", "sonarr", "lidarr", "whisparr", "prowlarr", "profilarr", "bazarr"}:
        assert request.headers["X-Api-Key"] == "native-key"
    elif name == "tdarr":
        assert request.headers["x-api-key"] == "native-key" and "Authorization" not in request.headers
    elif name == "sabnzbd":
        assert "apikey=native-key" in request.body
    else:
        assert "apikey=native-key" in request.url


def test_jellyfin_sends_headers_without_losing_its_key(monkeypatch, tmp_path):
    sent = []

    def send(_adapter, request, **kwargs):
        sent.append(request.copy())
        return reply(request, [] if request.url.endswith("/Backup") else {"Version": "12.4.0"})

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    cfg = {"url": "https://app.example", "api_key": "native-key", "backup_dir": str(tmp_path), "request_headers": HEADERS}
    backup.build_app("jellyfin", cfg).test_connection()
    assert [r.url for r in sent] == ["https://app.example/System/Info", "https://app.example/Backup"]
    # Jellyfin only takes its key in Authorization, so a proxy needs another header.
    assert all(r.headers["Proxy-Authorization"] == SECRET for r in sent)
    assert all(r.headers["Authorization"] == 'MediaBrowser Token="native-key"' for r in sent)


def test_emby_sends_headers_without_losing_its_key(monkeypatch, tmp_path):
    sent = []

    def send(_adapter, request, **kwargs):
        sent.append(request.copy())
        return reply(request, {"Version": "4.10.2.0", "Id": "server"})

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    cfg = {"url": "https://app.example", "api_key": "native-key", "data_dir": str(tmp_path), "request_headers": HEADERS}
    with pytest.raises(EmbyError, match="doesn't look like Emby's data folder"):
        backup.build_app("emby", cfg).test_connection()
    assert [r.url for r in sent] == ["https://app.example/emby/System/Info"]
    assert sent[0].headers["Proxy-Authorization"] == SECRET and sent[0].headers["X-Emby-Token"] == "native-key"


def test_seerr_sends_headers_without_losing_its_key(monkeypatch, tmp_path):
    sent = []

    def send(_adapter, request, **kwargs):
        sent.append(request.copy())
        return reply(request, {"version": "3.5.1", "plexClientIdentifier": "client"})

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    cfg = {"url": "https://app.example", "api_key": "native-key", "data_dir": str(tmp_path), "request_headers": HEADERS}
    with pytest.raises(SeerrError, match="doesn't look like Seerr's config folder"):
        backup.build_app("seerr", cfg).test_connection()
    assert [r.url for r in sent] == ["https://app.example/api/v1/settings/about", "https://app.example/api/v1/settings/public"]
    assert all(r.headers["Proxy-Authorization"] == SECRET and r.headers["X-Api-Key"] == "native-key" for r in sent)


def test_lazylibrarian_sends_headers_without_losing_its_key(monkeypatch, tmp_path):
    sent = []

    def send(_adapter, request, **kwargs):
        sent.append(request.copy())
        if "cmd=help" in request.url:
            return reply(request, content=b"<td>backup</td>")
        return reply(request, {"Success": True, "current_version": "fc698c6c"})

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    cfg = {"url": "https://app.example", "api_key": "native-key", "data_dir": str(tmp_path), "request_headers": HEADERS}
    with pytest.raises(LazyLibrarianError, match="doesn't look like LazyLibrarian's data folder"):
        backup.build_app("lazylibrarian", cfg).test_connection()
    assert [r.url for r in sent] == ["https://app.example/api?apikey=native-key&cmd=getVersion",
                                     "https://app.example/api?apikey=native-key&cmd=help"]
    assert all(r.headers["Proxy-Authorization"] == SECRET for r in sent)


def test_nzbget_sends_headers_without_losing_its_basic_auth(monkeypatch):
    sent = []

    def send(_adapter, request, **kwargs):
        sent.append(request.copy())
        return reply(request, {"version": "1.1", "result": "26.3"})

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    cfg = {"url": "https://app.example", "username": "nzbget", "password": "native-pass", "request_headers": HEADERS}
    with pytest.raises(NzbgetError, match="loadconfig returned no settings"):
        backup.build_app("nzbget", cfg).test_connection()
    assert [r.url for r in sent] == ["https://app.example/jsonrpc"] * 2
    # NZBGet's own Basic auth keeps Authorization; the proxy uses its own header.
    assert all(r.headers["Authorization"] == "Basic bnpiZ2V0Om5hdGl2ZS1wYXNz" for r in sent)
    assert all(r.headers["Proxy-Authorization"] == SECRET for r in sent)


def test_plex_sends_headers_without_losing_its_token(monkeypatch):
    sent = []

    def send(_adapter, request, **kwargs):
        sent.append(request.copy())
        body = b'<MediaContainer version="1.43.5" machineIdentifier="server"><Setting id="FriendlyName"/></MediaContainer>'
        response = requests.Response()
        response.request, response.url, response.status_code, response._content = request, request.url, 200, body
        response.raw = io.BytesIO(body)
        return response

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    cfg = {"url": "https://app.example", "api_key": "native-key", "request_headers": HEADERS}
    with pytest.raises(PlexError, match="set the data folder"):
        backup.build_app("plex", cfg).test_connection()
    assert [r.url for r in sent] == ["https://app.example/:/prefs", "https://app.example/identity"]
    assert all(r.headers["Proxy-Authorization"] == SECRET and r.headers["X-Plex-Token"] == "native-key" for r in sent)
    assert all("native-key" not in r.url for r in sent)


def test_settings_encrypt_all_header_values_and_allow_removal(authed_client, caplog):
    assert authed_client.get("/api/config").json["request_headers"] == []
    assert authed_client.post("/api/config", json={"request_headers": HEADERS}).status_code == 200
    assert authed_client.get("/api/config").json["request_headers"] == HEADERS
    on_disk = Path(config_store.CONFIG_PATH).read_text()
    assert all(row["value"] not in on_disk + caplog.text for row in HEADERS)
    assert all(row["value"].startswith("enc:v1:") for row in json.loads(on_disk)["request_headers"])
    assert authed_client.post("/api/config", json={"request_headers": []}).status_code == 200
    assert authed_client.get("/api/config").json["request_headers"] == []


def test_plaintext_header_config_is_migrated_without_losing_values(isolated_webui):
    cfg = copy.deepcopy(config_store.DEFAULTS)
    cfg["request_headers"] = HEADERS
    Path(config_store.CONFIG_PATH).write_text(json.dumps(cfg))
    assert config_store.load_config()["request_headers"] == HEADERS
    assert SECRET not in Path(config_store.CONFIG_PATH).read_text()


@pytest.mark.parametrize("route", ["/api/config", "/api/test/radarr", "/api/discovery/prowlarr"])
def test_invalid_api_header_input_does_not_reach_network(authed_client, wire, route):
    response = authed_client.post(route, json={"url": "https://app.example", "api_key": "native-key",
        "request_headers": [{"name": "X-Test", "value": SECRET + "\r\nInjected: 1"}]})
    assert response.status_code == 400 and SECRET not in response.text
    assert not wire


def test_connection_test_uses_unsaved_headers_without_changing_saved_settings(authed_client, wire):
    authed_client.post("/api/config", json={"request_headers": HEADERS})
    base = {"url": "https://app.example", "api_key": "native-key"}
    assert authed_client.post("/api/test/radarr", json=base).json["ok"]
    assert wire[-1].headers["Proxy-Authorization"] == SECRET
    unsaved = [{"name": "X-Proxy-Token", "value": "unsaved"}]
    assert authed_client.post("/api/test/radarr", json={**base, "request_headers": unsaved}).json["ok"]
    assert wire[-1].headers["X-Proxy-Token"] == "unsaved"
    assert "Proxy-Authorization" not in wire[-1].headers
    assert authed_client.post("/api/test/radarr", json={**base, "request_headers": []}).json["ok"]
    assert "X-Proxy-Token" not in wire[-1].headers
    assert authed_client.get("/api/config").json["request_headers"] == HEADERS


def test_discovery_includes_headers_on_backup_download(authed_client, isolated_webui, inline, monkeypatch, wire):
    def discover(app, progress):
        app.session.get(app.url + "/api/v1/applications")
        app.session.get(app.url + "/backup/manual/config.zip")
        return {"candidates": [], "warnings": []}

    monkeypatch.setattr(isolated_webui.services.discovery, "discover_prowlarr", discover)
    response = authed_client.post("/api/discovery/prowlarr", json={"url": "https://app.example", "api_key": "native-key", "request_headers": HEADERS})
    result = authed_client.get("/api/discovery/prowlarr/" + response.json["job_id"]).json
    assert result["state"] == "completed"
    assert len(wire) == 2 and all(r.headers["Proxy-Authorization"] == SECRET for r in wire)


def test_scheduled_backup_and_web_restore_send_headers_at_every_phase(authed_client, isolated_webui, inline, monkeypatch, tmp_path):
    content = io.BytesIO()
    with zipfile.ZipFile(content, "w") as archive:
        archive.writestr("config.xml", "<config />")
    zip_bytes, sent = content.getvalue(), []

    def send(adapter, request, **kwargs):
        sent.append(request.copy())
        assert request.headers["Proxy-Authorization"] == SECRET
        # The override's own key goes to the override's URL, never the saved one.
        expected_key = "target-key" if urlsplit(request.url).path.startswith("/target/") else "native-key"
        assert request.headers["X-Api-Key"] == expected_key
        path = urlsplit(request.url).path.removeprefix("/target")
        if path == "/api/v3/command":
            return reply(request, {"id": 1})
        if path == "/api/v3/command/1":
            # Who started it, as the app records it from the UserAgent header (#302).
            started = [r.headers.get("UserAgent") for r in sent if r.method == "POST" and r.url.endswith("/command")]
            return reply(request, {"status": "completed", "body": {"clientUserAgent": started[-1]}})
        if path == "/api/v3/system/status":
            return reply(request, {"appName": "Radarr", "version": "6.4.4.10685"})
        if path == "/api/v3/system/backup":
            # Listed only once a Backup command was sent, as a real app's new backup is (#304's guard).
            commanded = any(r.method == "POST" and r.url.endswith("/command") for r in sent)
            return reply(request, [{"id": 1, "type": "manual", "path": "/backup/manual/config.zip"}] if commanded else [])
        if path == "/backup/manual/config.zip":
            return reply(request, content=zip_bytes)
        if path.endswith("/restore/upload"):
            assert b"config.xml" in request.body.read()  # streamed
        return reply(request)

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    uploaded = {}
    def copyto(src, dst):
        if str(src).startswith("/dest"):
            Path(dst).write_bytes(uploaded[src])
        else:
            uploaded[dst] = Path(src).read_bytes()
    monkeypatch.setattr(rclone_util, "copyto", copyto)
    monkeypatch.setattr(backup, "apply_retention", lambda *a, **kw: None)
    monkeypatch.setattr(backup.destination_util, "remote_root", lambda *a: "/dest")
    cfg = config_store.load_config()
    cfg["request_headers"] = HEADERS
    cfg["apps"]["radarr"].update(enabled=True, url="https://app.example", api_key="native-key")
    config_store.save_config(cfg)
    assert backup.run_backup(cfg) == (["radarr"], [])
    [made] = uploaded  # the backup restored below, with the record of its run
    assert any(r.url.endswith("/backup/manual/config.zip") for r in sent)
    # The headers go to an override on the app's own scheme, host and port;
    # to another one they don't (#225, tests/test_webui_history_restore.py).
    response = authed_client.post("/api/restore/local/radarr", json={"confirm": True, "file": made.rsplit("/", 1)[1], "override": {"url": "https://app.example/target", "api_key": "target-key"}})
    assert response.status_code == 200 and response.json["started"]
    assert isolated_webui.runs.RESTORE_RUN_STATE["ok"]
    assert any(r.url == "https://app.example/target/api/v3/system/backup/restore/upload" for r in sent)
    assert sent[-1].url.endswith("/system/restart")
    assert "request_headers" not in config_store.load_config()["apps"]["radarr"]


@pytest.mark.parametrize("name, method", [("bazarr", "restore_from_file"), ("tdarr", "restore"), ("tautulli", "restore"), ("sabnzbd", "restore"),
                                          ("jellyfin", "restore_from_file"), ("emby", "restore_from_file"), ("plex", "restore_from_file"),
                                          ("seerr", "restore_from_file"), ("nzbget", "restore_from_file"),
                                          ("lazylibrarian", "restore_from_file"), ("pihole", "restore_from_file"),
                                          ("vaultwarden", "restore_from_file"), ("immich", "restore_from_file")])
def test_other_restore_drivers_receive_global_headers(name, method, monkeypatch, tmp_path, wire):
    classes = {"bazarr": backup.BazarrApp, "tdarr": backup.TdarrApp,
               "tautulli": backup.TautulliApp, "sabnzbd": backup.SabnzbdApp,
               "jellyfin": backup.JellyfinApp, "emby": backup.EmbyApp, "plex": backup.PlexApp,
               "seerr": backup.SeerrApp, "nzbget": backup.NzbgetApp, "lazylibrarian": backup.LazyLibrarianApp,
               "pihole": backup.PiholeApp, "vaultwarden": backup.VaultwardenApp,
               "immich": backup.ImmichApp}
    def restore(app, *args, **kwargs):
        app.session.post(app.url + "/restore")
        # What Bazarr's restore returns (#301); the others ignore it.
        return {"back": True, "key_ok": True, "settings_only": False, "elsewhere": False}
    monkeypatch.setattr(classes[name], method, restore)
    monkeypatch.setattr(restore_actions, "extract_zip", lambda *a: str(tmp_path))
    cfg = {"url": "https://app.example", "api_key": "native-key", "request_headers": HEADERS}
    restore_actions.restore_app(name, cfg, str(tmp_path), "backup.zip", bazarr_backup_dir=str(tmp_path),
                               sabnzbd_config={"config": {}}, sabnzbd_password_prompt=lambda *a: None)
    assert wire[-1].headers["Proxy-Authorization"] == SECRET


def test_notifications_never_receive_app_credentials(authed_client, wire):
    authed_client.post("/api/config", json={"request_headers": HEADERS})
    backup.notify("https://ntfy.example/topic", "test", raise_on_error=True)
    assert "Proxy-Authorization" not in wire[-1].headers and "X-Proxy-Token" not in wire[-1].headers


APP_IDS = config_store.APP_NAMES


@pytest.mark.parametrize("apps", [[], "radarr", ["qbittorrent"], ["radarr", "radarr"], [None]])
def test_invalid_app_scopes_fail_without_echoing_values(apps):
    with pytest.raises(RequestHeadersError) as error:
        validate_request_headers([{"name": "X-Test", "value": SECRET, "apps": apps}], APP_IDS)
    assert SECRET not in str(error.value) and "qbittorrent" not in str(error.value)


def test_scoped_rows_are_only_accepted_with_known_app_ids():
    with pytest.raises(RequestHeadersError):
        validate_request_headers([{"name": "X-Test", "value": SECRET, "apps": ["radarr"]}])


def test_a_name_may_repeat_only_for_apps_that_never_share_it():
    disjoint = [{"name": "Authorization", "value": "Basic a", "apps": ["radarr", "sonarr"]},
                {"name": "authorization", "value": "Basic b", "apps": ["tautulli"]}]
    validate_request_headers(disjoint, APP_IDS)
    for overlapping in ([*disjoint, {"name": "AUTHORIZATION", "value": "Basic c", "apps": ["sonarr"]}],
                        [{"name": "Authorization", "value": "Basic a"}, disjoint[1]]):
        with pytest.raises(RequestHeadersError, match="same app"):
            validate_request_headers(overlapping, APP_IDS)


def test_each_app_receives_only_the_headers_scoped_to_it():
    rows = [{"name": "X-Everyone", "value": "all"},
            {"name": "Authorization", "value": "Basic a", "apps": ["radarr"]},
            {"name": "Authorization", "value": "Basic b", "apps": ["tautulli", "sonarr"]}]
    cfg = {"apps": {name: {"url": "https://app.example"} for name in APP_IDS}, "request_headers": rows}
    connection = {name: backup.app_connection_config(cfg, name)["request_headers"] for name in APP_IDS}
    assert connection["radarr"] == [{"name": "X-Everyone", "value": "all"}, {"name": "Authorization", "value": "Basic a"}]
    assert connection["sonarr"] == connection["tautulli"] == [{"name": "X-Everyone", "value": "all"},
                                                              {"name": "Authorization", "value": "Basic b"}]
    assert connection["prowlarr"] == [{"name": "X-Everyone", "value": "all"}]


def test_settings_keep_header_scopes_and_encrypt_only_values(authed_client):
    rows = [{"name": "Proxy-Authorization", "value": SECRET, "apps": ["radarr", "tautulli"]}]
    assert authed_client.post("/api/config", json={"request_headers": rows}).status_code == 200
    assert authed_client.get("/api/config").json["request_headers"] == rows
    on_disk = json.loads(Path(config_store.CONFIG_PATH).read_text())["request_headers"][0]
    assert on_disk["apps"] == ["radarr", "tautulli"] and on_disk["value"].startswith("enc:v1:")
    bad = [{"name": "Proxy-Authorization", "value": SECRET, "apps": ["unknown"]}]
    assert authed_client.post("/api/config", json={"request_headers": bad}).status_code == 400


def test_connection_test_sends_only_headers_scoped_to_the_tested_app(authed_client, wire):
    rows = [{"name": "Proxy-Authorization", "value": SECRET, "apps": ["radarr"]}]
    base = {"url": "https://app.example", "api_key": "native-key", "request_headers": rows}
    assert authed_client.post("/api/test/radarr", json=base).json["ok"]
    assert wire[-1].headers["Proxy-Authorization"] == SECRET
    assert authed_client.post("/api/test/sonarr", json=base).json["ok"]
    assert "Proxy-Authorization" not in wire[-1].headers


@pytest.mark.parametrize("apps, sent", [(["prowlarr"], True), (["radarr"], False)])
def test_discovery_sends_only_headers_scoped_to_prowlarr(authed_client, isolated_webui, inline, monkeypatch, wire, apps, sent):
    def discover(app, progress):
        app.session.get(app.url + "/api/v1/applications")
        return {"candidates": [], "warnings": []}

    monkeypatch.setattr(isolated_webui.services.discovery, "discover_prowlarr", discover)
    rows = [{"name": "Proxy-Authorization", "value": SECRET, "apps": apps}]
    response = authed_client.post("/api/discovery/prowlarr", json={"url": "https://app.example", "api_key": "native-key", "request_headers": rows})
    assert authed_client.get("/api/discovery/prowlarr/" + response.json["job_id"]).json["state"] == "completed"
    assert ("Proxy-Authorization" in wire[-1].headers) is sent


# A header gate in front of Sonarr whose header is set up for Radarr only:
# the proxy answers Sonarr's requests with 401, as Sonarr does a wrong key.
SONARR = {"url": "https://sonarr.example", "api_key": "native-key"}
RADARR_ONLY = [{**HEADERS[0], "apps": ["radarr"]}]


@pytest.fixture
def answers(monkeypatch):
    status = [401]
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send",
                        lambda _adapter, request, **kwargs: reply(request, {}, status=status[0]))
    return status


def test_a_refusal_points_at_the_headers_when_some_are_set(authed_client, answers):
    authed_client.post("/api/config", json={"request_headers": RADARR_ONLY})
    message = authed_client.post("/api/test/sonarr", json=SONARR).json["message"]
    assert message == "Sonarr: unauthorized - check the API key" + REFUSAL_HINT


def test_no_hint_without_headers_or_without_a_refusal(authed_client, answers):
    assert authed_client.post("/api/test/sonarr", json=SONARR).json["message"] == (
        "Sonarr: unauthorized - check the API key")
    authed_client.post("/api/config", json={"request_headers": RADARR_ONLY})
    answers[0] = 500
    assert REFUSAL_HINT not in authed_client.post("/api/test/sonarr", json=SONARR).json["message"]


def test_a_backup_refused_by_a_proxy_points_at_the_headers(monkeypatch, caplog, answers):
    monkeypatch.setattr(backup, "enabled_apps", lambda cfg: ["sonarr"])
    monkeypatch.setattr(backup, "enabled_destinations", lambda cfg: ["local"])
    monkeypatch.setattr(backup.destination_util, "sync", lambda cfg: None)
    monkeypatch.setattr(backup.destination_util, "remote_root", lambda dest_id, cfg: "/dest")
    monkeypatch.setattr(backup, "apply_retention", lambda *args, **kwargs: None)
    ok, failed = backup.run_backup({"apps": {"sonarr": SONARR}, "destinations": {"local": {}},
                                    "request_headers": RADARR_ONLY})
    assert not ok and len(failed) == 1 and failed[0].endswith(REFUSAL_HINT)
    assert "backup failed" in caplog.text and REFUSAL_HINT in caplog.text
