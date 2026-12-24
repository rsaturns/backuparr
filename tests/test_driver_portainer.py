"""Portainer (#283): the driver against a fake Portainer API that answers the
way 2.45.5 did in the lab (api/http/handler/backup, users, system and
adminmonitor at 93a0aa0759fb): backups made on request and never kept, a
restore only onto a new install, with its setup token, after which it
restarts itself with the backup's data, tokens and certificate."""
import io
import json
import logging
import re
from types import SimpleNamespace

import pytest
import requests
from portainer_backup import PASSWORD, bolt, encrypt, make_backup, members, tar_gz

from apps import cert_pin, portainer
from apps.multipart import MultipartFile
from apps.portainer import PortainerApp, PortainerError, check_backup, decrypt, password_protected
from apps.servarr import SameHostSession, UnsendableError
from backups import archive_check, backup, manifest_backfill, restore_actions, restore_version
from core.config_store import always_encrypted, app_meta, restore_supported

TOKEN = "ptr_SKC7UM68qAsfSCHxx2h6e36+kBIroElS8JTTSnVhWZk="
SETUP = "e6d78078db935ff55322df2d59e8b235caf44bfd23073b1aedb250e747846e70"
URL = "http://portainer:9000"


def _form(request):
    """The multipart form's fields: {name: bytes}."""
    body = request.body if isinstance(request.body, bytes) else request.body.read()
    boundary = re.search(r"boundary=([^;]+)", request.headers["Content-Type"]).group(1).encode()
    fields = {}
    for part in body.split(b"--" + boundary)[1:-1]:
        headers, _, data = part.partition(b"\r\n\r\n")
        name = re.search(rb'name="([^"]+)"', headers).group(1).decode()
        fields[name] = data[:-2]
    return fields


class FakePortainer:
    def __init__(self, tmp_path):
        self.tmp_path = tmp_path
        self.sent = []
        self.version = "2.45.5"
        self.edition = "CE"
        self.keys = {TOKEN: 1, "standard-user-token": 2}  # token: role
        self.initialised = True
        self.timed_out = False
        self.setup_token = SETUP
        self.backup_status = 200
        self.backup_short = False
        self.backup_ignores_password = False
        self.backup_members = members()
        self.restore_answer = None  # forces (status, body)
        self.restored = []  # (file bytes, password)
        self.keys_after_restore = None  # the restored data's tokens
        self.down_after_restore = 2  # status calls refused before it's back
        self.down = 0

    def _backup(self, request):
        body = json.loads(request.body or b"{}")
        data = tar_gz(self.backup_members)
        password = body.get("password")
        if password and not self.backup_ignores_password:
            data = encrypt(data, password)
        name = "portainer-backup_2026-12-16_03-00-00.tar.gz" + (".encrypted" if password else "")
        return 200, data, {"Content-Disposition": f"attachment; filename={name}",
                           "Content-Length": str(len(data) + (10 if self.backup_short else 0))}

    def handle(self, request):
        path = request.path_url.split("?")[0]
        key = request.headers.get("X-API-Key")
        if self.down:
            self.down -= 1
            raise requests.ConnectionError("Connection refused")
        if self.timed_out and path not in ("/api/status", "/api/settings/public"):
            return 303, {"message": "Administrator initialization timeout"}, {"redirect-reason": "AdminInitTimeout"}
        if path == "/api/system/status":
            return 200, {"Version": self.version, "InstanceID": "6648357e"}
        if path == "/api/users/admin/check":
            return (204, b"") if self.initialised else (404, {"message": "No administrator account found"})
        if path == "/api/restore" and request.method == "POST":
            if self.setup_token and request.headers.get("X-Setup-Token") != self.setup_token:
                return 403, {"message": "Invalid or missing setup token. Provide the X-Setup-Token header with the "
                                        "token printed in the server logs at startup."}
            if self.initialised:
                return 400, {"message": "Cannot restore already initialized instance"}
            if self.restore_answer:
                return self.restore_answer
            form = _form(request)
            self.restored.append((form["file"], form.get("password", b"").decode() or None))
            self.initialised = True
            self.setup_token = None
            self.keys = self.keys_after_restore if self.keys_after_restore is not None else {TOKEN: 1}
            self.down = self.down_after_restore
            return 200, b""
        if key not in self.keys:
            return 401, {"message": "Invalid JWT token", "details": "Unauthorized"}
        if path == "/api/system/version":
            return 200, {"ServerVersion": self.version, "ServerEdition": self.edition, "VersionSupport": "LTS"}
        if path == "/api/users/me":
            return 200, {"Id": 1, "Username": "backuparr", "Role": self.keys[key]}
        if path == "/api/backup" and request.method == "POST":
            if self.keys[key] != 1:
                return 401, {"message": "User is not authorized to perform the action"}
            if self.backup_status != 200:
                return self.backup_status, {"message": "Failed to create backup", "details": "disk full"}
            return self._backup(request)
        return 404, {"message": "Not found"}


