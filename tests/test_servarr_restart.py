"""How a Servarr app's restore restarts it (#325): by itself, twice when it
restarts in the same process (Radarr, Lidarr, Prowlarr, Sonarr 5: #381), or,
when its own restart would loop in a container (Sonarr 4, Whisparr,
Bookshelf), as the user restarts the container, which the restore waits for;
the API key the backup brings back; and backups held until that restart."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import threading
from urllib.parse import urlsplit
import zipfile

import pytest

from apps import servarr
from apps.servarr import ServarrError, own_restart_loops
from backups import backup, restore_actions

OLD_START, NEW_START = "2026-12-09T10:00:00Z", "2026-12-09T10:05:00Z"
BACKUP = "/backup/manual/sonarr_backup_v4.0.20.3014_2026.12.09_10.10.00.zip"
# What the linuxserver and hotio images of Sonarr 4 report (#325's lab probe).
IN_ITS_IMAGE = {"isDocker": True, "packageUpdateMechanism": "docker"}
# And Radarr, Lidarr, Prowlarr and Sonarr 5, which restart in the same process.
IN_PROCESS = {**IN_ITS_IMAGE, "isContainerized": True}


@pytest.mark.parametrize("status, loops", [
    ({}, False),  # outside a container: the app's own restart works
    ({"isDocker": True, "packageUpdateMechanism": "docker"}, True),  # Sonarr 4, Whisparr, Bookshelf in their images
    ({"isDocker": True}, True),
    ({"isDocker": False, "packageUpdateMechanism": "docker"}, True),  # the same image under Podman or Kubernetes
    ({"isDocker": False, "packageUpdateMechanism": "Docker"}, True),
    ({"isDocker": False, "packageUpdateMechanism": "builtIn"}, False),
    ({"isDocker": True, "packageUpdateMechanism": "docker", "isContainerized": True}, False),  # in-process restart
    ({"isDocker": False, "isContainerized": False}, False),
    ({"isDocker": "true"}, False),
    ([], False),
    (None, False),
])
def test_which_apps_own_restart_would_loop(status, loops):
    assert own_restart_loops(status) is loops


@pytest.fixture
def sonarr(monkeypatch):
    """A Sonarr 4 in a container: asked to restart, it comes back with a new
    startTime; in its image, the user restarting the container does that
    (user_restarts). After a restart it takes the restored key
    (restored_keys) and URL base (restored_base); never_back: it doesn't
    answer again. After the upload, something in front of it can answer
    instead: an auth proxy's 401 (proxy_refuses) or a 200 without a
    startTime (stub_status). restarts: the start time and the key each
    restart request found. ignores_restart: it answers one and doesn't
    restart; second_restart: the status its second one gets. Its backup
    can fail (backup_fails), be one someone else started (others_backup) or
    refuse to be deleted (keeps_backup), or its answer can be another shape
    (odd_answer). listed_before: the size of a backup already listed under
    the name its next one gets."""
    monkeypatch.setattr(servarr, "START_WAIT_S", 0.5)
    monkeypatch.setattr(servarr, "_START_POLL_S", 0)
    state = {"requests": [], "status": dict(IN_ITS_IMAGE), "start": OLD_START, "keys": {"card-key"},
             "restored_keys": {"card-key"}, "base": "", "user_restarts": False, "never_back": False,
             "restarts": []}

    def restarted():
        if state["never_back"]:
            state["gone"] = True
        state.update(start=NEW_START, keys=state["restored_keys"], base=state.get("restored_base", ""))

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def reply(self, status, body=b"", **headers):
            self.send_response(status)
            for key, value in headers.items():
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(body)

        def route(self, body=b""):
            parts = urlsplit(self.path)
            state["requests"].append((self.command, parts.path, self.headers.get("X-Api-Key"), body))
            if state.get("gone"):
                return None, self.reply(503)
            if "uploaded" in state and state.get("proxy_refuses"):
                return None, self.reply(401)
            if "uploaded" in state and state.get("stub_status") and parts.path.endswith("/system/status"):
                return None, self.reply(200, b'{"status": "maintenance"}')
            if self.headers.get("X-Api-Key") not in state["keys"]:
                return None, self.reply(401)
            path = parts.path
            if state["base"]:
                if not path.startswith(state["base"] + "/"):
                    return None, self.reply(307, Location=state["base"] + path)
                path = path[len(state["base"]):]
            return path, None

        def do_GET(self):
            path, _done = self.route()
            if path == "/api/v3/system/status":
                status = {"appName": "Sonarr", "version": "4.0.20.3014", "databaseType": "sqLite",
                          **state["status"], "startTime": state["start"]}
                return self.reply(200, json.dumps(status).encode())
            if path == "/api/v3/command/12":
                return self.reply(200, json.dumps({"id": 12, "status": "failed" if state.get("backup_fails") else "completed",
                                                   "body": {"clientUserAgent": state.get("agent")}}).encode())
            if path == "/api/v3/system/backup":
                commanded = any(r[0] == "POST" and r[1] == "/api/v3/command" for r in state["requests"])
                listed = [{"id": 4, "type": "manual", "path": BACKUP, "time": "2026-12-09T10:10:00Z", "size": 9}]
                before = [{**listed[0], "size": state["listed_before"]}] if "listed_before" in state else []
                return self.reply(200, json.dumps(listed if commanded else before).encode())
            if path == BACKUP:
                return self.reply(200, sonarr_backup())
            if path == "/":
                return self.reply(200, b"<html/>")
            if path is not None:
                return self.reply(404)

        def do_POST(self):
            body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            path, _done = self.route(body)
            if path == "/api/v3/command":
                state["agent"] = "Firefox" if state.get("others_backup") else self.headers.get("UserAgent")
                return self.reply(201, b"[]" if state.get("odd_answer") else b'{"id":12}')
            if path == "/api/v3/system/backup/restore/upload":
                state["uploaded"] = body
                if state["user_restarts"]:
                    restarted()
                return self.reply(200, b'{"RestartRequired":true}')
            if path == "/api/v3/system/restart":
                state["restarts"].append((state["start"], self.headers.get("X-Api-Key")))
                if len(state["restarts"]) == 2 and "second_restart" in state:
                    return self.reply(state["second_restart"], b"{}")
                if not state.get("ignores_restart"):
                    restarted()
                return self.reply(200, b"{}")
            if path is not None:
                return self.reply(404)

        def do_DELETE(self):
            path, _done = self.route()
            if path is not None:
                return self.reply(200 if path == "/api/v3/system/backup/4" and not state.get("keeps_backup") else 404, b"{}")

    http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=http.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{http.server_port}", state
    http.shutdown()
    http.server_close()
    thread.join()


def sonarr_backup(key="card-key", database=True):
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as output:
        output.writestr("config.xml", f"<Config><ApiKey>{key}</ApiKey></Config>")
        if database:
            output.writestr("sonarr.db", b"SQLite format 3\x00")
    return archive.getvalue()


def restore(url, tmp_path, app="sonarr", key="card-key", card_key="card-key", backup_key="card-key", **options):
    archive = tmp_path / f"{app}_20261209_101000.zip"
    archive.write_bytes(sonarr_backup(backup_key, database=options.pop("database", True)))
    if card_key is not None:
        options["card_key"] = card_key
    result = restore_actions.restore_app(app, {"url": url, "api_key": key}, str(tmp_path), str(archive), **options)
    return result, restore_actions.restore_message(app, result)


RESTART, UPLOAD, COMMAND = "/api/v3/system/restart", "/api/v3/system/backup/restore/upload", "/api/v3/command"


def changes(state):
    """What was asked of the app, in order, without the reads."""
    return [(method, path) for method, path, *_rest in state["requests"] if method != "GET"]


def posted(state):
    return [path for method, path, *_rest in state["requests"] if method == "POST"]


def test_in_its_image_sonarr_4_is_restored_when_its_container_restarts(sonarr, tmp_path, caplog):
    url, state = sonarr
    state["user_restarts"] = True
    with caplog.at_level("INFO", logger="backuparr.apps.servarr"):
        result, message = restore(url, tmp_path, app="sonarr-anime")
    assert posted(state) == ["/api/v3/system/backup/restore/upload"]  # never its own restart
    assert result == {"kind": "upload", "container": True, "back": True, "staged": False, "moved": False,
                      "key_changed": False, "label": "Sonarr", "attention": False}
    assert message == "sonarr-anime restore complete, Sonarr restarted with the restored backup"
    assert ("sonarr: restart Sonarr's container now to finish the restore, as its own restart would loop there: "
            "Backuparr waits up to 0 minutes") in [r.getMessage() for r in caplog.records]


def test_outside_a_container_sonarr_4_restarts_itself_once(sonarr, tmp_path):
    """Its restart starts a second process, which has nothing of the old
    database open."""
    url, state = sonarr
    state["status"] = {}
    result, message = restore(url, tmp_path)
    assert posted(state) == ["/api/v3/system/backup/restore/upload", "/api/v3/system/restart"]
    assert result == {"kind": "upload"}
    assert message == "sonarr restore uploaded, app is restarting"


@pytest.mark.parametrize("status", [IN_PROCESS, {"isContainerized": False}])
def test_an_app_that_restarts_in_the_same_process_makes_a_backup_and_restarts_again(sonarr, tmp_path, status):
    """#381: these apps can go on using the database file the restore replaced,
    through connections they keep open. A backup makes them close those,
    asked for once the app is back from the first restart; a second restart
    alone often left them."""
    url, state = sonarr
    state["status"] = status
    result, message = restore(url, tmp_path)
    assert changes(state) == [("POST", UPLOAD), ("POST", RESTART), ("POST", COMMAND),
                              ("DELETE", "/api/v3/system/backup/4"), ("POST", RESTART)]
    assert state["restarts"] == [(OLD_START, "card-key"), (NEW_START, "card-key")]
    assert result == {"kind": "upload"}
    assert message == "sonarr restore uploaded, app is restarting"


def test_a_backup_someone_else_started_meanwhile_stays_in_the_app(sonarr, tmp_path):
    """The app answers with the one it's already making, which closes the
    connections as well."""
    url, state = sonarr
    state.update(status=IN_PROCESS, others_backup=True)
    result, _message = restore(url, tmp_path)
    assert changes(state) == [("POST", UPLOAD), ("POST", RESTART), ("POST", COMMAND), ("POST", RESTART)]
    assert result == {"kind": "upload"}


def test_a_backup_that_took_a_listed_ones_place_stays_in_the_app(sonarr, tmp_path):
    """Two in the same second get the same name: it may be the user's."""
    url, state = sonarr
    state.update(status=IN_PROCESS, listed_before=7)
    result, _message = restore(url, tmp_path)
    assert changes(state) == [("POST", UPLOAD), ("POST", RESTART), ("POST", COMMAND), ("POST", RESTART)]
    assert result == {"kind": "upload"}


