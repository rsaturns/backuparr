"""TrueNAS (#293): the driver against a fake TrueNAS that answers the way
25.10.9 did in the lab (middleware at 7fa2943ff6de): /api/versions and
/api/boot_id without a sign-in, JSON-RPC on /api/v25.10.0, the export
through core.download's single-use link, the restore through /_upload with
a single-use token, then a reboot with a new boot id, sign-ins that get no
answer while it starts, and the restored configuration's own keys after."""
import http.client
import io
import json
import logging
import os
import re
import tarfile

import pytest
import requests
import websocket
from truenas_backup import make_backup

from apps import base, cert_pin, truenas
from apps.truenas import TrueNASApp, TrueNASError, check_backup
from backups import archive_check, backup, restore_actions, restore_version
from core.config_store import MULTI_INSTANCE_APPS, always_encrypted, app_meta, restore_supported

URL = "https://truenas.lan"
USER = "backuparr"
KEY = "3-" + "k" * 64
LATER_KEY = "4-" + "l" * 64
CARD_CERT = {"sha256": "a" * 64, "subject": "localhost", "not_after": "2028-01-17T16:56:06+00:00"}
NEW_CERT = {"sha256": "b" * 64, "subject": "localhost", "not_after": "2028-02-01T00:00:00+00:00"}


class Clock:
    """Stands in for time.monotonic/sleep: waits pass at once."""

    def __init__(self):
        self.now = 1000.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class FakeWS:
    def __init__(self, nas):
        self.nas = nas
        self.queue = []
        self.closed = False
        self.timeout = None
        self.user = None
        self.pings = 0

    def settimeout(self, timeout):
        self.timeout = timeout

    def send(self, text):
        message = json.loads(text)
        assert message["jsonrpc"] == "2.0" and isinstance(message["params"], list)
        self.nas.calls.append((message["method"], message["params"]))
        answer = self.nas.rpc(self, message["method"], message["params"])
        if answer is None:
            return  # no answer: TrueNAS still starting
        kind, value = answer
        if kind == "result":
            self.queue.append({"jsonrpc": "2.0", "id": message["id"], "result": value})
        else:
            errname, reason = value
            self.queue.append({"jsonrpc": "2.0", "id": message["id"], "error": {
                "code": -32001, "message": "Method call error",
                "data": {"error": 13, "errname": errname, "reason": reason, "trace": {"formatted": "/tmp/tmpabc"}}}})

    def recv(self):
        if self.queue:
            return json.dumps(self.queue.pop(0))
        if self.closed:
            raise websocket.WebSocketConnectionClosedException("closed")
        self.nas.clock.sleep(self.timeout or 1)
        raise websocket.WebSocketTimeoutException("timed out")

    def ping(self):
        self.pings += 1

    def close(self, timeout=None):
        self.closed = True


class FakeSocket:
    def close(self):
        pass


class _Raw(io.BytesIO):
    def __init__(self, content):
        super().__init__(content)
        self._original_response = type("Original", (), {"msg": http.client.HTTPMessage()})()


