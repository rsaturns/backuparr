"""FUTO Backups: the API client, one endpoint per app, retention, config."""
import copy
import json
from datetime import datetime

import pytest

import config_store
import futo_api
import futo_util
import secrets_crypto


class FakeResponse:
    def __init__(self, status=200, payload=None, text=""):
        self.status_code = status
        self._payload = payload
        self.text = text or (json.dumps(payload) if payload is not None else "")

    @property
    def ok(self):
        return self.status_code < 400

    @property
    def content(self):
        return self.text.encode()

    def json(self):
        return self._payload


def test_create_endpoint_sends_name_and_append_only(monkeypatch):
    calls = {}

    def fake_request(method, url, **kwargs):
        calls.update(method=method, url=url, json=kwargs.get("json"), headers=kwargs.get("headers"))
        return FakeResponse(payload={"endpoint": {"id": "ep1", "name": "laptop", "appendOnly": True},
                                    "secret": "shh"})

    monkeypatch.setattr(futo_api.requests, "request", fake_request)
    endpoint, secret = futo_api.create_endpoint("http://futo:22676", "fbk_test", "laptop", True)
    assert endpoint["id"] == "ep1"
    assert secret == "shh"
    assert calls["json"] == {"name": "laptop", "appendOnly": True}
    assert calls["headers"]["Authorization"] == "Bearer fbk_test"
    assert calls["url"].endswith("/api/futo-backups/restic-endpoint")


def test_create_endpoint_rejects_a_bad_key(monkeypatch):
    def fake_request(*args, **kwargs):
        return FakeResponse(status=401, text="unauthorized")

    monkeypatch.setattr(futo_api.requests, "request", fake_request)
    with pytest.raises(futo_api.FutoAPIError) as exc:
        futo_api.create_endpoint("http://futo:22676", "fbk_bad", "laptop", False)
    assert exc.value.status == 401
    assert "API key" in str(exc.value)


def _repo_cfg(tmp_path):
    return {"url": str(tmp_path / "repo"), "name": "radarr", "secret": "secret",
            "repo_password": "repo-pass"}


def test_one_endpoint_per_app_with_per_app_append_only(tmp_path, monkeypatch):
    monkeypatch.setattr(futo_util, "_repo", lambda dest_cfg: str(tmp_path / "repo"))
    cfg = {
        "api_url": "http://futo:22676",
        "api_key": "fbk_test",
        "restic_url": "http://futo:22677/",
        "repo_password": "repo-pass",
        "append_only": False,
        "retention_days": 7,
        "apps": {"radarr": {"append_only": True}, "sonarr": {}},
        "endpoints": {},
    }
    created = []

    def fake_create(api_url, api_key, name, append_only=False):
        created.append((name, append_only))
        return {"id": f"ep{len(created)}", "name": name, "appendOnly": append_only}, f"secret-{name}"

    alive = []

    def fake_list(api_url, api_key):
        return {"endpoints": [{"id": ep["id"], "name": ep["name"]} for ep in alive]}

    monkeypatch.setattr(futo_api, "list_endpoints", fake_list)
    monkeypatch.setattr(futo_api, "create_endpoint", fake_create)

    def remember(api_url, api_key, name, append_only=False):
        endpoint, secret = fake_create(api_url, api_key, name, append_only)
        alive.append(endpoint)
        return endpoint, secret

    monkeypatch.setattr(futo_api, "create_endpoint", remember)
    persisted = []
    dest = futo_util.FutoDestination(cfg, persist=lambda c: persisted.append(copy.deepcopy(c["endpoints"])))

    assert dest.ensure_endpoint("radarr")["name"] == "radarr"
    assert dest.ensure_endpoint("sonarr")["name"] == "sonarr"
    assert created == [("radarr", True), ("sonarr", False)]
    assert cfg["endpoints"]["radarr"]["append_only"] is True
    assert cfg["endpoints"]["sonarr"]["append_only"] is False
    assert persisted and persisted[0]["radarr"]["secret"] == "secret-radarr"


