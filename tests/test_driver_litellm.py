"""LiteLLM (#385): the driver against a fake LiteLLM that answers as v1.116.0
and v1.84.0 do (checked on both), with apps/postgres.py's calls stood in for
(tests/test_postgres.py and tests/test_postgres_server.py cover those). The
stored credentials are ones real installs wrote, with throwaway keys."""
import hashlib
import io
import json
import os
import re
import zipfile

import pytest
import requests

from apps import litellm, postgres
from apps.litellm import LiteLLMError
from backups import archive_check, backup, manifest_backfill, restore_actions, restore_version
from core import config_store
from core.config_store import always_encrypted, app_meta, restore_supported

KEY = "sk-virtual-throwaway"
MASTER = "sk-master-throwaway-0123456789abcdef"
SALT = "sk-salt-throwaway-0123456789abcdef"
ROUTE = "/health/readiness/details"
DB = {"db_host": "postgres", "db_port": "", "db_name": "litellm", "db_username": "llmproxy", "db_password": "secret"}
# v1.116.0 with a salt key; v1.84.0 without one, so its master key; v1.116.0
# with general_settings.encryption_algorithm: aes-256-gcm.
BOX = {"rpm": 5, "model": "3_D_8bQBVx2pYSjeVdFSrJJRqJFFcHC7lzpxmODF22C4_GNyYzNvNvuA1Nz55VPqUTN_Sw==",
       "api_key": "jesPd0JevfMpda5PH-4_R928IlBAeLL41grGQrkRekhmYFdBa2pDV9vdcfI0f5eUBOOp6R8=", "use_xai_oauth": False}
BOX_MASTER = {"api_key": "OkUhgs5CBqVRvwBftRrUl3UMog4tYFtQut2-6sIdypWV1qIItIT3SadJBVEdMefQtg=="}
GCM = {"model": "v2:gcm:czX1HBguTELV8DlcUL0-nAe3COgH4ViGqjKhOnADO_oYvtM9fHsElg==",
       "api_key": "v2:gcm:1pmNNpN2vq3xwDmkvX_BYuHGOTTrzp26br6euRJq8fPyesH5WZr_2hc="}


def sha256(key):
    return hashlib.sha256(key.encode()).hexdigest()


class FakeLiteLLM:
    def __init__(self):
        self.sent = []
        self.version = "1.116.0"
        self.db = "connected"
        self.ready_status = 200
        self.ready = None  # the public answer, in place of LiteLLM's own
        self.refusals = {}  # key: (status, body)
        self.stopped = None  # an exception, or a proxy's status

    def handle(self, request):
        path = request.path_url
        if isinstance(self.stopped, Exception):
            raise self.stopped
        if self.stopped:
            return self.stopped, "404 page not found"
        if path == "/health/liveliness":
            return 200, "I'm alive!"
        if path == "/health/readiness":
            return self.ready_status, self.ready if self.ready is not None else {"status": "healthy", "db": self.db}
        if path == ROUTE:
            key = request.headers.get("x-litellm-api-key")
            if key in self.refusals:
                return self.refusals[key]
            if key not in (KEY, MASTER):
                return 401, {"error": {"message": "Authentication Error, Invalid API key provided.",
                                       "type": "token_not_found_in_db", "param": "key", "code": "401"}}
            return 200, {"status": "healthy", "db": self.db, "litellm_version": self.version}
        return 404, {"detail": "Not Found"}