def test_a_backup_that_cant_be_deleted_doesnt_stop_the_second_restart(sonarr, tmp_path, caplog):
    url, state = sonarr
    state.update(status=IN_PROCESS, keeps_backup=True)
    result, _message = restore(url, tmp_path)
    assert len(state["restarts"]) == 2 and result == {"kind": "upload"}
    assert ("sonarr: the backup Sonarr made to finish the restore stays in Sonarr: HTTPError"
            in [r.getMessage() for r in caplog.records])


def test_the_second_restart_uses_the_key_the_backup_brings_back(sonarr, tmp_path):
    url, state = sonarr
    state.update(status=IN_PROCESS, restored_keys={"backup-key"})
    result, message = restore(url, tmp_path, backup_key="backup-key")
    assert state["restarts"] == [(OLD_START, "card-key"), (NEW_START, "backup-key")]
    assert result == {"kind": "upload", "key_changed": True, "attention": True}
    assert message == ("sonarr restore uploaded and the app is restarting, but the backup brings back the API key it was "
                       "made with: enter that one in Settings")


@pytest.mark.parametrize("backup_key", ["card-key", "backup-key"])
def test_the_second_restart_follows_the_app_to_the_backups_url_base(sonarr, tmp_path, backup_key):
    url, state = sonarr
    state.update(status=IN_PROCESS, restored_base="/sonarr", restored_keys={backup_key})
    restore(url, tmp_path, backup_key=backup_key)
    assert state["restarts"] == [(OLD_START, "card-key"), (NEW_START, backup_key)]
    assert posted(state)[-1] == "/sonarr/api/v3/system/restart"


