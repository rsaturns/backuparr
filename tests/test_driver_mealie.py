"""Mealie (#287): the driver against a fake Mealie API that keeps its
backups folder, uploads and restores the way v3.33.0 does
(mealie/routes/admin/admin_backups.py at 43922816a2b8), with
apps/postgres.py's calls stood in for (tests/test_postgres_server.py runs
the permission check on real servers)."""
import io
import json
import re
import zipfile
from datetime import datetime, timezone

import pytest
import requests

from apps import mealie, postgres
from apps.mealie import MealieApp, MealieError
from backups import archive_check, backup, restore_actions, restore_version
from core.config_store import always_encrypted, app_meta, restore_supported

TOKEN = "admin-token"
USER = "6f1c0a8e-2b3d-4c5e-8f9a-0b1c2d3e4f50"
OLD = "mealie_v3.33.0_2026.12.01.10.00.00.zip"
DB = {"db_host": "postgres", "db_port": "5432", "db_name": "mealie", "db_username": "mealie", "db_password": "secret"}


def mealie_zip(tables=None, secret=b"signing-key", members=()):
    """A backup as BackupV2.backup() writes it: database.json and data/,
    nothing compressed."""
    tables = {"alembic_version": [{"version_num": "a136609cde0f"}], "recipes": [{"name": "Soup"}]} \
        if tables is None else tables
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as zf:
        zf.writestr("database.json", tables if isinstance(tables, (str, bytes)) else json.dumps(tables))
        if secret is not None:
            zf.writestr("data/.secret", secret)
        zf.writestr("data/recipes/1/images/original.webp", b"RIFF image")
        for name, data in members:
            zf.writestr(name, data)
    return out.getvalue()


class FakeMealie:
    def __init__(self):
        self.sent = []
        self.version = "v3.33.0"
        self.tokens = {TOKEN: True, "user-token": False}  # token: admin
        self.db_type = "sqlite"
        self.db_url = "sqlite:////app/data/mealie.db"
        self.files = {OLD: (mealie_zip(), "2026-12-01T10:00:00.123456")}
        self.clock = ["2026.12.12.20.00.00", "2026.12.12.20.05.00", "2026.12.12.20.10.00"]
        self.backup_status = 201
        self.backup_extra = []  # more files a backup makes (another backup in the same run)
        self.backup_makes = True  # a backup writes a file
        self.backup_name = None  # the name it writes, in place of a new one
        self.restore_status = 200
        self.restored = []
        self.tokens_after_restore = None  # the restored database's tokens
        self.upload_status = 200
        self.uploads = []  # each upload's (name, bytes)
        self.download_error = None

    def _list(self):
        return {"imports": [{"name": name, "date": date, "size": f"{len(data) / 1e6:.1f} MB"}
                            for name, (data, date) in sorted(self.files.items(), key=lambda item: item[1][1],
                                                             reverse=True)],
                "templates": ["recipes.md"]}

    def handle(self, request):
        path = request.path_url.split("?")[0]
        query = dict(re.findall(r"[?&]([^=&]+)=([^&]*)", request.path_url))
        method = request.method
        if path == "/api/app/about":
            return 200, {"version": self.version, "production": True}
        if path == "/api/utils/download":
            if self.download_error:
                raise self.download_error(f"broken: {request.url}")
            name = query.get("token", "").removeprefix("file-token-")
            if name not in self.files:
                return 401, {"detail": "Unauthorized"}
            return 200, self.files[name][0]
        token = (request.headers.get("Authorization") or "").removeprefix("Bearer ")
        if token not in self.tokens:
            return 401, {"detail": "Unauthorized"}
        if path == "/api/users/self":
            return 200, {"id": USER, "admin": self.tokens[token]}
        if not self.tokens[token]:
            return 403, {"detail": "Forbidden"}
        if path == "/api/admin/about":
            return 200, {"version": self.version, "dbType": self.db_type, "dbUrl": self.db_url}
        if path == "/api/admin/backups":
            if method == "GET":
                return 200, self._list()
            stamp = self.clock.pop(0)
            if self.backup_makes:
                name = self.backup_name or f"mealie_{self.version}_{stamp}.zip"
                self.files[name] = (mealie_zip(), f"{stamp}.5")
            for extra in self.backup_extra:
                self.files[extra] = (mealie_zip(), f"{stamp}.6")
            if self.backup_status != 201:
                return self.backup_status, {"detail": "Internal Server Error"}
            return 201, {"message": "Backup created successfully", "error": False}
        if path == "/api/admin/backups/upload" and method == "POST":
            name, data = _multipart(request)
            self.uploads.append((name, data))
            if self.upload_status != 200:
                return self.upload_status, {"detail": "error"}
            self.files[name] = (data, "2026-12-12T21:00:00.000001")
            return 200, {"message": "Upload successful"}
        match = re.fullmatch(r"/api/admin/backups/([^/]+)(/restore)?", path)
        if match:
            name = requests.utils.unquote(match.group(1))
            if match.group(2) and method == "POST":
                self.restored.append(name)
                if self.restore_status == 200 and self.tokens_after_restore is not None:
                    self.tokens = self.tokens_after_restore
                return self.restore_status, {"message": "Restore successful"}
            if name not in self.files:
                return (404 if method == "GET" else 400), {"detail": "Not found"}
            if method == "GET":
                return 200, {"fileToken": f"file-token-{name}"}
            if method == "DELETE":
                del self.files[name]
                return 200, {"message": f"{name} has been deleted."}
        return 404, {"detail": "Not Found"}


