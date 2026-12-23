"""Technitium DNS Server (#288): Test connection, the backup, its check, the
restore with an administrator's one-off token, and the Restore tab's rules.
The fake answers as 15.6.2 did in the lab: every API error is HTTP 200 with
a JSON "status"."""
import io
import json
import re
import zipfile
from urllib.parse import parse_qs, urlsplit

import pytest
import requests
from technitium_backup import make_backup

from apps import cert_pin, technitium
from apps.technitium import TechnitiumApp, TechnitiumError, check_backup
from backups import archive_check, backup, restore_actions, restore_version
from core.config_store import always_encrypted, app_meta, restore_supported

CARD = "c0ffee" * 10 + "card"
ONE_OFF = "0ff" * 21 + "one"
VIEWER = "beef" * 16
URL = "http://technitium:5380"
PERMISSIONS = ("Dashboard", "Zones", "Cache", "Allowed", "Blocked", "Apps", "DnsClient", "Settings", "DhcpServer",
               "Administration", "Logs")


def _permissions(settings_delete, admin=False):
    return {section: {"canView": True, "canModify": admin or (section == "Settings" and settings_delete),
                      "canDelete": admin or (section == "Settings" and settings_delete)} for section in PERMISSIONS}


def _form(request):
    body = request.body if isinstance(request.body, bytes) else request.body.read()
    boundary = re.search(r"boundary=([^;]+)", request.headers["Content-Type"]).group(1).encode()
    fields = {}
    for part in body.split(b"--" + boundary)[1:-1]:
        headers, _, data = part.partition(b"\r\n\r\n")
        name = re.search(rb'name="([^"]+)"', headers).group(1).decode()
        fields[name] = data[:-2]
    return fields


class FakeTechnitium:
    def __init__(self, tmp_path):
        self.tmp_path = tmp_path
        self.sent = []
        self.version = "15.6.2"
        self.cluster = False
        self.primary = True  # this node is the cluster's primary
        self.after_restore = {}  # what the restored cluster.config changes: cluster, primary
        self.primary_tokens = {ONE_OFF, CARD}  # what the primary holds, when it's another node
        # token: (username, Settings: Delete, in Administrators)
        self.tokens = {CARD: ("backuparr", True, False), ONE_OFF: ("admin", True, True),
                       VIEWER: ("viewer", False, False)}
        self.backup_kwargs = {}
        self.backup_answer = None  # forces (status, body, headers)
        self.restore_answer = None
        self.restored = []  # (params, file bytes)
        self.tokens_after_restore = None
        self.down_after_restore = 0

    def _ok(self, response=None, **fields):
        body = {**fields, "server": "dns1", "status": "ok"}
        if response is not None:
            body["response"] = response
        return 200, body

    def handle(self, request):
        parts = urlsplit(request.url)
        path, params = parts.path, {k: v[0] for k, v in parse_qs(parts.query).items()}
        auth = request.headers.get("Authorization", "")
        token = auth[len("Bearer "):] if auth.startswith("Bearer ") else None
        if self.down_after_restore and self.restored:
            self.down_after_restore -= 1
            raise requests.ConnectionError("Connection refused")
        if token not in self.tokens:
            return 200, {"server": "dns1", "status": "invalid-token",
                         "errorMessage": "Invalid token or session expired."}
        user, settings_delete, admin = self.tokens[token]
        if path == "/api/user/session/get":
            info = {"version": self.version, "uptimestamp": "2026-12-18T02:43:02Z", "dnsServerDomain": "dns1",
                    "clusterInitialized": self.cluster, "permissions": _permissions(settings_delete, admin)}
            if self.cluster:
                info["clusterDomain"] = "example.lan"
                info["clusterNodes"] = [
                    {"name": "dns1.example.lan", "type": "Primary", "state": "Self" if self.primary else "Connected"},
                    {"name": "dns2.example.lan", "type": "Secondary", "state": "Connected" if self.primary else "Self"}]
            return self._ok(username=user, token=token, info=info)
        if path == "/api/user/profile/get":
            return self._ok({"username": user, "memberOfGroups": ["Administrators"] if admin else ["Everyone"]})
        if path == "/api/admin/sessions/delete" and params.get("node") == "dns1.example.lan" and admin:
            held = [t for t in self.primary_tokens if t.startswith(params["partialToken"])]
            if len(params["partialToken"]) != 16 or not held:
                return 200, {"status": "error", "errorMessage": "No such active session was found"}
            self.primary_tokens.remove(held[0])
            return self._ok()
        if path == "/api/user/logout":
            del self.tokens[token]
            return self._ok()
        if path in ("/api/settings/backup", "/api/settings/restore") and not settings_delete:
            return 200, {"server": "dns1", "status": "error", "errorMessage": "Access was denied."}
        if path == "/api/settings/backup":
            if self.backup_answer:
                return self.backup_answer
            self.backup_params = params
            data = open(make_backup(self.tmp_path / "server-made.zip", logs=params.get("logs") == "true",
                                    **self.backup_kwargs), "rb").read()
            return 200, data, {"Content-Type": "application/zip",
                               "Content-Disposition": "attachment;filename=dns1_backup.zip"}
        if path == "/api/settings/restore" and request.method == "POST":
            if self.restore_answer:
                return self.restore_answer
            self.restored.append((params, _form(request)["file"]))
            for name, value in self.after_restore.items():
                setattr(self, name, value)
            if self.tokens_after_restore is not None:
                self.tokens = self.tokens_after_restore
            return self._ok({"version": self.version})
        return 404, b"Not Found"