class FakePostgres:
    """Stands in for apps.postgres's calls the driver makes."""

    def __init__(self):
        self.tables = {"LiteLLM_VerificationToken", "LiteLLM_ProxyModelTable", "LiteLLM_CredentialsTable",
                       "LiteLLM_UserTable", "LiteLLM_SpendLogs", "_prisma_migrations"}
        self.schemas = ["public"]
        self.role, self.login = ("llmproxy", True), ("llmproxy", True)
        self.keys = {sha256(KEY): "t"}  # its hash: whether it may only read the version
        self.credentials = [json.dumps(BOX)]
        self.calls = []
        self.fails = None  # raised by every query once the restore is done
        self.restored = False

    def check_readable(self, label, settings):
        self.calls.append(("check_readable", settings.database, settings.port))
        return 18

    def server_major(self, label, settings):
        return 18

    def table_names(self, label, settings, major):
        return set(self.tables)

    def app_role(self, label, settings, major):
        return self.role

    def login_role(self, label, settings, major):
        return self.login

    def query(self, label, settings, sql, *, major, options=(), messages=()):
        if self.fails and self.restored:
            raise self.fails
        if "nspname" in sql:
            return [[name] for name in self.schemas]
        if "WHERE token" in sql:
            found = re.search(r"token = '([0-9a-f]{64})'", sql).group(1)
            return [[self.keys[found]]] if found in self.keys else []
        self.credentials_sql = sql
        return [[text] for text in self.credentials]

    def dump(self, label, settings, major, path):
        self.calls.append(("dump", major))
        with open(path, "wb") as f:
            f.write(b"PGDMP fake")

    def dump_contents(self, label, settings, major, path):
        return postgres.DumpContents("18.7", "18.7", (), frozenset())

    def check_restore(self, label, settings, contents):
        self.calls.append(("check_restore", settings.username, settings.password))
        return 18

    def restore(self, label, settings, major, path):
        self.calls.append(("restore", major))
        self.restored = True


@pytest.fixture
def server(monkeypatch):
    fake = FakeLiteLLM()

    def send(_adapter, request, **kwargs):
        fake.sent.append(request)
        status, body = fake.handle(request)
        res = requests.Response()
        res.request, res.url, res.status_code = request, request.url, status
        res.raw = io.BytesIO(json.dumps(body).encode())
        if status in (301, 302, 307, 308):
            res.headers["Location"] = "https://login.example/"
        return res

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    return fake


@pytest.fixture
def pg(monkeypatch):
    fake = FakePostgres()
    for name in ("check_readable", "server_major", "table_names", "app_role", "login_role", "query", "dump",
                 "dump_contents", "check_restore", "restore"):
        monkeypatch.setattr(postgres, name, getattr(fake, name))
    return fake


def app(**fields):
    return backup.build_app("litellm", {"url": "http://litellm:4000/", "api_key": KEY, **DB, **fields})


def refused(call, **fields):
    with pytest.raises(LiteLLMError) as caught:
        call(app(**fields))
    return str(caught.value).removeprefix("litellm: ")


def both(tmp_path):
    """Test connection and a backup, which make the same checks."""
    return (lambda a: a.test_connection()), (lambda a: a.backup(str(tmp_path / "work")))


# Test connection ------------------------------------------------------------

def test_test_connection_checks_everything_and_only_reads(server, pg):
    assert app(salt_key=SALT).test_connection() == (
        "litellm 1.116.0 reachable, its PostgreSQL 18 database readable, the salt key is right")
    assert {req.method for req in server.sent} == {"GET"}
    assert pg.calls == [("check_readable", "litellm", 5432)]


def test_the_key_is_only_sent_to_the_version_route_and_not_as_authorization(server, pg):
    app().test_connection()
    assert [(req.path_url, req.headers.get("x-litellm-api-key"), req.headers.get("Authorization"))
            for req in server.sent] == [("/health/readiness", None, None), (ROUTE, KEY, None)]


