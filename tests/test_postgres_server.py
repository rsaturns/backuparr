"""apps/postgres.py against real PostgreSQL servers (#301), with the clients
the image ships. scripts/test_postgres.sh starts PostgreSQL 16, 17 and 18
and runs these in the test image (CI's postgres job); anywhere else they're
skipped. BACKUPARR_TEST_POSTGRES names the servers ("16=host,17=host,...")
and BACKUPARR_TEST_POSTGRES_PASSWORD is their superuser's password. The
servers ask for MD5 by pg_hba.conf, so a login stored as SCRAM signs in
with SCRAM and one stored as MD5 is asked for MD5."""
import os
import secrets
import subprocess
import time

import pytest

from apps import postgres

SERVERS = dict(pair.split("=", 1) for pair in os.environ.get("BACKUPARR_TEST_POSTGRES", "").split(",") if "=" in pair)
SUPERUSER_PASSWORD = os.environ.get("BACKUPARR_TEST_POSTGRES_PASSWORD", "")
PASSWORD = secrets.token_hex(12)

pytestmark = pytest.mark.skipif(not SERVERS or not SUPERUSER_PASSWORD,
                                reason="no PostgreSQL servers (scripts/test_postgres.sh runs these)")


def at(major, database="postgres", user="postgres", password=None):
    return postgres.Settings(SERVERS[str(major)], 5432, database, user,
                             password or (SUPERUSER_PASSWORD if user == "postgres" else PASSWORD))


def su(major, sql, database="postgres"):
    return postgres.query("test", at(major, database), sql, major=major, read_only=False)


@pytest.fixture(params=sorted(int(major) for major in SERVERS) or [postgres.NEWEST])
def server(request):
    """A server with an app's login owning appdb (a table, a sequence, a
    view, data), a read-only login and a login that can't read: all new."""
    major = request.param
    tag = secrets.token_hex(4)
    names = {"app": f"app_{tag}", "ro": f"ro_{tag}", "nobody": f"nobody_{tag}", "db": f"appdb_{tag}"}
    su(major, f"CREATE ROLE {names['app']} LOGIN PASSWORD {postgres.literal(PASSWORD)}")
    su(major, f"CREATE ROLE {names['ro']} LOGIN PASSWORD {postgres.literal(PASSWORD)}")
    su(major, f"GRANT pg_read_all_data TO {names['ro']}")
    su(major, f"CREATE ROLE {names['nobody']} LOGIN PASSWORD {postgres.literal(PASSWORD)}")
    su(major, f"CREATE DATABASE {names['db']} OWNER {names['app']}")
    postgres.query("test", at(major, names["db"], names["app"]), """
        CREATE TABLE "Movies" (id serial PRIMARY KEY, title text NOT NULL);
        INSERT INTO "Movies" (title) SELECT 'movie ' || g FROM generate_series(1, 500) g;
        CREATE VIEW "Titles" AS SELECT title FROM "Movies";
    """, major=major, read_only=False)
    yield major, names
    su(major, f"DROP DATABASE IF EXISTS {names['db']} WITH (FORCE)")
    for role in ("app", "ro", "nobody"):
        su(major, f"DROP ROLE IF EXISTS {names[role]}")


def count(major, names):
    rows = postgres.query("test", at(major, names["db"], names["app"]), 'SELECT count(*) FROM "Movies"', major=major)
    return int(rows[0][0])


def test_the_read_check_passes_a_read_only_login_and_refuses_one_that_cant_read(server):
    major, names = server
    assert postgres.check_readable("radarr", at(major, names["db"], names["ro"])) == major
    with pytest.raises(postgres.PostgresError, match="the database login can't read 3 of its tables"):  # the table, its sequence and the view
        postgres.check_readable("radarr", at(major, names["db"], names["nobody"]))


