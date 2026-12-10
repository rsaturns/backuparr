"""Restoring a Servarr app on PostgreSQL (#301), database first, against a
fake Radarr, with apps/postgres.py's calls stood in for; and the rules
around it: only recorded backups, the restore's own login, mismatches, and
a restore to another URL never taking the saved database."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import threading
from urllib.parse import urlsplit
import zipfile

import pytest

from apps import postgres, servarr
from backups import backup, manifest, restore_actions, restore_version

CONFIG = "<Config><ApiKey>card-key</ApiKey></Config>"
WIKI_CONFIG = "<Config><ApiKey>card-key</ApiKey><PostgresHost>postgres17</PostgresHost><PostgresMainDb>radarr-main</PostgresMainDb></Config>"
# The app's own login, saved on its card: backups and restores use it (#301).
DB = {"db_host": "postgres", "db_port": "5432", "db_name": "radarr-main", "db_username": "radarr",
      "db_password": "owner-secret"}


@pytest.fixture
def radarr():
    """A Radarr that's stopped until the database restore is done, then
    starts (unless state["starts"] is False). docker: in an image whose own
    restart would loop (#325), unless it has the in-process restart
    (containerized); user_restarts: the user restarts its container after
    the upload; never_back: it doesn't answer again then."""
    state = {"requests": [], "running": False, "starts": True, "docker": False, "restored": False, "start": "t1"}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def reply(self, status, body=b""):
            self.send_response(status)
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            path = urlsplit(self.path).path
            state["requests"].append(("GET", path))
            if path == "/api/v3/system/status":
                if state.get("gone") or (not state["running"] and not (state["restored"] and state["starts"])):
                    return self.reply(503)
                state["running"] = True
                status = {"version": "6.4.4.10685", "databaseType": state.get("type", "postgreSQL"),
                          "isDocker": state["docker"], "startTime": state["start"]}
                if "containerized" in state:
                    status["isContainerized"] = state["containerized"]
                return self.reply(200, json.dumps(status).encode())
            return self.reply(404)

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length)
            path = urlsplit(self.path).path
            state["requests"].append(("POST", path))
            if path == "/api/v3/system/backup/restore/upload":
                state["uploaded"] = body
                if state.get("user_restarts"):
                    state.update(start="t2", gone=state.get("never_back", False))
                return self.reply(200, b'{"RestartRequired":true}')
            if path == "/api/v3/system/restart":
                return self.reply(200, b"{}")
            return self.reply(404)

    http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=http.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{http.server_port}", state
    http.shutdown()
    http.server_close()
    thread.join()


class FakePostgres:
    def __init__(self, state):
        self.state, self.calls = state, []

    def dump_contents(self, label, settings, major, path):
        self.calls.append(("dump_contents", major))
        return postgres.DumpContents("17.12", "17.12", ("TABLE public Movies radarr",), frozenset())

    def check_restore(self, label, settings, contents):
        self.calls.append(("check_restore", settings.username, settings.password, settings.host))
        return 17

    def restore(self, label, settings, major, path):
        self.calls.append(("restore", major))
        self.state["restored"] = True


@pytest.fixture
def pg(monkeypatch, radarr):
    fake = FakePostgres(radarr[1])
    for name in ("dump_contents", "check_restore", "restore"):
        monkeypatch.setattr(servarr.postgres, name, getattr(fake, name))
    monkeypatch.setattr(servarr, "START_WAIT_S", 2)
    monkeypatch.setattr(servarr, "_START_POLL_S", 0.05)
    return fake


def database_backup(tmp_path, config=CONFIG, info=None):
    own = io.BytesIO()
    with zipfile.ZipFile(own, "w") as z:
        z.writestr("config.xml", config)
        z.writestr("INFO", "6.4.4.10685\n")
    path = tmp_path / "radarr_20261204_053453.zip"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("radarr_backup_v6.4.4.10685_2026.12.04_05.34.53.zip", own.getvalue())
        z.writestr("postgresql.dump", b"PGDMP fake")
        z.writestr("backuparr-postgresql.json", json.dumps(info or {"server_version": "17.12", "client_version": "17.12"}))
    return str(path)