@pytest.mark.parametrize("setup, says", [
    ({"db": "Not connected"}, "this LiteLLM has no database, so there's nothing to back up"),
    ({"ready_status": 503, "db": "disconnected"},
     "LiteLLM can't reach its database: check that PostgreSQL is running, and LiteLLM's log"),
    ({"ready_status": 503, "ready": {"detail": "Service Unhealthy (x)"}},
     "LiteLLM can't reach its database: check that PostgreSQL is running, and LiteLLM's log"),
    ({"ready": {"hello": "world"}}, "no LiteLLM at this URL - check it (e.g. http://litellm:4000)"),
    ({"ready": ["status", "db"]}, "no LiteLLM at this URL - check it (e.g. http://litellm:4000)"),
    ({"ready_status": 302}, "this URL redirects to another address - enter LiteLLM's own (e.g. http://litellm:4000), "
                            "with https:// if that's where it leads"),
    # Before 1.84.0 the public answer had the version, and there was no other route for it.
    ({"ready": {"status": "healthy", "db": "connected", "litellm_version": "1.83.14"}},
     "LiteLLM 1.83.14 is too old - update it to 1.84.0 or newer"),
])
def test_a_litellm_it_cant_back_up_is_refused_without_the_key(server, pg, tmp_path, setup, says):
    for name, value in setup.items():
        setattr(server, name, value)
    for attempt in both(tmp_path):
        assert refused(attempt) == says
    assert not any("x-litellm-api-key" in req.headers for req in server.sent) and pg.calls == []


@pytest.mark.parametrize("status, body, says", [
    (401, {"error": {"message": "Authentication Error, Invalid API key provided.", "type": "token_not_found_in_db"}},
     "LiteLLM refused the virtual key - check it, or make a new one"),
    # A key without allowed routes, as LiteLLM makes them unless told.
    (401, {"error": {"message": "Authentication Error, Only proxy admin can be used to generate, delete, update info "
                                "for new keys/users/teams. Route=/health/readiness/details.", "type": "auth_error"}},
     f"this virtual key can't read LiteLLM's version - make one with the allowed route {ROUTE}"),
    (403, {"detail": "Virtual key is not allowed to call this route."},
     f"this virtual key can't read LiteLLM's version - make one with the allowed route {ROUTE}"),
    (401, {"error": {"message": "Expired Key", "type": "expired_key"}},
     "this virtual key has expired - make a new one"),
    (400, {"error": {"message": "Expired Key", "type": "expired_key"}},  # 1.84.0
     "this virtual key has expired - make a new one"),
    (404, {"detail": "Not Found"}, "this LiteLLM is too old - update it to 1.84.0 or newer"),
    (200, {"status": "healthy", "db": "connected"}, "LiteLLM didn't say its version - check the URL"),
])
def test_why_the_virtual_key_was_refused(server, pg, status, body, says):
    server.refusals[KEY] = (status, body)
    assert refused(lambda a: a.test_connection()) == says
    assert KEY not in says


@pytest.mark.parametrize("version, works", [("1.84.0", True), ("1.117.0rc1", True), ("1.83.99", False)])
def test_the_oldest_supported_version(server, pg, version, works):
    server.version = version
    if works:
        assert app().test_connection().startswith(f"litellm {version} reachable")
    else:
        assert "is too old" in refused(lambda a: a.test_connection())


def test_a_key_that_can_do_more_is_accepted_with_a_note(server, pg):
    pg.keys[sha256(KEY)] = "f"
    assert app(salt_key=SALT).test_connection().endswith(
        f"the salt key is right; this virtual key can do more than it needs: allow it only {ROUTE}")


# The database ---------------------------------------------------------------

def test_without_a_database_login_the_card_is_asked_for_one(server, pg, tmp_path):
    empty = dict.fromkeys(DB, "")
    for attempt in both(tmp_path):
        with pytest.raises(litellm.DatabaseLoginRequiredError) as caught:
            attempt(app(**empty))
        assert str(caught.value) == "litellm: LiteLLM uses PostgreSQL: add its database login."
        assert caught.value.needs_database


NOT_HERE = ("this database doesn't hold this virtual key: check the database's host and name, and that the key isn't "
            "LiteLLM's master key.")