def test_endpoint_name_is_futo_safe_and_unique():
    assert futo_util._endpoint_name("Radarr 4K", {}) == "radarr-4k"
    assert futo_util._endpoint_name("../bad", {}) == "bad"
    assert futo_util._endpoint_name("radarr", {"radarr": {"name": "radarr"}}) != "radarr"
    assert len(futo_util._endpoint_name("x" * 100, {})) <= 63


def test_upload_fetch_list_and_retention_per_app(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    monkeypatch.setattr(futo_util, "_repo", lambda dest_cfg: str(repo))
    cfg = {
        "api_url": "http://futo:22676",
        "api_key": "fbk_test",
        "restic_url": "http://futo:22677/",
        "repo_password": "repo-pass",
        "append_only": False,
        "retention_days": 1,
        "apps": {},
        "endpoints": {"radarr": {"id": "ep1", "name": "radarr", "secret": "secret-radarr"}},
    }
    monkeypatch.setattr(futo_api, "list_endpoints", lambda api_url, api_key: {
        "endpoints": [{"id": "ep1", "name": "radarr"}], "port": 22677})
    dest = futo_util.FutoDestination(cfg)
    archive = tmp_path / "radarr_20260101_030000.zip"
    archive.write_bytes(b"new backup")
    old = tmp_path / "radarr_20200101_030000.zip"
    old.write_bytes(b"old backup")

    dest.upload("radarr", archive, archive.name)
    entries = dest.list_entries("radarr")
    assert [e["Name"] for e in entries] == [archive.name]

    fetched = tmp_path / "fetched.zip"
    dest.fetch("radarr", archive.name, fetched)
    assert fetched.read_bytes() == b"new backup"

    present = dest.retain(["radarr"], datetime(2026, 1, 2), lambda app: 1)
    assert f"radarr/{old.name}" not in present
    assert f"radarr/{archive.name}" in present

    dest.delete("radarr", archive.name)
    assert dest.list_entries("radarr") == []


def test_missing_repository_is_an_empty_history(tmp_path, monkeypatch):
    monkeypatch.setattr(futo_util, "_repo", lambda dest_cfg: str(tmp_path / "missing"))
    cfg = {
        "api_url": "http://futo:22676",
        "api_key": "fbk_test",
        "restic_url": "http://futo:22677/",
        "repo_password": "repo-pass",
        "apps": {},
        "endpoints": {"radarr": {"id": "ep1", "name": "radarr", "secret": "secret"}},
    }
    monkeypatch.setattr(futo_api, "list_endpoints", lambda api_url, api_key: {
        "endpoints": [{"id": "ep1", "name": "radarr"}], "port": 22677})
    dest = futo_util.FutoDestination(cfg)
    assert dest.list_entries("radarr") == []
    assert dest.list_entries() == []


def test_futo_endpoint_secret_is_encrypted_in_config(tmp_path, monkeypatch):
    monkeypatch.setattr(config_store, "CONFIG_PATH", str(tmp_path / "config.json"))
    monkeypatch.setattr(secrets_crypto, "KEY_PATH", str(tmp_path / "secrets.key"))
    monkeypatch.setattr(secrets_crypto, "_fernet", None)
    cfg = copy.deepcopy(config_store.DEFAULTS)
    cfg["destinations"]["futo"].update({
        "enabled": True,
        "api_url": "http://futo:22676",
        "api_key": "fbk_test",
        "repo_password": "repo-pass",
        "apps": {"radarr": {"append_only": True, "retention_days": 3}},
        "endpoints": {"radarr": {"id": "ep1", "name": "radarr", "secret": "shh-secret"}},
    })
    config_store.save_config(cfg)

    stored = json.loads((tmp_path / "config.json").read_text(encoding="utf-8"))
    assert stored["destinations"]["futo"]["api_key"].startswith(secrets_crypto.PREFIX)
    assert stored["destinations"]["futo"]["repo_password"].startswith(secrets_crypto.PREFIX)
    assert stored["destinations"]["futo"]["endpoints"]["radarr"]["secret"].startswith(secrets_crypto.PREFIX)
    loaded = config_store.load_config()["destinations"]["futo"]
    assert loaded["api_key"] == "fbk_test"
    assert loaded["repo_password"] == "repo-pass"
    assert loaded["endpoints"]["radarr"]["secret"] == "shh-secret"
    assert loaded["apps"]["radarr"] == {"append_only": True, "retention_days": 3}


def test_futo_config_validation(tmp_path, monkeypatch):
    monkeypatch.setattr(config_store, "CONFIG_PATH", str(tmp_path / "config.json"))
    monkeypatch.setattr(secrets_crypto, "KEY_PATH", str(tmp_path / "secrets.key"))
    monkeypatch.setattr(secrets_crypto, "_fernet", None)
    from webui.settings import _futo_dest_error

    assert _futo_dest_error({"enabled": False}) is None
    assert _futo_dest_error({"enabled": True}) is not None
    assert _futo_dest_error({
        "enabled": True,
        "api_url": "http://futo:22676",
        "api_key": "fbk_test",
        "repo_password": "repo-pass",
        "apps": {"radarr": {"append_only": True, "retention_days": 3}},
    }) is None
    assert _futo_dest_error({
        "enabled": True,
        "api_url": "http://",
        "api_key": "fbk_test",
        "repo_password": "repo-pass",
        "apps": {},
    }) is not None
    assert _futo_dest_error({
        "enabled": True,
        "api_url": "http://futo:22676",
        "api_key": "fbk_test",
        "repo_password": "repo-pass",
        "apps": {"radarr": {"retention_days": 0}},
    }) is not None
    assert _futo_dest_error({
        "enabled": True,
        "api_url": "http://futo:22676",
        "api_key": "fbk_test",
        "repo_password": "repo-pass",
        "apps": {"not an app": {}},
    }) is not None

def test_run_backup_uses_one_endpoint_per_app(monkeypatch, tmp_path):
    import backup
    import zipfile

    uploads = []
    retained = []

    class FakeApp:
        def __init__(self, cfg):
            self.cfg = cfg

        def backup(self, work_dir):
            path = tmp_path / "radarr_20260101_030000.zip"
            with zipfile.ZipFile(path, "w") as zf:
                zf.writestr("test.txt", "hello")
            return str(path)

        def app_version(self):
            return "1.0"

    class FakeFuto:
        def __init__(self, dest_cfg, persist=None):
            self.dest_cfg = dest_cfg

        def retention_days(self, app, fallback):
            return self.dest_cfg.get("apps", {}).get(app, {}).get("retention_days") or fallback

        def upload(self, app, local_path, name):
            uploads.append((app, name))

        def retain(self, apps, now, retention_for):
            retained.extend((app, retention_for(app)) for app in apps)
            return {f"{app}/kept.zip" for app in apps}

    monkeypatch.setattr(backup, "build_app", lambda name, cfg: FakeApp(cfg))
    monkeypatch.setattr(backup.destination_util, "sync", lambda cfg: None)
    monkeypatch.setattr(backup.manifest, "record", lambda *a, **k: None)
    monkeypatch.setattr(backup.manifest, "reconcile", lambda *a, **k: None)
    monkeypatch.setattr(backup.runlog, "save", lambda run: None)
    monkeypatch.setattr(backup.runlog, "prune", lambda *a, **k: None)
    monkeypatch.setattr(backup.futo_util, "FutoDestination", FakeFuto)

    cfg = copy.deepcopy(config_store.DEFAULTS)
    cfg["apps"]["radarr"].update({"enabled": True, "url": "http://radarr:7878", "api_key": "test", "encrypt": False})
    cfg["destinations"]["local"]["enabled"] = False
    cfg["destinations"]["futo"].update({
        "enabled": True,
        "api_url": "http://futo:22676",
        "api_key": "fbk_test",
        "restic_url": "http://futo:22677/",
        "repo_password": "repo-pass",
        "retention_days": 7,
        "apps": {"radarr": {"retention_days": 3}},
        "endpoints": {},
    })
    ok, failed = backup.run_backup(cfg, only="radarr")
    assert ok == ["radarr"], failed
    assert len(uploads) == 1
    assert uploads[0][0] == "radarr"
    assert uploads[0][1].startswith("radarr_") and uploads[0][1].endswith(".zip")
    assert ("radarr", 3) in retained


def test_manifest_backfill_reads_each_futo_endpoint(tmp_path):
    import zipfile

    import manifest_backfill

    archive = tmp_path / "radarr_20260101_030000.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("test.txt", "hello")

    class FakeFuto:
        def list_entries(self, app=None):
            if app is None:
                return [{"Path": f"radarr/{archive.name}", "Name": archive.name, "Size": archive.stat().st_size,
                         "ModTime": "2026-01-01T00:00:00Z", "IsDir": False}]
            return [entry for entry in self.list_entries() if entry["Path"].startswith(app + "/")]

        def fetch(self, app, filename, path):
            with open(path, "wb") as f:
                f.write(archive.read_bytes())

    found = manifest_backfill._backups_on_futo(FakeFuto())
    assert found == [("radarr", archive.name, archive.stat().st_size)]
    expected_sha = manifest_backfill.manifest.file_sha256(archive)
    fetched_dir = tmp_path / "fetched"
    fetched_dir.mkdir()
    details = manifest_backfill._examine_futo(FakeFuto(), "radarr", archive.name, fetched_dir)
    assert details[0] is None or isinstance(details[0], str)
    assert details[2] == expected_sha


def test_restic_url_defaults_to_api_host_and_endpoint_port(monkeypatch):
    cfg = {
        "api_url": "http://futo:22676",
        "api_key": "fbk_test",
        "restic_url": "",
        "repo_password": "repo-pass",
        "endpoints": {"radarr": {"id": "ep1", "name": "radarr", "secret": "shh"}},
    }
    monkeypatch.setattr(futo_api, "list_endpoints", lambda api_url, api_key: {"port": 22677})
    dest = futo_util.FutoDestination(cfg)
    repo = dest._repo("radarr", create=False)
    assert repo["url"] == "http://futo:22677/"
    assert repo["name"] == "radarr"
    assert repo["secret"] == "shh"
    assert repo["repo_password"] == "repo-pass"


def test_restic_url_override_keeps_its_path():
    cfg = {
        "api_url": "http://futo:22676",
        "api_key": "fbk_test",
        "restic_url": "https://restic.example.com/restic/",
        "repo_password": "repo-pass",
        "endpoints": {"radarr": {"id": "ep1", "name": "radarr", "secret": "shh"}},
    }
    dest = futo_util.FutoDestination(cfg)
    assert dest._repo("radarr", create=False)["url"] == "https://restic.example.com/restic/"


def test_stale_endpoint_is_dropped_and_recreated(tmp_path, monkeypatch):
    monkeypatch.setattr(futo_util, "_repo", lambda dest_cfg: str(tmp_path / "repo"))
    cfg = {
        "api_url": "http://futo:22676",
        "api_key": "fbk_test",
        "restic_url": "http://futo:22677/",
        "repo_password": "repo-pass",
        "apps": {},
        "endpoints": {"radarr": {"id": "old", "name": "radarr", "secret": "old-secret"}},
    }
    monkeypatch.setattr(futo_api, "list_endpoints", lambda api_url, api_key: {"endpoints": [{"id": "new", "name": "radarr"}]})
    monkeypatch.setattr(futo_api, "create_endpoint", lambda api_url, api_key, name, append_only=False: (
        {"id": "new", "name": name, "appendOnly": append_only}, "new-secret"))
    dest = futo_util.FutoDestination(cfg)
    assert dest.ensure_endpoint("radarr")["secret"] == "new-secret"
    assert cfg["endpoints"]["radarr"]["id"] == "new"


def test_retain_returns_none_when_futo_cannot_be_listed(tmp_path, monkeypatch):
    cfg = {
        "api_url": "http://futo:22676",
        "api_key": "fbk_test",
        "restic_url": "http://futo:22677/",
        "repo_password": "repo-pass",
        "apps": {},
        "endpoints": {"radarr": {"id": "ep1", "name": "radarr", "secret": "secret"}},
    }
    monkeypatch.setattr(futo_api, "list_endpoints", lambda api_url, api_key: (_ for _ in ()).throw(
        futo_api.FutoAPIError("FUTO is down", 502)))
    dest = futo_util.FutoDestination(cfg)
    assert dest.retain(["radarr"], datetime(2026, 1, 2), lambda app: 7) is None


def test_retain_keeps_other_apps_entries_for_the_manifest(tmp_path, monkeypatch):
    monkeypatch.setattr(futo_util, "_repo", lambda dest_cfg: str(tmp_path / "repo"))
    cfg = {
        "api_url": "http://futo:22676",
        "api_key": "fbk_test",
        "restic_url": "http://futo:22677/",
        "repo_password": "repo-pass",
        "apps": {},
        "endpoints": {
            "radarr": {"id": "ep1", "name": "radarr", "secret": "s1"},
            "sonarr": {"id": "ep2", "name": "sonarr", "secret": "s2"},
        },
    }
    monkeypatch.setattr(futo_api, "list_endpoints", lambda api_url, api_key: {
        "endpoints": [{"id": "ep1", "name": "radarr"}, {"id": "ep2", "name": "sonarr"}], "port": 22677})
    # Both endpoints are one local repo in this test; sonarr's archive stays.
    archive = tmp_path / "sonarr_20260101_030000.zip"
    archive.write_bytes(b"sonarr")
    dest = futo_util.FutoDestination(cfg)
    dest.upload("sonarr", archive, archive.name)
    present = dest.retain(["radarr"], datetime(2026, 1, 2), lambda app: 7)
    assert present is not None
    assert f"sonarr/{archive.name}" in present


def test_restore_helpers_use_the_app_endpoint(tmp_path):
    import restore_actions

    newest = tmp_path / "radarr_20260102_030000.zip"
    oldest = tmp_path / "radarr_20260101_030000.zip"
    newest.write_bytes(b"new")
    oldest.write_bytes(b"old")

    class Fake:
        def list_entries(self, app=None):
            return [
                {"Path": f"radarr/{oldest.name}", "Name": oldest.name, "Size": 3, "ModTime": "2026-01-01T00:00:00Z", "IsDir": False},
                {"Path": f"radarr/{newest.name}", "Name": newest.name, "Size": 3, "ModTime": "2026-01-02T00:00:00Z", "IsDir": False},
            ]

        def fetch(self, app, filename, path):
            with open(path, "wb") as f:
                f.write((newest if filename == newest.name else oldest).read_bytes())

    assert restore_actions.latest_backup_futo(Fake(), "radarr") == newest.name
    tmp_dir, local, filename = restore_actions.fetch_backup_futo(Fake(), "radarr", oldest.name)
    try:
        assert filename == oldest.name
        assert open(local, "rb").read() == b"old"
    finally:
        import shutil
        shutil.rmtree(tmp_dir)


@pytest.mark.self_backup
def test_self_backup_uploads_to_its_own_futo_endpoint(tmp_path, monkeypatch):
    import io
    import zipfile

    import self_backup

    uploads = []

    class FakeFuto:
        def upload(self, app, local_path, name):
            uploads.append((app, name))

    def fake_build():
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("config.json", "{}")
        return buf.getvalue()

    monkeypatch.setattr(self_backup, "build", fake_build)
    monkeypatch.setattr(self_backup, "open_archive", lambda data: None)
    monkeypatch.setattr(self_backup.runlog, "save", lambda record: None)
    problem = self_backup.run({"futo": FakeFuto()}, "20260101_030000")
    assert problem is None
    assert len(uploads) == 1
    assert uploads[0][0] == self_backup.FOLDER
    assert uploads[0][1].startswith("backuparr_20260101_030000")


def test_api_calls_use_the_documented_paths_and_bearer_token():
    import json
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    seen = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length", 0))
            body = json.loads(self.rfile.read(length))
            seen.append((self.path, self.headers.get("Authorization"), body))
            payload = {"endpoint": {"id": "ep1", "name": body["name"], "appendOnly": body["appendOnly"]},
                       "secret": "shh"}
            data = json.dumps(payload).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_port}/api"
        endpoint, secret = futo_api.create_endpoint(base, "fbk_test", "laptop", True)
        assert endpoint["id"] == "ep1"
        assert secret == "shh"
        assert seen == [("/api/futo-backups/restic-endpoint", "Bearer fbk_test",
                        {"name": "laptop", "appendOnly": True})]
    finally:
        server.shutdown()
        thread.join(timeout=5)


