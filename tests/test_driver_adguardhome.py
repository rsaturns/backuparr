"""AdGuard Home (#294): the driver against a fake AdGuard Home that answers
as v1.0.2 and v0.107.68 did in the lab (tests/adguardhome_backup.py) and
keeps what its API changes, with real folders, the real flock() lock on
data/sessions.db standing in for a running AdGuard Home."""
import base64
import copy
import fcntl
import io
import json
import logging
import os
import stat
import zipfile
from pathlib import Path
from urllib.parse import urlsplit

import pytest
import requests
from adguardhome_backup import API_V0_107_68, API_V1_0_2, SETTINGS_V0_107_68, SETTINGS_V1_0_2, api_backup, folder_backup
from urllib3.exceptions import MaxRetryError, NewConnectionError

from apps import adguardhome, mounted
from apps.adguardhome import AdGuardHomeApp, AdGuardHomeError, check_backup
from backups import archive_check, restore_actions, restore_version
from core import config_store

# The real archive check, not conftest's stand-in.
pytestmark = pytest.mark.archive_check

URL = "http://adguardhome"
USER, PASSWORD = "backuparr", "a-long-password"


class FakeAdGuard:
    """AdGuard Home's API, as far as the driver uses it."""

    def __init__(self, parts=API_V1_0_2, version=None):
        self.parts = copy.deepcopy(parts)
        if version:
            self.parts["status"]["version"] = version
        self.users = {(USER, PASSWORD)}
        self.sent = []
        self.running = True
        self.redirect = None
        self.refuse = {}  # path -> status for that write
        self.fail_lists = set()  # list URLs AdGuard Home can't download
        self.drop_at = None  # the write the connection breaks on
        self.writes = 0
        self.dhcp_501 = False  # no DHCP server on its system (Windows): every DHCP route answers 501
        self.get_status = {}  # route -> status for a GET

    def logins(self):
        return [r for r in self.sent if urlsplit(r.url).path.startswith("/control")]

    def handle(self, request):
        path = urlsplit(request.url).path
        self.sent.append(request)
        if not self.running:
            raise requests.ConnectionError(MaxRetryError(None, request.url, NewConnectionError(None, "refused")))
        if path == "/login.html":
            return 200, b"<html>"
        if self.redirect:
            return 307, b"", {"Location": self.redirect}
        header = request.headers.get("Authorization", "")
        login = tuple(base64.b64decode(header.removeprefix("Basic ")).decode().split(":", 1)) if header else None
        if login not in self.users:
            return 401, b""
        route = path.removeprefix("/control")
        if route.startswith("/dhcp/") and self.dhcp_501:
            return 501, b'{"message":"dhcp: not supported on windows"}'
        if request.method == "GET":
            if route in self.get_status:
                return self.get_status[route], b"internal error"
            for part, (part_path, _keys) in adguardhome.PARTS.items():
                if route == part_path and part in self.parts:
                    return 200, self.parts[part]
            return 404, b"404 page not found"
        self.writes += 1
        if self.drop_at == self.writes:
            raise requests.ConnectionError("Connection aborted.")
        if route in self.refuse:
            status, text = self.refuse[route] if isinstance(self.refuse[route], tuple) else (self.refuse[route],
                                                                                              "refused by the fake")
            return status, text.encode() + b"\n"
        body = json.loads(request.body) if request.body else None
        return self.write(route, body)

    def write(self, route, body):
        p = self.parts
        if route == "/profile/update":
            if not body["language"]:  # validateLang(lang, false) at v1.0.2
                return 400, b'unknown language: ""\n'
            p["profile"].update(language=body["language"], theme=body["theme"])
        elif route == "/dns_config":
            p["dns"].update(body)
            if "protection_enabled" in body:
                p["status"]["protection_enabled"] = body["protection_enabled"]
                p["status"]["protection_disabled_duration"] = 0
        elif route == "/access/set":
            p["access"] = body
        elif route in ("/filtering/add_url", "/filtering/remove_url", "/filtering/set_url"):
            key = "whitelist_filters" if body["whitelist"] else "filters"
            lists = p["filtering"][key] or []
            if route == "/filtering/remove_url":
                p["filtering"][key] = [f for f in lists if f["url"] != body["url"]]
            elif body["url"] in self.fail_lists:
                return 400, b"couldn't fetch filter: refused\n"
            elif route == "/filtering/add_url":
                p["filtering"][key] = lists + [{"url": body["url"], "name": body["name"], "id": len(lists) + 9,
                                                "rules_count": 1, "enabled": True}]
            else:
                for f in lists:
                    if f["url"] == body["url"]:
                        f.update(name=body["data"]["name"], enabled=body["data"]["enabled"])
        elif route == "/filtering/set_rules":
            p["filtering"]["user_rules"] = body["rules"]
        elif route == "/filtering/config":
            p["filtering"].update(enabled=body["enabled"], interval=body["interval"])
        elif route in ("/safebrowsing/enable", "/safebrowsing/disable", "/parental/enable", "/parental/disable"):
            part, action = route.strip("/").split("/")
            p[part]["enabled"] = action == "enable"
        elif route == "/safesearch/settings":
            p["safesearch"] = body
        elif route == "/blocked_services/update":
            p["blocked_services"] = body
        elif route == "/rewrite/add":
            p["rewrites"] = (p["rewrites"] or []) + [body]
        elif route == "/rewrite/delete":
            p["rewrites"] = [r for r in p["rewrites"] if r != body]
        elif route == "/rewrite/update":
            p["rewrites"] = [body["update"] if r == body["target"] else r for r in p["rewrites"]]
        elif route == "/rewrite/settings/update":
            p["rewrite_settings"] = body
        elif route == "/clients/delete":
            p["clients"]["clients"] = [c for c in p["clients"]["clients"] or [] if c["name"] != body["name"]]
        elif route == "/clients/add":
            if any(set(c["ids"]) & set(body["ids"]) for c in p["clients"]["clients"] or []):
                return 400, b"another client uses the same id\n"
            p["clients"]["clients"] = (p["clients"]["clients"] or []) + [body]
        elif route == "/querylog/config/update":
            p["querylog"] = body
        elif route == "/stats/config/update":
            p["stats"] = body
        elif route == "/dhcp/set_config":
            if body["enabled"]:
                raise AssertionError("a restore must never turn DHCP on")
            p["dhcp"].update(interface_name=body["interface_name"], v4=body["v4"], v6=body["v6"])
        elif route == "/dhcp/remove_static_lease":
            p["dhcp"]["static_leases"] = [lease for lease in p["dhcp"]["static_leases"] if lease != body]
        elif route == "/dhcp/add_static_lease":
            if any(lease["ip"] == body["ip"] for lease in p["dhcp"]["static_leases"]):
                return 400, b"static lease already exists\n"
            p["dhcp"]["static_leases"] = p["dhcp"]["static_leases"] + [body]
        else:
            return 404, b"404 page not found"
        return 200, b"OK"