@pytest.mark.parametrize("change, fields, says", [
    ({"keys": {}}, {}, NOT_HERE),
    ({}, {"api_key": MASTER}, NOT_HERE),  # LiteLLM takes it, but never stores it
    ({"tables": {"user", "media"}, "schemas": []}, {},
     "this database isn't LiteLLM's: enter the one in its DATABASE_URL."),
    ({"schemas": ["llm"]}, {}, "LiteLLM's tables are in the schema llm, and Backuparr reads only public: remove "
                               "DATABASE_SCHEMA, or schema= from its DATABASE_URL."),
    ({"login": ("reader", False)}, {}, "enter LiteLLM's own database login, llmproxy, which owns its tables: Backuparr "
                                       "reads the database with no other."),
])
def test_another_database_key_or_login_is_refused_before_the_dump(server, pg, tmp_path, change, fields, says):
    for name, value in change.items():
        setattr(pg, name, value)
    for attempt in both(tmp_path):
        assert refused(attempt, **fields) == says
    assert not any(call[0] == "dump" for call in pg.calls)


def test_a_cloud_login_with_a_token_is_named():
    error = ('connection to server at "db" (10.0.0.5), port 5432 failed: authentication method requirement '
             '"scram-sha-256" failed: server requested a cleartext password')
    settings = postgres.make_settings("litellm", "db", 5432, "litellm", "llmproxy", "secret")
    assert "cloud logins with a token do (AWS IAM or Azure)" in postgres.describe_error(
        error, settings, (litellm._CLOUD_LOGIN,))


# The salt key ---------------------------------------------------------------

@pytest.mark.parametrize("stored, right", [(BOX, SALT), (BOX_MASTER, MASTER), (GCM, SALT)])
def test_the_salt_key_is_checked_against_what_real_installs_stored(server, pg, tmp_path, stored, right):
    pg.credentials = [json.dumps(stored)]
    assert app(salt_key=right).test_connection().endswith(", the salt key is right")
    for attempt in both(tmp_path):
        assert refused(attempt, salt_key=right + "x") == (
            "this isn't the key LiteLLM's credentials are encrypted with: check the salt key.")
    assert not any(call[0] == "dump" for call in pg.calls)


def test_the_key_of_litellms_fips_build_is_derived_as_it_does():
    """What v1.116.0's own _kbkdf_hmac_sha256 gives for this salt key."""
    assert litellm._fips_key(SALT).hex() == "e1ccb083df66c9a2581bcc1a2cc66b48614d4da03e9e81d8cf1b3aedc15d2c14"
    nonce = b"\0" * 12
    sealed = nonce + litellm.AESGCM(litellm._fips_key(SALT)).encrypt(nonce, b"sk-provider", None)
    value = "v2:gcm:" + litellm.base64.urlsafe_b64encode(sealed).decode()
    assert litellm._opens(value, SALT) and not litellm._opens(value, SALT + "x")


@pytest.mark.parametrize("credentials", [
    [], ["{}"], ["null"], ["not json"], [json.dumps([BOX["model"]])],
    [json.dumps({"model": "openai/gpt-5", "api_base": "https://a-provider.example/v1/with/a/long/path/to/its/models",
                 "rpm": 5, "nested": {"api_key": BOX["api_key"]}, "none": None})]])
def test_with_nothing_stored_the_salt_key_cant_be_checked(server, pg, tmp_path, caplog, credentials):
    pg.credentials = credentials
    assert app(salt_key="sk-any").test_connection().endswith(
        "; the salt key couldn't be checked, as LiteLLM has no stored credentials to check it with")
    caplog.clear()
    app(salt_key="sk-any").backup(str(tmp_path / "work"))
    assert "the salt key couldn't be checked" in caplog.text


def test_values_stored_as_a_json_string_are_read_too(server, pg):
    pg.credentials = [json.dumps(json.dumps(BOX))]
    assert app(salt_key=SALT).test_connection().endswith(", the salt key is right")