@pytest.fixture
def server(monkeypatch, tmp_path):
    fake = FakePortainer(tmp_path)

    def send(_adapter, request, **kwargs):
        fake.sent.append(request)
        answer = fake.handle(request)
        status, body = answer[0], answer[1]
        headers = answer[2] if len(answer) > 2 else {}
        res = requests.Response()
        res.request, res.url, res.status_code = request, request.url, status
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        res.raw = io.BytesIO(data)
        res.headers["Content-Type"] = "application/octet-stream" if isinstance(body, bytes) else "application/json"
        res.headers["Content-Length"] = str(len(data))
        res.headers.update(headers)
        return res

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    monkeypatch.setattr(portainer, "_POLL_S", 0)
    return fake


def app(key=TOKEN, **extra):
    return PortainerApp(URL, key, **extra)


def calls(fake, method, path):
    return [req for req in fake.sent if req.method == method and req.path_url.split("?")[0] == path]


# Test connection ----------------------------------------------------------

def test_test_connection_reads_the_version_and_checks_the_token_changing_nothing(server):
    assert app().test_connection() == "portainer 2.45.5 reachable, the access token is an admin's"
    assert [req.path_url for req in server.sent] == ["/api/system/version", "/api/users/me"]
    assert all(req.method == "GET" and req.headers["X-API-Key"] == TOKEN for req in server.sent)


def test_test_connection_says_when_backups_use_the_portainer_backup_password(server):
    assert app(backup_password=PASSWORD).test_connection().endswith(", backups use the Portainer backup password")


def test_the_token_only_goes_to_the_cards_own_host():
    assert isinstance(app().session, SameHostSession)


@pytest.mark.parametrize("key, text, refusal", [
    ("wrong", "the access token was refused - check it (an admin's access token", False),
    ("standard-user-token", "the access token's user isn't an admin - use a token of an admin account", True),
])
def test_test_connection_says_when_the_token_isnt_valid_or_an_admins(server, key, text, refusal):
    with pytest.raises(PortainerError, match=re.escape(text)) as caught:
        app(key).test_connection()
    assert getattr(caught.value, "refusal", False) is refusal


@pytest.mark.parametrize("version, edition, text", [
    ("2.20.0", "CE", "Portainer 2.20.0 is too old - update it to 2.21.0 or newer"),
    ("2.19.4", "CE", "Portainer 2.19.4 is too old - update it to 2.21.0 or newer"),
    ("2.45.5", "BE", "this is Portainer Business Edition, and Backuparr backs up only Portainer Community Edition"),
    ("develop", "CE", "Portainer develop is a development build - use a release, 2.21.0 or newer"),
])
def test_unsupported_installs_are_refused_in_one_sentence(server, version, edition, text):
    server.version, server.edition = version, edition
    with pytest.raises(PortainerError, match=re.escape(text) + "$") as caught:
        app().test_connection()
    assert caught.value.refusal is True


def test_the_oldest_supported_version_works(server):
    server.version = "2.21.0"
    assert app().test_connection().startswith("portainer 2.21.0 reachable")


def test_no_portainer_at_the_url(server, monkeypatch):
    monkeypatch.setattr(FakePortainer, "handle", lambda self, request: (404, b"<html>not found</html>"))
    with pytest.raises(PortainerError, match=re.escape("no Portainer at this URL - check it (e.g. "
                                                       "https://portainer:9443)")):
        app().test_connection()


def test_a_redirect_is_never_followed(server, monkeypatch):
    monkeypatch.setattr(FakePortainer, "handle",
                        lambda self, request: (302, b"", {"Location": "https://elsewhere.example/api/system/version"}))
    with pytest.raises(PortainerError, match="no Portainer at this URL"):
        app().test_connection()
    assert len(server.sent) == 1


# Backup ---------------------------------------------------------------------

def test_backup_downloads_portainers_tar_gz_unchanged_and_records_its_exports_version(server, tmp_path):
    server.version = "2.45.5"
    server.backup_members = members(version="2.45.5")
    driver = app()
    path = driver.backup(str(tmp_path / "work"))
    assert path.endswith("portainer-backup.tar.gz") and not password_protected(path)
    with open(path, "rb") as f:
        assert f.read() == tar_gz(server.backup_members)
    (request,) = calls(server, "POST", "/api/backup")
    assert json.loads(request.body) == {} and request.headers["X-API-Key"] == TOKEN
    assert driver.app_version() == "2.45.5" and driver.made_details == {"encrypted_database": False}
    archive_check.check("portainer", path)


def test_backup_with_the_portainer_backup_password(server, tmp_path):
    driver = app(backup_password=PASSWORD)
    path = driver.backup(str(tmp_path / "work"))
    assert path.endswith("portainer-backup.tar.gz.encrypted") and password_protected(path)
    (request,) = calls(server, "POST", "/api/backup")
    assert json.loads(request.body) == {"password": PASSWORD}
    assert driver.app_version() == "2.45.5"
    archive_check.check("portainer", path)  # its layer, without the password
    assert backup.archive_suffix(path) == ".tar.gz.encrypted"