@pytest.fixture
def server(monkeypatch, tmp_path):
    fake = FakeTechnitium(tmp_path)

    def send(_adapter, request, **kwargs):
        fake.sent.append(request)
        answer = fake.handle(request)
        status, body = answer[0], answer[1]
        headers = answer[2] if len(answer) > 2 else {}
        res = requests.Response()
        res.request, res.url, res.status_code = request, request.url, status
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        res.raw = io.BytesIO(data)
        res.headers["Content-Type"] = "text/html" if isinstance(body, bytes) else "application/json; charset=utf-8"
        res.headers["Content-Length"] = str(len(data))
        res.headers.update(headers)
        return res

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    monkeypatch.setattr(technitium, "_POLL_S", 0)
    monkeypatch.setattr(technitium, "RESTART_PAUSE_S", 0)
    return fake


def app(key=CARD, **extra):
    return TechnitiumApp(URL, key, **extra)


def calls(fake, path):
    return [req for req in fake.sent if urlsplit(req.url).path == path]


# Test connection ------------------------------------------------------------

def test_test_connection_reads_the_version_and_the_permission(server):
    assert app().test_connection() == "technitium 15.6.2 reachable, the API token has Settings: Delete"
    server.cluster = True
    assert "in a cluster: this card backs up the node at this URL" in app().test_connection()
    # The token only ever goes in the Authorization header, never a URL.
    assert all(CARD not in req.url for req in server.sent)
    assert calls(server, "/api/user/session/get")[0].headers["Authorization"] == f"Bearer {CARD}"


def test_test_connection_changes_nothing(server):
    app().test_connection()
    assert {urlsplit(req.url).path for req in server.sent} == {"/api/user/session/get"}


@pytest.mark.parametrize("version, ok", [("15.0", True), ("15.6.2", True), ("16.0.1", True), ("14.3", False),
                                         ("13.6.0", False)])
def test_the_minimum_is_15_0(server, version, ok):
    server.version = version
    if ok:
        assert app().test_connection().startswith(f"technitium {version} reachable")
    else:
        with pytest.raises(TechnitiumError, match=f"Technitium {version} is too old - update it to 15.0 or newer"):
            app().test_connection()


def test_a_version_before_the_bearer_header_is_told_to_update(server, monkeypatch):
    # 14.3.0's own answer in the lab: it never sees the token in the header.
    monkeypatch.setattr(FakeTechnitium, "handle", lambda self, request: (
        200, {"server": "dns1", "status": "error", "errorMessage": "Parameter 'token' missing."}))
    with pytest.raises(TechnitiumError, match="too old to take the API token safely - update it to 15.0 or newer"):
        app().test_connection()


def test_a_token_without_settings_delete_is_named(server):
    with pytest.raises(TechnitiumError, match="doesn't have Settings: Delete, which the backup needs"):
        app(VIEWER).test_connection()


def test_a_refused_token_says_so_plainly(server):
    with pytest.raises(TechnitiumError, match="the API token was refused - check it"):
        app("wrong").test_connection()


def test_another_app_at_the_url(server, monkeypatch):
    monkeypatch.setattr(FakeTechnitium, "handle", lambda self, request: (200, b"<html>Pi-hole</html>"))
    with pytest.raises(TechnitiumError, match="no Technitium DNS Server at this URL"):
        app().test_connection()


def test_the_version_tuple():
    assert technitium.version_tuple("15.0") == (15, 0, 0)
    assert technitium.version_tuple("15.6.2") == (15, 6, 2)
    assert technitium.version_tuple("15.6.2.1") == (15, 6, 2)  # its build number, when it has one
    assert technitium.version_tuple("15.6.2-beta") is None