def restore(url, tmp_path, archive, **options):
    app_cfg = {"url": url, "api_key": "card-key", **DB, **options.pop("app_cfg", {})}
    options = {"check": {"database": "postgresql", "postgresql": True}, **options}
    return restore_actions.restore_app("radarr", app_cfg, str(tmp_path), archive, **options)


def test_database_first_then_the_settings_and_a_restart(radarr, pg, tmp_path):
    url, state = radarr
    result = restore(url, tmp_path, database_backup(tmp_path))
    assert result["settings"] == "restored" and not result["attention"]
    # The saved login, never the backup's, at the saved database.
    assert pg.calls == [("dump_contents", 17), ("check_restore", "radarr", "owner-secret", "postgres"),
                        ("restore", 17)]
    assert [r for r in state["requests"] if r[0] == "POST"] == [("POST", "/api/v3/system/backup/restore/upload"),
                                                                ("POST", "/api/v3/system/restart")]
    assert b'filename="radarr_backup_v6.4.4.10685_2026.12.04_05.34.53.zip"' in state["uploaded"]
    assert restore_actions.restore_message("radarr", result) == (
        "radarr restore complete, its database restored and the app restarting with the backup's settings")


def test_in_docker_an_app_restarting_in_its_own_process_restarts_itself(radarr, pg, tmp_path):
    """Radarr, Lidarr, Prowlarr and Sonarr 5 (#325)."""
    url, state = radarr
    state.update(docker=True, containerized=True)
    result = restore(url, tmp_path, database_backup(tmp_path))
    assert result["settings"] == "restored" and not result["attention"]
    assert ("POST", "/api/v3/system/restart") in state["requests"]


def test_in_its_image_an_app_whose_restart_would_loop_waits_for_its_container(radarr, pg, tmp_path):
    """Sonarr 4, Whisparr and Bookshelf (#325)."""
    url, state = radarr
    state.update(docker=True, user_restarts=True)
    result = restore(url, tmp_path, database_backup(tmp_path))
    assert (result["settings"], result["back"], result["attention"]) == ("restored", True, False)
    assert ("POST", "/api/v3/system/restart") not in state["requests"]
    assert restore_actions.restore_message("radarr", result) == (
        "radarr restore complete, its database restored and the app restarted with the backup's settings")


def test_a_container_not_restarted_in_time_says_so_and_holds_backups(radarr, pg, tmp_path):
    url, state = radarr
    state["docker"] = True
    result = restore(url, tmp_path, database_backup(tmp_path))
    assert result["settings"] == "restart_container" and result["attention"]
    assert ("POST", "/api/v3/system/restart") not in state["requests"]
    assert ("POST", "/api/v3/system/backup/restore/upload") in state["requests"]
    assert restore_actions.restore_message("radarr", result) == (
        "radarr database and settings restored: restart its container to finish the restore")
    app = backup.build_app("radarr", {"url": url, "api_key": "card-key", **DB})
    with pytest.raises(servarr.ServarrError, match="^radarr: restart Radarr's container to finish its restore first$"):
        app.backup(str(tmp_path))
    app._check_restarted({"startTime": "t2"})  # restarted: backups run again
    assert servarr._NOT_RESTARTED == {}


def test_a_container_that_doesnt_answer_after_the_restore_says_to_check_it(radarr, pg, tmp_path):
    url, state = radarr
    state.update(docker=True, user_restarts=True, never_back=True)
    result = restore(url, tmp_path, database_backup(tmp_path))
    assert result["settings"] == "not_back" and result["attention"]
    assert restore_actions.restore_message("radarr", result) == (
        "radarr database restored and its settings handed to the app, but it didn't answer within 0 minutes: check "
        "it's running")