@pytest.fixture
def server(monkeypatch):
    fake = FakeAdGuard()

    def send(_adapter, request, **kwargs):
        answer = fake.handle(request)
        status, body = answer[0], answer[1]
        res = requests.Response()
        res.request, res.url, res.status_code = request, request.url, status
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        res.raw = io.BytesIO(data)
        res.headers["Content-Type"] = "text/plain" if isinstance(body, bytes) else "application/json"
        res.headers.update(answer[2] if len(answer) > 2 else {})
        return res

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    return fake


@pytest.fixture
def folders(tmp_path):
    """AdGuard Home's two folders, as v1.0.2 leaves them: (conf, work)."""
    conf, work = tmp_path / "conf", tmp_path / "work"
    (work / "data" / "filters").mkdir(parents=True)
    conf.mkdir()
    (conf / "AdGuardHome.yaml").write_text(SETTINGS_V1_0_2)
    (work / "data" / "sessions.db").write_bytes(b"sessions")
    (work / "data" / "stats.db").write_bytes(b"stats")
    (work / "data" / "leases.json").write_text('{"version":1,"leases":[]}')
    (work / "data" / "filters" / "1797474574.txt").write_text("||local.test^\n")
    (work / "data" / "querylog.json").write_text('{"T":"1"}\n{"T":"2"}\n{"T":"3, cut')
    (work / "userfilters").mkdir()
    (work / "userfilters" / "local.txt").write_text("||local.test^\n")
    return conf, work


@pytest.fixture
def running(folders):
    """AdGuard Home holding data/sessions.db, as bbolt does while it runs."""
    with open(folders[1] / "data" / "sessions.db", "rb") as f:
        fcntl.flock(f.fileno(), fcntl.LOCK_EX)
        yield f


def app(method="folders", folders=None, **extra):
    dirs = {"config_dir": str(folders[0]), "work_dir": str(folders[1])} if folders else {}
    return AdGuardHomeApp(URL, username=USER, password=PASSWORD, method=method, **dirs, **extra)


def zip_names(path):
    with zipfile.ZipFile(path) as z:
        return sorted(z.namelist())


# ---------------------------------------------------------- Test connection --

def test_folders_pass_with_the_lock_held(server, folders, running):
    assert app(folders=folders).test_connection() == "adguardhome v1.0.2 reachable, folders OK"


def test_the_api_method_needs_no_folders(server):
    assert app("api").test_connection() == "adguardhome v1.0.2 reachable; backups use its API (settings only)"


def test_read_only_folders_back_up_but_dont_restore(server, folders, running, monkeypatch):
    real = os.access
    monkeypatch.setattr(adguardhome.os, "access", lambda path, mode: False if mode == os.W_OK else real(path, mode))
    assert app(folders=folders).test_connection() == (
        "adguardhome v1.0.2 reachable, folders OK; Backuparr can't write its files, so backups work but restores "
        "won't (mount both folders read-write to restore)")


@pytest.mark.parametrize("method, version, minimum", [
    ("folders", "v0.107.28", "v0.107.29"), ("api", "v0.107.67", "v0.107.68"), ("api", "v0.107.29", "v0.107.68")])
def test_an_older_adguard_home_is_told_to_update(server, folders, running, method, version, minimum):
    server.parts["status"]["version"] = version
    how = "folder" if method == "folders" else "API"
    with pytest.raises(AdGuardHomeError) as exc:
        app(method, folders=folders).test_connection()
    assert str(exc.value) == (f"adguardhome: AdGuard Home {version} is too old for {how} backups. Update AdGuard "
                              f"Home to {minimum} or newer.")
    assert exc.value.refusal


@pytest.mark.parametrize("version", ["v0.107.29", "v0.107.68", "v1.0.2", "v1.1.0-b.2"])
def test_the_minimum_and_newer_pass(server, folders, running, version):
    server.parts["status"]["version"] = version
    assert app(folders=folders).test_connection().startswith(f"adguardhome {version} reachable")


def test_a_wrong_login_is_tried_once(server, folders):
    driver = AdGuardHomeApp(URL, username=USER, password="wrong", config_dir=str(folders[0]), work_dir=str(folders[1]))
    message = ("adguardhome: AdGuard Home refused the login - check the username and password; too many wrong ones "
               "block Backuparr's address for a while, even for the right login (see the docs)")
    for _ in range(3):
        with pytest.raises(AdGuardHomeError, match="^" + message.replace("(", r"\(").replace(")", r"\)") + "$"):
            driver.test_connection()
    assert len(server.logins()) == 1  # never sent again


def test_a_redirect_to_https_says_to_use_that_address(server):
    server.redirect = "https://adguardhome:443/control/status"
    with pytest.raises(AdGuardHomeError, match="^adguardhome: AdGuard Home redirects to HTTPS - use its https:// "
                                               "address as the URL$"):
        app("api").test_connection()
    assert len(server.sent) == 1  # not followed: the login would be dropped
    server.redirect = "http://elsewhere/control/status"
    with pytest.raises(AdGuardHomeError, match="redirects elsewhere - use the address it redirects to$"):
        app("api").test_connection()


def test_no_adguard_home_at_the_url(server):
    server.parts["status"] = {"hello": "world"}
    with pytest.raises(AdGuardHomeError, match="no AdGuard Home at this URL"):
        app("api").test_connection()


def test_folders_are_refused_while_its_dhcp_server_is_on(server, folders, running):
    server.parts["dhcp"]["enabled"] = True
    with pytest.raises(AdGuardHomeError, match=r"^adguardhome: AdGuard Home's DHCP server is on, which folder backups "
                                               r"don't support yet \(see the docs\)$"):
        app(folders=folders).test_connection()
    assert app("api").test_connection().startswith("adguardhome v1.0.2 reachable")  # the API method backs it up
    server.parts["dhcp"]["enabled"], server.dhcp_501 = True, True
    assert app(folders=folders).test_connection().endswith("folders OK")  # no DHCP server on its system


def test_the_folders_must_be_set_and_there(server, folders, running, tmp_path):
    with pytest.raises(AdGuardHomeError, match="^adguardhome: set the config folder - AdGuard Home's "
                                               "/opt/adguardhome/conf folder, mounted into this container$"):
        AdGuardHomeApp(URL, username=USER, password=PASSWORD, work_dir=str(folders[1])).test_connection()
    with pytest.raises(AdGuardHomeError, match="work folder .*/nope doesn't exist in this container - mount the "
                                               "folder AdGuard Home has at /opt/adguardhome/work there"):
        AdGuardHomeApp(URL, username=USER, password=PASSWORD, config_dir=str(folders[0]),
                       work_dir=str(tmp_path / "nope")).test_connection()
    (folders[0] / "AdGuardHome.yaml").rename(folders[0] / "old.yaml")
    with pytest.raises(AdGuardHomeError, match=f"^adguardhome: {folders[0]} has no AdGuardHome.yaml - mount the "
                                               "folder AdGuard Home has at /opt/adguardhome/conf there$"):
        app(folders=folders).test_connection()