def test_a_dump_by_the_read_only_login_restores_with_the_apps_own(server, tmp_path):
    major, names = server
    dump = str(tmp_path / "postgresql.dump")
    postgres.dump("radarr", at(major, names["db"], names["ro"]), major, dump)
    postgres.check_dump("radarr", None, major, dump)
    contents = postgres.dump_contents("radarr", None, major, dump)
    assert contents.major == major and ("public", "Movies") in contents.tables and contents.owners == {names["app"]}
    owner = at(major, names["db"], names["app"])
    postgres.query("test", owner, "DELETE FROM \"Movies\" WHERE id > 100", major=major, read_only=False)
    assert count(major, names) == 100
    assert postgres.check_restore("radarr", owner, contents) == major
    postgres.restore("radarr", owner, major, dump)
    assert count(major, names) == 500


def test_a_damaged_dump_fails_its_check(server, tmp_path):
    major, names = server
    dump = tmp_path / "postgresql.dump"
    postgres.dump("radarr", at(major, names["db"], names["ro"]), major, str(dump))
    data = dump.read_bytes()
    dump.write_bytes(data[:len(data) // 2])
    with pytest.raises(postgres.PostgresError):
        postgres.check_dump("radarr", None, major, str(dump))


def test_what_stops_a_restore_changes_nothing(server, tmp_path):
    major, names = server
    dump = str(tmp_path / "postgresql.dump")
    postgres.dump("radarr", at(major, names["db"], names["ro"]), major, dump)
    contents = postgres.dump_contents("radarr", None, major, dump)
    with pytest.raises(postgres.PostgresError, match="can't replace"):
        postgres.check_restore("radarr", at(major, names["db"], names["ro"]), contents)
    with pytest.raises(postgres.PostgresError):  # without the check, pg_restore refuses too, all or nothing
        postgres.restore("radarr", at(major, names["db"], names["ro"]), major, dump)
    assert count(major, names) == 500
    # A newer table with a foreign key into a restored one.
    owner = at(major, names["db"], names["app"])
    postgres.query("test", owner, 'CREATE TABLE "Extra" (movie int REFERENCES "Movies"(id))', major=major, read_only=False)
    with pytest.raises(postgres.PostgresError, match=r"has a table the backup doesn't \(Extra\)"):
        postgres.check_restore("radarr", owner, contents)


def test_another_apps_database_is_never_replaced(server, tmp_path):
    """A Radarr backup aimed at Sonarr's database on the same server, owned by
    the same login, as the Servarr wiki sets them up (#326's review)."""
    major, names = server
    dump = str(tmp_path / "postgresql.dump")
    postgres.dump("radarr", at(major, names["db"], names["ro"]), major, dump)
    contents = postgres.dump_contents("radarr", None, major, dump)
    other = f"other_{names['db']}"
    su(major, f"CREATE DATABASE {other} OWNER {names['app']}")
    try:
        owner = at(major, other, names["app"])
        postgres.query("test", owner, 'CREATE TABLE "Series" (id int); CREATE TABLE "Movies" (id int)', major=major,
                       read_only=False)
        with pytest.raises(postgres.PostgresError, match=r"has a table the backup doesn't \(Series\)"):
            postgres.check_restore("radarr", owner, contents)
        # An empty database is fine: a new install's, before the app started.
        su(major, f"DROP DATABASE {other} WITH (FORCE)")
        su(major, f"CREATE DATABASE {other} OWNER {names['app']}")
        assert postgres.check_restore("radarr", at(major, other, names["app"]), contents) == major
    finally:
        su(major, f"DROP DATABASE IF EXISTS {other} WITH (FORCE)")


def test_another_session_stops_the_restore(server, tmp_path):
    major, names = server
    dump = str(tmp_path / "postgresql.dump")
    postgres.dump("radarr", at(major, names["db"], names["ro"]), major, dump)
    contents = postgres.dump_contents("radarr", None, major, dump)
    env = {**os.environ, "PGPASSWORD": PASSWORD}  # a test's own session, not Backuparr's
    session = subprocess.Popen([postgres.client(major, "psql"), "-h", SERVERS[str(major)], "-U", names["app"], "-d",
                                names["db"], "-c", "SELECT pg_sleep(20)"], env=env, stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL)
    try:
        owner = at(major, names["db"], names["app"])
        for _ in range(100):
            if postgres.other_sessions("radarr", owner, major):
                break
        with pytest.raises(postgres.PostgresError, match="other session is using the database"):
            postgres.check_restore("radarr", owner, contents)
    finally:
        session.kill()
        session.wait()


def test_a_dump_from_another_major_version_is_refused(server, tmp_path):
    major, names = server
    others = [int(m) for m in SERVERS if int(m) != major]
    if not others:
        pytest.skip("only one server")
    other = others[0]
    su(other, f"CREATE DATABASE other_{names['db']}")
    try:
        dump = str(tmp_path / "other.dump")
        postgres.dump("radarr", at(other, f"other_{names['db']}"), other, dump)
        contents = postgres.dump_contents("radarr", None, other, dump)
        with pytest.raises(postgres.PostgresError, match=f"from PostgreSQL {other} and the server runs PostgreSQL {major}"):
            postgres.check_restore("radarr", at(major, names["db"], names["app"]), contents)
    finally:
        su(other, f"DROP DATABASE IF EXISTS other_{names['db']}")


def test_a_login_the_server_asks_for_an_md5_password_is_refused(server):
    major, names = server
    md5 = f"md5_{names['db']}"
    su(major, f"SET password_encryption = 'md5'; CREATE ROLE {md5} LOGIN PASSWORD {postgres.literal(PASSWORD)}")
    try:
        with pytest.raises(postgres.PostgresError, match="didn't ask for a SCRAM password"):
            postgres.server_major("radarr", at(major, names["db"], md5))
    finally:
        su(major, f"DROP ROLE IF EXISTS {md5}")


def test_the_settings_cant_add_connection_options(server):
    major, names = server
    with pytest.raises(postgres.PostgresError, match="there's no database with that name"):
        postgres.server_major("radarr", at(major, f"{names['db']} sslmode=disable", names["app"]))


def test_a_restore_waiting_on_a_lock_stops_and_changes_nothing(server, tmp_path, monkeypatch):
    """The dump's script sets lock_timeout to 0, so a watcher cancels the
    restore's own session (#326's review). A session that starts after the
    checks holds a lock past the limit (3 s here)."""
    major, names = server
    monkeypatch.setattr(postgres, "RESTORE_LOCK_WAIT_S", 3)
    monkeypatch.setattr(postgres, "_WATCH_EVERY_S", 0.5)
    dump = str(tmp_path / "postgresql.dump")
    postgres.dump("radarr", at(major, names["db"], names["ro"]), major, dump)
    owner = at(major, names["db"], names["app"])
    postgres.query("test", owner, 'DELETE FROM "Movies" WHERE id > 100', major=major, read_only=False)
    env = {**os.environ, "PGPASSWORD": PASSWORD}
    holder = subprocess.Popen([postgres.client(major, "psql"), "-h", SERVERS[str(major)], "-U", names["app"], "-d",
                               names["db"], "-c", 'BEGIN; SELECT count(*) FROM "Movies"; SELECT pg_sleep(30); COMMIT;'],
                              env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        # Its lock taken, not just its session started (#326's third review).
        for _ in range(200):
            held = postgres.query("test", at(major, names["db"]), "SELECT count(*) FROM pg_locks l JOIN pg_class c "
                                  "ON c.oid = l.relation WHERE c.relname = 'Movies' AND l.granted "
                                  "AND l.pid <> pg_backend_pid()", major=major)
            if held[0][0] != "0":
                break
            time.sleep(0.05)
        else:
            pytest.fail("the other session never took its lock")
        with pytest.raises(postgres.PostgresError, match="another session held a lock on the database for over 3 s"):
            postgres.restore("radarr", owner, major, dump)
    finally:
        holder.kill()
        holder.wait()
    assert count(major, names) == 100  # nothing changed


def test_a_public_schema_granted_to_the_app_restores_with_its_own_login(server, tmp_path):
    """PostgreSQL 15+: a database owned by the superuser, its public schema
    granted to the app. The dump's ACL entry names pg_database_owner, which
    isn't an owner to check (#326's review)."""
    major, names = server
    db = f"granted_{names['db']}"
    su(major, f"CREATE DATABASE {db}")
    try:
        su(major, f"GRANT ALL ON SCHEMA public TO {names['app']}", database=db)
        owner = at(major, db, names["app"])
        postgres.query("test", owner, 'CREATE TABLE "Series" (id int); INSERT INTO "Series" VALUES (1)', major=major,
                       read_only=False)
        dump = str(tmp_path / "granted.dump")
        postgres.dump("sonarr", owner, major, dump)
        contents = postgres.dump_contents("sonarr", None, major, dump)
        assert contents.owners == {names["app"]}
        assert postgres.check_restore("sonarr", owner, contents) == major
        postgres.restore("sonarr", owner, major, dump)
    finally:
        su(major, f"DROP DATABASE IF EXISTS {db} WITH (FORCE)")



def test_another_roles_session_counts(server):
    """PostgreSQL hides the type of another role's session from the login,
    but not its role (#326's third review)."""
    major, names = server
    other = f"other_{names['db']}"
    su(major, f"CREATE ROLE {other} LOGIN PASSWORD {postgres.literal(PASSWORD)}")
    env = {**os.environ, "PGPASSWORD": PASSWORD}
    session = subprocess.Popen([postgres.client(major, "psql"), "-h", SERVERS[str(major)], "-U", other, "-d", names["db"],
                                "-c", "SELECT pg_sleep(20)"], env=env, stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL)
    try:
        owner = at(major, names["db"], names["app"])
        for _ in range(200):
            if postgres.other_sessions("radarr", owner, major):
                break
            time.sleep(0.05)
        assert postgres.other_sessions("radarr", owner, major) == 1
    finally:
        session.kill()
        session.wait()
        su(major, f"DROP ROLE IF EXISTS {other}")


def test_an_extensions_own_objects_are_the_extensions(server, tmp_path):
    """citext's 48 functions and types aren't the login's to replace one by
    one: the extension check says whose it is (#326's third review)."""
    major, names = server
    db = f"ext_{names['db']}"
    su(major, f"CREATE DATABASE {db} OWNER {names['app']}")
    try:
        su(major, "CREATE EXTENSION citext", database=db)
        owner = at(major, db, names["app"])
        postgres.query("test", owner, 'CREATE TABLE "Movies" (id int, title citext)', major=major, read_only=False)
        dump = str(tmp_path / "ext.dump")
        postgres.dump("radarr", owner, major, dump)
        contents = postgres.dump_contents("radarr", None, major, dump)
        with pytest.raises(postgres.PostgresError, match="the extension citext belongs to another role"):
            postgres.check_restore("radarr", owner, contents)
        # Its owner can restore it.
        assert postgres.check_restore("radarr", at(major, db), contents) == major
    finally:
        su(major, f"DROP DATABASE IF EXISTS {db} WITH (FORCE)")


def test_a_table_forcing_row_level_security_on_its_owner_is_refused(server):
    """FORCE ROW LEVEL SECURITY binds the owner too, so pg_dump would fail
    (#326's third review)."""
    major, names = server
    owner = at(major, names["db"], names["app"])
    postgres.query("test", owner, 'ALTER TABLE "Movies" ENABLE ROW LEVEL SECURITY; ALTER TABLE "Movies" FORCE ROW LEVEL '
                                  'SECURITY; CREATE POLICY hide ON "Movies" USING (false)', major=major, read_only=False)
    with pytest.raises(postgres.PostgresError, match="row-level security this login can't read in full"):
        postgres.check_readable("radarr", owner)