def test_an_app_not_started_in_time_keeps_its_settings(radarr, pg, tmp_path):
    url, state = radarr
    state["starts"] = False
    result = restore(url, tmp_path, database_backup(tmp_path))
    assert result["settings"] == "not_started" and result["attention"]
    assert [r for r in state["requests"] if r[0] == "POST"] == []
    assert restore_actions.restore_message("radarr", result) == (
        "radarr database restored, but the app didn't start within 15 minutes, so its settings were left as they were")


def test_an_app_back_without_postgresql_keeps_its_settings(radarr, pg, tmp_path):
    """Shared with Bazarr (postgres.restore_with_database): the app's own
    status when it starts again decides, not the Restore tab's earlier check."""
    url, state = radarr
    state["type"] = "sqLite"  # its container came back on SQLite
    result = restore(url, tmp_path, database_backup(tmp_path))
    assert result["settings"] == "not_postgresql" and result["attention"]
    assert [r for r in state["requests"] if r[0] == "POST"] == []
    assert restore_actions.restore_message("radarr", result) == (
        "radarr database restored, but the app came back without PostgreSQL, so its settings were left as they were")


def test_a_running_app_is_refused_before_anything_changes(radarr, pg, tmp_path):
    url, state = radarr
    state["running"] = True
    with pytest.raises(servarr.ServarrError, match=r"^radarr: stop Radarr before restoring its database: it's still answering\.$"):
        restore(url, tmp_path, database_backup(tmp_path))
    assert pg.calls == []


def test_settings_naming_a_database_dont_go_to_another_url(radarr, pg, tmp_path):
    url, state = radarr
    result = restore(url, tmp_path, database_backup(tmp_path, config=WIKI_CONFIG), elsewhere=True)
    assert result["settings"] == "names_database" and result["attention"]
    assert [r for r in state["requests"] if r[0] == "POST"] == []
    assert "would point it at the original database" in restore_actions.restore_message("radarr", result)


def test_settings_naming_a_database_go_to_the_apps_own_url(radarr, pg, tmp_path):
    url, _state = radarr
    assert restore(url, tmp_path, database_backup(tmp_path, config=WIKI_CONFIG))["settings"] == "restored"


@pytest.mark.parametrize("options, says", [
    ({"app_cfg": {"db_username": "", "db_password": ""}}, "add Radarr's database settings and login in Settings."),
    ({"app_cfg": {"db_password": ""}}, "add Radarr's database settings and login in Settings."),
    ({"app_cfg": {"db_host": ""}}, "add Radarr's database settings and login in Settings."),
    ({"app_cfg": {"db_username": ""}, "elsewhere": True},
     "enter the database's host, port, name and login under Restore to a different target."),
    ({"check": {"database": "sqlite", "postgresql": True}}, "this backup holds a PostgreSQL database and Radarr now uses SQLite."),
])
def test_what_a_database_restore_needs(radarr, pg, tmp_path, options, says):
    url, _state = radarr
    with pytest.raises(servarr.ServarrError) as exc:
        restore(url, tmp_path, database_backup(tmp_path), **options)
    assert str(exc.value) == f"radarr: {says}"
    assert pg.calls == []


def test_another_targets_database_must_be_given(radarr, pg, tmp_path):
    url, _state = radarr
    with pytest.raises(servarr.ServarrError, match="enter the database's host, port, name and login under Restore to a "
                                                   "different target"):
        restore_actions.restore_app("radarr", {"url": url, "api_key": "k"}, str(tmp_path), database_backup(tmp_path),
                                    check={"database": "postgresql"}, elsewhere=True)


def own_backup_zip(tmp_path, members):
    path = tmp_path / "radarr_20261204_000000.zip"
    with zipfile.ZipFile(path, "w") as z:
        for name, data in members.items():
            z.writestr(name, data)
    return str(path)


def test_a_sqlite_backup_onto_postgresql_is_refused(radarr, tmp_path):
    url, state = radarr
    archive = own_backup_zip(tmp_path, {"config.xml": CONFIG, "radarr.db": b"SQLite format 3\0"})
    with pytest.raises(servarr.ServarrError, match=r"^radarr: this backup holds a SQLite database and Radarr now uses PostgreSQL\.$"):
        restore_actions.restore_app("radarr", {"url": url, "api_key": "card-key"}, str(tmp_path), archive,
                                    check={"database": "postgresql"})
    assert [r for r in state["requests"] if r[0] == "POST"] == []