def _multipart(request):
    body = request.body if isinstance(request.body, bytes) else request.body.read()
    boundary = re.search(r"boundary=([^;]+)", request.headers["Content-Type"]).group(1).encode()
    part = body.split(b"--" + boundary)[1]
    headers, _, data = part.partition(b"\r\n\r\n")
    assert b'name="archive"' in headers
    return re.search(rb'filename="([^"]+)"', headers).group(1).decode(), data[:-2]


@pytest.fixture
def server(monkeypatch):
    fake = FakeMealie()

    def send(_adapter, request, **kwargs):
        fake.sent.append((request, kwargs))
        status, body = fake.handle(request)
        res = requests.Response()
        res.request, res.url, res.status_code = request, request.url, status
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        res.raw = io.BytesIO(data)
        res.headers["Content-Type"] = "application/json"
        res.headers["Content-Length"] = str(len(data))
        return res

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    return fake


def app(**extra):
    return MealieApp("http://mealie:9000", TOKEN, **extra)


def calls(fake, method, path):
    return [req for req, _kw in fake.sent if req.method == method and req.path_url.split("?")[0] == path]


# Test connection --------------------------------------------------------

def test_test_connection_reads_the_version_and_checks_the_token_changing_nothing(server):
    assert app().test_connection() == "mealie v3.33.0 reachable, the API token is an admin's, 1 backup in Mealie"
    assert all(req.method == "GET" for req, _kw in server.sent)
    assert calls(server, "GET", "/api/app/about")[0].headers.get("Authorization") is None


@pytest.mark.parametrize("token, text", [("wrong", "the API token was refused - check it"),
                                         ("user-token", "the API token's user isn't an admin")])
def test_test_connection_says_when_the_token_isnt_valid_or_an_admins(server, token, text):
    with pytest.raises(MealieError, match=re.escape(text)):
        MealieApp("http://mealie:9000", token).test_connection()


@pytest.mark.parametrize("version, text", [
    ("v3.19.2", "Mealie v3.19.2 is too old - update it to 3.25.0 or newer"),
    ("v3.24.0", "Mealie v3.24.0 is too old - update it to 3.25.0 or newer"),
    ("nightly", "Mealie nightly is a nightly or development build"),
    ("develop", "Mealie develop is a nightly or development build"),
    ("v3.33.0-beta", "is a nightly or development build"),
])
def test_old_versions_and_nightly_builds_are_refused(server, version, text):
    server.version = version
    with pytest.raises(MealieError, match=re.escape(text)) as caught:
        app().test_connection()
    assert caught.value.refusal is True


def test_the_oldest_supported_version_works(server):
    server.version = "v3.25.0"
    assert app().test_connection().startswith("mealie v3.25.0 reachable")