def test_unreadable_files_say_which_user_to_run_adguard_home_as(server, folders, running, monkeypatch):
    real = os.access
    monkeypatch.setattr(adguardhome.os, "access", lambda path, mode: False if str(path).endswith("data") and
                        mode & os.R_OK else real(path, mode))
    with pytest.raises(AdGuardHomeError) as exc:
        app(folders=folders).test_connection()
    assert str(exc.value) == (f"adguardhome: Backuparr can't read AdGuard Home's files: run AdGuard Home as user "
                              f"{os.getuid()}:{os.getgid()}")


def test_a_work_folder_adguard_home_isnt_using_is_refused(server, folders):
    """Its sessions.db isn't locked: an old copy, another install's, or (on
    Unraid) mounted by another path than AdGuard Home's (Tim's call)."""
    message = (f"adguardhome: the AdGuard Home at this URL isn't using the Work folder {folders[1]} - mount the folders "
               "it uses, by the same host path its container has (on Unraid, the same /mnt/user or /mnt/cache path), "
               "not an old copy or another install's")
    with pytest.raises(AdGuardHomeError) as exc:
        app(folders=folders).test_connection()
    assert str(exc.value) == message
    (folders[1] / "data" / "sessions.db").unlink()
    with pytest.raises(AdGuardHomeError) as exc:
        app(folders=folders).backup(str(folders[1].parent))
    assert str(exc.value) == message


def test_a_filesystem_without_locks_cant_be_checked(server, folders, monkeypatch):
    monkeypatch.setattr(mounted, "lock_held", lambda root, name: None)
    with pytest.raises(AdGuardHomeError, match="can't tell whether AdGuard Home uses the Work folder .*, as its "
                                               "filesystem doesn't take locks - mount it from a local disk$"):
        app(folders=folders).test_connection()


# ------------------------------------------------------------ folder backups --

def test_a_folder_backup_holds_the_settings_leases_and_lists_and_never_the_sign_ins(server, folders, running, tmp_path):
    driver = app(folders=folders)
    out = tmp_path / "out"
    out.mkdir()
    path = driver.backup(str(out))
    assert zip_names(path) == ["AdGuardHome.yaml", "backuparr-adguardhome.json", "data/filters/1797474574.txt",
                               "data/leases.json", "userfilters/local.txt"]
    with zipfile.ZipFile(path) as z:
        assert z.read("AdGuardHome.yaml").decode() == SETTINGS_V1_0_2
        assert json.loads(z.read("backuparr-adguardhome.json"))["adguardhome_version"] == "v1.0.2"
    assert driver.app_version() == "v1.0.2" and driver.made_details == {"method": "folders", "querylog": False}
    check_backup(path)
    archive_check.check("adguardhome", path, own_file=True)
    assert os.listdir(out) == ["adguardhome.zip"]  # its work folder is gone


def test_the_query_log_up_to_its_last_full_line_and_statistics_when_asked(server, folders, running, tmp_path):
    (folders[1] / "data" / "querylog.json.1").write_text('{"T":"0"}\n')
    driver = app(folders=folders, querylog=True)
    path = driver.backup(str(tmp_path))
    with zipfile.ZipFile(path) as z:
        assert z.read("data/querylog.json") == b'{"T":"1"}\n{"T":"2"}\n'
        assert z.read("data/querylog.json.1") == b'{"T":"0"}\n'
        assert z.read("data/stats.db") == b"stats"
        assert "data/sessions.db" not in z.namelist()
    assert driver.made_details == {"method": "folders", "querylog": True}
    assert driver.restore_notices(driver.made_details) == ["This backup includes the query log and statistics."]


def test_statistics_that_keep_changing_are_left_out(server, folders, running, tmp_path, monkeypatch, caplog):
    copies = []
    real = adguardhome.shutil.copyfileobj

    def copy_and_change(src, dst, *args):
        real(src, dst, *args)
        if getattr(src, "name", None) is not None and isinstance(src.name, int):  # an open_in_place() file
            pass
        if dst.__class__.__name__ == "BufferedWriter" and dst.name.endswith("stats.db"):
            copies.append(1)
            with open(folders[1] / "data" / "stats.db", "ab") as f:
                f.write(b"x")  # the hour changed while it was read
    monkeypatch.setattr(adguardhome.shutil, "copyfileobj", copy_and_change)
    with caplog.at_level(logging.WARNING, logger="backuparr.apps.adguardhome"):
        path = app(folders=folders, querylog=True).backup(str(tmp_path))
    assert len(copies) == 3 and "data/stats.db" not in zip_names(path) and "data/querylog.json" in zip_names(path)
    assert "data/stats.db kept changing while it was copied, so this backup leaves out the statistics" in caplog.text


def test_statistics_that_change_once_are_copied_again(server, folders, running, tmp_path, monkeypatch):
    changed = []
    real = adguardhome.shutil.copyfileobj

    def copy_and_change_once(src, dst, *args):
        real(src, dst, *args)
        if dst.__class__.__name__ == "BufferedWriter" and dst.name.endswith("stats.db") and not changed:
            changed.append(1)
            with open(folders[1] / "data" / "stats.db", "ab") as f:
                f.write(b"+an hour")
    monkeypatch.setattr(adguardhome.shutil, "copyfileobj", copy_and_change_once)
    with zipfile.ZipFile(app(folders=folders, querylog=True).backup(str(tmp_path))) as z:
        assert z.read("data/stats.db") == b"stats+an hour"


def test_links_in_the_work_folder_arent_followed(server, folders, running, tmp_path):
    (tmp_path / "secret").write_text("Backuparr's own file")
    os.symlink(tmp_path / "secret", folders[1] / "userfilters" / "linked.txt")
    os.symlink(tmp_path, folders[1] / "userfilters" / "linked-folder")
    (folders[1] / "data" / "leases.json").unlink()
    os.symlink(tmp_path / "secret", folders[1] / "data" / "leases.json")
    names = zip_names(app(folders=folders).backup(str(tmp_path)))
    assert "userfilters/linked.txt" not in names and "data/leases.json" not in names
    assert not any("linked-folder" in name for name in names)


# --------------------------------------------------------------- API backups --