def test_a_settings_only_backup_onto_postgresql_restores_with_a_warning(radarr, tmp_path):
    url, state = radarr
    state["running"] = True
    archive = own_backup_zip(tmp_path, {"config.xml": CONFIG, "INFO": "6.4.4.10685\n"})
    result = restore_actions.restore_app("radarr", {"url": url, "api_key": "card-key"}, str(tmp_path), archive,
                                         check={"database": "postgresql"})
    assert result["settings_only"] and result["attention"]
    assert restore_actions.restore_message("radarr", result) == (
        "radarr restore uploaded, app is restarting: this backup holds only its settings, not its database")


def record(file, **changes):
    values = dict(app_version="6.4.4.10685", sha256="a" * 64, size=1, backuparr_version="3.5.0", postgresql=True)
    values.update(changes)
    manifest.record("radarr", file, ["local"], **values)


def test_only_backups_recorded_when_made_with_a_matching_checksum_are_restored():
    record("radarr_1.zip")
    restore_version.require_recorded("radarr", "radarr_1.zip", True)
    with pytest.raises(restore_version.RestoreVersionError) as exc:
        restore_version.require_recorded("radarr", "radarr_1.zip", False)
    assert str(exc.value) == ("radarr: this backup holds a PostgreSQL database and wasn't recorded when it was made, so "
                              "it isn't restored, as a restore can run code from it.")
    manifest.add_found("radarr", "radarr_2.zip", "local", app_version="6.4.4.10685", sha256="b" * 64, size=1,
                       expected_generation=manifest.generation())
    with pytest.raises(restore_version.RestoreVersionError):
        restore_version.require_recorded("radarr", "radarr_2.zip", True)  # found at startup
    with pytest.raises(restore_version.RestoreVersionError):
        restore_version.require_recorded("radarr", "radarr_3.zip", False)  # no record at all
    # Recorded when made, but not as a dump Backuparr made itself (#326's review).
    record("radarr_4.zip", postgresql=False)
    with pytest.raises(restore_version.RestoreVersionError):
        restore_version.require_recorded("radarr", "radarr_4.zip", True)


def test_a_postgresql_backup_recorded_without_the_apps_version_isnt_restored():
    """#332's review: a run records no version when it can't read it after
    the backup, and the version is the only check the dump suits the app's
    schema."""
    record("radarr_5.zip", app_version=None)
    says = ("radarr: this backup holds a PostgreSQL database and its record doesn't say which Radarr version made it, "
            "so it isn't restored.")
    with pytest.raises(restore_version.RestoreVersionError) as exc:
        restore_version.require_recorded("radarr", "radarr_5.zip", True)
    assert str(exc.value) == says


def test_a_postgresql_backup_is_restored_with_the_app_stopped():
    record("radarr_1.zip")
    record("radarr_2.zip", postgresql=False)
    assert restore_version.stopped_for_restore("radarr", "radarr_1.zip")
    assert not restore_version.stopped_for_restore("radarr", "radarr_2.zip")
    assert restore_version.stopped_for_restore("seerr", "seerr_1.zip")


@pytest.mark.version_check
def test_the_restore_tabs_check_refuses_a_postgresql_backup_onto_sqlite(monkeypatch):
    record("radarr_1.zip")

    class Driver:
        def app_version(self):
            return "6.4.4.10685"

        def database_type(self):
            return "sqlite"

    monkeypatch.setattr(restore_version, "build_app", lambda name, cfg: Driver())
    with pytest.raises(restore_version.RestoreVersionError, match="this backup holds a PostgreSQL database and Radarr now uses SQLite"):
        restore_version.check("radarr", "radarr_1.zip", {"url": "http://radarr:7878"})
    Driver.database_type = lambda self: "postgresql"
    result = restore_version.check("radarr", "radarr_1.zip", {"url": "http://radarr:7878"})
    assert (result["status"], result["postgresql"], result["database"]) == ("match", True, "postgresql")