def test_the_version_comes_from_the_backup_not_the_api(server, tmp_path):
    server.backup_members = members(version="2.45.4")  # what the backup records
    driver = app()
    driver.backup(str(tmp_path / "work"))
    assert driver.app_version() == "2.45.4"


def test_an_older_export_with_its_version_as_text_is_read(server, tmp_path):
    server.backup_members = members(version="2.21.0", as_text=True)
    driver = app()
    driver.backup(str(tmp_path / "work"))
    assert driver.app_version() == "2.21.0"


def test_without_an_export_the_version_is_portainers_own(server, tmp_path, caplog):
    server.version = "2.45.5"
    server.backup_members = members(with_export=False)
    driver = app()
    with caplog.at_level(logging.INFO, logger="backuparr.apps.portainer"):
        driver.backup(str(tmp_path / "work"))
    assert driver.app_version() == "2.45.5"
    assert "the backup's database export isn't there or couldn't be read, so its version is Portainer's own" in caplog.text


def test_an_encrypted_database_is_recorded(server, tmp_path):
    server.backup_members = members(encrypted_database=True)
    driver = app()
    driver.backup(str(tmp_path / "work"))
    assert driver.made_details == {"encrypted_database": True}


@pytest.mark.parametrize("change, text", [
    ({"backup_short": True}, "the backup's download was cut short - back up again"),
    ({"backup_status": 500}, "Portainer couldn't make a backup (HTTP 500: Failed to create backup) - see its log"),
])
def test_a_failed_backup_says_why(server, tmp_path, change, text):
    for name, value in change.items():
        setattr(server, name, value)
    with pytest.raises(PortainerError, match=re.escape(text)):
        app().backup(str(tmp_path / "work"))


def test_a_backup_without_the_password_asked_for_is_refused(server, tmp_path):
    server.backup_ignores_password = True
    with pytest.raises(PortainerError, match="Portainer didn't apply the backup password as asked"):
        app(backup_password=PASSWORD).backup(str(tmp_path / "work"))


def test_a_backup_made_with_another_password_than_the_cards_fails_its_check(server, tmp_path, monkeypatch):
    real = server._backup

    def other_password(request):
        request.body = json.dumps({"password": "another"}).encode()
        return real(request)
    monkeypatch.setattr(server, "_backup", other_password)
    with pytest.raises(PortainerError, match="the Portainer backup password doesn't open it"):
        app(backup_password=PASSWORD).backup(str(tmp_path / "work"))


def test_a_damaged_backup_isnt_uploaded(server, tmp_path):
    server.backup_members = members(extra={"/portainer.db": b"not a database"})
    with pytest.raises(PortainerError, match="portainer.db in it isn't a Portainer database"):
        app().backup(str(tmp_path / "work"))


def test_a_business_edition_export_is_refused(server, tmp_path):
    server.backup_members = members(edition=2)
    with pytest.raises(PortainerError, match="it's a Portainer Business Edition backup"):
        app().backup(str(tmp_path / "work"))


# The backup file --------------------------------------------------------------

def test_check_backup_reads_absolute_member_names(tmp_path):
    info = check_backup(make_backup(tmp_path / "b.tar.gz", version="2.21.0"))
    assert info == {"version": "2.21.0", "edition": 1, "encrypted_database": False, "protected": False}


def test_check_backup_opens_the_password_layer(tmp_path):
    path = make_backup(tmp_path / "b.bin", password=PASSWORD, encrypted_database=True)
    assert check_backup(path) == {"protected": True}
    assert check_backup(path, PASSWORD) == {"version": "2.45.5", "edition": 1, "encrypted_database": True,
                                            "protected": True}


def test_a_backup_over_one_block_is_decrypted_whole(tmp_path):
    data = tar_gz(members()) + bytes(3 * 1024 * 1024 + 5)  # four blocks, the last one short
    protected = tmp_path / "b.bin"
    protected.write_bytes(encrypt(data))
    out = tmp_path / "out"
    decrypt(str(protected), PASSWORD, str(out))
    assert out.read_bytes() == data


def test_the_nonce_carries_into_the_next_byte(tmp_path):
    data = bytes(2 * 1024 * 1024 + 1)
    protected = tmp_path / "b.bin"
    protected.write_bytes(encrypt(data, nonce=bytes(11) + b"\xff"))  # 0x..ff then 0x..0100
    out = tmp_path / "out"
    decrypt(str(protected), PASSWORD, str(out))
    assert out.read_bytes() == data


def written(path, data):
    path.write_bytes(data)
    return str(path)