def test_the_key_the_app_still_takes_is_kept_at_a_new_url_base(sonarr, tmp_path):
    """Its key can be set outside config.xml (Sonarr__Auth__ApiKey), and it
    redirects only a key it takes."""
    url, state = sonarr
    state.update(status=IN_PROCESS, restored_base="/sonarr", restored_keys={"card-key"})
    result, _message = restore(url, tmp_path, backup_key="older-key")
    assert state["restarts"] == [(OLD_START, "card-key"), (NEW_START, "card-key")]
    assert "unfinished" not in result


@pytest.mark.parametrize("backup_key", ["card-key", "backup-key"])
def test_an_app_that_doesnt_come_back_from_its_restart_says_to_check_it(sonarr, tmp_path, backup_key):
    url, state = sonarr
    state.update(status=IN_PROCESS, never_back=True)
    result, message = restore(url, tmp_path, backup_key=backup_key)
    assert len(state["restarts"]) == 1
    assert (result["unfinished"], result["attention"]) == ("not_back", True)
    then_key = f", then {THEN_KEY}" if backup_key == "backup-key" else ""
    assert message == ("sonarr restore uploaded, but the app didn't answer within 15 minutes: check it's running, and "
                       "whether the backup moved it to another port or URL base. Stop it and start it again to finish "
                       f"the restore{then_key}")