def test_no_mealie_at_the_url(server, monkeypatch):
    server.version = None
    with pytest.raises(MealieError, match=r"no Mealie at this URL - check it \(e.g. http://mealie:9000\)"):
        app().test_connection()


def test_sqlite_with_database_settings_says_theyre_not_used(server):
    assert app(**DB).test_connection().endswith("; it keeps its data in SQLite, so the database settings aren't used")


def test_postgresql_without_a_login_shows_the_fields_filled_from_mealies_report(server):
    server.db_type, server.db_url = "postgres", "postgresql://******:******@postgres:5433/mealie"
    driver = app()
    assert driver.test_connection().endswith("; it uses PostgreSQL: add its database login to restore it")
    assert driver.card_info == {"database": "postgresql",
                                "database_hint": {"db_host": "postgres", "db_port": "5433", "db_name": "mealie"}}


def test_the_prefilled_fields_alone_dont_need_a_login(server):
    """Test connection fills in the host, port and name, and Save keeps
    them: until the login is given, they aren't the database's settings
    (#287's review)."""
    server.db_type = "postgres"
    prefilled = {key: DB[key] for key in ("db_host", "db_port", "db_name")}
    assert app(**prefilled).test_connection().endswith("; it uses PostgreSQL: add its database login to restore it")
    with pytest.raises(postgres.PostgresError, match="enter the database's password"):
        app(**prefilled, db_username="mealie").test_connection()
    with pytest.raises(MealieError, match="add its database login"):
        app(**prefilled).check_restore_target()


def test_postgresql_url_override_gives_no_hint(server):
    server.db_type, server.db_url = "postgres", "Postgres Url Overridden"
    driver = app()
    driver.test_connection()
    assert driver.card_info["database_hint"] == {}


def test_postgresql_with_a_login_runs_the_restore_checks(server, monkeypatch):
    server.db_type = "postgres"
    checked = []
    monkeypatch.setattr(MealieApp, "_check_database", lambda self, settings: checked.append(settings) or 18)
    assert app(**DB).test_connection().endswith(", its PostgreSQL 18 database ready for restores")
    assert checked[0].database == "mealie" and checked[0].username == "mealie"


# The database checks ----------------------------------------------------

class FakeDatabase:
    """postgres.query and login_role, answered by the SQL asked."""

    def __init__(self, monkeypatch, users=1, sessions=("mealie",), login="mealie", permission=True):
        self.users, self.sessions, self.login, self.permission = users, sessions, login, permission
        self.sql = []
        monkeypatch.setattr(postgres, "query", self.query)
        monkeypatch.setattr(postgres, "login_role", lambda label, settings, major: (self.login, False))

    def query(self, label, settings, sql, major=postgres.NEWEST, messages=(), **kwargs):
        self.sql.append(sql)
        if "FROM ONLY public.users" in sql:
            assert f"'{USER}'" in sql
            return [[str(self.users)]]
        if "pg_stat_activity" in sql:
            return [[name] for name in self.sessions]
        if "session_replication_role" in sql:
            assert sql == "BEGIN; SET LOCAL session_replication_role = 'replica'; ROLLBACK"
            if not self.permission:
                text = postgres.describe_error('ERROR:  permission denied to set parameter "session_replication_role"',
                                               settings, messages)
                raise postgres.PostgresError(f"{label}: {text}.")
            return []
        raise AssertionError(sql)


def settings():
    return postgres.make_settings("mealie", "postgres", "5432", "mealie", "mealie", "secret")


def test_the_database_must_hold_this_installs_user(server, monkeypatch):
    FakeDatabase(monkeypatch, users=0)
    with pytest.raises(MealieError, match="this database doesn't hold this Mealie's users"):
        app()._prove_its_own(settings(), 18)


def test_the_login_must_be_the_only_one_connected(server, monkeypatch):
    for sessions in ((), ("mealie", "pgadmin"), ("postgres",)):
        FakeDatabase(monkeypatch, sessions=sessions)
        with pytest.raises(MealieError, match="couldn't confirm that Mealie connects to this database with this login"):
            app()._check_sessions(settings(), 18)
    FakeDatabase(monkeypatch, sessions=("mealie", "mealie"))
    app()._check_sessions(settings(), 18)