# Backup ---------------------------------------------------------------------

@pytest.mark.archive_check
def test_a_backup_asks_for_everything_but_the_log_files(server, tmp_path):
    driver = app()
    path = driver.backup(str(tmp_path / "out"))
    assert server.backup_params == {**{item: "true" for item in technitium.ITEMS if item != "logs"}, "logs": "false"}
    assert driver.app_version() == "15.6.2" and driver.made_details == {"cluster": False, "logs": False}
    assert "logs/2026-12-18.log" not in zipfile.ZipFile(path).namelist()
    archive_check.check("technitium", path, own_file=True)


def test_include_log_files_adds_them(server, tmp_path):
    driver = app(include_logs=True)
    path = driver.backup(str(tmp_path / "out"))
    assert server.backup_params["logs"] == "true"
    assert "logs/2026-12-18.log" in zipfile.ZipFile(path).namelist()
    assert driver.made_details == {"cluster": False, "logs": True}


def test_a_cluster_nodes_backup_records_it(server, tmp_path):
    server.backup_kwargs = {"cluster": True}
    driver = app()
    driver.backup(str(tmp_path / "out"))
    assert driver.made_details["cluster"] is True


def test_technitiums_refusal_is_shown_without_the_token(server, tmp_path):
    server.backup_answer = (200, {"server": "dns1", "status": "error",
                                  "errorMessage": f"Disk full while writing for token {CARD}"})
    with pytest.raises(TechnitiumError) as raised:
        app().backup(str(tmp_path / "out"))
    assert str(raised.value) == "technitium: Technitium refused it: Disk full while writing for token [token]"


def test_a_cut_short_download_fails(server, tmp_path):
    data = open(make_backup(tmp_path / "x.zip"), "rb").read()
    server.backup_answer = (200, data, {"Content-Type": "application/zip", "Content-Length": str(len(data) + 5)})
    with pytest.raises(TechnitiumError, match="cut short"):
        app().backup(str(tmp_path / "out"))


def test_no_new_version_without_a_backup(server, tmp_path):
    driver = app(VIEWER)
    with pytest.raises(TechnitiumError):
        driver.backup(str(tmp_path / "out"))
    assert driver._made_version is None and driver.made_details is None


# The backup file --------------------------------------------------------------

def test_check_backup_lists_the_items(tmp_path):
    info = check_backup(make_backup(tmp_path / "b.zip"))
    assert info == {"items": ["authConfig", "webServiceSettings", "dnsSettings", "logSettings", "zones",
                              "allowedZones", "blockedZones", "blockLists", "apps", "scopes", "stats"],
                    "logs": False, "cluster": False}
    info = check_backup(make_backup(tmp_path / "c.zip", logs=True, cluster=True))
    assert info["logs"] and info["cluster"] and info["items"][:2] == ["authConfig", "clusterConfig"]


@pytest.mark.archive_check
@pytest.mark.parametrize("name", technitium.REQUIRED)
def test_each_required_file_is_needed(tmp_path, name):
    with pytest.raises(TechnitiumError, match=f"{re.escape(name)} is missing from it"):
        check_backup(make_backup(tmp_path / "b.zip", members={name: None}))
    with pytest.raises(archive_check.ArchiveCheckError, match=f"{re.escape(name)} is missing from it"):
        archive_check.check("technitium", make_backup(tmp_path / "c.zip", members={name: None}))


def test_an_empty_zip_fails(tmp_path):
    path = tmp_path / "empty.zip"
    zipfile.ZipFile(path, "w").close()
    with pytest.raises(TechnitiumError, match="auth.config is missing"):
        check_backup(str(path))


def test_a_damaged_member_fails(tmp_path):
    path = make_backup(tmp_path / "b.zip", members={"dns.config": b"D" * 4000})
    data = bytearray(open(path, "rb").read())
    start = data.find(b"dns.config") + len("dns.config")
    data[start + 5] ^= 0xFF  # inside dns.config's compressed data
    open(path, "wb").write(bytes(data))
    with pytest.raises(TechnitiumError, match="damaged"):
        check_backup(path)


@pytest.mark.parametrize("name", ["../auth.config", "/etc/passwd", "zones/../../x", "C:/x", "zones\\x"])
def test_a_member_outside_the_backup_fails(tmp_path, name):
    with pytest.raises(TechnitiumError, match="points outside the backup"):
        check_backup(make_backup(tmp_path / "b.zip", members={name: b"x"}))


def test_not_a_zip_fails(tmp_path):
    path = tmp_path / "b.zip"
    path.write_bytes(b"<html>")
    with pytest.raises(TechnitiumError, match="not a zip"):
        check_backup(str(path))