def test_per_app_retention_falls_back_to_the_destination():
    cfg = {
        "retention_days": 7,
        "apps": {"radarr": {"retention_days": 3}, "sonarr": {"retention_days": None}},
    }
    dest = futo_util.FutoDestination(cfg)
    assert dest.retention_days("radarr", 99) == 3
    assert dest.retention_days("sonarr", 99) == 7
    assert dest.retention_days("missing", 99) == 7


def test_test_initialises_a_missing_repository(tmp_path, monkeypatch):
    monkeypatch.setattr(futo_util, "_repo", lambda dest_cfg: str(tmp_path / "repo"))
    cfg = {
        "api_url": "http://futo:22676",
        "api_key": "fbk_test",
        "restic_url": "http://futo:22677/",
        "repo_password": "repo-pass",
        "apps": {},
        "endpoints": {"radarr": {"id": "ep1", "name": "radarr", "secret": "secret"}},
    }
    monkeypatch.setattr(futo_api, "list_endpoints", lambda api_url, api_key: {
        "endpoints": [{"id": "ep1", "name": "radarr"}], "port": 22677})
    dest = futo_util.FutoDestination(cfg)
    dest.test()
    assert (tmp_path / "repo" / "config").exists()


def test_upload_uses_a_saved_endpoint_when_the_api_is_down(tmp_path, monkeypatch):
    monkeypatch.setattr(futo_util, "_repo", lambda dest_cfg: str(tmp_path / "repo"))
    cfg = {
        "api_url": "http://futo:22676",
        "api_key": "fbk_test",
        "restic_url": "http://futo:22677/",
        "repo_password": "repo-pass",
        "apps": {},
        "endpoints": {"radarr": {"id": "ep1", "name": "radarr", "secret": "secret"}},
    }
    def down(api_url, api_key):
        raise futo_api.FutoAPIError("FUTO is down", 502)
    monkeypatch.setattr(futo_api, "list_endpoints", down)
    dest = futo_util.FutoDestination(cfg)
    archive = tmp_path / "radarr_20260101_030000.zip"
    archive.write_bytes(b"backup")
    dest.upload("radarr", archive, archive.name)
    assert [e["Name"] for e in dest.list_entries("radarr")] == [archive.name]