def test_the_permission_check_says_what_mealie_needs(server, monkeypatch):
    FakeDatabase(monkeypatch, permission=False)
    with pytest.raises(postgres.PostgresError, match="isn't a superuser and doesn't have the permission Mealie needs "
                                                     "to restore: grant it SET ON PARAMETER session_replication_role"):
        app()._check_permission(settings(), 18)


def test_every_check_runs_after_the_shared_ones(server, monkeypatch):
    database = FakeDatabase(monkeypatch)
    shared = []
    monkeypatch.setattr(postgres, "check_app_database", lambda *args: shared.append(args) or 18)
    assert app(**DB)._check_database(settings()) == 18
    assert shared[0][4] is MealieApp._tables_problem or shared[0][4](set()) == MealieApp.db_not_theirs
    assert [sql.split()[0] for sql in database.sql] == ["SELECT", "BEGIN;"]


def test_mealies_tables(server):
    assert MealieApp._tables_problem({"alembic_version", "users", "groups", "households", "recipes",
                                      "long_live_tokens", "other"}) is None
    assert MealieApp._tables_problem({"users", "recipes"}) == MealieApp.db_not_theirs


# Backups ----------------------------------------------------------------

def test_a_backup_downloads_the_one_new_file_and_records_its_version(server, tmp_path):
    driver = app()
    path = driver.backup(str(tmp_path))
    name = "mealie_v3.33.0_2026.12.12.20.00.00.zip"
    assert open(path, "rb").read() == server.files[name][0]
    # As it is: Mealie gzips for a client that accepts it, and Content-Length is then the gzipped size.
    assert calls(server, "GET", "/api/utils/download")[0].headers["Accept-Encoding"] == "identity"
    assert driver.made_copy == {"name": name, "date": "2026.12.12.20.00.00.5"}
    assert driver.app_version() == "v3.33.0"
    assert not calls(server, "DELETE", f"/api/admin/backups/{name}")
    # The wait for Mealie's backup: up to 30 minutes.
    post = [kw for req, kw in server.sent if req.method == "POST"][0]
    assert post["timeout"] == (60, 30 * 60)
    # The app's copy, for #304.
    assert driver.copy_present(driver.made_copy)
    driver.delete_copy(driver.made_copy)
    assert name not in server.files


def test_no_new_file_fails_the_run(server, tmp_path):
    server.backup_makes = False
    with pytest.raises(MealieError, match=re.escape("Mealie couldn't make a backup: see its log, and check its data "
                                                    "folder has free space")):
        app().backup(str(tmp_path))


def test_more_than_one_new_file_fails_and_deletes_none(server, tmp_path):
    server.backup_extra = ["mine.zip"]
    driver = app()
    with pytest.raises(MealieError, match="Mealie made more than one backup during this run: run it again"):
        driver.backup(str(tmp_path))
    assert not getattr(driver, "made_copy", None)
    assert not calls(server, "DELETE", "/api/admin/backups/mine.zip")


def test_a_backup_saved_over_one_of_the_same_name_is_never_deleted(server, tmp_path, caplog):
    server.backup_name = OLD
    driver = app()
    driver.backup(str(tmp_path))
    assert not getattr(driver, "made_copy", None)
    assert f"saved this backup over {OLD}" in caplog.text


def test_a_failed_backup_names_the_file_it_left(server, tmp_path):
    server.backup_status = 500
    with pytest.raises(MealieError, match=r"couldn't make a backup \(HTTP 500\): see its log, and check its data folder "
                                          r"has free space; it left mealie_v3.33.0_2026.12.12.20.00.00.zip there"):
        app().backup(str(tmp_path))