@pytest.mark.parametrize("trouble, restarts", [
    ({"ignores_restart": True}, 1),  # it answered, but never restarted: still the old start time
    ({"backup_fails": True}, 1),
    ({"odd_answer": True}, 1),
    ({"second_restart": 500}, 2),
    ({"second_restart": 401}, 2),
])
def test_an_app_that_cant_be_restarted_twice_says_to_stop_and_start_it(sonarr, tmp_path, trouble, restarts):
    """The restore is in, so this never fails it. Stopped and started: its
    own restart is what can keep the old database."""
    url, state = sonarr
    state.update(status=IN_PROCESS, **trouble)
    result, message = restore(url, tmp_path)
    assert len(state["restarts"]) == restarts
    assert (result["unfinished"], result["attention"]) == ("restart", True)
    assert message == "sonarr restore uploaded: stop the app and start it again to finish the restore"


def test_a_backup_it_loses_sight_of_is_named_in_the_log(sonarr, tmp_path, caplog):
    """The app took the command, but a check of it failed: the backup it
    makes stays there, as nothing deletes a manual one."""
    url, state = sonarr
    state.update(status=IN_PROCESS, backup_fails=True)
    restore(url, tmp_path)
    assert ("sonarr: a backup Sonarr made to finish the restore can still be in its System > Backup"
            in [r.getMessage() for r in caplog.records])


def test_a_second_restart_without_an_answer_says_to_stop_and_start_it(sonarr, tmp_path, monkeypatch):
    url, state = sonarr
    state["status"] = IN_PROCESS
    real = servarr.ServarrApp.restart

    def restart(app):
        real(app)
        app.restart_unanswered = len(state["restarts"]) == 2
    monkeypatch.setattr(servarr.ServarrApp, "restart", restart)
    result, _message = restore(url, tmp_path)
    assert (result["unfinished"], result["attention"]) == ("restart", True)


def test_a_first_restart_without_an_answer_doesnt_matter_once_the_app_is_back(sonarr, tmp_path, monkeypatch):
    url, state = sonarr
    state["status"] = IN_PROCESS
    real = servarr.ServarrApp.restart

    def restart(app):
        real(app)
        app.restart_unanswered = len(state["restarts"]) == 1
    monkeypatch.setattr(servarr.ServarrApp, "restart", restart)
    result, _message = restore(url, tmp_path)
    assert len(state["restarts"]) == 2 and result == {"kind": "upload"}