def test_retain_survives_a_prune_failure_and_keeps_the_manifest(tmp_path, monkeypatch):
    monkeypatch.setattr(futo_util, "_repo", lambda dest_cfg: str(tmp_path / "repo"))
    cfg = {
        "api_url": "http://futo:22676",
        "api_key": "fbk_test",
        "restic_url": "http://futo:22677/",
        "repo_password": "repo-pass",
        "apps": {},
        "endpoints": {
            "radarr": {"id": "ep1", "name": "radarr", "secret": "s1"},
            "sonarr": {"id": "ep2", "name": "sonarr", "secret": "s2"},
        },
    }
    monkeypatch.setattr(futo_api, "list_endpoints", lambda api_url, api_key: {
        "endpoints": [{"id": "ep1", "name": "radarr"}, {"id": "ep2", "name": "sonarr"}], "port": 22677})
    # Both endpoints are one local repo in this test; the old snapshots stay
    # (as an append-only endpoint would) and the manifest keeps them.
    for app, payload in (("radarr", b"old"), ("sonarr", b"new")):
        archive = tmp_path / f"{app}_20260101_030000.zip"
        archive.write_bytes(payload)
        futo_util.FutoDestination(cfg).upload(app, archive, archive.name)
    def refuse(app, ids, dry_run=False):
        raise futo_util.FutoError("append-only")
    monkeypatch.setattr(futo_util, "delete_snapshots", refuse)
    dest = futo_util.FutoDestination(cfg)
    present = dest.retain(["radarr", "sonarr"], datetime(2026, 1, 2), lambda app: 7)
    assert present is not None
    assert "radarr/radarr_20260101_030000.zip" in present
    assert "sonarr/sonarr_20260101_030000.zip" in present