@pytest.mark.version_check
def test_the_restore_tabs_check_refuses_a_bazarr_postgresql_backup_onto_sqlite(monkeypatch):
    """Bazarr says which database it uses too (#301)."""
    manifest.record("bazarr", "bazarr_1.zip", ["local"], app_version="1.6.2", size=1, backuparr_version="3.5.0",
                    sha256="0" * 64, postgresql=True)

    class Driver:
        def app_version(self):
            return "1.6.2"

        def database_type(self):
            return "sqlite"

    monkeypatch.setattr(restore_version, "build_app", lambda name, cfg: Driver())
    with pytest.raises(restore_version.RestoreVersionError, match="this backup holds a PostgreSQL database and Bazarr "
                                                                  "now uses SQLite"):
        restore_version.check("bazarr", "bazarr_1.zip", {"url": "http://bazarr:6767"})


def test_a_restore_to_another_url_never_takes_the_saved_database(authed_client, isolated_webui):
    authed_client.post("/api/secrets-key/acknowledge", json={"confirm": True})
    saved = authed_client.post("/api/config", json={
        "apps": {"radarr": {"enabled": True, "url": "http://radarr:7878", "api_key": "saved-key", **DB, "db_tls": True}},
        "destinations": {"local": {"enabled": True}},
    })
    assert saved.status_code == 200
    target = isolated_webui.backups._restore_target
    with isolated_webui.app.test_request_context():
        *_, app_cfg, error = target("local", "radarr", {"override": {"url": "http://other:7878", "api_key": "k"}})
        assert error is None
        assert [app_cfg[f] for f in ("db_host", "db_port", "db_name", "db_username", "db_password", "db_tls")] == \
            ["", "", "", "", "", False]
        *_, app_cfg, error = target("local", "radarr", {"override": {
            "url": "http://other:7878", "api_key": "k", "db_host": "pg-test", "db_name": "radarr-test",
            "db_username": "radarr-test", "db_password": "test-secret"}})
        # Host, name and login from the override, for this restore only.
        assert (app_cfg["db_host"], app_cfg["db_name"], app_cfg["db_username"], app_cfg["db_password"]) == \
            ("pg-test", "radarr-test", "radarr-test", "test-secret")
        # The app's own URL keeps its saved database, and its saved login.
        *_, app_cfg, error = target("local", "radarr", {"override": {"url": "http://radarr:7878"}})
        assert (app_cfg["db_host"], app_cfg["db_tls"], app_cfg["db_username"], app_cfg["db_password"]) == \
            ("postgres", True, "radarr", "owner-secret")


def test_the_saved_database_login_goes_only_to_the_saved_database(authed_client, isolated_webui):
    authed_client.post("/api/secrets-key/acknowledge", json={"confirm": True})
    saved = authed_client.post("/api/config", json={
        "apps": {"radarr": {"enabled": True, "url": "http://radarr:7878", "api_key": "saved-key", **DB}},
        "destinations": {"local": {"enabled": True}},
    })
    assert saved.status_code == 200
    target = isolated_webui.backups._restore_target

    def login(override):
        *_, app_cfg, error = target("local", "radarr", {"override": override})
        assert error is None
        return app_cfg["db_username"], app_cfg["db_password"]

    with isolated_webui.app.test_request_context():
        # The app's own database: the saved login, unless this restore gives one.
        assert login({"url": ""}) == ("radarr", "owner-secret")
        assert login({"url": "", "db_host": "postgres", "db_name": "radarr-main"}) == ("radarr", "owner-secret")
        assert login({"url": "", "db_username": "other", "db_password": "pw"}) == ("other", "pw")
        # A login given is taken whole: never the saved password with another username.
        assert login({"url": "", "db_username": "other"}) == ("other", "")
        # Another database at the app's own URL: never the saved login, nor half of it.
        for other in ({"db_host": "pg-test"}, {"db_name": "radarr-test"}, {"db_port": "5433"}):
            assert login({"url": "", **other}) == ("", "")
            assert login({"url": "", **other, "db_username": "radarr"}) == ("radarr", "")
            assert login({"url": "", **other, "db_username": "t", "db_password": "pw"}) == ("t", "pw")