@pytest.mark.parametrize("cut", ["timeout", 504, 524])
def test_a_backup_cut_off_says_mealie_may_still_be_making_it(server, tmp_path, monkeypatch, cut):
    if cut == "timeout":
        real = requests.adapters.HTTPAdapter.send

        def send(adapter, request, **kwargs):
            if request.method == "POST":
                raise requests.ReadTimeout("read timed out")
            return real(adapter, request, **kwargs)
        monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    else:
        server.backup_status = cut
    driver = app()
    said = "Mealie didn't answer within 30 minutes" if cut == "timeout" else \
        f"a proxy in front of Mealie gave up waiting (HTTP {cut})"
    with pytest.raises(MealieError, match=re.escape(f"{said}, so it may still be making the backup: check Mealie's "
                                                    "Backups page for a leftover file")):
        driver.backup(str(tmp_path))
    assert driver.late_copy == {"before": [OLD]}


def test_a_failed_download_never_shows_the_file_token(server, tmp_path):
    server.download_error = requests.ConnectionError
    with pytest.raises(MealieError) as caught:
        app().backup(str(tmp_path))
    assert "token" not in str(caught.value).replace("file token", "") and "file-token" not in str(caught.value)
    assert str(caught.value).endswith("failed (ConnectionError)")


def test_a_backup_named_without_a_release_version_fails(server, tmp_path):
    server.backup_name = "mealie_nightly-abc1234_2026.12.12.20.00.00.zip"
    driver = app()
    with pytest.raises(MealieError, match="without a release version"):
        driver.backup(str(tmp_path))
    assert driver.made_copy["name"] == server.backup_name  # kept by #304 like any other


# The archive check ------------------------------------------------------

def write(tmp_path, data, name="mealie.zip"):
    path = tmp_path / name
    path.write_bytes(data)
    return str(path)


@pytest.mark.archive_check
def test_the_archive_check_passes_mealies_own_zip(tmp_path):
    assert mealie.check_backup(write(tmp_path, mealie_zip())) == "a136609cde0f"
    archive_check.check("mealie", write(tmp_path, mealie_zip(), "mealie_20261212_120000.zip"))


@pytest.mark.parametrize("data, text", [
    (mealie_zip(secret=None), "data/.secret, Mealie's signing key, is missing from it"),
    (mealie_zip(secret=b""), "data/.secret, Mealie's signing key, is empty in it"),
    (mealie_zip(tables={"recipes": []}), "has no schema version (alembic_version)"),
    (mealie_zip(tables={"alembic_version": []}), "has no schema version (alembic_version)"),
    (mealie_zip(tables="{not json"), "database.json in it isn't valid JSON"),
    (mealie_zip(members=[("other.txt", b"x")]), "other.txt in it isn't part of a Mealie backup"),
    (b"not a zip", "it can't be opened (BadZipFile)"),
])
def test_the_archive_check_refuses_what_a_restore_needs_missing(tmp_path, data, text):
    with pytest.raises(MealieError, match=re.escape(text)):
        mealie.check_backup(write(tmp_path, data))


@pytest.mark.archive_check
def test_the_archive_check_refuses_a_damaged_zip(tmp_path):
    data = bytearray(mealie_zip())
    spot = data.find(b"RIFF image")
    data[spot] ^= 0xFF
    with pytest.raises(archive_check.ArchiveCheckError, match="data/recipes/1/images/original.webp in it is damaged"):
        archive_check.check("mealie", write(tmp_path, bytes(data)))


# Restores ---------------------------------------------------------------

def restore(server, tmp_path, driver=None, card_key=TOKEN):
    return (driver or app()).restore_from_file(write(tmp_path, mealie_zip(), "backup.zip"), card_key=card_key)


def test_a_restore_makes_a_safety_backup_uploads_restores_and_cleans_up(server, tmp_path):
    result = restore(server, tmp_path)
    safety = "mealie_v3.33.0_2026.12.12.20.00.00.zip"
    uploaded = server.restored[0]
    assert re.fullmatch(r"backuparr-restore_\d{4}(\.\d{2}){5}_[0-9a-f]{6}\.zip", uploaded)
    assert result == {"safety": safety, "uploaded": uploaded, "key_ok": True, "cleaned": True,
                      "old_database": f"mealie_{datetime.now(timezone.utc):%Y.%m.%d}.bak.db"}
    assert set(server.files) == {OLD}  # both deleted, the user's own kept
    order = [(req.method, req.path_url.split("?")[0]) for req, _kw in server.sent if req.method != "GET"]
    assert order == [("POST", "/api/admin/backups/upload"), ("POST", "/api/admin/backups"),
                     ("POST", f"/api/admin/backups/{uploaded}/restore"), ("DELETE", f"/api/admin/backups/{uploaded}"),
                     ("DELETE", f"/api/admin/backups/{safety}")]
    restore_post = [kw for req, kw in server.sent if req.path_url.endswith("/restore")][0]
    assert restore_post["timeout"] == (60, 30 * 60)