def test_values_from_an_older_key_are_counted_and_dont_stop_the_backup(server, pg, tmp_path, caplog):
    pg.credentials = [json.dumps(BOX), json.dumps(BOX_MASTER)]
    assert app(salt_key=SALT).test_connection().endswith("; the salt key opens only 2 of LiteLLM's 3 stored values")
    app(salt_key=SALT).backup(str(tmp_path / "work"))
    assert "the salt key opens 2 of LiteLLM's 3 stored values" in caplog.text


def test_a_key_litellm_had_before_is_refused(server, pg, tmp_path):
    """#385's review: it still opens the older rows, and every backup would
    hold a key that doesn't open the credentials in use."""
    pg.credentials = [json.dumps(BOX), json.dumps(BOX_MASTER)]  # newest first, as the query orders them
    for attempt in both(tmp_path):
        assert refused(attempt, salt_key=MASTER) == (
            "this salt key is an older one, as LiteLLM's newest credentials are encrypted with another: enter the one "
            "LiteLLM has now.")
    assert "ORDER BY at DESC NULLS LAST" in pg.credentials_sql
    assert not any(call[0] == "dump" for call in pg.calls)


def test_a_newest_row_with_values_of_both_keys_warns(server, pg, tmp_path, caplog):
    """#385's second review: LiteLLM keeps a row's other values as they are
    when one is edited, so such a row says neither key is the wrong one."""
    pg.credentials = [json.dumps({**BOX, "api_key": BOX_MASTER["api_key"]}), json.dumps(BOX)]
    for key in (SALT, MASTER):
        assert app(salt_key=key).test_connection().endswith(
            "; the salt key opens only part of LiteLLM's newest credentials: check it's the one LiteLLM has now")
    caplog.clear()
    app(salt_key=SALT).backup(str(tmp_path / "work"))
    assert "it may be one LiteLLM had before" in caplog.text and "can't read them" not in caplog.text


def test_the_newest_row_without_a_secret_doesnt_decide(server, pg):
    pg.credentials = [json.dumps({"rpm": 5}), json.dumps(BOX)]
    assert app(salt_key=SALT).test_connection().endswith(", the salt key is right")


def test_only_the_tables_this_litellm_has_are_read(server, pg):
    """Those of MCP servers and saved environment variables too, where they are."""
    app(salt_key=SALT).test_connection()
    assert "LiteLLM_MCPServerTable" not in pg.credentials_sql and pg.credentials_sql.count("UNION ALL") == 1
    pg.tables |= {"LiteLLM_MCPServerTable", "LiteLLM_Config"}
    app(salt_key=SALT).test_connection()
    assert pg.credentials_sql.count("UNION ALL") == 3 and "param_name = 'environment_variables'" in pg.credentials_sql


def test_without_a_salt_key_backups_run_and_say_to_keep_it(server, pg, tmp_path, caplog):
    assert app().test_connection().endswith("; keep its salt key somewhere safe, as the backups don't hold it")
    with caplog.at_level("INFO", logger="backuparr"):
        app().backup(str(tmp_path / "work"))
    assert "this backup doesn't hold the salt key" in caplog.text


# config.yaml ----------------------------------------------------------------

def test_a_config_file_that_cant_be_read_fails_the_backup(server, pg, tmp_path):
    folder, empty, big, pipe, key = (tmp_path / name for name in ("a.yaml", "b.yml", "c.yaml", "d.yaml", "secrets.key"))
    folder.mkdir()
    empty.write_text(" \n")
    big.write_bytes(b"#" * (litellm._MAX_CONFIG + 1))
    os.mkfifo(pipe)
    key.write_text("Backuparr's own key")
    link = tmp_path / "e.yaml"
    link.symlink_to(key)
    for path, says in ((tmp_path / "none.yaml", "doesn't exist in this container - mount it there"),
                       (folder, "is a folder - Docker makes one when the file it should mount doesn't exist"),
                       (empty, "is empty"), (big, "is over 10 MB, so it isn't LiteLLM's"), (pipe, "isn't a file"),
                       (key, "the config file must be a .yaml or .yml file"),
                       (link, "the config file must be a .yaml or .yml file"),
                       ("config.yaml", "enter the config file's full path in this container")):
        for attempt in both(tmp_path):
            assert says in refused(attempt, config_file=str(path))
    assert not any(call[0] == "dump" for call in pg.calls)