def test_a_restore_login_given_is_taken_only_as_strings(authed_client, isolated_webui):
    authed_client.post("/api/secrets-key/acknowledge", json={"confirm": True})
    authed_client.post("/api/config", json={
        "apps": {"radarr": {"enabled": True, "url": "http://radarr:7878", "api_key": "saved-key", **DB}},
        "destinations": {"local": {"enabled": True}},
    })
    target = isolated_webui.backups._restore_target
    with isolated_webui.app.test_request_context():
        *_, app_cfg, _error = target("local", "radarr", {"override": {"url": "", "db_username": ["radarr"],
                                                                      "db_password": {"x": 1}}})
    assert (app_cfg["db_username"], app_cfg["db_password"]) == ("", "")


def test_backups_build_a_radarr_with_the_database_settings():
    app = backup.build_app("radarr", {"url": "http://radarr:7878", "api_key": "k", **DB,
                                      "db_trusted_cert": {"sha256": "a" * 64, "subject": "db", "not_after": "x"}})
    settings = app._database_settings()
    assert (settings.host, settings.database, settings.username, settings.trusted_cert["subject"]) == (
        "postgres", "radarr-main", "radarr", "db")


def test_trust_pins_the_databases_certificate_as_it_is_now(authed_client, isolated_webui, monkeypatch):
    der = b"0\x82fake-der"
    monkeypatch.setattr(isolated_webui.settings.postgres, "fetch_certificate", lambda host, port: der)
    monkeypatch.setattr(isolated_webui.settings.cert_pin, "describe", lambda data: {
        "sha256": "ab" * 32, "subject": "db", "not_after": "2027-01-01T00:00:00+00:00", "issuer": "db"})
    trust = lambda **body: authed_client.post("/api/trust-certificate/radarr-4k", json={"field": "db_trusted_cert", **body})  # noqa: E731
    response = trust(host="postgres", port="5432", sha256="AB" * 32)
    assert response.status_code == 200
    assert response.get_json()["trusted_cert"] == {"sha256": "ab" * 32, "subject": "db", "not_after": "2027-01-01T00:00:00+00:00"}
    assert trust(host="postgres", sha256="cd" * 32).status_code == 409
    assert trust(host="bad host", sha256="ab" * 32).get_json()["error"] == "the database's host must be a host name or an IP address"
    assert authed_client.post("/api/trust-certificate/tautulli", json={"field": "db_trusted_cert", "host": "x",
                                                                         "sha256": "ab" * 32}).status_code == 404


def test_the_log_says_the_database_comes_first():
    assert restore_actions.restore_step("radarr-4k", postgresql=True) == "restoring radarr-4k's database first, then its settings"
    assert restore_actions.restore_step("radarr-4k") == "uploading the backup to radarr-4k"



OTHER_KEY_CONFIG = "<Config><ApiKey>backup-key</ApiKey></Config>"


@pytest.mark.parametrize("docker, says", [
    (False, "radarr restore complete, but the API key in Settings no longer works, as the backup brought back the API "
            "key it was made with: enter that one in Settings"),
    (True, "radarr database and settings restored: restart its container to finish the restore, then enter the API "
           "key the backup was made with in Settings, as its settings bring that one back"),
])
def test_settings_bringing_back_another_api_key_say_so(radarr, pg, tmp_path, docker, says):
    """For Bookshelf's promise to check the key, and the other apps (#326's review)."""
    url, state = radarr
    state["docker"] = docker
    result = restore(url, tmp_path, database_backup(tmp_path, config=OTHER_KEY_CONFIG), card_key="card-key")
    assert result["key_changed"] and result["attention"]
    assert restore_actions.restore_message("radarr", result) == says


def test_the_same_api_key_is_no_news(radarr, pg, tmp_path):
    url, _state = radarr
    result = restore(url, tmp_path, database_backup(tmp_path), card_key="card-key")
    assert not result["key_changed"] and result["settings"] == "restored"