def test_a_restore_whose_card_token_stops_working_keeps_both_files(server, tmp_path, caplog):
    server.tokens_after_restore = {"other": True}
    driver = MealieApp("http://mealie:9000", "one-off")
    server.tokens["one-off"] = True
    result = restore(server, tmp_path, driver)
    assert result["key_ok"] is False and result["cleaned"] is False
    assert {result["safety"], result["uploaded"]} <= set(server.files)
    assert "restart Mealie, then run Test connection. If it fails, make a new API token" in caplog.text


def test_a_saved_token_that_cant_be_sent_never_fails_a_restore_that_worked(server, headers_encoded, tmp_path):
    result = restore(server, tmp_path, card_key="pasted-with-an-ellipsis\u2026")
    assert result["key_ok"] is False and len(server.restored) == 1


def test_a_restore_to_another_url_asks_for_a_restart_and_names_both_files(server, tmp_path, caplog):
    result = restore(server, tmp_path, card_key=None)
    assert result["key_ok"] is None and not result["cleaned"]
    assert "restart Mealie so it signs in with the restored signing key" in caplog.text
    assert result["uploaded"] in caplog.text and result["safety"] in caplog.text


def test_on_postgresql_mealie_keeps_no_copy_of_its_database(server, tmp_path, monkeypatch):
    server.db_type = "postgres"
    monkeypatch.setattr(MealieApp, "_check_database", lambda self, settings: 18)
    assert restore(server, tmp_path, app(**DB))["old_database"] is None


def test_on_postgresql_a_restore_needs_the_database_login(server, tmp_path):
    server.db_type = "postgres"
    with pytest.raises(MealieError, match="Mealie uses PostgreSQL: add its database login in Settings, or under Restore "
                                          "to a different target, to restore it. Nothing was changed."):
        restore(server, tmp_path)
    assert not [req for req, _kw in server.sent if req.method != "GET"]


def test_on_postgresql_a_login_that_fails_its_checks_changes_nothing(server, tmp_path, monkeypatch):
    server.db_type = "postgres"
    FakeDatabase(monkeypatch, permission=False)
    monkeypatch.setattr(postgres, "check_app_database", lambda *args: 18)
    with pytest.raises(MealieError, match="doesn't have the permission Mealie needs to restore.*Nothing was changed.$"):
        restore(server, tmp_path, app(**DB))
    assert not [req for req, _kw in server.sent if req.method != "GET"]


def test_a_damaged_backup_is_refused_before_anything_is_sent(server, tmp_path):
    with pytest.raises(MealieError, match="schema version"):
        app().restore_from_file(write(tmp_path, mealie_zip(tables={})), card_key=TOKEN)
    assert not server.sent


def test_a_failed_safety_backup_restores_nothing_and_deletes_the_upload(server, tmp_path):
    server.backup_makes = False
    with pytest.raises(MealieError, match="couldn't make a backup: see its log.*Nothing was restored.$"):
        restore(server, tmp_path)
    assert set(server.files) == {OLD} and not server.restored


def test_a_failed_upload_happens_before_the_safety_backup(server, tmp_path):
    server.upload_status = 500
    with pytest.raises(MealieError, match=r"couldn't upload the backup to Mealie \(.*\). Nothing was restored.$"):
        restore(server, tmp_path)
    assert set(server.files) == {OLD} and not server.restored
    assert not calls(server, "POST", "/api/admin/backups")