def test_on_postgresql_an_app_is_restarted_once(sonarr, tmp_path):
    """A backup of only its settings: no database file is replaced."""
    url, state = sonarr
    state["status"] = {**IN_PROCESS, "databaseType": "postgreSQL"}
    result, _message = restore(url, tmp_path, database=False)
    assert len(state["restarts"]) == 1 and result["settings_only"]


@pytest.mark.parametrize("backup_key, says", [
    ("card-key", "sonarr restore uploaded: restart Sonarr's container to finish the restore"),
    ("backup-key", "sonarr restore uploaded: restart Sonarr's container to finish the restore, then enter the API key "
                   "the backup was made with in Settings, as its settings bring that one back"),
])
def test_a_container_not_restarted_in_time_holds_its_backups_until_it_is(sonarr, tmp_path, backup_key, says):
    url, state = sonarr
    result, message = restore(url, tmp_path, backup_key=backup_key)
    assert (result["back"], result["staged"], result["attention"]) == (False, True, True)
    assert message == says
    card = {"url": url, "api_key": "card-key"}
    with pytest.raises(ServarrError, match="^sonarr: restart Sonarr's container to finish its restore first$"):
        backup.build_app("sonarr", card).backup(str(tmp_path))
    assert "/api/v3/command" not in posted(state)  # refused before asking for a backup
    state["start"] = NEW_START  # the container restarted
    backup.build_app("sonarr", card).backup(str(tmp_path))
    assert "/api/v3/command" in posted(state) and servarr._NOT_RESTARTED == {}


def test_only_the_restored_urls_backups_are_held(sonarr, tmp_path):
    url, state = sonarr
    restore(url, tmp_path)
    other = backup.build_app("sonarr", {"url": url.replace("127.0.0.1", "localhost"), "api_key": "card-key"})
    other.backup(str(tmp_path))
    assert "/api/v3/command" in posted(state)


def test_a_restore_that_then_sees_the_restart_lets_backups_run_again(sonarr, tmp_path):
    url, state = sonarr
    restore(url, tmp_path)
    assert servarr._NOT_RESTARTED == {url: OLD_START}
    state["user_restarts"] = True
    result, _message = restore(url, tmp_path)
    assert result["back"] and servarr._NOT_RESTARTED == {}


def test_a_container_that_doesnt_answer_says_to_check_it(sonarr, tmp_path):
    url, state = sonarr
    state.update(user_restarts=True, never_back=True)
    result, message = restore(url, tmp_path)
    assert (result["back"], result["staged"], result["attention"]) == (False, False, True)
    assert message == ("sonarr restore uploaded, but Sonarr didn't answer within 15 minutes: check its container is "
                       "running, and whether the backup moved it to another port or URL base")


def test_the_restarted_app_refusing_the_cards_key_is_back_with_the_backups(sonarr, tmp_path):
    """Only the restarted app can refuse the key the restore used: the
    backup's config.xml brought back the key it was made with."""
    url, state = sonarr
    state.update(user_restarts=True, restored_keys={"backup-key"})
    result, message = restore(url, tmp_path, backup_key="backup-key")
    assert (result["back"], result["key_changed"], result["attention"]) == (True, True, True)
    assert message == ("sonarr restore complete, but the API key in Settings no longer works, as the backup brought "
                       "back the API key it was made with: enter that one in Settings")


def test_a_backup_that_moves_the_app_to_another_url_base_says_so(sonarr, tmp_path):
    url, state = sonarr
    state.update(user_restarts=True, restored_base="/sonarr")
    result, message = restore(url, tmp_path)
    assert (result["back"], result["moved"], result["attention"]) == (True, True, True)
    assert message == "sonarr restore complete, but the backup gave Sonarr another URL base: use its new URL from now on"


@pytest.mark.parametrize("card_key, backup_key, news", [
    ("card-key", "backup-key", True),
    ("card-key", "card-key", False),
    (None, "backup-key", False),  # another URL: the card's key isn't compared
])
def test_an_app_restarting_itself_says_when_the_backup_brings_back_another_key(sonarr, tmp_path, card_key,
                                                                                backup_key, news):
    url, state = sonarr
    state["status"] = {}
    result, message = restore(url, tmp_path, card_key=card_key, backup_key=backup_key)
    if news:
        assert result == {"kind": "upload", "key_changed": True, "attention": True}
        assert message == ("sonarr restore uploaded and the app is restarting, but the backup brings back the API key "
                           "it was made with: enter that one in Settings")
    else:
        assert result == {"kind": "upload"}