@pytest.mark.parametrize("make, text", [
    (lambda p: make_backup(p, extra={"/../escape": b"x"}), "points outside the backup"),
    (lambda p: make_backup(p, extra={"/portainer.edb": bolt()}), "it holds more than one Portainer database"),
    (lambda p: written(p, tar_gz({"/certs/cert.pem": b"x"})), "it holds no Portainer database"),
    (lambda p: make_backup(p, extra={"/portainer.db": bolt(pages=6)[:4096 * 5 + 100]}), "portainer.db in it is cut short"),
    (lambda p: make_backup(p, extra={"/export-1.json": b"{not json"}), "export-1.json in it isn't valid JSON"),
    (lambda p: written(p, tar_gz(members())[:-40]), "it's damaged"),
    (lambda p: written(p, b"FIPS-AES256-GCM" + bytes(64)), "made in FIPS mode, which only Portainer Business Edition "
                                                            "has"),
    (lambda p: written(p, b"AES256-GCM" + bytes(20)), "it's cut short"),
])
def test_check_backup_refuses_what_portainer_cant_restore(tmp_path, make, text):
    path = make(tmp_path / "b.tar.gz")
    with pytest.raises(PortainerError, match=re.escape(text)):
        check_backup(path, PASSWORD)


def test_a_wrong_password_and_a_damaged_block_are_told_apart(tmp_path):
    path = tmp_path / "b.bin"
    data = encrypt(tar_gz(members()) + bytes(2 * 1024 * 1024))
    path.write_bytes(data)
    with pytest.raises(PortainerError, match="the Portainer backup password doesn't open it"):
        check_backup(str(path), "wrong")
    damaged = bytearray(data)
    damaged[-5] ^= 1  # the last block
    path.write_bytes(bytes(damaged))
    with pytest.raises(PortainerError, match=re.escape("it's damaged (a part of it doesn't decrypt)")):
        check_backup(str(path), PASSWORD)


def test_the_backfill_reads_a_plain_backups_version_only(tmp_path):
    assert manifest_backfill.read_version("portainer", make_backup(tmp_path / "a.tar.gz", version="2.39.9")) == "2.39.9"
    assert manifest_backfill.read_version("portainer", make_backup(tmp_path / "b.bin", password=PASSWORD)) is None


def test_the_multipart_body_carries_the_password_before_the_file(tmp_path):
    path = tmp_path / "f"
    path.write_bytes(b"DATA")
    body = MultipartFile(str(path), "file", "f", "application/octet-stream", fields={"password": "pw é"})
    data = body.read()
    body.close()
    assert len(data) == len(body)
    assert data.index(b'name="password"\r\n\r\npw \xc3\xa9\r\n') < data.index(b'name="file"; filename="f"')


# Restore ----------------------------------------------------------------------

@pytest.fixture
def fresh(server):
    """A new Portainer, not set up yet."""
    server.initialised = False
    server.keys = {}
    return server


def test_a_fresh_install_is_asked_its_version_without_a_token(fresh):
    assert app().app_version() == "2.45.5"
    (request,) = fresh.sent
    assert request.path_url == "/api/system/status" and "X-API-Key" not in request.headers


def test_the_restore_check_refuses_portainer_once_its_set_up(server):
    with pytest.raises(PortainerError, match="Portainer is already set up here, and it only restores onto a fresh "
                                             "install") as caught:
        app().check_restore_target()
    assert caught.value.refusal is True


def test_the_restore_check_says_when_portainers_5_minutes_are_over(fresh):
    fresh.timed_out = True
    for check in (app().check_restore_target, app().app_version):
        with pytest.raises(PortainerError, match="stopped waiting after 5 minutes - restart it, then restore within 5 "
                                                 "minutes"):
            check()


def test_the_restore_notices_an_encrypted_database():
    assert PortainerApp.restore_notices({"encrypted_database": True}) == [
        "This backup's database is encrypted: start the new Portainer with the same secret before restoring."]
    assert PortainerApp.restore_notices({}) == []


def test_a_restore_sends_the_backup_with_its_password_and_the_setup_token(fresh, tmp_path, caplog):
    path = make_backup(tmp_path / "portainer_20261216_030000.tar.gz.encrypted", password=PASSWORD)
    with caplog.at_level(logging.INFO, logger="backuparr.apps.portainer"):
        result = app(backup_password=PASSWORD).restore_from_file(path, setup_token=SETUP, card_key=TOKEN)
    assert result == {"back": True, "version": "2.45.5", "key_ok": True, "certificate": None,
                      "encrypted_database": False}
    ((sent, password),) = fresh.restored
    assert sent == open(path, "rb").read() and password == PASSWORD
    (request,) = calls(fresh, "POST", "/api/restore")
    assert request.headers["X-Setup-Token"] == SETUP and "X-API-Key" not in request.headers
    assert "still waiting for Portainer to come back online" not in caplog.text  # back at once here
    assert calls(fresh, "GET", "/api/users/me")[-1].headers["X-API-Key"] == TOKEN