@pytest.mark.archive_check
def test_the_query_log_database_isnt_checked_as_sqlite(tmp_path):
    # Copied while in use: it may not open, and that mustn't stop the backup.
    archive_check.check("technitium", make_backup(tmp_path / "b.zip", members={
        "apps/Query Logs (Sqlite)/querylogs.db": b"SQLite format 3\x00" + b"\xff" * 200}))


# Restore ----------------------------------------------------------------------

def test_a_restore_sends_the_items_it_holds(server, tmp_path):
    result = app(ONE_OFF).restore_from_file(make_backup(tmp_path / "b.zip"), card_key=CARD)
    params, data = server.restored[0]
    assert params == {**{item: "true" for item in check_backup(make_backup(tmp_path / "c.zip"))["items"]},
                      "deleteExistingFiles": "true"}
    assert "logs" not in params and "clusterConfig" not in params
    assert data == open(tmp_path / "b.zip", "rb").read()
    assert result == {"back": True, "version": "15.6.2", "key_ok": True, "logged_out": True, "token_left": None,
                      "certificate": None, "items": result["items"]}
    # The one-off token is logged out, which deletes it.
    assert ONE_OFF not in server.tokens
    assert calls(server, "/api/user/logout")[0].headers["Authorization"] == f"Bearer {ONE_OFF}"


def test_log_files_go_only_when_the_backup_has_them(server, tmp_path):
    app(ONE_OFF).restore_from_file(make_backup(tmp_path / "b.zip", logs=True))
    assert server.restored[0][0]["logs"] == "true"


def test_the_cards_token_never_restores(server, tmp_path):
    with pytest.raises(TechnitiumError, match="doesn't restore with the card's API token"):
        app(CARD).restore_from_file(make_backup(tmp_path / "b.zip"), card_key=CARD)
    assert not server.restored and not calls(server, "/api/user/profile/get")


def test_a_token_that_isnt_an_administrators_is_refused(server, tmp_path):
    for token in (CARD, VIEWER):
        with pytest.raises(TechnitiumError, match="isn't an administrator's"):
            app(token).restore_from_file(make_backup(tmp_path / "b.zip"))
    with pytest.raises(TechnitiumError, match="isn't an administrator's"):
        app(VIEWER).check_restore_target()
    assert not server.restored


@pytest.mark.parametrize("cluster_target, cluster_backup", [(True, False), (False, True)])
def test_a_cluster_restore_needs_the_tick(server, tmp_path, cluster_target, cluster_backup):
    server.cluster = cluster_target
    path = make_backup(tmp_path / "b.zip", cluster=cluster_backup)
    assert app(ONE_OFF).restore_asks({"cluster": cluster_backup}) == ["confirm_cluster"]
    with pytest.raises(TechnitiumError, match="cluster restore, so nothing was restored"):
        app(ONE_OFF).restore_from_file(path)
    assert not server.restored
    app(ONE_OFF).restore_from_file(path, confirm_cluster=True)
    assert ("clusterConfig" in server.restored[0][0]) is cluster_backup


def test_no_tick_without_a_cluster(server):
    assert app(ONE_OFF).restore_asks({"cluster": False}) == []


def test_a_damaged_backup_sends_nothing(server, tmp_path):
    with pytest.raises(TechnitiumError, match="dns.config is missing"):
        app(ONE_OFF).restore_from_file(make_backup(tmp_path / "b.zip", members={"dns.config": None}))
    assert not server.sent


def test_a_refused_restore_may_have_changed_some(server, tmp_path):
    server.restore_answer = (200, {"server": "dns1", "status": "error",
                                   "errorMessage": "Failed to read DNS Server config file: version not supported."})
    with pytest.raises(TechnitiumError) as raised:
        app(ONE_OFF).restore_from_file(make_backup(tmp_path / "b.zip"))
    assert str(raised.value) == (
        "technitium: Technitium refused it: Failed to read DNS Server config file: version not supported.: Technitium "
        "may be only partly restored - check its log, and delete the one-off token there (Administration > Sessions)")


def test_a_restore_that_never_reached_it_changed_nothing(server, tmp_path, monkeypatch):
    handle = FakeTechnitium.handle

    def refuse_restore(self, request):
        if request.method == "POST":
            raise requests.ConnectTimeout("timed out")
        return handle(self, request)
    monkeypatch.setattr(FakeTechnitium, "handle", refuse_restore)
    with pytest.raises(TechnitiumError, match="so nothing was restored"):
        app(ONE_OFF).restore_from_file(make_backup(tmp_path / "b.zip"))