def test_a_config_file_kubernetes_mounts_as_a_link_is_read(server, pg, tmp_path):
    (tmp_path / "..data").mkdir()
    (tmp_path / "..data" / "config.yaml").write_text("model_list: []\n")
    (tmp_path / "config.yaml").symlink_to("..data/config.yaml")
    assert ", its config file too" in app(config_file=str(tmp_path / "config.yaml")).test_connection()


# Backups --------------------------------------------------------------------

def make_archive(tmp_path, **fields):
    path = str(tmp_path / "litellm_20261231_030000.zip")
    built = app(**fields)
    backup.zip_dir(built.backup(str(tmp_path / "made")), path)
    return built, path


def own_files(path):
    with zipfile.ZipFile(path) as zf, zipfile.ZipFile(zf.open(litellm.OWN_BACKUP)) as own:
        return {name: own.read(name).decode() for name in own.namelist()}


def test_a_backup_holds_the_dump_the_version_the_salt_key_and_the_config(server, pg, tmp_path):
    config = tmp_path / "config.yaml"
    config.write_text("general_settings:\n  master_key: os.environ/LITELLM_MASTER_KEY\n")
    built, path = make_archive(tmp_path, salt_key=SALT, config_file=str(config))
    with zipfile.ZipFile(path) as zf:
        assert sorted(zf.namelist()) == [postgres.INFO_NAME, litellm.OWN_BACKUP, postgres.DUMP_NAME]
    assert own_files(path) == {"backuparr-litellm.json": json.dumps({"litellm_version": "1.116.0"}, indent=2),
                               "salt-key.txt": SALT + "\n", "config.yaml": config.read_text()}
    assert manifest_backfill.read_version("litellm", path) == "1.116.0"
    # The version the backup was made with, though LiteLLM was updated since.
    server.version = "1.117.0"
    assert built.app_version() == "1.116.0"


def test_a_backup_without_the_optional_settings_holds_only_the_version(server, pg, tmp_path):
    assert set(own_files(make_archive(tmp_path)[1])) == {"backuparr-litellm.json"}


def test_no_key_is_ever_logged(server, pg, tmp_path, caplog):
    with caplog.at_level("DEBUG", logger="backuparr"):
        make_archive(tmp_path, salt_key=SALT)
    assert "backing up the database, the salt key (LiteLLM 1.116.0)" in caplog.text
    assert not any(secret in caplog.text for secret in (KEY, SALT, "secret"))


@pytest.mark.archive_check
def test_the_archive_check_reads_the_dump_and_needs_the_version(server, pg, tmp_path, monkeypatch):
    checked = []
    monkeypatch.setattr(postgres, "check_dump", lambda label, settings, major, path: checked.append(major))
    path = make_archive(tmp_path)[1]
    archive_check.check("litellm", path)
    assert checked == [18]
    broken = tmp_path / "broken.zip"
    with zipfile.ZipFile(path) as zf, zipfile.ZipFile(broken, "w") as out:
        for name in (postgres.INFO_NAME, postgres.DUMP_NAME):
            out.writestr(name, zf.read(name))
        with out.open(litellm.OWN_BACKUP, "w") as f, zipfile.ZipFile(f, "w") as own:
            own.writestr("salt-key.txt", SALT)
    with pytest.raises(archive_check.ArchiveCheckError, match="backuparr-litellm.json is missing"):
        archive_check.check("litellm", str(broken))


# Restores -------------------------------------------------------------------

GONE = requests.ConnectionError(requests.packages.urllib3.exceptions.MaxRetryError(
    None, "/", requests.packages.urllib3.exceptions.NewConnectionError(None, "refused")))