class FakeTrueNAS:
    def __init__(self, clock, tar):
        self.clock = clock
        self.version = "TrueNAS-25.10.9"
        self.api_versions = ["v25.04.0", "v25.04.1", "v25.04.2", "v25.10.0", "v25.10.1", "v25.10.2", "v25.10.3",
                             "v25.10.4", "v25.10.5"]
        self.keys = {(USER, KEY)}
        self.roles = {"$set": ["FULL_ADMIN"]}
        self.login_answer = None  # e.g. "EXPIRED", "REDIRECT", or ("EOPNOTSUPP", reason)
        self.tar = tar
        self.boot_id = "d4f166c2-4d07-4ce1-b8e3-c29aa8a2e875"
        self.presented = CARD_CERT  # the certificate it serves
        self.calls = []
        self.http = []
        self.sockets = 0
        self.jobs = {}
        self.links = {}
        self.tokens = set()
        self.download_status = 200
        self.download_link = None  # another link core.download answers
        self.upload_status = 200
        self.job_result = "SUCCESS"
        self.uploaded = None
        # The reboot after a restore: boot id polls answering the old id,
        # then ones that fail, then sign-ins that get no answer.
        self.down_polls = 2
        self.old_id_polls = 1
        self.starting_logins = 2
        self.never_back = False
        self.keys_after = {(USER, KEY)}  # the restored configuration's keys
        self.cert_after = CARD_CERT
        self.rebooting = False
        self.rebooted = False

    # -------------------------------------------------------- websocket --
    def connect(self):
        if self.rebooting:
            raise ConnectionRefusedError("down")
        self.sockets += 1
        return FakeWS(self)

    def rpc(self, ws, method, params):
        if method == "auth.login_ex":
            data = params[0]
            assert data["mechanism"] == "API_KEY_PLAIN"
            if self.rebooted and self.starting_logins:
                self.starting_logins -= 1
                return None
            if isinstance(self.login_answer, tuple):
                return "error", self.login_answer
            if self.login_answer:
                return "result", {"response_type": self.login_answer}
            if (data["username"], data["api_key"]) in self.keys:
                ws.user = data["username"]
                return "result", {"response_type": "SUCCESS", "user_info": None}
            return "result", {"response_type": "AUTH_ERR"}
        if ws.user is None:
            return "error", ("ENOTAUTHENTICATED", "Not authenticated")
        if method == "system.version":
            return "result", self.version
        if method == "auth.me":
            return "result", {"pw_name": ws.user, "privilege": {"roles": self.roles, "web_shell": True}}
        if method == "auth.generate_token":
            assert params == [300, {}, True, True]
            token = f"token-{len(self.tokens)}"
            self.tokens.add(token)
            return "result", token
        if method == "core.download":
            job_id = 100 + len(self.jobs)
            self.jobs[job_id] = {"method": params[0], "args": params[1], "state": "RUNNING"}
            link = self.download_link or f"/_download/{job_id}?auth_token=secret-{job_id}"
            self.links[link] = job_id
            return "result", [job_id, link]
        if method == "core.get_jobs":
            (field, op, job_id), = params[0]
            assert (field, op) == ("id", "=")
            job = self.jobs.get(job_id)
            return "result", [{"id": job_id, "state": job["state"], "error": "trace /tmp/x"}] if job else []
        return "error", ("EINVAL", f"no {method}")

    # ------------------------------------------------------------ http --
    def handle(self, request):
        self.http.append(request)
        path = request.path_url.split("?")[0]
        if path == "/api/versions":
            return 200, self.api_versions
        if path == "/api/boot_id":
            if self.rebooting:
                if self.old_id_polls:  # the 10 s before it goes down
                    self.old_id_polls -= 1
                    return 200, self.boot_id
                # Down, then back with the restored configuration's keys and certificate.
                self.keys, self.presented = self.keys_after, self.cert_after
                if self.never_back or self.down_polls:
                    self.down_polls -= 1
                    raise requests.ConnectionError("down")
                self.rebooting, self.rebooted = False, True
                self.boot_id = "d63aab4c-775b-49fb-9c19-dc7e5340c3c4"
            return 200, self.boot_id
        if path.startswith("/_download/"):
            job_id = self.links.pop(request.path_url, None)
            if job_id is None:
                return 401, b""
            self.jobs[job_id]["state"] = "SUCCESS" if self.download_status == 200 else "FAILED"
            return self.download_status, self.tar if self.download_status == 200 else b"[EFAULT] trace"
        if path == "/_upload":
            return self._upload(request)
        return 404, b"404: Not Found"

    def _upload(self, request):
        auth = request.headers.get("Authorization", "")
        assert KEY not in auth and not auth.startswith("Bearer")
        token = auth.removeprefix("Token ")
        if token not in self.tokens:
            return 403, b"Invalid token"
        self.tokens.discard(token)  # single-use
        body = request.body if isinstance(request.body, bytes) else request.body.read()
        boundary = re.search(r"boundary=([^;]+)", request.headers["Content-Type"]).group(1).encode()
        parts = [p for p in body.split(b"--" + boundary) if p.strip() not in (b"", b"--")]
        names = [re.search(rb'name="([^"]+)"', p).group(1) for p in parts]
        assert names == [b"data", b"file"]
        assert json.loads(parts[0].split(b"\r\n\r\n", 1)[1].rstrip(b"\r\n")) == {"method": "config.upload",
                                                                               "params": []}
        self.uploaded = parts[1].split(b"\r\n\r\n", 1)[1][:-2]
        if self.upload_status != 200:
            return self.upload_status, b"nope"
        job_id = 100 + len(self.jobs)
        self.jobs[job_id] = {"method": "config.upload", "state": self.job_result}
        if self.job_result == "SUCCESS":
            self.rebooting = True
        return 200, {"job_id": job_id}


def _presented_check(nas, trusted):
    """The rules cert_pin applies, against the certificate the fake serves."""
    if trusted and trusted["sha256"] == nas.presented["sha256"]:
        return
    raise cert_pin.CertificateUntrusted("truenas", dict(nas.presented), trusted)