def test_a_lost_answer_may_have_changed_some(server, tmp_path, monkeypatch):
    handle = FakeTechnitium.handle

    def drop(self, request):
        if request.method == "POST":
            raise requests.ReadTimeout("read timed out")
        return handle(self, request)
    monkeypatch.setattr(FakeTechnitium, "handle", drop)
    with pytest.raises(TechnitiumError, match="may be only partly restored"):
        app(ONE_OFF).restore_from_file(make_backup(tmp_path / "b.zip"))


def test_it_waits_for_the_web_service_to_come_back(server, tmp_path):
    server.down_after_restore = 3
    result = app(ONE_OFF).restore_from_file(make_backup(tmp_path / "b.zip"), card_key=CARD)
    assert result["back"] and result["key_ok"] and result["logged_out"]


def test_when_it_doesnt_come_back_the_restore_still_counts(server, tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(technitium, "BACK_UP_S", 0)
    server.down_after_restore = 10 ** 6
    result = app(ONE_OFF).restore_from_file(make_backup(tmp_path / "b.zip"), card_key=CARD)
    assert result["back"] is False and result["key_ok"] is None and result["logged_out"] is False
    assert "its address, port or certificate may have changed" in caplog.text
    assert "check Technitium's log" in caplog.text


def test_a_saved_token_that_cant_be_sent_never_fails_a_restore_that_worked(server, headers_encoded, tmp_path):
    result = app(ONE_OFF).restore_from_file(make_backup(tmp_path / "b.zip"), card_key="pasted-with-an-ellipsis\u2026")
    assert result["back"] is True and result["key_ok"] is False and result["logged_out"] is True


def test_a_card_token_the_restored_data_lacks(server, tmp_path, caplog):
    server.tokens_after_restore = {ONE_OFF: ("admin", True, True)}
    result = app(ONE_OFF).restore_from_file(make_backup(tmp_path / "b.zip"), card_key=CARD)
    assert result["key_ok"] is False and result["logged_out"] is True
    assert "make a new one and run Test connection" in caplog.text


CARD_CERT = {"sha256": "a" * 64, "subject": "card", "not_after": "2031-01-01T00:00:00+00:00"}
NEW_CERT = {"sha256": "b" * 64, "subject": "new", "not_after": "2031-01-01T00:00:00+00:00"}


@pytest.mark.parametrize("card_cert", [CARD_CERT, None])
def test_the_cards_token_never_goes_over_a_certificate_trusted_for_one_restore(server, tmp_path, caplog, card_cert):
    # A new install at the card's URL: the card doesn't trust its certificate.
    result = app(ONE_OFF, trusted_cert=NEW_CERT).restore_from_file(make_backup(tmp_path / "b.zip"), card_key=CARD,
                                                                   card_cert=card_cert)
    assert result["certificate"] == "restore" and result["key_ok"] is None and result["logged_out"] is True
    assert all(CARD not in req.headers["Authorization"] for req in server.sent)
    assert "trust it in Settings, then run Test connection" in caplog.text
    message = restore_actions.restore_message("technitium", result)
    assert "trust Technitium's certificate in Settings" in message


def test_the_cards_token_is_checked_over_the_cards_certificate(server, tmp_path):
    result = app(ONE_OFF, trusted_cert=CARD_CERT).restore_from_file(make_backup(tmp_path / "b.zip"), card_key=CARD,
                                                                    card_cert=CARD_CERT)
    assert result["key_ok"] is True and result["certificate"] is None


def test_at_another_url_the_cards_token_isnt_checked(server, tmp_path):
    result = app(ONE_OFF).restore_from_file(make_backup(tmp_path / "b.zip"), card_key=None)
    assert result["key_ok"] is None
    assert all(req.headers.get("Authorization") == f"Bearer {ONE_OFF}" for req in server.sent)


def test_a_failed_logout_is_logged(server, tmp_path, monkeypatch, caplog):
    handle = FakeTechnitium.handle
    monkeypatch.setattr(FakeTechnitium, "handle", lambda self, request: (
        (500, b"") if urlsplit(request.url).path == "/api/user/logout" else handle(self, request)))
    result = app(ONE_OFF).restore_from_file(make_backup(tmp_path / "b.zip"))
    assert result["logged_out"] is False
    assert "delete it in Technitium (Administration > Sessions)" in caplog.text


def test_on_a_secondary_node_the_one_off_token_goes_from_the_primary_too(server, tmp_path, caplog):
    # The lab: logging out on a secondary left the administrator's token on the primary.
    caplog.set_level("INFO")
    server.cluster, server.primary = True, False
    result = app(ONE_OFF).restore_from_file(make_backup(tmp_path / "b.zip", cluster=True), confirm_cluster=True)
    assert result["logged_out"] is True and server.primary_tokens == {CARD} and ONE_OFF not in server.tokens
    assert "at their next sync, within 15 minutes by default" in caplog.text


def test_a_backup_from_when_this_node_was_the_primary_still_clears_the_real_one(server, tmp_path):
    # The lab: B was promoted since. The restored cluster.config says this
    # node is the primary, and the administrator's token stayed on B.
    server.cluster, server.primary, server.after_restore = True, False, {"primary": True}
    result = app(ONE_OFF).restore_from_file(make_backup(tmp_path / "b.zip", cluster=True), confirm_cluster=True)
    assert server.primary_tokens == {CARD} and result["logged_out"] is True and ONE_OFF not in server.tokens


def test_a_secondarys_backup_outside_its_cluster_asks_no_other_node(server, tmp_path):
    # The token was made on this server: that cluster's primary never had it.
    server.after_restore = {"cluster": True, "primary": False}
    result = app(ONE_OFF).restore_from_file(make_backup(tmp_path / "b.zip", cluster=True), confirm_cluster=True)
    assert result["logged_out"] is True and not calls(server, "/api/admin/sessions/delete")


def test_on_the_primary_node_it_only_logs_out(server, tmp_path):
    server.cluster = True
    result = app(ONE_OFF).restore_from_file(make_backup(tmp_path / "b.zip"), confirm_cluster=True)
    assert result["logged_out"] is True and not calls(server, "/api/admin/sessions/delete")


def test_a_primary_thats_down_keeps_the_token_but_this_node_doesnt(server, tmp_path, caplog):
    # The lab: Technitium deletes API tokens only on the primary, so a token
    # left on this node couldn't be deleted at all.
    server.cluster, server.primary, server.primary_tokens = True, False, set()
    result = app(ONE_OFF).restore_from_file(make_backup(tmp_path / "b.zip"), confirm_cluster=True)
    assert result["logged_out"] is False and result["token_left"] == "primary" and ONE_OFF not in server.tokens
    assert "couldn't delete the one-off token on the cluster's primary node" in caplog.text
    assert "delete the one-off token on the cluster's primary node" in restore_actions.restore_message("technitium", result)


@pytest.mark.parametrize("path", ["/api/user/session/get", "/api/user/logout"])
def test_a_certificate_that_changes_after_it_answered_doesnt_fail_the_restore(server, tmp_path, monkeypatch, path):
    # Slow hardware: the old web service answered, then it restarted.
    handle = FakeTechnitium.handle

    def changed(self, request):
        card = request.headers["Authorization"] == f"Bearer {CARD}"
        if self.restored and urlsplit(request.url).path == path and (card or path.endswith("logout")):
            raise cert_pin.CertificateUntrusted("technitium", None, CARD_CERT)
        return handle(self, request)
    monkeypatch.setattr(FakeTechnitium, "handle", changed)
    result = restore_actions.restore_app("technitium", {"url": URL, "api_key": ONE_OFF}, str(tmp_path),
                                         make_backup(tmp_path / "b.zip"), card_key=CARD)
    assert result["back"] is True and result["attention"] is True
    message = restore_actions.restore_message("technitium", result)
    if path.endswith("logout"):
        assert result["token_left"] == "here" and "delete the one-off token in Technitium" in message
    else:
        assert result["certificate"] == "untrusted" and result["key_ok"] is None
        assert "trust Technitium's certificate in Settings" in message and "make a new one" not in message


def test_a_backup_too_big_to_restore_is_said_and_sends_nothing(server, tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(technitium, "MAX_RESTORE", 100)
    driver = app()
    path = driver.backup(str(tmp_path / "out"))
    assert driver.made_details["too_big"] is True
    assert "over 2 GiB" in caplog.text and "lower maxLogDays or maxLogRecords" in caplog.text
    sent = len(server.sent)
    with pytest.raises(TechnitiumError, match="nothing was changed, as this backup is over 2 GiB"):
        app(ONE_OFF).restore_from_file(path)
    assert len(server.sent) == sent and not server.restored
    with pytest.raises(TechnitiumError, match="this backup is over 2 GiB"):
        TechnitiumApp.check_restore_backup("b.zip", driver.made_details)
    TechnitiumApp.check_restore_backup("b.zip", {"cluster": True, "logs": False})


def test_the_limit_leaves_room_for_the_form(tmp_path):
    from apps.multipart import MultipartFile
    path = tmp_path / "b.zip"
    path.write_bytes(b"x")
    body = MultipartFile(str(path), "file", "backup.zip", "application/zip")
    assert technitium.MAX_RESTORE + len(body) - 1 <= 2 ** 31 - 1  # Technitium's MaxRequestBodySize
    body.close()


def test_the_finished_messages():
    done = lambda result: restore_actions.restore_message("technitium", result)  # noqa: E731
    assert done({"back": True, "key_ok": True, "logged_out": True}) == \
        "technitium restore complete: check Technitium's log for any files it couldn't restore"
    assert "make a new one and run Test connection" in done({"back": True, "key_ok": False, "logged_out": True})
    assert "delete the one-off token in Technitium" in done({"back": True, "key_ok": True, "logged_out": False})
    message = done({"back": False})
    assert "didn't answer at the same address within 5 minutes" in message and "update Settings" in message
    assert "came back with a certificate Backuparr doesn't trust" in done({"back": False, "certificate": "untrusted"})


def test_the_restore_action_passes_the_tick_and_the_cards_token(server, tmp_path):
    server.cluster = True
    cfg = {"url": URL, "api_key": ONE_OFF}
    result = restore_actions.restore_app("technitium", cfg, str(tmp_path), make_backup(tmp_path / "b.zip"),
                                         card_key=CARD, restore_fields={"confirm_cluster": True})
    assert result["kind"] == "technitium" and result["key_ok"] is True and result["attention"] is False
    server.tokens[ONE_OFF] = ("admin", True, True)  # logged out by the first
    with pytest.raises(TechnitiumError, match="cluster restore"):
        restore_actions.restore_app("technitium", cfg, str(tmp_path), make_backup(tmp_path / "b.zip"),
                                    restore_fields={"confirm_cluster": "yes"})


def test_the_install_hint_names_the_docker_tag():
    assert restore_version._install_hint("technitium", "Technitium DNS Server", "15.0") == \
        "Install Technitium DNS Server 15.0 (Docker tag 15.0.0), then restore."
    assert restore_version._install_hint("technitium", "Technitium DNS Server", "15.6.2") == \
        "Install Technitium DNS Server 15.6.2, then restore."


# Settings ---------------------------------------------------------------------

def test_technitium_is_set_up_like_its_decisions_say():
    meta = app_meta("technitium")
    assert always_encrypted("technitium") and meta["pins_certificate"] and meta["restore_trusts_certificate"]
    assert meta["restore_needs_own_key"] and restore_supported("technitium")
    assert "technitium" in restore_actions.RESTORES and "technitium" in backup.DRIVERS
    assert "technitium" in restore_version.RECORDED_ONLY
    assert meta["multi_instance"] and meta["key_label"] == "API token" and "manual_restore" not in meta
    assert [(f["name"], f["type"], f.get("default"), f.get("option")) for f in meta["extra_fields"]] == [
        ("include_logs", "switch", False, True)]
    assert [(f["name"], f["type"], f["asked"]) for f in meta["restore_fields"]] == [
        ("confirm_cluster", "switch", True)]


# Web UI -----------------------------------------------------------------------

def _save(authed_client, **extra):
    apps = {"technitium": {"enabled": True, "url": URL, "api_key": CARD, **extra}}
    assert authed_client.post("/api/config", json={"apps": apps}).status_code == 200


def _start(monkeypatch):
    from webui import backups as webui_backups
    seen = {}
    monkeypatch.setattr(webui_backups, "_start_restore_run",
                        lambda app_id, root, app_cfg, data, bazarr_dir, card_key, elsewhere:
                        seen.update(app_cfg=app_cfg, data=data, card_key=card_key) or True)
    return seen


def _restore(authed_client, **body):
    return authed_client.post("/api/restore/local/technitium", json={
        "confirm": True, "file": "technitium_20261218_030000.zip.enc", **body})


def test_a_restore_needs_a_one_off_token(authed_client, monkeypatch):
    _save(authed_client)
    seen = _start(monkeypatch)
    for body in ({}, {"override": {"url": ""}}, {"override": {"url": "", "api_key": CARD}},
                 {"override": {"url": "", "api_key": f" {CARD} "}}, {"override": {"url": "", "api_key": ["x"]}}):
        answer = _restore(authed_client, **body)
        assert answer.status_code == 400, body
        assert answer.get_json()["error"] == ("technitium: enter a one-off API token under Restore to a different "
                                              "target - the one in Settings never restores")
    assert not seen


def test_at_the_cards_url_the_one_off_token_restores_and_the_cards_is_checked(authed_client, monkeypatch):
    _save(authed_client)
    seen = _start(monkeypatch)
    answer = _restore(authed_client, override={"url": "", "api_key": ONE_OFF})
    assert answer.status_code == 200, answer.get_json()
    assert seen["app_cfg"]["api_key"] == ONE_OFF and seen["app_cfg"]["url"] == URL and seen["card_key"] == CARD


def test_at_another_url_the_cards_token_goes_nowhere(authed_client, monkeypatch):
    _save(authed_client)
    seen = _start(monkeypatch)
    answer = _restore(authed_client, override={"url": "http://new-dns:5380", "api_key": ONE_OFF})
    assert answer.status_code == 200, answer.get_json()
    assert seen["app_cfg"]["api_key"] == ONE_OFF and seen["card_key"] is None


def test_the_cluster_tick_is_a_switch(authed_client, monkeypatch):
    _save(authed_client)
    seen = _start(monkeypatch)
    answer = _restore(authed_client, override={"url": "", "api_key": ONE_OFF},
                      restore_fields={"confirm_cluster": True})
    assert answer.status_code == 200 and seen["data"]["restore_fields"] == {"confirm_cluster": True}
    answer = _restore(authed_client, override={"url": "", "api_key": ONE_OFF},
                      restore_fields={"confirm_cluster": False})
    assert answer.status_code == 200 and seen["data"]["restore_fields"] == {}
    for value in ("true", 1, None):
        answer = _restore(authed_client, override={"url": "", "api_key": ONE_OFF},
                          restore_fields={"confirm_cluster": value})
        assert answer.status_code == 400 and "must be true or false" in answer.get_json()["error"], value


def test_the_card_is_unchanged_by_a_restore(authed_client, monkeypatch):
    _save(authed_client)
    _start(monkeypatch)
    _restore(authed_client, override={"url": "", "api_key": ONE_OFF})
    from core.config_store import load_config
    assert load_config()["apps"]["technitium"]["api_key"] == CARD


@pytest.mark.version_check
def test_the_check_asks_for_the_tick_on_a_cluster(authed_client, server):
    _save(authed_client)
    server.cluster = True
    from backups import manifest
    manifest.record("technitium", "technitium_20261218_030000.zip.enc", ["local"], app_version="15.6.2",
                    sha256="x", size=1, backuparr_version="3.5.0", details={"cluster": False, "logs": True})
    answer = authed_client.post("/api/restore/local/technitium/check", json={
        "file": "technitium_20261218_030000.zip.enc", "override": {"url": "", "api_key": ONE_OFF}}).get_json()
    assert answer["status"] == "match" and answer["asks"] == ["confirm_cluster"]
    assert answer["notices"] == ["This backup holds Technitium's log files, which replace the server's own."]
    # Asked with the one-off token only.
    assert {req.headers["Authorization"] for req in server.sent} == {f"Bearer {ONE_OFF}"}


@pytest.mark.version_check
def test_the_check_refuses_a_token_that_isnt_an_administrators(authed_client, server):
    _save(authed_client)
    from backups import manifest
    manifest.record("technitium", "technitium_20261218_030000.zip.enc", ["local"], app_version="15.6.2",
                    sha256="x", size=1, backuparr_version="3.5.0")
    answer = authed_client.post("/api/restore/local/technitium/check", json={
        "file": "technitium_20261218_030000.zip.enc", "override": {"url": "", "api_key": VIEWER}}).get_json()
    assert answer["status"] == "refused" and "isn't an administrator's" in answer["message"]


@pytest.mark.version_check
def test_the_check_refuses_a_backup_too_big_to_restore(authed_client, server):
    _save(authed_client)
    from backups import manifest
    manifest.record("technitium", "technitium_20261218_030000.zip.enc", ["local"], app_version="15.6.2",
                    sha256="x", size=1, backuparr_version="3.5.0", details={"too_big": True})
    answer = authed_client.post("/api/restore/local/technitium/check", json={
        "file": "technitium_20261218_030000.zip.enc", "override": {"url": "", "api_key": ONE_OFF}}).get_json()
    assert answer["status"] == "refused" and "over 2 GiB" in answer["message"]


@pytest.mark.version_check
def test_an_unrecorded_backup_is_refused(authed_client, server):
    _save(authed_client)
    answer = authed_client.post("/api/restore/local/technitium/check", json={
        "file": "technitium_20261218_030000.zip.enc", "override": {"url": "", "api_key": ONE_OFF}}).get_json()
    assert answer["status"] == "refused" and "wasn't recorded when Backuparr made it" in answer["message"]
    assert not server.sent