@pytest.fixture
def archive(server, pg, tmp_path):
    path = make_archive(tmp_path, salt_key=SALT)[1]
    server.stopped = GONE
    pg.calls.clear()
    return path


def restore(archive, tmp_path, card_key=KEY, **fields):
    work = tmp_path / "restore"
    work.mkdir(exist_ok=True)
    cfg = {"url": "http://litellm:4000", "api_key": KEY, "salt_key": SALT, **DB, **fields}
    result = restore_actions.restore_app("litellm", cfg, str(work), archive, card_key=card_key,
                                         check={"database": "postgresql"})
    return result, restore_actions.restore_message("litellm-2", result)


def test_a_restore_replaces_the_database_with_litellm_stopped(archive, pg, tmp_path):
    result, message = restore(archive, tmp_path)
    assert pg.calls == [("check_restore", "llmproxy", "secret"), ("restore", 18)]
    assert message == "litellm-2 restore complete: start LiteLLM again to load it" and not result["attention"]
    assert restore_actions.restore_step("litellm-2", postgresql=True) == "restoring litellm-2's database"


@pytest.mark.parametrize("stopped, says", [
    (None, "stop LiteLLM before restoring - it's still answering at litellm:4000"),
    (requests.ReadTimeout("slow"), "LiteLLM gave no clear answer in 3 tries, so Backuparr can't tell it's stopped: "
                                   "stop it, then restore again."),
    (401, "LiteLLM gave no clear answer in 3 tries, so Backuparr can't tell it's stopped: stop it, then restore "
          "again.")])
def test_a_litellm_that_may_run_is_never_restored_over(archive, server, pg, tmp_path, stopped, says):
    server.stopped = stopped
    with pytest.raises(LiteLLMError) as caught:
        restore(archive, tmp_path)
    assert str(caught.value) == f"litellm: {says}" and pg.calls == []


def test_a_proxys_404_means_its_stopped(archive, server, pg, tmp_path):
    server.stopped = 404
    restore(archive, tmp_path)
    assert ("restore", 18) in pg.calls


def test_keys_that_dont_fit_the_restored_data_are_said_and_dont_fail_it(archive, pg, tmp_path):
    pg.keys, pg.credentials = {}, [json.dumps(BOX_MASTER), json.dumps(BOX)]  # its own key opens only the older
    result, message = restore(archive, tmp_path)
    assert result["attention"] and ("restore", 18) in pg.calls
    assert message == (
        "litellm-2 restore complete: start LiteLLM again to load it; the salt key in Settings doesn't open the restored "
        "credentials, so LiteLLM needs the one it had when this backup was made; the virtual key in Settings isn't in "
        "the backup, so make a new one and enter it there")


@pytest.mark.parametrize("change", [{"keys": {}}, {"credentials": [json.dumps(BOX_MASTER)]}])
def test_either_key_that_doesnt_fit_makes_the_message_a_warning(archive, pg, tmp_path, change):
    for name, value in change.items():
        setattr(pg, name, value)
    assert restore(archive, tmp_path)[0]["attention"]


def test_a_litellm_starting_again_meanwhile_is_not_restored_over(archive, server, pg, tmp_path, monkeypatch):
    """Asked again just before the database is replaced, and no clear answer
    then counts as running too."""
    answers = iter([True, None])
    monkeypatch.setattr(litellm, "stopped", lambda *args: next(answers))
    with pytest.raises(LiteLLMError, match="stop LiteLLM before restoring its database: it's still answering"):
        restore(archive, tmp_path)
    assert pg.calls == []


def test_a_restore_elsewhere_checks_neither_key(archive, pg, tmp_path):
    """Another URL: the saved virtual key and salt key don't go there."""
    pg.keys = {}
    result, message = restore(archive, tmp_path, card_key=None, salt_key="")
    assert not result["attention"] and message == "litellm-2 restore complete: start LiteLLM again to load it"