def test_a_backup_over_mealies_upload_limit_says_how_to_raise_it(server, tmp_path, monkeypatch):
    server.upload_status = 413
    with pytest.raises(MealieError, match=r"refused the upload as too large: set its MAX_UPLOAD_SIZE_MB \(1024 unless "
                                          r"it's set\) above the backup's 0 MiB, and a reverse proxy's limit too"):
        restore(server, tmp_path)
    # Refused while it's still sent: the connection drops.
    monkeypatch.setattr(mealie, "_DEFAULT_UPLOAD_LIMIT", 10)
    real = requests.adapters.HTTPAdapter.send

    def send(adapter, request, **kwargs):
        if request.path_url.endswith("/upload"):
            raise requests.ConnectionError("Connection aborted: BrokenPipeError")
        return real(adapter, request, **kwargs)
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    with pytest.raises(MealieError, match="MAX_UPLOAD_SIZE_MB"):
        restore(server, tmp_path)


def test_a_failed_restore_names_the_safety_backup_and_the_upload(server, tmp_path):
    server.restore_status = 500
    with pytest.raises(MealieError) as caught:
        restore(server, tmp_path)
    text = str(caught.value)
    assert "Mealie's restore failed (HTTP 500) - its log says why" in text
    assert "restore mealie_v3.33.0_2026.12.12.20.00.00.zip, the backup it made first" in text
    assert f"delete {server.restored[0]}, the uploaded backup" in text
    assert {server.restored[0], "mealie_v3.33.0_2026.12.12.20.00.00.zip"} <= set(server.files)


@pytest.mark.parametrize("cut", ["timeout", 502, 524])
def test_a_restore_cut_off_says_not_to_restart_or_try_again(server, tmp_path, monkeypatch, cut):
    if cut == "timeout":
        real = requests.adapters.HTTPAdapter.send

        def send(adapter, request, **kwargs):
            if request.path_url.endswith("/restore"):
                raise requests.ConnectionError(requests.packages.urllib3.exceptions.ProtocolError("dropped"))
            return real(adapter, request, **kwargs)
        monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    else:
        server.restore_status = cut
    said = "the connection to Mealie dropped" if cut == "timeout" else \
        f"a proxy in front of Mealie gave up waiting (HTTP {cut})"
    with pytest.raises(MealieError, match=re.escape(f"{said}, so it may still be restoring: don't restart Mealie or try "
                                                    "again until its log shows the restore has ended")):
        restore(server, tmp_path)


def test_an_upload_cut_off_names_the_file_mealie_may_still_save(server, tmp_path):
    server.upload_status = 504
    with pytest.raises(MealieError, match=r"gave up waiting \(HTTP 504\) during the upload, so Mealie may still save it "
                                          r"as backuparr-restore_.*\.zip: delete that on Mealie's Backups page"):
        restore(server, tmp_path)
    assert not calls(server, "POST", "/api/admin/backups")


def test_the_restore_tab_checks_the_database_login_while_mealie_runs(server, monkeypatch):
    server.db_type = "postgres"
    with pytest.raises(MealieError, match="add its database login"):
        app().check_restore_target()
    monkeypatch.setattr(MealieApp, "_check_database", lambda self, settings: 18)
    app(**DB).check_restore_target()
    server.db_type = "sqlite"
    app().check_restore_target()


# How it's wired in ------------------------------------------------------

def test_mealie_is_restored_by_backuparr_always_encrypted_and_recorded_only():
    meta = app_meta("mealie")
    assert restore_supported("mealie") and always_encrypted("mealie") and meta["pins_certificate"]
    assert meta["postgres"] and meta["multi_instance"]
    assert "mealie" in restore_version.RECORDED_ONLY and "mealie" not in restore_version.STOPPED_FOR_RESTORE
    assert backup.DRIVERS["mealie"] is MealieApp


def test_the_finished_messages():
    done = restore_actions.RESTORES["mealie"].done
    base = {"safety": "s.zip", "uploaded": "u.zip", "old_database": None}
    assert done({**base, "key_ok": True, "cleaned": True}) == "{name} restore complete"
    assert "restart Mealie, then run Test connection" in done({**base, "key_ok": False, "cleaned": False})
    assert "delete u.zip and s.zip" in done({**base, "key_ok": None, "cleaned": False})
    assert "kept its old database as mealie_2026.12.12.bak.db" in done(
        {**base, "key_ok": True, "cleaned": True, "old_database": "mealie_2026.12.12.bak.db"})