def test_an_api_backup_holds_every_part_and_who_made_it(server, tmp_path):
    driver = app("api")
    path = driver.backup(str(tmp_path))
    assert path.endswith("adguardhome.json")
    data = json.loads(Path(path).read_text())
    assert list(data) == ["backuparr", *adguardhome.PARTS]
    assert data["backuparr"]["adguardhome_version"] == "v1.0.2" and data["backuparr"]["method"] == "api"
    assert data["filtering"] == API_V1_0_2["filtering"] and data["dhcp"]["static_leases"] == API_V1_0_2["dhcp"]["static_leases"]
    assert driver.made_details == {"method": "api"}
    check_backup(path)
    assert adguardhome.read_version(path) == "v1.0.2"
    assert not any(request.method != "GET" for request in server.sent)  # changes nothing


def test_an_api_backup_of_the_minimum_version(server, tmp_path):
    server.parts = copy.deepcopy(API_V0_107_68)
    check_backup(app("api").backup(str(tmp_path)))


def test_an_api_backup_fails_without_a_route_or_a_setting(server, tmp_path):
    del server.parts["rewrite_settings"]
    with pytest.raises(AdGuardHomeError, match="AdGuard Home has no /rewrite/settings route"):
        app("api").backup(str(tmp_path))
    server.parts["rewrite_settings"] = {"enabled": True}
    del server.parts["filtering"]["user_rules"]
    with pytest.raises(AdGuardHomeError, match="^adguardhome: its filtering settings have no user_rules$"):
        app("api").backup(str(tmp_path))


# ------------------------------------------------------------ archive check --

@pytest.mark.parametrize("settings", [SETTINGS_V1_0_2, SETTINGS_V0_107_68])
def test_real_settings_files_pass_the_check(tmp_path, settings):
    check_backup(folder_backup(tmp_path / "b.zip", settings=settings))


@pytest.mark.parametrize("change, message", [
    ({"AdGuardHome.yaml": None}, "AdGuardHome.yaml is missing from it"),
    ({"backuparr-adguardhome.json": None}, "backuparr-adguardhome.json is missing from it"),
    ({"AdGuardHome.yaml": SETTINGS_V1_0_2[:2000]}, "AdGuardHome.yaml in it doesn't end with its schema_version, so it may be cut short"),
    ({"AdGuardHome.yaml": SETTINGS_V1_0_2.replace("users:", "people:")}, "AdGuardHome.yaml in it has no users setting"),
    ({"data/sessions.db": b"x"}, "it holds data/sessions.db, which AdGuard Home's backups don't"),
    ({"userfilters/../../x": b"x"}, "it holds userfilters/../../x, which AdGuard Home's backups don't"),
    ({"data/filters/sub/1.txt": b"x"}, "it holds data/filters/sub/1.txt, which AdGuard Home's backups don't"),
    ({"backuparr-adguardhome.json": '{"method": "api"}'}, "backuparr-adguardhome.json in it isn't a folder backup's"),
])
def test_a_broken_folder_backup_fails_the_check(tmp_path, change, message):
    with pytest.raises(archive_check.ArchiveCheckError) as exc:
        archive_check.check("adguardhome", folder_backup(tmp_path / "b.zip", members=change), own_file=True)
    assert str(exc.value) == f"adguardhome: the backup failed its check, so it wasn't uploaded - {message}"


@pytest.mark.parametrize("change, message", [
    ({"dhcp": None}, "it has no dhcp settings"),
    ({"rewrites": {"a": 1}}, "its rewrites aren't a list"),
    ({"backuparr": None}, "it has no record of the AdGuard Home that made it"),
    ({"profile": {"name": "x"}}, "its profile settings have no language"),
])
def test_a_broken_api_backup_fails_the_check(tmp_path, change, message):
    with pytest.raises(archive_check.ArchiveCheckError) as exc:
        archive_check.check("adguardhome", api_backup(tmp_path / "b.json", **change), own_file=True)
    assert str(exc.value) == f"adguardhome: the backup failed its check, so it wasn't uploaded - {message}"
    (tmp_path / "c.json").write_text('{"status": ')
    with pytest.raises(archive_check.ArchiveCheckError, match="it isn't valid JSON"):
        archive_check.check("adguardhome", str(tmp_path / "c.json"), own_file=True)


# ------------------------------------------------- the Restore tab's check --

@pytest.mark.parametrize("card, file, made", [
    ("folders", "adguardhome_20261216_030000.json.enc", "over AdGuard Home's API"),
    ("api", "adguardhome_20261216_030000.zip.enc", "from AdGuard Home's folders"),
])
def test_a_backup_is_only_restored_the_way_it_was_made(server, folders, running, card, file, made):
    choose = "API (settings only)" if card == "folders" else "Mounted folders"
    with pytest.raises(AdGuardHomeError) as exc:
        app(card, folders=folders).check_restore_backup(file, {})
    assert str(exc.value) == (f"adguardhome: this backup was made {made}, so it's only restored that way - choose "
                              f"{choose} as the Backup method in Settings to restore it")


def test_a_folder_backup_isnt_restored_where_dhcp_is_on(server, folders, running):
    driver = app(folders=folders)
    driver.check_restore_backup("adguardhome_20261216_030000.zip.enc", {"method": "folders"})
    server.parts["dhcp"]["enabled"] = True
    with pytest.raises(AdGuardHomeError) as exc:
        driver.check_restore_backup("adguardhome_20261216_030000.zip.enc", {"method": "folders"})
    assert str(exc.value) == ("adguardhome: AdGuard Home's DHCP server is on here. Set up DHCP somewhere else and turn "
                              "it off before restoring.")
    # An API restore leaves DHCP alone where it's on: not refused.
    app("api").check_restore_backup("adguardhome_20261216_030000.json.enc", {"method": "api"})


def test_a_folder_restore_check_needs_the_folders_adguard_home_uses(server, folders):
    with pytest.raises(AdGuardHomeError, match="isn't using the Work folder"):
        app(folders=folders).check_restore_backup("adguardhome_20261216_030000.zip.enc", {"method": "folders"})


# ---------------------------------------------------------- folder restores --

@pytest.fixture
def stopped_adguard(server, folders):
    server.running = False
    return folders


def test_a_folder_restore_writes_the_files_at_adguard_homes_mode(stopped_adguard, tmp_path):
    conf, work = stopped_adguard
    (work / "data" / "sessions.db").write_bytes(b"its own sign-ins")
    (work / "userfilters" / "mine.txt").write_text("kept")
    backup = folder_backup(tmp_path / "b.zip", querylog=True, members={"data/stats.db": b"old stats"})
    result = restore_actions.restore_app("adguardhome", {"url": URL, "username": USER, "password": PASSWORD,
                                                         "config_dir": str(conf), "work_dir": str(work)},
                                         str(tmp_path), backup)
    assert result == {"kind": "adguardhome", "method": "folders", "files": 5, "modes_kept": [], "attention": False}
    assert (conf / "AdGuardHome.yaml").read_text() == SETTINGS_V1_0_2
    assert (work / "data" / "stats.db").read_bytes() == b"old stats"
    assert (work / "userfilters" / "local.txt").read_text() == "||local.test^\n"
    assert (work / "userfilters" / "mine.txt").read_text() == "kept"  # not in the backup: left alone
    assert (work / "data" / "sessions.db").read_bytes() == b"its own sign-ins"
    assert not (conf / "backuparr-adguardhome.json").exists() and not (work / "backuparr-adguardhome.json").exists()
    for path in (conf / "AdGuardHome.yaml", work / "data" / "stats.db", work / "data" / "filters" / "1797474574.txt"):
        assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert restore_actions.restore_message("adguardhome", result) == (
        "adguardhome restore complete. Start AdGuard Home, then Test connection: the login must be a user in the "
        "restored settings.")