def test_another_targets_key_isnt_compared(radarr, pg, tmp_path):
    url, _state = radarr
    result = restore(url, tmp_path, database_backup(tmp_path, config=OTHER_KEY_CONFIG), card_key=None)
    assert not result["key_changed"]


def test_a_bookshelf_restore_with_a_database_compares_the_key_too(radarr, pg, tmp_path, monkeypatch):
    url, _state = radarr
    seen = {}
    real = servarr.ServarrApp.restore_with_database

    def spy(self, *args, **kwargs):
        seen.update(kwargs)
        return real(self, *args, **kwargs)

    monkeypatch.setattr(servarr.ServarrApp, "restore_with_database", spy)
    app = servarr.ServarrApp("radarr", url, "card-key")
    restore_actions._bookshelf(app, str(tmp_path), database_backup(tmp_path, config=OTHER_KEY_CONFIG), {
        "check": {"database": "postgresql"}, "card_key": "card-key",
        "app_cfg": {"url": url, "api_key": "card-key", **DB}})
    assert seen["card_key"] == "card-key"


def test_a_one_off_targets_self_signed_certificate_says_what_to_do(radarr, pg, tmp_path, monkeypatch):
    url, _state = radarr

    def untrusted(*args, **kwargs):
        raise postgres.DatabaseCertificateUntrusted("radarr", {"sha256": "a" * 64, "subject": "db",
                                                               "not_after": "2099-01-01T00:00:00+00:00"})

    monkeypatch.setattr(servarr.postgres, "check_restore", untrusted)
    with pytest.raises(servarr.ServarrError) as exc:
        restore(url, tmp_path, database_backup(tmp_path), elsewhere=True)
    assert str(exc.value) == ("radarr: a restore to a different target can't trust that database's self-signed "
                              "certificate: turn off Require TLS for this restore.")
    with pytest.raises(postgres.DatabaseCertificateUntrusted):  # the saved database: trust it in Settings
        restore(url, tmp_path, database_backup(tmp_path))


def test_settings_that_cant_be_uploaded_after_the_database_say_so(radarr, pg, tmp_path, monkeypatch):
    """The database is already restored then (#326's review)."""
    url, state = radarr

    def refused(self, path):
        raise servarr.ServarrError("radarr: Radarr answered HTTP 500 to the upload")

    monkeypatch.setattr(servarr.ServarrApp, "upload_restore", refused)
    result = restore(url, tmp_path, database_backup(tmp_path))
    assert state["restored"] and result["settings"] == "upload_failed" and result["attention"]
    assert restore_actions.restore_message("radarr", result) == (
        "radarr database restored, but its settings couldn't be restored (Radarr answered HTTP 500 to the upload), so "
        "they were left as they were")



def test_a_restart_that_fails_after_the_restore_says_whats_left(radarr, pg, tmp_path, monkeypatch):
    """The database and settings are in by then (#326's third review)."""
    url, state = radarr

    def refused(self):
        raise servarr.ServarrError("radarr: the backup was uploaded, but the restart request didn't reach Radarr: "
                                   "restart it to finish the restore")

    monkeypatch.setattr(servarr.ServarrApp, "restart", refused)
    result = restore(url, tmp_path, database_backup(tmp_path))
    assert state["restored"] and result["settings"] == "restart_failed" and result["attention"]
    assert restore_actions.restore_message("radarr", result) == (
        "radarr database and settings restored, but its restart request failed: restart it to finish the restore")


def test_a_backup_from_a_version_without_a_client_is_refused_in_one_sentence(radarr, pg, tmp_path):
    url, _state = radarr
    with pytest.raises(postgres.PostgresError) as exc:
        restore(url, tmp_path, database_backup(tmp_path, info={"server_version": "16.16", "client_version": "16.16"}))
    assert str(exc.value) == "radarr: PostgreSQL 16 isn't supported: upgrade it to 17, 18 or 19."
    assert pg.calls == []