@pytest.mark.parametrize("in_front", ["proxy_refuses", "stub_status"])
def test_something_in_front_answering_isnt_taken_for_the_restart(sonarr, tmp_path, in_front):
    """#325's review: an auth proxy's 401, while the backup has the key this
    restore uses (only the restarted app could refuse it if it didn't), or
    a 200 without a startTime: the container wasn't restarted, so its
    backups are held."""
    url, state = sonarr
    state[in_front] = True
    result, message = restore(url, tmp_path)
    assert (result["back"], result["attention"]) == (False, True)
    assert servarr._NOT_RESTARTED == {url: OLD_START}


def test_the_wait_says_it_waits_for_the_container(sonarr, tmp_path, caplog, monkeypatch):
    """#325's review: not that the app restarts by itself."""
    from apps import base
    monkeypatch.setattr(base, "_PROGRESS_EVERY", 0.1)
    monkeypatch.setattr(servarr, "_START_POLL_S", 0.05)
    url, _state = sonarr
    with caplog.at_level("INFO", logger="backuparr.apps.servarr"):
        restore(url, tmp_path)
    waits = [r.getMessage() for r in caplog.records if "waiting for" in r.getMessage()]
    assert waits and all(line.startswith("sonarr: waiting for Sonarr's container to restart (") for line in waits)


THEN_KEY = "enter the API key the backup was made with in Settings, as its settings bring that one back"


@pytest.mark.parametrize("app, result", [
    ("sonarr", {"kind": "upload", "restart_unanswered": True}),
    ("sonarr", {"kind": "upload", "unfinished": "restart"}),
    ("sonarr", {"kind": "upload", "unfinished": "not_back"}),
    ("sonarr", {"kind": "upload", "container": True, "back": True, "moved": True, "label": "Sonarr"}),
    ("sonarr", {"kind": "upload", "container": True, "back": False, "staged": True, "label": "Sonarr"}),
    ("sonarr", {"kind": "upload", "container": True, "back": False, "staged": False, "label": "Sonarr"}),
    ("radarr", {"database": True, "settings": "restored", "restart_unanswered": True}),
    ("radarr", {"database": True, "settings": "restart_failed"}),
    ("sonarr", {"database": True, "settings": "restored", "back": True, "moved": True}),
    ("sonarr", {"database": True, "settings": "not_back", "waited": 15}),
    ("sonarr", {"database": True, "settings": "restart_container"}),
    ("bookshelf", {"kind": "bookshelf", "container": True, "back": False, "staged": False}),
    ("bookshelf", {"kind": "bookshelf", "container": False, "back": False, "staged": True}),
    ("bookshelf", {"kind": "bookshelf", "container": False, "back": False, "staged": False}),
])
def test_every_message_says_when_the_backup_brings_back_another_key(app, result):
    """#325's review: also when the message asks for something else first."""
    assert THEN_KEY in restore_actions.restore_message(app, {**result, "key_changed": True})
    assert "API key" not in restore_actions.restore_message(app, {**result, "key_changed": False})


def test_settings_only_onto_postgresql_in_a_container_say_so(sonarr, tmp_path):
    """A backup holding only the app's settings (3.0.x's of an app on
    PostgreSQL) restored once the container restarts."""
    url, state = sonarr
    state["status"].update(databaseType="postgreSQL")
    state["user_restarts"] = True
    result, message = restore(url, tmp_path, database=False)
    assert (result["back"], result["settings_only"], result["attention"]) == (True, True, True)
    assert message == "sonarr settings restored and Sonarr restarted: this backup holds only its settings, not its database"


def test_the_restore_tab_says_what_it_does():
    assert restore_actions.restore_step("whisparr-v3") == "uploading the backup to whisparr-v3"
    assert restore_actions.restore_step("bookshelf") == "uploading the backup to bookshelf"