def test_a_folder_restore_is_refused_while_adguard_home_answers(server, folders, tmp_path):
    with pytest.raises(AdGuardHomeError, match="^adguardhome: stop AdGuard Home before restoring - it still answers at "
                                               "its URL$"):
        app(folders=folders).restore_from_file(folder_backup(tmp_path / "b.zip"))
    assert not any(urlsplit(r.url).path.startswith("/control") for r in server.sent)  # the login wasn't sent
    assert (folders[0] / "AdGuardHome.yaml").read_text() == SETTINGS_V1_0_2


def test_a_folder_restore_is_refused_while_anything_holds_the_sessions(stopped_adguard, running, tmp_path):
    conf, _work = stopped_adguard
    (conf / "AdGuardHome.yaml").write_text("users: []\nschema_version: 35\n")
    with pytest.raises(AdGuardHomeError, match="^adguardhome: stop AdGuard Home before restoring - data/sessions.db in "
                                               r".* is in use \(is it still running somewhere\?\)$"):
        app(folders=stopped_adguard).restore_from_file(folder_backup(tmp_path / "b.zip"))
    assert (conf / "AdGuardHome.yaml").read_text() == "users: []\nschema_version: 35\n"


def test_a_folder_restore_needs_an_install_that_was_set_up(stopped_adguard, tmp_path):
    (stopped_adguard[1] / "data" / "sessions.db").unlink()
    with pytest.raises(AdGuardHomeError, match="has no data/sessions.db - set AdGuard Home up there and run it once, "
                                               "then stop it and restore$"):
        app(folders=stopped_adguard).restore_from_file(folder_backup(tmp_path / "b.zip"))


def test_a_folder_restore_refuses_links_and_strange_members(stopped_adguard, tmp_path):
    conf, work = stopped_adguard
    with pytest.raises(AdGuardHomeError, match=r"the backup holds data/sessions.db, which AdGuard Home's backups "
                                               "don't, so nothing was restored"):
        app(folders=stopped_adguard).restore_from_file(folder_backup(tmp_path / "a.zip", members={
            "data/sessions.db": b"planted sign-ins"}))
    (tmp_path / "elsewhere").mkdir()
    for child in (work / "userfilters").iterdir():
        child.unlink()
    (work / "userfilters").rmdir()
    os.symlink(tmp_path / "elsewhere", work / "userfilters")
    with pytest.raises(AdGuardHomeError, match="userfilters in .* is a link - Backuparr won't write through it"):
        app(folders=stopped_adguard).restore_from_file(folder_backup(tmp_path / "b.zip"))
    assert not os.listdir(tmp_path / "elsewhere")
    assert (conf / "AdGuardHome.yaml").read_text() == SETTINGS_V1_0_2  # nothing written


def test_a_folder_restore_says_when_a_files_mode_couldnt_be_set(stopped_adguard, tmp_path, monkeypatch):
    real = mounted._set_mode
    monkeypatch.setattr(mounted, "_set_mode", lambda fd, mode, name, app: False if name == "AdGuardHome.yaml"
                        else real(fd, mode, name, app))
    result = restore_actions.restore_app("adguardhome", {"url": URL, "username": USER, "password": PASSWORD,
                                                         "config_dir": str(stopped_adguard[0]),
                                                         "work_dir": str(stopped_adguard[1])},
                                         str(tmp_path), folder_backup(tmp_path / "b.zip"))
    assert result["modes_kept"] == ["AdGuardHome.yaml"] and result["attention"]
    assert "(1 file(s) kept their old mode, as Backuparr's user doesn't own them)" in \
        restore_actions.restore_message("adguardhome", result)
    assert (stopped_adguard[0] / "AdGuardHome.yaml").read_text() == SETTINGS_V1_0_2


def test_a_folder_backup_isnt_restored_over_the_api(server, tmp_path):
    with pytest.raises(AdGuardHomeError, match="made from AdGuard Home's folders"):
        app("api").restore_from_file(folder_backup(tmp_path / "b.zip"))


# ------------------------------------------------------------- API restores --

def covered(parts):
    """What an API restore puts back, as AdGuard Home lists it."""
    p = copy.deepcopy(parts)
    lists = {k: sorted((f["url"], f["name"], f["enabled"]) for f in p["filtering"][k] or [])
             for k in ("filters", "whitelist_filters")}
    # The language: the backup's is empty, which keeps the install's own (test_the_language_and_theme).
    return {"theme": p["profile"]["theme"], "lists": lists,
            "rules": p["filtering"]["user_rules"], "rewrites": sorted(map(json.dumps, p["rewrites"] or [])),
            "clients": sorted(c["name"] for c in p["clients"]["clients"] or []), "access": p["access"],
            "leases": sorted(map(json.dumps, p["dhcp"]["static_leases"] or [])), "v4": p["dhcp"]["v4"],
            "safebrowsing": p["safebrowsing"]["enabled"], "querylog": p["querylog"], "stats": p["stats"]}


@pytest.fixture
def its_own(server):
    """An install with its own settings, some of them in the way of the backup's."""
    p = server.parts
    p["profile"].update(language="de", theme="dark")
    p["filtering"]["filters"] = [{"url": "https://lists.example/own.txt", "name": "Own", "id": 7, "rules_count": 3,
                                  "enabled": True}, dict(p["filtering"]["filters"][1], enabled=True)]
    p["filtering"]["user_rules"] = ["||its-own.example^"]
    p["rewrites"] = [{"domain": "nas.lan", "answer": "192.0.2.99", "enabled": True},
                     {"domain": "old.lan", "answer": "192.0.2.98", "enabled": True}]
    p["clients"]["clients"] = [dict(p["clients"]["clients"][0], name="laptop")]  # holds the backup's tv's address
    p["dhcp"]["static_leases"] = [{"mac": "aa:bb:cc:00:00:09", "ip": "172.31.94.150", "hostname": "old-printer"}]
    p["safebrowsing"]["enabled"] = True
    return server