@pytest.mark.parametrize("error", [postgres.PostgresError("litellm: gone"), OSError("disk"), KeyError("odd")])
def test_a_check_after_the_restore_never_fails_it(archive, pg, tmp_path, caplog, error):
    pg.fails = error
    result, _message = restore(archive, tmp_path)
    assert not result["attention"] and "couldn't check the keys in Settings" in caplog.text


def test_a_file_without_a_dump_isnt_restored(archive, pg, tmp_path):
    other = tmp_path / "other.zip"
    with zipfile.ZipFile(other, "w") as zf:
        zf.writestr("litellm.zip", b"")
    with pytest.raises(litellm.AppError, match="isn't a LiteLLM backup made by Backuparr"):
        restore(str(other), tmp_path)
    assert pg.calls == []


def test_the_restore_tabs_check_proves_the_database_but_not_the_salt_key(server, pg):
    """A new install's salt key can still be changed, so it doesn't stop it."""
    pg.credentials = [json.dumps(BOX_MASTER)]
    app(salt_key=SALT).check_restore_target()
    pg.keys = {}
    assert refused(lambda a: a.check_restore_target()) == NOT_HERE


# The card and the web UI ----------------------------------------------------

def test_the_cards_settings():
    meta = app_meta("litellm-2")
    assert meta["category"] == "server" and always_encrypted("litellm") and restore_supported("litellm")
    assert "litellm" in restore_version.STOPPED_FOR_RESTORE
    fields = {field["name"]: field for field in meta["extra_fields"]}
    # Always shown, as LiteLLM keeps its data nowhere else.
    assert not any(field.get("database") for field in fields.values())
    assert {name for name, field in fields.items() if field.get("required")} == {
        "db_host", "db_name", "db_username", "db_password"}
    # Mealie's stay hidden until it's found on PostgreSQL.
    assert all(f["database"] and not f.get("required") for f in app_meta("mealie")["extra_fields"])


def test_the_database_fields_show_from_the_start(authed_client):
    html = authed_client.get("/").get_data(as_text=True)
    card = html.split('data-app="litellm"', 1)[1].split('data-app="portainer"', 1)[0]
    assert 'data-field="db_host"' in card and "PostgreSQL database</p>" in card and "database-field" not in card
    mealie = html.split('data-app="mealie"', 1)[1].split('data-app="reactiveresume"', 1)[0]
    assert 'class="field-group-label database-field hidden">PostgreSQL database</p>' in mealie


def test_the_salt_key_and_the_database_password_are_encrypted_at_rest(isolated_webui):
    with config_store.editing_config() as cfg:
        cfg["apps"]["litellm"].update({"salt_key": SALT, "db_password": "a-database-password", "api_key": KEY})
        cfg["apps"]["litellm-2"] = {"salt_key": SALT + "2", "db_password": "another-password"}
    with open(config_store.CONFIG_PATH) as f:
        stored = f.read()
    assert not any(secret in stored for secret in (SALT, "a-database-password", "another-password", KEY))
    loaded = config_store.load_config()["apps"]
    assert loaded["litellm"]["salt_key"] == SALT and loaded["litellm-2"]["db_password"] == "another-password"


def test_a_restore_to_another_url_never_gets_the_saved_keys_or_database(authed_client, isolated_webui):
    from webui import backups
    with config_store.editing_config() as cfg:
        cfg["apps"]["litellm"].update({"enabled": True, "url": "http://litellm:4000", "salt_key": SALT, "api_key": KEY,
                                       **DB})
    with isolated_webui.app.test_request_context():
        _cfg, _root, target, error = backups._restore_target("local", "litellm", {"override": {
            "url": "http://new:4000", "api_key": "sk-new", "db_host": "new-db", "db_name": "litellm",
            "db_username": "llmproxy", "db_password": "new-password", "salt_key": "sk-ignored"}})
    assert error is None
    assert (target["api_key"], target["salt_key"], target["db_host"], target["db_password"]) == (
        "sk-new", "", "new-db", "new-password")