def test_the_restore_passes_the_card_key_and_flags_leftovers(server, tmp_path, monkeypatch):
    got = {}

    def restore_from_file(self, path, card_key=None):
        got["card_key"] = card_key
        return {"safety": "s", "uploaded": "u", "key_ok": None, "cleaned": False, "old_database": None}
    monkeypatch.setattr(MealieApp, "restore_from_file", restore_from_file)
    result = restore_actions.restore_app("mealie", {"url": "http://mealie:9000", "api_key": TOKEN}, str(tmp_path),
                                         "x.zip", card_key="card")
    assert got["card_key"] == "card" and result["attention"] is True


def test_a_download_shorter_than_mealie_said_fails(server, tmp_path, monkeypatch):
    real = requests.adapters.HTTPAdapter.send

    def send(adapter, request, **kwargs):
        res = real(adapter, request, **kwargs)
        if request.path_url.startswith("/api/utils/download"):
            res.headers["Content-Length"] = str(int(res.headers["Content-Length"]) + 10)
        return res
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    with pytest.raises(MealieError, match="was cut short - back up again"):
        app().backup(str(tmp_path))


def test_folders_mealie_doesnt_make_are_named_before_and_after_a_failed_restore(server, tmp_path, caplog):
    path = write(tmp_path, mealie_zip(members=[("data/img/logo.png", b"png"), ("data/debug/a/b.txt", b"x"),
                                               ("data/mealie_2026.12.12.bak.db", b"db")]), "backup.zip")
    assert mealie.other_folders(path) == ["debug", "img"]
    server.restore_status = 500
    with pytest.raises(MealieError, match="If it says a folder is missing, create data/debug and data/img in Mealie's "
                                          "data folder and restore backuparr-restore_.* again there"):
        app().restore_from_file(path, card_key=TOKEN)
    assert "the backup holds data/debug and data/img, which Mealie doesn't make itself" in caplog.text
    assert mealie.other_folders(write(tmp_path, mealie_zip())) == []


def test_a_backups_or_temp_subfolder_is_left_out_of_the_upload(server, tmp_path, caplog):
    """Mealie's restore replaces each folder a backup holds: a file in a
    subfolder of data/backups would make it delete every backup it keeps,
    the one it makes first included (#287's review). The upload leaves out
    data/backups/ and data/.temp/; the stored backup is unchanged."""
    members = [("data/backups/old/readme.txt", b"notes"), ("data/.temp/x/y.txt", b"t"), ("data/recipes/2/a.webp", b"w")]
    path = write(tmp_path, mealie_zip(members=members), "backup.zip")
    before = open(path, "rb").read()
    result = app().restore_from_file(path, card_key=TOKEN)
    (_name, data), = server.uploads
    with zipfile.ZipFile(io.BytesIO(data)) as sent:
        names = sent.namelist()
        assert sent.testzip() is None and sent.read("data/recipes/2/a.webp") == b"w"
    assert "data/backups/old/readme.txt" not in names and "data/.temp/x/y.txt" not in names
    assert {"database.json", "data/.secret", "data/recipes/1/images/original.webp"} <= set(names)
    assert open(path, "rb").read() == before and result["cleaned"]
    assert ("2 files in data/backups or data/.temp aren't restored (data/backups/old/readme.txt, data/.temp/x/y.txt)"
            in caplog.text)
    assert not list(tmp_path.glob("mealie-*"))  # the copy is removed


def test_a_backup_without_those_folders_is_uploaded_as_it_is(server, tmp_path):
    path = write(tmp_path, mealie_zip(members=[("data/recipes/2/a.webp", b"w")]))
    assert mealie.restorable_copy(path, str(tmp_path)) == (path, [])
    app().restore_from_file(path, card_key=TOKEN)
    assert server.uploads[0][1] == open(path, "rb").read()