def test_an_api_restore_replaces_what_it_covers(its_own, tmp_path, caplog):
    backup = api_backup(tmp_path / "b.json")
    with caplog.at_level(logging.INFO):
        result = restore_actions.restore_app("adguardhome", {"url": URL, "username": USER, "password": PASSWORD,
                                                             "method": "api"}, str(tmp_path), backup)
    assert covered(its_own.parts) == covered(API_V1_0_2)
    assert result["lists_failed"] == [] and not result["dhcp_skipped"] and not result["attention"]
    assert restore_actions.restore_message("adguardhome", result) == \
        "adguardhome restore complete, AdGuard Home has the backup's settings"
    assert its_own.parts["dhcp"]["enabled"] is False


@pytest.mark.parametrize("backup_language, own_language, then_language, then_theme", [
    ("fr", "", "fr", "dark"),  # the backup's
    ("", "de", "de", "dark"),  # follows the browser in the backup: its own stays
    ("", "", "", "light"),  # neither: nothing sent, the theme can't go alone
])
def test_the_language_and_theme(server, tmp_path, caplog, backup_language, own_language, then_language, then_theme):
    """Found in the lab (#294): an empty language, a new install's, is refused."""
    server.parts["profile"].update(language=own_language, theme="light")
    profile = dict(API_V1_0_2["profile"], language=backup_language, theme="dark")
    with caplog.at_level(logging.INFO, logger="backuparr.apps.adguardhome"):
        app("api").restore_from_file(api_backup(tmp_path / "b.json", profile=profile))
    assert (server.parts["profile"]["language"], server.parts["profile"]["theme"]) == (then_language, then_theme)
    if not backup_language and not own_language:
        assert "the web interface's theme wasn't restored" in caplog.text


def test_protection_only_paused_comes_back_on_and_turned_off_stays_off(server, tmp_path):
    assert API_V1_0_2["status"]["protection_disabled_duration"] and not API_V1_0_2["status"]["protection_enabled"]
    app("api").restore_from_file(api_backup(tmp_path / "a.json"))
    assert server.parts["dns"]["protection_enabled"] is True
    off = dict(API_V1_0_2["status"], protection_enabled=False, protection_disabled_duration=0)
    app("api").restore_from_file(api_backup(tmp_path / "b.json", status=off,
                                            dns=dict(API_V1_0_2["dns"], protection_enabled=False)))
    assert server.parts["dns"]["protection_enabled"] is False


def test_a_list_adguard_home_cant_download_is_skipped_and_named(its_own, tmp_path):
    its_own.fail_lists = {API_V1_0_2["filtering"]["filters"][0]["url"]}
    result = restore_actions.restore_app("adguardhome", {"url": URL, "username": USER, "password": PASSWORD,
                                                         "method": "api"}, str(tmp_path), api_backup(tmp_path / "b.json"))
    assert result["lists_failed"] == ["AdGuard DNS filter"] and result["attention"]
    assert restore_actions.restore_message("adguardhome", result) == (
        "adguardhome restore complete: these filter lists couldn't be restored, as AdGuard Home couldn't download or "
        "read them: AdGuard DNS filter")
    assert its_own.parts["clients"]["clients"][0]["name"] == "tv"  # the rest went on


def test_any_other_refusal_stops_the_restore_and_running_it_again_finishes_it(its_own, tmp_path):
    backup = api_backup(tmp_path / "b.json")
    its_own.refuse = {"/clients/add": 400}
    with pytest.raises(AdGuardHomeError) as exc:
        app("api").restore_from_file(backup)
    assert str(exc.value) == ("adguardhome: AdGuard Home refused the client 'tv' (HTTP 400: refused by the fake) - some "
                              "settings may already have changed: run the restore again")
    assert its_own.parts["dhcp"]["static_leases"][0]["hostname"] == "old-printer"  # stopped before DHCP
    its_own.refuse = {}
    app("api").restore_from_file(backup)
    assert covered(its_own.parts) == covered(API_V1_0_2)
    before = copy.deepcopy(its_own.parts)
    result = app("api").restore_from_file(backup)
    assert its_own.parts == before  # a third run changes nothing more
    assert result["calls"] == len([name for name in ("profile", "dns", "access", "rules", "filtering", "safebrowsing",
                                                     "parental", "safesearch", "blocked", "rewrite settings",
                                                     "clients delete", "clients add", "querylog", "stats", "dhcp")])


def test_a_lost_connection_stops_the_restore(its_own, tmp_path):
    its_own.drop_at = 4
    with pytest.raises(AdGuardHomeError) as exc:
        app("api").restore_from_file(api_backup(tmp_path / "b.json"))
    assert str(exc.value) == ("adguardhome: the connection to AdGuard Home was lost (ConnectionError) - some settings "
                              "may already have changed: run the restore again")


def test_dhcp_is_never_turned_on_and_left_alone_where_it_is_on(its_own, tmp_path, caplog):
    its_own.parts["dhcp"]["enabled"] = True
    own_dhcp = copy.deepcopy(its_own.parts["dhcp"])
    with caplog.at_level(logging.WARNING):
        result = restore_actions.restore_app("adguardhome", {"url": URL, "username": USER, "password": PASSWORD,
                                                             "method": "api"}, str(tmp_path),
                                             api_backup(tmp_path / "b.json"))
    assert its_own.parts["dhcp"] == own_dhcp and result["dhcp_skipped"] and result["attention"]
    assert restore_actions.restore_message("adguardhome", result) == (
        "adguardhome restore complete: its DHCP server is on, so the backup's DHCP settings and static leases were "
        "left out")
    assert "DHCP server is on here, so the backup's DHCP settings and static leases were left out" in caplog.text


def test_dhcp_settings_go_back_off_on_a_new_install(server, tmp_path):
    """The backup's are kept off, on the new install's own interface: the
    user checks it, then turns DHCP on."""
    server.parts["dhcp"].update(interface_name="", v4={}, static_leases=[])
    backup_dhcp = dict(API_V1_0_2["dhcp"], enabled=True)  # on where the backup was made
    app("api").restore_from_file(api_backup(tmp_path / "b.json", dhcp=backup_dhcp))
    assert server.parts["dhcp"]["enabled"] is False and server.parts["dhcp"]["interface_name"] == ""
    assert server.parts["dhcp"]["v4"] == API_V1_0_2["dhcp"]["v4"]
    assert server.parts["dhcp"]["static_leases"] == API_V1_0_2["dhcp"]["static_leases"]


def test_an_api_backup_isnt_restored_from_the_folders(server, folders, tmp_path):
    with pytest.raises(AdGuardHomeError, match="made over AdGuard Home's API"):
        app(folders=folders).restore_from_file(api_backup(tmp_path / "b.json"))


# --------------------------------------------------------------- the app --