def test_a_plain_backup_is_sent_without_a_password_even_when_the_card_has_one(fresh, tmp_path):
    path = make_backup(tmp_path / "b.tar.gz")
    app(backup_password=PASSWORD).restore_from_file(path, setup_token=SETUP, card_key=TOKEN)
    ((_sent, password),) = fresh.restored
    assert password is None


def test_the_wait_logs_every_10_seconds(fresh, tmp_path, monkeypatch, caplog):
    clock = iter(range(0, 10000, 4))
    monkeypatch.setattr(portainer, "poll_until", portainer.poll_until)
    import apps.base as base
    monkeypatch.setattr(base.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(base.time, "sleep", lambda seconds: None)
    fresh.down_after_restore = 6
    with caplog.at_level(logging.INFO, logger="backuparr.apps.portainer"):
        result = app().restore_from_file(make_backup(tmp_path / "b.tar.gz"), setup_token=SETUP, card_key=TOKEN)
    assert result["back"] is True
    assert re.search(r"still waiting for Portainer to come back online \(\d+s\)\.\.\.", caplog.text)


@pytest.mark.parametrize("password, text", [
    (None, "this backup is protected with a Portainer backup password - enter it under Restore to a different target"),
    ("wrong", "the Portainer backup password doesn't open this backup - enter the one it was made with under Restore "
              "to a different target"),
])
def test_a_password_that_doesnt_open_the_backup_is_refused_before_anything_is_sent(fresh, tmp_path, password, text):
    path = make_backup(tmp_path / "b.bin", password=PASSWORD)
    with pytest.raises(PortainerError, match=re.escape(text)):
        app(backup_password=password).restore_from_file(path, setup_token=SETUP)
    assert not calls(fresh, "POST", "/api/restore")


@pytest.mark.parametrize("change, token, text", [
    ({}, None, "Portainer needs its setup token for a restore, so nothing was restored - enter it from the "
               "setup_token=... line in Portainer's log"),
    ({}, "wrong", "Portainer refused the setup token, so nothing was restored - enter the one from the setup_token="),
    ({"restore_answer": (500, {"message": "Failed to restore the backup", "details": "Failed to decrypt the archive. "
                                                                                     "Please ensure the password"})},
     SETUP, "Portainer couldn't open the backup with its backup password, so nothing was restored"),
    ({"restore_answer": (500, {"message": "Failed to restore the backup", "details": "disk full"})},
     SETUP, "Portainer's restore failed (HTTP 500: Failed to restore the backup) - see its log"),
])
def test_a_refused_restore_says_why(fresh, tmp_path, change, token, text):
    for name, value in change.items():
        setattr(fresh, name, value)
    with pytest.raises(PortainerError, match=re.escape(text)):
        app().restore_from_file(make_backup(tmp_path / "b.tar.gz"), setup_token=token)


def test_portainer_set_up_since_the_check_is_refused_before_the_upload(fresh, tmp_path):
    fresh.initialised = True
    with pytest.raises(PortainerError, match="Portainer is already set up here"):
        app().restore_from_file(make_backup(tmp_path / "b.tar.gz"), setup_token=SETUP)
    assert not calls(fresh, "POST", "/api/restore")


def test_a_portainer_without_a_setup_token_restores_without_one(fresh, tmp_path):
    fresh.setup_token = None  # before 2.39.4, or --no-setup-token
    assert app().restore_from_file(make_backup(tmp_path / "b.tar.gz"), card_key=TOKEN)["back"] is True
    assert "X-Setup-Token" not in calls(fresh, "POST", "/api/restore")[0].headers


def test_a_token_the_restored_data_doesnt_have_is_reported(fresh, tmp_path):
    fresh.keys_after_restore = {"another": 1}
    result = app().restore_from_file(make_backup(tmp_path / "b.tar.gz"), setup_token=SETUP, card_key=TOKEN)
    assert result["back"] is True and result["key_ok"] is False


def test_a_saved_token_that_cant_be_sent_never_fails_a_restore_that_worked(fresh, headers_encoded, tmp_path):
    result = app().restore_from_file(make_backup(tmp_path / "b.tar.gz"), setup_token=SETUP, card_key="pasted-with-an-ellipsis\u2026")
    assert result["back"] is True and result["key_ok"] is False


def test_a_setup_token_that_cant_be_sent_says_so_and_restores_nothing(fresh, headers_encoded, tmp_path):
    with pytest.raises(UnsendableError, match="token, password or a header has a character that can't be sent"):
        app().restore_from_file(make_backup(tmp_path / "b.tar.gz"), setup_token="setup\u201d", card_key=TOKEN)
    assert not fresh.restored


def test_at_another_url_without_a_token_nothing_is_checked_after(fresh, tmp_path):
    result = app(key="").restore_from_file(make_backup(tmp_path / "b.tar.gz"), setup_token=SETUP)
    assert result == {"back": True, "version": "2.45.5", "key_ok": None, "certificate": None,
                      "encrypted_database": False}
    assert not calls(fresh, "GET", "/api/users/me")


def test_portainer_not_coming_back_is_reported(fresh, tmp_path, monkeypatch):
    monkeypatch.setattr(portainer, "BACK_UP_S", 0)
    fresh.down_after_restore = 10 ** 6
    result = app().restore_from_file(make_backup(tmp_path / "b.tar.gz"), setup_token=SETUP, card_key=TOKEN)
    assert result == {"back": False, "version": None, "key_ok": None, "certificate": None,
                      "encrypted_database": False}
    assert restore_actions.restore_message("portainer", {**result, "kind": "portainer"}).endswith(
        "didn't come back within 30 minutes - start it again")


def test_portainer_not_coming_back_after_an_encrypted_database_names_the_secret(fresh, tmp_path, monkeypatch,
                                                                                caplog):
    """Seen in the lab: without the secret, Portainer can't open the restored
    database and stops each time it starts."""
    monkeypatch.setattr(portainer, "BACK_UP_S", 0)
    fresh.down_after_restore = 10 ** 6
    with caplog.at_level(logging.WARNING, logger="backuparr.apps.portainer"):
        result = app().restore_from_file(make_backup(tmp_path / "b.tar.gz", encrypted_database=True),
                                         setup_token=SETUP, card_key=TOKEN)
    assert result["back"] is False and result["encrypted_database"] is True
    assert "Portainer needs the same secret it was made with (/run/secrets/portainer)" in caplog.text
    assert restore_actions.restore_message("portainer", result).endswith(
        "start it again: its database is encrypted, so start it with the same secret it was backed up with")


def test_after_the_restore_the_cards_certificate_is_trusted_first(fresh, tmp_path, monkeypatch):
    """The restored data brings back the certificate the card trusts; the new
    install's, trusted for this restore, only if it kept its own."""
    card = {"sha256": "a" * 64, "subject": "card", "not_after": "2031-01-01"}
    new = {"sha256": "b" * 64, "subject": "new", "not_after": "2031-01-01"}
    tried = []

    def answers(self, session):
        trusted = session.adapters["https://"].trusted
        tried.append(trusted["subject"])
        if trusted is card:
            raise cert_pin.CertificateUntrusted("portainer", {"sha256": "c" * 64}, card)
        raise cert_pin.CertificateUntrusted("portainer", {"sha256": "c" * 64}, new)
    monkeypatch.setattr(PortainerApp, "_answers", answers)
    result = app(trusted_cert=new).restore_from_file(make_backup(tmp_path / "b.tar.gz"), setup_token=SETUP,
                                                    card_key=TOKEN, card_cert=card)
    assert tried == ["card", "new"] and result["certificate"] == "untrusted" and result["back"] is True
    assert "certificate Backuparr doesn't trust" in restore_actions.restore_message("portainer", result)


def _answers_only_with(trusted):
    """PortainerApp._answers as a Portainer that answers only over the session
    pinned to the certificate trusted, and refuses any other."""
    def answers(self, session):
        if session.adapters["https://"].trusted is not trusted:
            raise cert_pin.CertificateUntrusted("portainer", {"sha256": "c" * 64}, None)
        return "2.45.5"
    return answers


def _token_checks(monkeypatch):
    """Each /api/users/me the driver sends, with the token and the pin."""
    sent, real = [], PortainerApp._request

    def request(self, method, path, key=None, session=None, **kwargs):
        if path == "/api/users/me":
            sent.append((key, (session or self.session).adapters["https://"].trusted))
            return type("Answer", (), {"status_code": 200})()
        return real(self, method, path, key=key, session=session, **kwargs)
    monkeypatch.setattr(PortainerApp, "_request", request)
    return sent


CARD_CERT = {"sha256": "a" * 64, "subject": "card", "not_after": "2031-01-01"}
NEW_CERT = {"sha256": "b" * 64, "subject": "new", "not_after": "2031-01-01"}


def test_a_portainer_that_kept_its_own_certificate_says_so_and_gets_no_card_token(fresh, tmp_path, monkeypatch):
    """#283's review: started with --sslcert, Portainer keeps the certificate
    trusted for this restore. The card's token never goes over it, and the
    restore says to trust it in Settings, as the next backup would fail."""
    monkeypatch.setattr(PortainerApp, "_answers", _answers_only_with(NEW_CERT))
    sent = _token_checks(monkeypatch)
    result = app(trusted_cert=NEW_CERT).restore_from_file(make_backup(tmp_path / "b.tar.gz"), setup_token=SETUP,
                                                         card_key=TOKEN, card_cert=CARD_CERT)
    assert result["back"] is True and result["certificate"] == "kept" and result["key_ok"] is None
    assert sent == []
    done = restore_actions.restore_message("portainer", result)
    assert done.endswith("kept the certificate it was started with, which the card doesn't trust - trust it in "
                         "Settings, then run Test connection")


def test_the_cards_token_is_checked_over_the_cards_certificate(fresh, tmp_path, monkeypatch):
    monkeypatch.setattr(PortainerApp, "_answers", _answers_only_with(CARD_CERT))
    sent = _token_checks(monkeypatch)
    result = app(trusted_cert=NEW_CERT).restore_from_file(make_backup(tmp_path / "b.tar.gz"), setup_token=SETUP,
                                                         card_key=TOKEN, card_cert=CARD_CERT)
    assert result["certificate"] is None and result["key_ok"] is True
    assert sent == [(TOKEN, CARD_CERT)]


def test_at_another_url_a_token_given_for_the_restore_is_checked_over_its_certificate(fresh, tmp_path, monkeypatch):
    monkeypatch.setattr(PortainerApp, "_answers", _answers_only_with(NEW_CERT))
    sent = _token_checks(monkeypatch)
    result = app(key="one-off", trusted_cert=NEW_CERT).restore_from_file(
        make_backup(tmp_path / "b.tar.gz"), setup_token=SETUP, card_cert=CARD_CERT)
    assert result["certificate"] is None and result["key_ok"] is True
    assert sent[-1] == ("one-off", NEW_CERT)


def test_the_finished_messages():
    done = lambda result: restore_actions.restore_message("portainer", result)  # noqa: E731
    assert done({"back": True, "version": "2.45.5", "key_ok": True}) == \
        "portainer restore complete, Portainer 2.45.5 restarted with the restored data"
    assert "the access token doesn't work with the restored data" in done({"back": True, "version": "2.45.5",
                                                                           "key_ok": False})


# Settings ---------------------------------------------------------------------

def test_portainer_is_set_up_like_its_decisions_say():
    meta = app_meta("portainer")
    assert always_encrypted("portainer") and meta["pins_certificate"] and meta["restore_trusts_certificate"]
    assert restore_supported("portainer") and "portainer" in restore_actions.RESTORES
    assert meta["manual_restore"]["alongside_restore"] is True
    assert meta["restore_warning"] == {"lead": "Restore within 5 minutes of starting the new Portainer.", "text": ""}
    assert [f["name"] for f in meta["restore_fields"]] == ["setup_token"]
    assert "portainer" in restore_version.RECORDED_ONLY
    assert meta["multi_instance"] and meta["key_label"] == "Access token"


# Web UI -----------------------------------------------------------------------

def _save(authed_client, **extra):
    apps = {"portainer": {"enabled": True, "url": "https://portainer:9443", "api_key": TOKEN, **extra}}
    assert authed_client.post("/api/config", json={"apps": apps}).status_code == 200


def test_restore_to_a_different_target_needs_no_token(authed_client, monkeypatch):
    _save(authed_client, backup_password=PASSWORD)
    from webui import backups as webui_backups
    seen = {}
    monkeypatch.setattr(webui_backups, "_start_restore_run",
                        lambda app_id, root, app_cfg, data, *args: seen.update(app_cfg=app_cfg, data=data) or True)
    answer = authed_client.post("/api/restore/local/portainer", json={
        "confirm": True, "file": "portainer_20261216_030000.tar.gz.enc",
        "override": {"url": "https://new-portainer:9443"}, "restore_fields": {"setup_token": SETUP}})
    assert answer.status_code == 200, answer.get_json()
    cfg = seen["app_cfg"]
    # Neither the card's token nor its backup password goes to another URL.
    assert cfg["url"] == "https://new-portainer:9443" and not cfg["api_key"] and not cfg["backup_password"]
    # The run gets the setup token as checked here.
    assert seen["data"]["restore_fields"] == {"setup_token": SETUP}


def test_a_setup_token_pasted_with_spaces_works():
    seen = []
    app = SimpleNamespace(restore_from_file=lambda path, setup_token, **kwargs: seen.append(setup_token) or {"back": True, "key_ok": True, "certificate": None})
    for typed in (f" {SETUP} ", None):
        restore_actions.RESTORES["portainer"].run(app, "", "b.tar.gz", {"restore_fields": {"setup_token": typed} if typed else {}, "app_cfg": {}})
    assert seen == [SETUP, None]


def test_restore_fields_are_only_the_apps_own(authed_client, monkeypatch):
    _save(authed_client)
    from webui import backups as webui_backups
    monkeypatch.setattr(webui_backups, "_start_restore_run", lambda *args: True)
    for fields in ({"api_key": "x"}, {"setup_token": 5}, "token"):
        answer = authed_client.post("/api/restore/local/portainer", json={
            "confirm": True, "file": "portainer_20261216_030000.tar.gz.enc", "restore_fields": fields})
        assert answer.status_code == 400, fields


def test_a_certificate_for_one_restore_is_used_for_it_and_never_saved(authed_client, monkeypatch, isolated_webui):
    card = {"sha256": "a" * 64, "subject": "card", "not_after": "2031-01-01T00:00:00+00:00"}
    new = {"sha256": "b" * 64, "subject": "new", "not_after": "2031-01-01T00:00:00+00:00"}
    _save(authed_client, trusted_cert=card)
    from webui import backups as webui_backups
    seen = {}
    monkeypatch.setattr(webui_backups, "_start_restore_run",
                        lambda app_id, root, app_cfg, *args: seen.update(app_cfg) or True)
    answer = authed_client.post("/api/restore/local/portainer", json={
        "confirm": True, "file": "portainer_20261216_030000.tar.gz.enc", "restore_cert": new})
    assert answer.status_code == 200, answer.get_json()
    assert seen["trusted_cert"] == new and seen["card_trusted_cert"] == card
    from core.config_store import load_config
    assert load_config()["apps"]["portainer"]["trusted_cert"] == card
    bad = authed_client.post("/api/restore/local/portainer", json={
        "confirm": True, "file": "portainer_20261216_030000.tar.gz.enc", "restore_cert": {"sha256": "nope"}})
    assert bad.status_code == 400


def test_other_apps_take_no_certificate_for_one_restore(authed_client):
    apps = {"mealie": {"enabled": True, "url": "https://mealie:9000", "api_key": "k"}}
    assert authed_client.post("/api/config", json={"apps": apps}).status_code == 200
    answer = authed_client.post("/api/restore/local/mealie", json={
        "confirm": True, "file": "mealie_20261216_030000.zip.enc",
        "restore_cert": {"sha256": "b" * 64, "subject": "new", "not_after": "2031"}})
    assert answer.status_code == 400 and "trusted on its card" in answer.get_json()["error"]


@pytest.mark.version_check
def test_the_check_shows_a_new_installs_certificate(authed_client, monkeypatch):
    _save(authed_client)
    presented = {"sha256": "c" * 64, "subject": "localhost", "issuer": "localhost",
                 "not_after": "2031-12-16T06:03:00+00:00", "self_signed": True}

    def untrusted(self):
        raise cert_pin.CertificateUntrusted("portainer", presented, None)
    monkeypatch.setattr(PortainerApp, "_status", lambda self, session=None: untrusted(self))
    from backups import manifest
    manifest.record("portainer", "portainer_20261216_030000.tar.gz.enc", ["local"], app_version="2.45.5", sha256="x",
                    size=1, backuparr_version="3.5.0")
    answer = authed_client.post("/api/restore/local/portainer/check",
                                json={"file": "portainer_20261216_030000.tar.gz.enc"}).get_json()
    assert answer["status"] == "certificate" and answer["certificate"] == presented
    assert "trust it for this restore" in answer["message"]


@pytest.mark.version_check
def test_an_unrecorded_backup_points_to_manual_restore(authed_client):
    _save(authed_client)
    answer = authed_client.post("/api/restore/local/portainer/check",
                                json={"file": "portainer_20261216_030000.tar.gz.enc"}).get_json()
    assert answer == {"status": "refused", "message": "this backup wasn't recorded when Backuparr made it, so Backuparr "
                                                      "doesn't restore it: use Manual restore below."}


@pytest.mark.version_check
def test_the_check_passes_on_notices_from_the_record(authed_client, monkeypatch):
    _save(authed_client)
    monkeypatch.setattr(PortainerApp, "_status", lambda self, session=None: "2.45.5")
    monkeypatch.setattr(PortainerApp, "check_restore_target", lambda self: None)
    from backups import manifest
    manifest.record("portainer", "portainer_20261216_030000.tar.gz.enc", ["local"], app_version="2.45.5", sha256="x",
                    size=1, backuparr_version="3.5.0", details={"encrypted_database": True})
    answer = authed_client.post("/api/restore/local/portainer/check",
                                json={"file": "portainer_20261216_030000.tar.gz.enc"}).get_json()
    assert answer["status"] == "match" and answer["notices"] == [
        "This backup's database is encrypted: start the new Portainer with the same secret before restoring."]


def test_the_sessions_after_the_restart_get_the_proxy_headers(fresh, tmp_path, monkeypatch):
    # #293's review: a proxy in front of Portainer that wants the Service
    # Authentication headers on every request, the polls after the restart too.
    monkeypatch.setattr(portainer, "BACK_UP_S", 5)  # real seconds: without the headers it never comes back
    handle = FakePortainer.handle
    monkeypatch.setattr(FakePortainer, "handle", lambda self, request: (
        (401, {"message": "proxy login"}) if request.headers.get("X-Proxy") != "pass" else handle(self, request)))
    restorer = backup.build_app("portainer", {"url": URL, "api_key": TOKEN,
                                              "request_headers": [{"name": "X-Proxy", "value": "pass"}]})
    result = restorer.restore_from_file(make_backup(tmp_path / "b.tar.gz"), setup_token=SETUP, card_key=TOKEN)
    assert result["back"] is True and result["key_ok"] is True
    assert all(request.headers.get("X-Proxy") == "pass" for request in fresh.sent)