@pytest.fixture
def nas(monkeypatch, tmp_path):
    clock = Clock()
    fake = FakeTrueNAS(clock, open(make_backup(tmp_path / "made.tar"), "rb").read())

    def send(adapter, request, **kwargs):
        trusted = getattr(adapter, "_sha256", None)
        if trusted is not None and trusted != fake.presented["sha256"]:
            raise requests.exceptions.SSLError("Fingerprints did not match")
        if trusted is None:
            raise requests.exceptions.SSLError("CERTIFICATE_VERIFY_FAILED")
        status, body = fake.handle(request)
        res = requests.Response()
        res.request, res.url, res.status_code = request, request.url, status
        res.raw = _Raw(body if isinstance(body, bytes) else json.dumps(body).encode())
        res.headers["Content-Type"] = "application/json"
        return res

    def connect_socket(url, app, trusted=None, timeout=10):
        assert url == URL and app == "truenas"
        if fake.rebooting:
            raise ConnectionRefusedError("down")
        _presented_check(fake, trusted)
        return FakeSocket()

    def create_connection(url, **options):
        assert url == "wss://truenas.lan/api/v25.10.0"
        assert options["redirect_limit"] == 0 and isinstance(options["socket"], FakeSocket)
        fake.ws_options = options
        return fake.connect()

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    monkeypatch.setattr(cert_pin.PinnedAdapter, "_presented", lambda self, url: dict(fake.presented))
    monkeypatch.setattr(cert_pin, "connect_socket", connect_socket)
    monkeypatch.setattr(truenas.websocket, "create_connection", create_connection)
    monkeypatch.setattr(truenas.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(base.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(base.time, "sleep", clock.sleep)
    return fake


def make(**options):
    return TrueNASApp(options.pop("url", URL), options.pop("api_key", KEY), username=options.pop("username", USER),
                      trusted_cert=options.pop("trusted_cert", CARD_CERT), **options)


def rpc_calls(nas, method=None):
    return [c for c in nas.calls if method is None or c[0] == method]


# The card -------------------------------------------------------------------

def test_the_card_is_an_always_encrypted_pinned_https_only_server_app():
    meta = app_meta("truenas")
    assert always_encrypted("truenas") and meta["pins_certificate"] and meta["https_only"]
    assert meta["restore_trusts_certificate"] and "restore_without_key" not in meta
    assert "truenas" in MULTI_INSTANCE_APPS and meta["multi_instance"]
    assert [f["name"] for f in meta["extra_fields"]] == ["username"] and meta["extra_fields"][0]["required"]
    # Backuparr's restore and TrueNAS's own Upload File, side by side.
    assert meta["manual_restore"]["alongside_restore"] and restore_supported("truenas")
    assert restore_version.recorded_only("truenas")
    assert "truenas" in restore_actions.RESTORES and backup.DRIVERS["truenas"] is TrueNASApp


def test_build_app_passes_the_username_and_the_trusted_certificate():
    app = backup.build_app("truenas-office", {"url": URL, "api_key": KEY, "username": USER,
                                              "trusted_cert": CARD_CERT})
    assert isinstance(app, TrueNASApp) and app.username == USER and app.trusted_cert == CARD_CERT


def test_service_authentication_headers_go_on_the_websocket_too(nas):
    app = backup.build_app("truenas", {"url": URL, "api_key": KEY, "username": USER, "trusted_cert": CARD_CERT,
                                       "request_headers": [{"name": "X-Proxy", "value": "pass"}]})
    app.test_connection()
    assert "X-Proxy: pass" in nas.ws_options["header"]


# Signing in -----------------------------------------------------------------

def test_an_http_address_is_refused_before_anything_is_sent(nas):
    with pytest.raises(TrueNASError, match="https://.*revokes an API key sent over plain HTTP") as exc:
        make(url="http://truenas.lan").test_connection()
    assert exc.value.refusal and nas.http == [] and nas.sockets == 0


def test_test_connection_checks_the_api_signs_in_and_checks_full_admin(nas):
    message = make().test_connection()
    assert message == ("truenas 25.10.9 reachable, signed in as backuparr, who has the Full Admin role to export its "
                       "configuration")
    assert [r.path_url for r in nas.http] == ["/api/versions"]
    assert [c[0] for c in nas.calls] == ["auth.login_ex", "system.version", "auth.me"]
    assert rpc_calls(nas, "auth.login_ex")[0][1] == [{"mechanism": "API_KEY_PLAIN", "username": USER, "api_key": KEY}]


def test_a_list_of_roles_counts_too(nas):
    nas.roles = ["READONLY_ADMIN", "FULL_ADMIN"]
    assert make().test_connection().startswith("truenas 25.10.9 reachable")


def test_a_read_only_administrator_is_refused_naming_full_admin(nas):
    nas.roles = {"$set": ["READONLY_ADMIN"]}
    with pytest.raises(TrueNASError, match="needs the Full Admin role.*read-only administrator can't") as exc:
        make().test_connection()
    assert exc.value.refusal


@pytest.mark.parametrize("versions, message", [
    (["v25.04.0", "v25.04.1", "v25.04.2"], "too old - update it to 25.10 or newer"),
    (["v27.0.0", "v28.0.0"], r"no longer offers the API Backuparr uses \(v25.10.0\) - update Backuparr"),
])
def test_the_api_versions_say_whether_truenas_is_too_old_or_too_new(nas, versions, message):
    nas.api_versions = versions
    with pytest.raises(TrueNASError, match=message) as exc:
        make().test_connection()
    assert exc.value.refusal and nas.sockets == 0  # before any sign-in


def test_no_api_versions_route_is_truenas_24_10_or_older_or_not_truenas(nas, monkeypatch):
    handle = FakeTrueNAS.handle
    monkeypatch.setattr(FakeTrueNAS, "handle", lambda self, request: (404, b"<html>")
                        if request.path_url == "/api/versions" else handle(self, request))
    with pytest.raises(TrueNASError, match="no TrueNAS 25.10 or newer at this URL.*24.10 and older"):
        make().test_connection()
    assert nas.sockets == 0


def test_a_refused_key_is_never_retried(nas):
    with pytest.raises(TrueNASError, match="refused the API key - check the username and the key"):
        make(api_key=LATER_KEY).test_connection()
    assert len(rpc_calls(nas, "auth.login_ex")) == 1


def test_an_expired_or_revoked_key_says_so_and_why_it_can_happen(nas):
    nas.login_answer = "EXPIRED"
    with pytest.raises(TrueNASError, match="expired or been revoked - TrueNAS revokes a key sent over plain HTTP, "
                                           "also by a reverse proxy"):
        make().test_connection()
    assert len(rpc_calls(nas, "auth.login_ex")) == 1


def test_an_ha_standby_and_a_security_level_without_keys_are_refused(nas):
    nas.login_answer = "REDIRECT"
    with pytest.raises(TrueNASError, match="standby controller of a TrueNAS HA pair") as exc:
        make().test_connection()
    assert exc.value.refusal
    nas.login_answer = ("EOPNOTSUPP", "API_KEY_PLAIN: authentication mechanism is not supported")
    with pytest.raises(TrueNASError, match="STIG security mode allows no API key sign-ins") as exc:
        make().test_connection()
    assert exc.value.refusal


def test_an_untrusted_certificate_is_shown_and_nothing_is_sent(nas):
    nas.presented = NEW_CERT
    with pytest.raises(cert_pin.CertificateUntrusted) as exc:
        make(trusted_cert=None).test_connection()
    assert "TrueNAS's certificate isn't trusted" in str(exc.value)
    assert exc.value.certificate["sha256"] == NEW_CERT["sha256"] and nas.calls == []


def test_a_missing_username_is_asked_for_before_anything_is_sent(nas):
    with pytest.raises(TrueNASError, match="enter the username"):
        make(username="").test_connection()
    assert nas.http == []


# Backup ---------------------------------------------------------------------

def test_backup_downloads_the_export_with_the_secret_seed_and_ssh_keys(nas, tmp_path):
    app = make()
    path = app.backup(str(tmp_path / "out"))
    assert os.path.basename(path) == "truenas-config.tar" and open(path, "rb").read() == nas.tar
    assert rpc_calls(nas, "core.download")[0][1] == [
        "config.save", [{"secretseed": True, "root_authorized_keys": True}], "truenas-config.tar", False]
    # The link was fetched once, and the job then checked.
    assert [r.path_url for r in nas.http] == ["/api/versions", "/_download/100?auth_token=secret-100"]
    assert rpc_calls(nas, "core.get_jobs")
    assert app.app_version() == "25.10.9"
    assert len(rpc_calls(nas, "auth.login_ex")) == 1  # the version came from the backup's own session
    assert backup.archive_suffix(path) == ".tar"


def test_a_failed_export_names_truenas_log_without_its_trace_or_the_link(nas, tmp_path):
    nas.download_status = 422
    with pytest.raises(TrueNASError) as exc:
        make().backup(str(tmp_path))
    assert "couldn't make the configuration backup - see TrueNAS's middleware log" in str(exc.value)
    assert "secret-" not in str(exc.value) and "trace" not in str(exc.value)


def test_a_download_link_to_anywhere_else_is_never_fetched(nas, tmp_path):
    nas.download_link = "https://elsewhere.example/_download/100?auth_token=x"
    with pytest.raises(TrueNASError, match="unexpected download link"):
        make().backup(str(tmp_path))
    assert [r.path_url for r in nas.http] == ["/api/versions"]


def test_a_download_error_never_carries_the_link(nas, tmp_path, monkeypatch):
    def broken(self, *args, **kwargs):
        raise requests.ConnectionError(f"HTTPSConnectionPool: {args[0] if args else ''} auth_token=secret-100")
    monkeypatch.setattr(truenas.SameHostSession, "get", broken)
    monkeypatch.setattr(TrueNASApp, "_check_api", lambda self: None)
    with pytest.raises(TrueNASError) as exc:
        make().backup(str(tmp_path))
    assert str(exc.value) == "truenas: the backup's download failed (ConnectionError) - back up again"


def test_an_export_over_what_truenas_takes_back_is_refused(nas, tmp_path):
    nas.tar = b"\0" * (truenas.MAX_UPLOAD + 1)
    with pytest.raises(TrueNASError, match="over the 10 MB TrueNAS takes back"):
        make().backup(str(tmp_path))


# The backup file ------------------------------------------------------------

def test_check_backup_takes_25_10s_and_27s_tar(tmp_path):
    assert check_backup(make_backup(tmp_path / "a.tar")) == [
        "freenas-v1.db", "pwenc_secret", "truenas_admin_authorized_keys", "root_authorized_keys"]
    assert "snmp_engine_id" in check_backup(make_backup(tmp_path / "b.tar", snmp=True))
    # Without SSH keys: just the database and the seed.
    assert check_backup(make_backup(tmp_path / "c.tar", members={"truenas_admin_authorized_keys": None,
                                                                 "root_authorized_keys": None})) == [
        "freenas-v1.db", "pwenc_secret"]


@pytest.mark.parametrize("members, message", [
    ({"pwenc_secret": None}, "pwenc_secret is missing"),
    ({"freenas-v1.db": None}, "freenas-v1.db is missing"),
    ({"pwenc_secret": b""}, "pwenc_secret in it is empty"),
    ({"freenas-v1.db": b"not a database at all"}, "isn't a TrueNAS database"),
    ({"other.db": b"SQLite format 3\x00"}, "holds other.db, which a TrueNAS configuration backup never does"),
])
def test_check_backup_refuses_what_truenas_would_not_restore(tmp_path, members, message):
    with pytest.raises(TrueNASError, match=message):
        check_backup(make_backup(tmp_path / "x.tar", members=members))


def test_check_backup_refuses_a_tar_cut_short_even_at_a_member_edge(tmp_path):
    path = make_backup(tmp_path / "x.tar")
    with tarfile.open(path) as tar:
        last = tar.getmembers()[-1]
    data = open(path, "rb").read()
    cut = tmp_path / "cut.tar"
    cut.write_bytes(data[:last.offset])  # the last member and the end marker gone
    with pytest.raises(TrueNASError, match="cut short"):
        check_backup(str(cut))
    cut.write_bytes(data[:len(data) // 2])
    with pytest.raises(TrueNASError, match="damaged|cut short"):
        check_backup(str(cut))


def test_check_backup_refuses_one_over_10_mb(tmp_path):
    path = tmp_path / "big.tar"
    path.write_bytes(b"\0" * (truenas.MAX_UPLOAD + 1))
    with pytest.raises(TrueNASError, match="over the 10 MB TrueNAS takes back"):
        check_backup(str(path))


@pytest.mark.archive_check
def test_the_archive_check_runs_sqlites_quick_check_on_the_database(tmp_path):
    archive_check.check("truenas-office", make_backup(tmp_path / "truenas_20261216_030000.tar"), own_file=True)
    damaged = bytearray(open(make_backup(tmp_path / "a.tar"), "rb").read())
    start = damaged.index(b"SQLite format 3\x00")
    damaged[start + 4096:start + 8192] = b"\xff" * 4096  # a page of the database
    (tmp_path / "truenas_20261216_030001.tar").write_bytes(bytes(damaged))
    with pytest.raises(archive_check.ArchiveCheckError):
        archive_check.check("truenas", str(tmp_path / "truenas_20261216_030001.tar"), own_file=True)


# Restore --------------------------------------------------------------------

def test_restore_uploads_with_a_one_time_token_and_waits_for_the_reboot(nas, tmp_path, caplog):
    caplog.set_level(logging.INFO)
    backup_file = make_backup(tmp_path / "b.tar")
    result = make().restore_from_file(backup_file, expected_version="25.10.9", card_key=KEY, card_username=USER,
                                      card_cert=CARD_CERT)
    assert result == {"back": True, "version": "25.10.9", "key_ok": True, "certificate": None}
    assert nas.uploaded == open(backup_file, "rb").read()
    upload = next(r for r in nas.http if r.path_url == "/_upload")
    assert upload.headers["Authorization"] == "Token token-0"
    # The API key never went in an HTTP request.
    assert all(KEY not in json.dumps(dict(r.headers)) for r in nas.http)
    assert "TrueNAS accepted the backup and reboots with it" in caplog.text
    assert "the API key in Settings works" in caplog.text


def test_restore_refuses_when_the_version_changed_since_the_check(nas, tmp_path):
    nas.version = "TrueNAS-25.10.8"
    with pytest.raises(TrueNASError, match="TrueNAS 25.10.8 is installed now and this backup is from 25.10.9"):
        make().restore_from_file(make_backup(tmp_path / "b.tar"), expected_version="25.10.9", card_key=KEY)
    assert nas.uploaded is None


def test_restore_refuses_a_damaged_backup_before_signing_in(nas, tmp_path):
    with pytest.raises(TrueNASError, match="pwenc_secret is missing"):
        make().restore_from_file(make_backup(tmp_path / "b.tar", members={"pwenc_secret": None}), card_key=KEY)
    assert nas.calls == [] and nas.http == []


def test_a_backup_truenas_refuses_changes_nothing_and_never_shows_its_trace(nas, tmp_path):
    nas.job_result = "FAILED"
    with pytest.raises(TrueNASError) as exc:
        make().restore_from_file(make_backup(tmp_path / "b.tar"), card_key=KEY)
    assert str(exc.value) == ("truenas: TrueNAS refused the backup, so nothing changed and it didn't reboot - see "
                              "TrueNAS's middleware log (/var/log/middlewared.log)")


def test_a_refused_upload_token_restores_nothing(nas, tmp_path, monkeypatch):
    rpc = FakeTrueNAS.rpc
    monkeypatch.setattr(FakeTrueNAS, "rpc", lambda self, ws, method, params: (
        ("result", "not-the-token") if method == "auth.generate_token" else rpc(self, ws, method, params)))
    with pytest.raises(TrueNASError, match="refused the upload's one-time token, so nothing was restored"):
        make().restore_from_file(make_backup(tmp_path / "b.tar"), card_key=KEY)


def test_after_the_reboot_sign_ins_without_an_answer_are_tried_until_it_answers(nas, tmp_path):
    nas.starting_logins = 5
    result = make().restore_from_file(make_backup(tmp_path / "b.tar"), card_key=KEY, card_username=USER,
                                      card_cert=CARD_CERT)
    assert result["key_ok"] is True
    after = rpc_calls(nas, "auth.login_ex")[1:]
    assert len(after) == 6 and all(c[1][0]["api_key"] == KEY for c in after)


def test_a_card_key_the_restored_configuration_lacks_is_refused_once(nas, tmp_path, caplog):
    nas.keys_after = {(USER, LATER_KEY)}
    result = make().restore_from_file(make_backup(tmp_path / "b.tar"), card_key=KEY, card_username=USER,
                                      card_cert=CARD_CERT)
    assert result == {"back": True, "version": None, "key_ok": False, "certificate": None}
    # Two attempts got no answer while it started; the answer after that is final.
    assert len(rpc_calls(nas, "auth.login_ex")) == 1 + 3
    assert "isn't in the restored configuration" in caplog.text


def test_restoring_to_another_truenas_never_signs_in_there_afterwards(nas, tmp_path):
    nas.keys = {(USER, LATER_KEY)}  # the other TrueNAS's one-off key
    result = make(api_key=LATER_KEY).restore_from_file(make_backup(tmp_path / "b.tar"), card_key=None,
                                                       card_cert=CARD_CERT)
    assert result == {"back": True, "version": None, "key_ok": None, "certificate": None}
    assert len(rpc_calls(nas, "auth.login_ex")) == 1


def test_a_new_install_trusted_for_one_restore_comes_back_with_the_cards_certificate(nas, tmp_path):
    # TrueNAS reinstalled at the card's address: its own certificate is
    # trusted for this restore and the one-off key signs in; the restored
    # configuration brings back the card's certificate and the card's key.
    nas.presented, nas.keys, nas.cert_after = NEW_CERT, {("truenas_admin", LATER_KEY)}, CARD_CERT
    app = make(api_key=LATER_KEY, username="truenas_admin", trusted_cert=NEW_CERT)
    result = app.restore_from_file(make_backup(tmp_path / "b.tar"), card_key=KEY, card_username=USER,
                                   card_cert=CARD_CERT)
    assert result == {"back": True, "version": "25.10.9", "key_ok": True, "certificate": None}
    assert rpc_calls(nas, "auth.login_ex")[-1][1][0] == {"mechanism": "API_KEY_PLAIN", "username": USER,
                                                         "api_key": KEY}


def test_the_cards_key_never_goes_over_the_certificate_trusted_for_one_restore(nas, tmp_path):
    nas.presented, nas.keys, nas.cert_after = NEW_CERT, {("truenas_admin", LATER_KEY)}, NEW_CERT
    app = make(api_key=LATER_KEY, username="truenas_admin", trusted_cert=NEW_CERT)
    result = app.restore_from_file(make_backup(tmp_path / "b.tar"), card_key=KEY, card_username=USER,
                                   card_cert=CARD_CERT)
    assert result["certificate"] == "kept" and result["key_ok"] is None
    assert all(c[1][0]["api_key"] != KEY for c in rpc_calls(nas, "auth.login_ex"))


def test_back_with_a_certificate_nothing_trusts(nas, tmp_path):
    nas.cert_after = {"sha256": "c" * 64, "subject": "x", "not_after": "2030-01-01T00:00:00+00:00"}
    result = make().restore_from_file(make_backup(tmp_path / "b.tar"), card_key=KEY, card_username=USER,
                                      card_cert=CARD_CERT)
    assert result == {"back": False, "version": None, "key_ok": None, "certificate": "untrusted"}
    assert len(rpc_calls(nas, "auth.login_ex")) == 1


def test_a_truenas_that_never_comes_back_is_reported_after_an_hour(nas, tmp_path):
    nas.never_back = True
    start = nas.clock.now
    result = make().restore_from_file(make_backup(tmp_path / "b.tar"), card_key=KEY, card_username=USER,
                                      card_cert=CARD_CERT)
    assert result == {"back": False, "version": None, "key_ok": None, "certificate": None}
    assert truenas.BACK_UP_S <= nas.clock.now - start <= truenas.BACK_UP_S + 60


def test_the_upload_keeps_the_connection_alive(monkeypatch):
    class Rpc:
        pings = 0

        def ping(self):
            Rpc.pings += 1
    monkeypatch.setattr(truenas, "_KEEPALIVE_S", 0.01)
    with truenas._KeepAlive(Rpc()):
        for _ in range(500):
            if Rpc.pings:
                break
            truenas.threading.Event().wait(0.01)
    assert Rpc.pings >= 1


# The restore's messages -------------------------------------------------------

@pytest.mark.parametrize("result, card_key, message, attention", [
    ({"back": True, "version": "25.10.9", "key_ok": True, "certificate": None}, KEY,
     "truenas restore complete, TrueNAS 25.10.9 rebooted with the restored configuration", False),
    ({"back": True, "version": None, "key_ok": False, "certificate": None}, KEY,
     "truenas restore complete, but the API key in Settings isn't in the restored configuration - make one for an "
     "account with the Full Admin role and enter it in Settings", True),
    ({"back": True, "version": None, "key_ok": None, "certificate": None}, None,
     "truenas restore complete: TrueNAS rebooted with the restored configuration, which has the backup's API keys",
     False),
    ({"back": True, "version": None, "key_ok": None, "certificate": None}, KEY,
     "truenas restore complete and TrueNAS rebooted, but it didn't let Backuparr sign in within 60 minutes - check "
     "it, then run Test connection", True),
    ({"back": False, "version": None, "key_ok": None, "certificate": None}, KEY,
     "truenas restore sent and TrueNAS accepted it, but it didn't come back within 60 minutes - check it", True),
    ({"back": False, "version": None, "key_ok": None, "certificate": "untrusted"}, KEY,
     "truenas restore complete, but TrueNAS came back with a certificate Backuparr doesn't trust - trust it in "
     "Settings, then run Test connection", True),
    ({"back": True, "version": None, "key_ok": None, "certificate": "kept"}, KEY,
     "truenas restore complete, but TrueNAS answered with the certificate trusted for this restore only - trust it "
     "in Settings, then run Test connection", True),
])
def test_the_restores_finished_message(monkeypatch, result, card_key, message, attention):
    seen = {}

    def restore(self, path, **kwargs):
        seen.update(kwargs)
        return dict(result)
    monkeypatch.setattr(TrueNASApp, "restore_from_file", restore)
    app_cfg = {"url": URL, "api_key": KEY, "username": "truenas_admin", "card_username": USER,
               "card_trusted_cert": CARD_CERT}
    out = restore_actions.restore_app("truenas", app_cfg, "/tmp", "/tmp/x.tar", card_key=card_key,
                                      check={"backup_version": "25.10.9"})
    assert seen == {"expected_version": "25.10.9", "card_key": card_key, "card_username": USER,
                    "card_cert": CARD_CERT}
    assert restore_actions.restore_message("truenas", out) == message
    assert out["attention"] is attention
    assert restore_actions.restore_step("truenas") == ("restoring truenas: TrueNAS replaces its configuration with "
                                                       "the backup's and reboots")


# Web UI -----------------------------------------------------------------------

def _save(authed_client, **extra):
    apps = {"truenas": {"enabled": True, "url": URL, "api_key": KEY, "username": USER, "trusted_cert": CARD_CERT,
                        **extra}}
    response = authed_client.post("/api/config", json={"apps": apps})
    assert response.status_code == 200, response.get_json()


def _started(monkeypatch):
    from webui import backups as webui_backups
    seen = {}
    monkeypatch.setattr(webui_backups, "_start_restore_run",
                        lambda app_id, root, app_cfg, data, bazarr_dir, card_key, elsewhere:
                        seen.update(app_cfg=app_cfg, card_key=card_key, elsewhere=elsewhere) or True)
    return seen


def test_a_restore_at_the_cards_address_checks_the_cards_key_and_account_after(authed_client, monkeypatch):
    # TrueNAS reinstalled at the same address: a one-off key and account for
    # the restore, its own certificate trusted for it, the card's after.
    _save(authed_client)
    seen = _started(monkeypatch)
    answer = authed_client.post("/api/restore/local/truenas", json={
        "confirm": True, "file": "truenas_20261216_030000.tar.enc", "restore_cert": NEW_CERT,
        "override": {"url": URL, "api_key": LATER_KEY, "username": "truenas_admin"}})
    assert answer.status_code == 200, answer.get_json()
    cfg = seen["app_cfg"]
    assert (cfg["api_key"], cfg["username"], cfg["trusted_cert"]) == (LATER_KEY, "truenas_admin", NEW_CERT)
    assert (seen["card_key"], cfg["card_username"], cfg["card_trusted_cert"]) == (KEY, USER, CARD_CERT)


@pytest.mark.parametrize("path", ["/api/restore/local/truenas/check", "/api/restore/local/truenas"])
@pytest.mark.parametrize("override", [None, {"url": URL, "api_key": "", "username": "truenas_admin"}])
def test_the_cards_key_never_goes_over_a_certificate_trusted_for_one_restore(authed_client, monkeypatch, path, override):
    # A new install doesn't know that key: sent there, it's only given away.
    _save(authed_client)
    seen = _started(monkeypatch)
    monkeypatch.setattr(TrueNASApp, "_signed_in", lambda self: pytest.fail("signed in"))
    answer = authed_client.post(path, json={"confirm": True, "file": "truenas_20261216_030000.tar.enc",
                                            "restore_cert": NEW_CERT, "override": override})
    assert answer.status_code == 400 and answer.get_json()["error"] == (
        "TrueNAS: enter that install's API key under Restore to a different target - the one in Settings is never sent over "
        "a certificate trusted for one restore only")
    assert seen == {}


@pytest.mark.parametrize("cert, kept", [(CARD_CERT, True), (NEW_CERT, False)])
def test_service_authentication_never_goes_over_a_certificate_trusted_for_one_restore(isolated_webui, cert, kept):
    headers = [{"name": "X-Proxy", "value": "secret"}]
    app_cfg = {"request_headers": headers}
    data = {"restore_cert": cert, "override": {"api_key": "one-off"}}
    assert isolated_webui.backups._restore_certificate("truenas", data, {"trusted_cert": CARD_CERT}, app_cfg) is None
    assert app_cfg["request_headers"] == (headers if kept else [])


def test_the_cards_own_certificate_still_takes_the_cards_key(authed_client, monkeypatch):
    _save(authed_client)
    seen = _started(monkeypatch)
    answer = authed_client.post("/api/restore/local/truenas", json={
        "confirm": True, "file": "truenas_20261216_030000.tar.enc", "restore_cert": CARD_CERT})
    assert answer.status_code == 200 and seen["app_cfg"]["api_key"] == KEY


def test_a_restore_to_another_truenas_takes_nothing_of_the_cards_there(authed_client, monkeypatch):
    _save(authed_client)
    seen = _started(monkeypatch)
    missing = authed_client.post("/api/restore/local/truenas", json={
        "confirm": True, "file": "truenas_20261216_030000.tar.enc", "override": {"url": "https://other.lan"}})
    assert missing.status_code == 400 and "enter the API key for that URL" in missing.get_json()["error"]
    answer = authed_client.post("/api/restore/local/truenas", json={
        "confirm": True, "file": "truenas_20261216_030000.tar.enc",
        "override": {"url": "https://other.lan", "api_key": LATER_KEY, "username": "truenas_admin"}})
    assert answer.status_code == 200, answer.get_json()
    cfg = seen["app_cfg"]
    assert cfg["api_key"] == LATER_KEY and seen["card_key"] is None and cfg["card_username"] is None
    assert seen["elsewhere"] is True


def test_a_connection_lost_after_the_upload_waits_for_the_reboot(nas, tmp_path, monkeypatch, caplog):
    # TrueNAS has the file: losing the connection while it checks it isn't
    # "nothing was restored" - it may still reboot with it.
    rpc = FakeTrueNAS.rpc

    def closing(self, ws, method, params):
        if method == "core.get_jobs" and self.uploaded is not None:
            ws.closed = True
            return None
        return rpc(self, ws, method, params)
    monkeypatch.setattr(FakeTrueNAS, "rpc", closing)
    result = make().restore_from_file(make_backup(tmp_path / "b.tar"), card_key=KEY, card_username=USER,
                                      card_cert=CARD_CERT)
    assert result == {"back": True, "version": "25.10.9", "key_ok": True, "certificate": None}
    assert "closed the connection while it checked the backup" in caplog.text


def test_an_unreachable_truenas_before_the_upload_restores_nothing(nas, tmp_path, monkeypatch):
    handle = FakeTrueNAS.handle

    def down(self, request):
        if request.path_url == "/api/boot_id":
            raise requests.ConnectionError("HTTPSConnectionPool(host='truenas.lan'): /api/boot_id refused")
        return handle(self, request)
    monkeypatch.setattr(FakeTrueNAS, "handle", down)
    with pytest.raises(TrueNASError) as exc:
        make().restore_from_file(make_backup(tmp_path / "b.tar"), card_key=KEY)
    assert str(exc.value) == "truenas: couldn't connect - check the URL and that it's reachable from this container"
    assert nas.uploaded is None


# Review round 1 (#293) ----------------------------------------------------------

def test_the_sessions_after_the_reboot_get_the_proxy_headers(nas, tmp_path, monkeypatch):
    # A proxy in front of TrueNAS that wants the Service Authentication
    # headers on every request: the boot id polls after the reboot too.
    handle = FakeTrueNAS.handle
    monkeypatch.setattr(FakeTrueNAS, "handle", lambda self, request: (
        (401, b"proxy login") if request.headers.get("X-Proxy") != "pass" else handle(self, request)))
    app = backup.build_app("truenas", {"url": URL, "api_key": KEY, "username": USER, "trusted_cert": CARD_CERT,
                                       "request_headers": [{"name": "X-Proxy", "value": "pass"}]})
    result = app.restore_from_file(make_backup(tmp_path / "b.tar"), card_key=KEY, card_username=USER,
                                   card_cert=CARD_CERT)
    assert result == {"back": True, "version": "25.10.9", "key_ok": True, "certificate": None}
    assert all(r.headers.get("X-Proxy") == "pass" for r in nas.http)


def test_a_file_a_newer_truenas_adds_is_kept_and_named(tmp_path, caplog):
    caplog.set_level(logging.INFO)
    names = check_backup(make_backup(tmp_path / "x.tar", members={"future_settings": b"x"}))
    assert names[-1] == "future_settings"
    assert "the backup also holds future_settings, which this Backuparr doesn't know - kept as TrueNAS made it" \
        in caplog.text


@pytest.mark.parametrize("name", ["OTHER.DB", "/etc/passwd", "../outside"])
def test_another_database_or_a_path_out_is_still_refused(tmp_path, name):
    with pytest.raises(TrueNASError, match="which a TrueNAS configuration backup never does"):
        check_backup(make_backup(tmp_path / "x.tar", members={name: b"SQLite format 3\x00"}))


def test_without_a_card_certificate_the_key_goes_only_where_a_ca_vouches(nas, monkeypatch):
    # The card pins nothing (a CA-signed certificate): the card's key after a
    # restore never goes over the certificate trusted for that restore only.
    offered = []

    def record(url, app, trusted=None, timeout=10):
        offered.append(trusted)
        raise cert_pin.CertificateUntrusted("truenas", None, trusted)
    monkeypatch.setattr(cert_pin, "connect_socket", record)
    app = make(api_key=LATER_KEY, username="truenas_admin", trusted_cert=NEW_CERT)
    assert app._card_key_works(KEY, USER, None) == (None, None)
    assert offered == [None]