def test_adguard_home_is_a_network_app_backed_up_two_ways():
    meta = config_store.app_meta("adguardhome")
    assert config_store._APP_CATEGORY["adguardhome"] == "network"
    assert "adguardhome" in config_store.MULTI_INSTANCE_APPS and "adguardhome" in config_store.PASSWORD_APPS
    assert config_store.always_encrypted("adguardhome") and meta["pins_certificate"] and meta["no_api_key"]
    assert config_store.restore_supported("adguardhome-pi")
    assert "adguardhome" in restore_version.RECORDED_ONLY
    assert restore_version.stopped_for_restore("adguardhome-pi", "adguardhome-pi_20261216_030000.zip.enc")
    assert not restore_version.stopped_for_restore("adguardhome-pi", "adguardhome-pi_20261216_030000.json.enc")
    assert config_store.restore_warning_for("adguardhome", "adguardhome_1.zip.enc")["lead"] == "Stop AdGuard Home first"
    assert config_store.restore_warning_for("adguardhome", "adguardhome_1.json.enc")["lead"] == \
        "Replaces AdGuard Home's settings"
    assert config_store.manual_restore_for("adguardhome", "adguardhome_1.zip.enc")["alongside_restore"]
    assert config_store.manual_restore_for("adguardhome", "adguardhome_1.json.enc") is None
    assert meta["restore_warning"][0]["files"] == adguardhome.FOLDER_FILES
    assert meta["restore_warning"][1]["files"] == adguardhome.API_FILES
    assert meta["manual_restore"]["files"] == adguardhome.FOLDER_FILES


# ------------------------------------------------------------------ Web UI --

def _save(authed_client, app_id="adguardhome", **extra):
    card = {"enabled": True, "url": URL, "username": USER, "password": PASSWORD, **extra}
    return authed_client.post("/api/config", json={"apps": {app_id: card}})


def _started(monkeypatch):
    from webui import backups as webui_backups
    seen = {}
    monkeypatch.setattr(webui_backups, "_start_restore_run",
                        lambda app_id, root, app_cfg, data, bazarr_dir, card_key, elsewhere:
                        seen.update(app_cfg=app_cfg, elsewhere=elsewhere) or True)
    return seen


def test_settings_need_the_folders_only_for_the_folders_method(authed_client, folders):
    refused = _save(authed_client)
    assert refused.status_code == 400 and refused.get_json()["error"] == \
        "adguardhome: Config folder is required to enable it"
    assert _save(authed_client, "adguardhome-pi", name="Pi", method="api").status_code == 200
    assert _save(authed_client, config_dir=str(folders[0]), work_dir=str(folders[1]), querylog=True).status_code == 200
    page = authed_client.get("/").get_data(as_text=True)
    assert """data-field="method" data-default="folders">""" in page
    assert page.count("""data-show-if='[{"method": ["folders"]}]'""") == 3  # its folders and switch (app.js copies the card)


def test_two_instances_cant_share_a_folder_of_either_kind(authed_client, folders):
    conf, work = folders
    assert _save(authed_client, config_dir=str(conf), work_dir=str(work)).status_code == 200
    refused = _save(authed_client, "adguardhome-two", name="Two", config_dir=str(work / "x"), work_dir=str(conf.parent / "w"))
    assert refused.status_code == 400 and refused.get_json()["error"] == \
        f"adguardhome-two: {work / 'x'} is AdGuard Home's Work folder too - give each instance its own"


@pytest.mark.version_check
def test_an_unrecorded_backup_of_either_kind_is_refused(authed_client, folders):
    assert _save(authed_client, config_dir=str(folders[0]), work_dir=str(folders[1])).status_code == 200
    folder = authed_client.post("/api/restore/local/adguardhome/check",
                                json={"file": "adguardhome_20261216_030000.zip.enc"}).get_json()
    assert folder == {"status": "refused", "message": "this backup wasn't recorded when Backuparr made it, so "
                                                      "Backuparr doesn't restore it: use Manual restore below."}
    api = authed_client.post("/api/restore/local/adguardhome/check",
                             json={"file": "adguardhome_20261216_030000.json.enc"}).get_json()
    assert api == {"status": "refused", "message": "this backup wasn't recorded when Backuparr made it, so it isn't "
                                                   "restored: restore it by hand in AdGuard Home (see its page in the docs)."}


@pytest.mark.version_check
def test_the_check_refuses_a_backup_made_the_other_way(authed_client, server, folders, running):
    from backups import manifest
    assert _save(authed_client, method="api").status_code == 200
    manifest.record("adguardhome", "adguardhome_20261216_030000.zip.enc", ["local"], app_version="1.0.2",
                    sha256="x", size=1, backuparr_version="3.5.0", details={"method": "folders", "querylog": False})
    answer = authed_client.post("/api/restore/local/adguardhome/check",
                                json={"file": "adguardhome_20261216_030000.zip.enc"}).get_json()
    assert answer == {"status": "refused", "message": "this backup was made from AdGuard Home's folders, so it's only "
                                                      "restored that way - choose Mounted folders as the Backup method "
                                                      "in Settings to restore it"}


@pytest.mark.version_check
def test_a_folder_restore_uses_the_check_made_while_adguard_home_ran(authed_client, server, folders, running,
                                                                     monkeypatch):
    from backups import manifest
    assert _save(authed_client, config_dir=str(folders[0]), work_dir=str(folders[1])).status_code == 200
    manifest.record("adguardhome", "adguardhome_20261216_030000.zip.enc", ["local"], app_version="1.0.2",
                    sha256="x", size=1, backuparr_version="3.5.0", details={"method": "folders", "querylog": True})
    answer = authed_client.post("/api/restore/local/adguardhome/check",
                                json={"file": "adguardhome_20261216_030000.zip.enc"}).get_json()
    assert answer["status"] == "match" and answer["notices"] == ["This backup includes the query log and statistics."]
    from webui import backups as webui_backups
    server.running = False
    from apps.http_headers import app_connection_config
    cfg = app_connection_config(config_store.load_config(), "adguardhome")
    assert webui_backups._version_gate("adguardhome", "adguardhome_20261216_030000.zip.enc", cfg)["status"] == "match"


def test_restore_to_another_adguard_home_takes_no_login_or_folders_of_the_cards(authed_client, folders, monkeypatch,
                                                                               tmp_path):
    assert _save(authed_client, config_dir=str(folders[0]), work_dir=str(folders[1])).status_code == 200
    seen = _started(monkeypatch)
    restore = {"confirm": True, "file": "adguardhome_20261216_030000.zip.enc"}
    for override, field in (({"url": "http://new-adguard", "password": "its-own"}, "Config folder"),
                            ({"url": "http://new-adguard", "config_dir": str(tmp_path / "c"),
                              "work_dir": str(tmp_path / "w")}, "Password")):
        refused = authed_client.post("/api/restore/local/adguardhome", json={**restore, "override": override})
        assert refused.status_code == 400 and refused.get_json()["error"] == \
            f"adguardhome: enter the {field} for that URL - the saved one only goes to the app's own URL"
    answer = authed_client.post("/api/restore/local/adguardhome", json={**restore, "override": {
        "url": "http://new-adguard", "password": "its-own", "config_dir": str(tmp_path / "c"),
        "work_dir": str(tmp_path / "w")}})
    assert answer.status_code == 200, answer.get_json()
    cfg = seen["app_cfg"]
    assert (cfg["url"], cfg["username"], cfg["password"], cfg["config_dir"]) == \
        ("http://new-adguard", USER, "its-own", str(tmp_path / "c"))
    assert cfg.get("method", "folders") == "folders" and seen["elsewhere"] is True


def test_restore_to_another_adguard_home_over_the_api_needs_no_folders(authed_client, monkeypatch):
    assert _save(authed_client, method="api").status_code == 200
    seen = _started(monkeypatch)
    answer = authed_client.post("/api/restore/local/adguardhome", json={
        "confirm": True, "file": "adguardhome_20261216_030000.json.enc",
        "override": {"url": "http://new-adguard", "username": "admin", "password": "its-own"}})
    assert answer.status_code == 200, answer.get_json()
    assert (seen["app_cfg"]["username"], seen["app_cfg"]["method"]) == ("admin", "api")


# ------------------------------------------------------- review round 1 (#294) --

def test_an_api_backup_of_adguard_home_without_a_dhcp_server(server, tmp_path):
    """Windows: every DHCP route answers 501 (internal/dhcpd/http_windows.go)."""
    server.dhcp_501 = True
    path = app("api").backup(str(tmp_path))
    held = json.loads(Path(path).read_text())
    assert held["dhcp"] == adguardhome.NO_DHCP
    check_backup(path)


def test_an_api_restore_onto_adguard_home_without_a_dhcp_server_leaves_dhcp_out(its_own, tmp_path, caplog):
    its_own.dhcp_501 = True
    with caplog.at_level(logging.WARNING):
        result = restore_actions.restore_app("adguardhome", {"url": URL, "username": USER, "password": PASSWORD,
                                                             "method": "api"}, str(tmp_path), api_backup(tmp_path / "b.json"))
    assert result["dhcp_skipped"] == "none" and result["attention"]
    assert restore_actions.restore_message("adguardhome", result) == (
        "adguardhome restore complete: it has no DHCP server on its system, so the backup's DHCP settings and static "
        "leases were left out")
    assert not any(urlsplit(r.url).path.startswith("/control/dhcp/") and r.method == "POST" for r in its_own.sent)
    assert covered(its_own.parts)["clients"] == covered(API_V1_0_2)["clients"]  # the rest went back


def test_a_backup_from_adguard_home_without_a_dhcp_server_leaves_this_ones_dhcp_alone(its_own, tmp_path):
    own = copy.deepcopy(its_own.parts["dhcp"])
    result = app("api").restore_from_file(api_backup(tmp_path / "b.json", dhcp=dict(adguardhome.NO_DHCP)))
    assert its_own.parts["dhcp"] == own and result["dhcp_skipped"] is False


def test_a_refusal_never_shows_the_address_adguard_home_repeats(its_own, tmp_path):
    """AdGuard Home repeats what it refused, as the lab showed: an address can hold a private token."""
    its_own.refuse = {"/dns_config": (400, "validating dns config: checking bootstrap https://dns.example/SECRET-1: "
                                           "not a bootstrap; failed to parse sdns://SECRET2")}
    with pytest.raises(AdGuardHomeError) as exc:
        app("api").restore_from_file(api_backup(tmp_path / "b.json"))
    assert "SECRET" not in str(exc.value)
    assert str(exc.value) == ("adguardhome: AdGuard Home refused the DNS settings (HTTP 400: validating dns config: "
                              "checking bootstrap <address> not a bootstrap; failed to parse <address>) - some settings "
                              "may already have changed: run the restore again")


def test_an_unnamed_list_that_cant_be_added_is_named_by_its_host_only(its_own, tmp_path):
    lists = copy.deepcopy(API_V1_0_2["filtering"])
    lists["filters"].append({"url": "https://lists.example/SECRET-TOKEN.txt", "name": "", "id": 9, "rules_count": 0,
                             "enabled": True})
    its_own.fail_lists = {"https://lists.example/SECRET-TOKEN.txt"}
    result = app("api").restore_from_file(api_backup(tmp_path / "b.json", filtering=lists))
    assert result["lists_failed"] == ["an unnamed list at lists.example"]


def test_a_restore_that_fails_before_changing_anything_says_so(its_own, tmp_path):
    its_own.get_status = {"/clients": 500}
    with pytest.raises(AdGuardHomeError) as exc:
        app("api").restore_from_file(api_backup(tmp_path / "b.json"))
    assert str(exc.value) == ("adguardhome: AdGuard Home answered HTTP 500 to /clients (see its log) - nothing was "
                              "changed")
    assert its_own.writes == 0


def restore_folders(conf, work, backup, tmp_path):
    return restore_actions.restore_app("adguardhome", {"url": URL, "username": USER, "password": PASSWORD,
                                                       "config_dir": str(conf), "work_dir": str(work)}, str(tmp_path), backup)


def test_a_folder_restore_that_stopped_partway_can_be_done_again(stopped_adguard, tmp_path, restored_again):
    backup = folder_backup(tmp_path / "b.zip", members={"data/stats.db": b"s" * 20_000})
    written = restored_again(lambda: restore_folders(*stopped_adguard, backup, tmp_path), *stopped_adguard)
    assert "data/stats.db" in written and written[-1] == "AdGuardHome.yaml"


def test_a_folder_restore_the_disk_fills_up_under_says_to_restore_again(stopped_adguard, tmp_path, disk_fills_up):
    backup = folder_backup(tmp_path / "b.zip")
    disk_fills_up()
    with pytest.raises(AdGuardHomeError) as caught:
        restore_folders(*stopped_adguard, backup, tmp_path)
    assert str(caught.value) == ("adguardhome: the restore stopped partway (No space left on device) - restore again before "
                                 "starting AdGuard Home")


def test_a_folder_restore_without_room_changes_nothing(stopped_adguard, tmp_path, no_room):
    conf, work = stopped_adguard
    before = {path: path.read_bytes() for folder in (conf, work) for path in folder.rglob("*") if path.is_file()}
    backup = folder_backup(tmp_path / "b.zip", members={"data/stats.db": b"x" * 10_000})
    no_room()
    with pytest.raises(AdGuardHomeError, match="so nothing was restored - free some space first"):
        restore_folders(conf, work, backup, tmp_path)
    assert {path: path.read_bytes() for path in before} == before
