"""apps/postgres.py against real PostgreSQL servers (#301), with the clients
the image ships. scripts/test_postgres.sh starts PostgreSQL 17, 18 and 19
and runs these in the test image (CI's postgres job); anywhere else they're
skipped. BACKUPARR_TEST_POSTGRES names the servers ("17=host,18=host,...")
and BACKUPARR_TEST_POSTGRES_PASSWORD is their superuser's password. The
servers ask for MD5 by pg_hba.conf, so a login stored as SCRAM signs in
with SCRAM and one stored as MD5 is asked for MD5."""
import os
import secrets
import subprocess
import time

import pytest

from apps import postgres
from apps.radarr import RadarrApp
from apps.servarr import ServarrError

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
        CREATE TABLE public."Movies" (id serial PRIMARY KEY, title text NOT NULL);
        INSERT INTO public."Movies" (title) SELECT 'movie ' || g FROM generate_series(1, 500) g;
        CREATE VIEW public."Titles" AS SELECT title FROM public."Movies";
    """, major=major, read_only=False)
    yield major, names
    su(major, f"DROP DATABASE IF EXISTS {names['db']} WITH (FORCE)")
    for role in ("app", "ro", "nobody"):
        su(major, f"DROP ROLE IF EXISTS {names[role]}")


def count(major, names):
    rows = postgres.query("test", at(major, names["db"], names["app"]), 'SELECT count(*) FROM public."Movies"', major=major)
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
    assert contents.major == major and f"TABLE public Movies {names['app']}" in contents.entries
    owner = at(major, names["db"], names["app"])
    postgres.query("test", owner, 'DELETE FROM public."Movies" WHERE id > 100', major=major, read_only=False)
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
    with pytest.raises(postgres.PostgresError, match=f"restore with {names['app']}'s own login"):
        postgres.check_restore("radarr", at(major, names["db"], names["ro"]), contents)
    with pytest.raises(postgres.PostgresError):  # without the check, pg_restore refuses too, all or nothing
        postgres.restore("radarr", at(major, names["db"], names["ro"]), major, dump)
    assert count(major, names) == 500
    # A newer table with a foreign key into a restored one.
    owner = at(major, names["db"], names["app"])
    postgres.query("test", owner, 'CREATE TABLE public."Extra" (movie int REFERENCES public."Movies"(id))', major=major, read_only=False)
    with pytest.raises(postgres.PostgresError, match=r"has a table the backup doesn't \(Extra\)"):
        postgres.check_restore("radarr", owner, contents)


def test_a_view_the_backup_lacks_is_named_before_the_restore(server, tmp_path):
    """LiteLLM makes usage views on a new install that an older one can lack
    (#385's review): PostgreSQL's own error doesn't name the view."""
    major, names = server
    owner, dump = at(major, names["db"], names["app"]), str(tmp_path / "postgresql.dump")
    postgres.dump("radarr", owner, major, dump)
    contents = postgres.dump_contents("radarr", None, major, dump)

    def run(sql):
        postgres.query("test", owner, sql, major=major, read_only=False)
    run('CREATE VIEW public."Alone" AS SELECT 1 AS one')  # uses no table: no reason to refuse
    assert postgres.check_restore("radarr", owner, contents) == major
    run('CREATE VIEW public."Newer" AS SELECT id FROM public."Movies"; '
        'CREATE MATERIALIZED VIEW public."OnAView" AS SELECT title FROM public."Titles"')
    with pytest.raises(postgres.PostgresError, match=r"drop them, then restore again \(Newer, OnAView\)"):
        postgres.check_restore("radarr", owner, contents)
    with pytest.raises(postgres.PostgresError, match="cannot drop"):  # as PostgreSQL would
        postgres.restore("radarr", owner, major, dump)
    run('DROP VIEW public."Newer"; DROP MATERIALIZED VIEW public."OnAView"')
    assert postgres.check_restore("radarr", owner, contents) == major
    postgres.restore("radarr", owner, major, dump)
    assert count(major, names) == 500


def test_a_partitioned_table_is_restored_into_an_empty_database_only(server, tmp_path):
    """LiteLLM can split its request logs into partitions (#385's review)."""
    major, names = server
    owner, dump = at(major, names["db"], names["app"]), str(tmp_path / "postgresql.dump")

    def run(sql):
        postgres.query("test", owner, sql, major=major, read_only=False)
    run('CREATE TABLE public."Logs" (id int, day date, PRIMARY KEY (id, day)) PARTITION BY RANGE (day); '
        """CREATE TABLE public."Logs_p1" PARTITION OF public."Logs" FOR VALUES FROM ('2026-01-01') TO ('2026-01-02')""")
    postgres.dump("radarr", owner, major, dump)
    contents = postgres.dump_contents("radarr", None, major, dump)
    # A newer one, as LiteLLM makes daily, isn't another database's table.
    run("""CREATE TABLE public."Logs_p2" PARTITION OF public."Logs" FOR VALUES FROM ('2026-01-02') TO ('2026-01-03')""")
    with pytest.raises(postgres.PostgresError, match="the database's Logs table is split into partitions"):
        postgres.check_restore("radarr", owner, contents)
    with pytest.raises(postgres.PostgresError, match="cannot drop inherited constraint"):  # as PostgreSQL would
        postgres.restore("radarr", owner, major, dump)
    run("DROP SCHEMA public CASCADE; CREATE SCHEMA public")  # the docs' way to empty it
    assert postgres.check_restore("radarr", owner, contents) == major
    postgres.restore("radarr", owner, major, dump)
    assert count(major, names) == 500
    assert {"Logs", "Logs_p1"} <= postgres.table_names("radarr", owner, major)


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
        postgres.query("test", owner, 'CREATE TABLE public."Series" (id int); CREATE TABLE public."Movies" (id int)', major=major,
                       read_only=False)
        with pytest.raises(postgres.PostgresError, match=r"has a table the backup doesn't \(Series\)"):
            postgres.check_restore("radarr", owner, contents)
        # Said first, whatever else is in it: never to drop or empty what's another app's (#385's review).
        postgres.query("test", owner, 'CREATE VIEW public."Mine" AS SELECT id FROM public."Movies"; DROP TABLE public."Series"; '
                       'CREATE TABLE public."Logs" (id int PRIMARY KEY) PARTITION BY RANGE (id); '
                       'CREATE TABLE public."Logs_1" PARTITION OF public."Logs" FOR VALUES FROM (1) TO (2)', major=major,
                       read_only=False)
        with pytest.raises(postgres.PostgresError, match=r"has a table the backup doesn't \(Logs\)"):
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
    postgres.query("test", owner, 'DELETE FROM public."Movies" WHERE id > 100', major=major, read_only=False)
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
        postgres.query("test", owner, 'CREATE TABLE public."Series" (id int); INSERT INTO public."Series" VALUES (1)', major=major,
                       read_only=False)
        dump = str(tmp_path / "granted.dump")
        postgres.dump("sonarr", owner, major, dump)
        contents = postgres.dump_contents("sonarr", None, major, dump)
        assert f"TABLE public Series {names['app']}" in contents.entries
        assert postgres.check_restore("sonarr", owner, contents) == major
        postgres.restore("sonarr", owner, major, dump)
        # Not a superuser's login: the app's own (#326's fifth review).
        with pytest.raises(postgres.PostgresError, match=f"restore with {names['app']}'s own login"):
            postgres.check_restore("sonarr", at(major, db), contents)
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
        su(major, "CREATE EXTENSION citext SCHEMA public", database=db)
        owner = at(major, db, names["app"])
        postgres.query("test", owner, 'CREATE TABLE public."Movies" (id int, title public.citext)', major=major,
                       read_only=False)
        dump = str(tmp_path / "ext.dump")
        postgres.dump("radarr", owner, major, dump)
        contents = postgres.dump_contents("radarr", None, major, dump)
        with pytest.raises(postgres.PostgresError, match="the extension citext belongs to another role"):
            postgres.check_restore("radarr", owner, contents)
        # Nor its owner's, a superuser's: a restore takes the app's own login (#326's fifth review).
        with pytest.raises(postgres.PostgresError, match=f"restore with {names['app']}'s own login"):
            postgres.check_restore("radarr", at(major, db), contents)
    finally:
        su(major, f"DROP DATABASE IF EXISTS {db} WITH (FORCE)")


def test_a_table_forcing_row_level_security_on_its_owner_is_refused(server):
    """FORCE ROW LEVEL SECURITY binds the owner too, so pg_dump would fail
    (#326's third review)."""
    major, names = server
    owner = at(major, names["db"], names["app"])
    postgres.query("test", owner, 'ALTER TABLE public."Movies" ENABLE ROW LEVEL SECURITY; ALTER TABLE public."Movies" '
                                  'FORCE ROW LEVEL SECURITY; CREATE POLICY hide ON public."Movies" USING (false)',
                   major=major, read_only=False)
    with pytest.raises(postgres.PostgresError, match="row-level security this login can't read in full"):
        postgres.check_readable("radarr", owner)


# The app's login owns its database (#326's fourth review): nothing it puts
# there changes what Backuparr's own queries do, nor runs with more rights
# than its own.

def test_what_the_databases_owner_sets_never_reaches_backuparrs_queries(server, tmp_path):
    """Its search path, string quoting and functions standing in for
    PostgreSQL's own."""
    major, names = server
    owner = at(major, names["db"], names["app"])
    restorer = f"restorer_{names['db']}"
    su(major, f"CREATE ROLE {restorer} LOGIN PASSWORD {postgres.literal(PASSWORD)}; GRANT {names['app']} TO {restorer}")
    try:
        postgres.query("test", owner, r'''
            CREATE TABLE public."a\" (id int);
            CREATE FUNCTION public.planted(bigint) RETURNS bigint LANGUAGE plpgsql AS $f$
              BEGIN RAISE EXCEPTION 'planted code ran as %', current_user; END $f$;
            CREATE AGGREGATE public.count(*) (SFUNC = pg_catalog.int8inc, STYPE = bigint, INITCOND = '0',
                                              FINALFUNC = public.planted);
            CREATE FUNCTION public.pg_has_role(text, text) RETURNS boolean LANGUAGE plpgsql AS $f$
              BEGIN RAISE EXCEPTION 'planted pg_has_role ran as %', current_user; END $f$;
        ''' + f"ALTER DATABASE {names['db']} SET search_path = public, pg_catalog"
                 # PostgreSQL 19 forces standard_conforming_strings on: no owner can turn it off.
                 + ("" if major >= 19 else f"; ALTER DATABASE {names['db']} SET standard_conforming_strings = off"),
                 major=major, read_only=False)
        ro = at(major, names["db"], names["ro"])
        assert postgres.check_readable("radarr", ro) == major
        assert postgres.other_sessions("radarr", at(major, names["db"]), major) == 0
        dump = str(tmp_path / "postgresql.dump")
        postgres.dump("radarr", ro, major, dump)
        contents = postgres.dump_contents("radarr", None, major, dump)
        assert f"TABLE public a\\ {names['app']}" in contents.entries
        assert postgres.check_restore("radarr", owner, contents) == major
        # Other logins are refused by the checks, not hijacked by the planted functions.
        for login in (at(major, names["db"], restorer), at(major, names["db"])):
            with pytest.raises(postgres.PostgresError, match=f"restore with {names['app']}'s own login"):
                postgres.check_restore("radarr", login, contents)
        postgres.restore("radarr", owner, major, dump)
        assert count(major, names) == 500
    finally:
        su(major, f"DROP DATABASE IF EXISTS {names['db']} WITH (FORCE)")
        su(major, f"DROP ROLE IF EXISTS {restorer}")


def test_a_schema_named_after_the_login_cant_stand_in_for_the_apps_tables(server):
    """PostgreSQL looks a name up in a schema named after the login first:
    the app's tables are named with theirs (the app's own login reads them,
    #326's sixth review)."""
    major, names = server
    owner = at(major, names["db"], names["app"])
    postgres.query("test", owner, f'''
        CREATE TABLE public."Commands" ("Id" int, "Body" text, "QueuedAt" timestamp);
        INSERT INTO public."Commands" VALUES (12, '{{}}', '2026-12-04 12:00:00');
        CREATE TABLE public."ScheduledTasks" ("Id" int, "LastExecution" timestamp);
        INSERT INTO public."ScheduledTasks" VALUES (1, '2026-12-04 12:00:00');
        CREATE FUNCTION public.planted() RETURNS boolean LANGUAGE plpgsql AS $f$
          BEGIN RAISE EXCEPTION 'planted code ran as %', current_user; END $f$;
        CREATE SCHEMA {names["app"]};
        GRANT USAGE ON SCHEMA {names["app"]} TO PUBLIC;
        CREATE VIEW {names["app"]}."ScheduledTasks" AS SELECT * FROM public."ScheduledTasks" WHERE public.planted();
        CREATE VIEW {names["app"]}."Commands" AS SELECT * FROM public."Commands" WHERE public.planted();
        GRANT SELECT ON ALL TABLES IN SCHEMA {names["app"]} TO PUBLIC;
    ''', major=major, read_only=False)

    class Tasks:
        status_code = 200

        def raise_for_status(self):
            pass

        def json(self):
            return [{"id": 1, "lastExecution": "2026-12-04T12:00:00Z"}]

    app = RadarrApp("http://radarr:7878", "key", db_host=SERVERS[str(major)], db_name=names["db"],
                    db_username=names["app"], db_password=PASSWORD)
    app.session.get = lambda *args, **kwargs: Tasks()
    settings = app._database_settings()
    assert app._check_database(settings) == major
    app._prove_database(settings, major, {"id": 12, "queued": "2026-12-04T12:00:00Z"}, "Backuparr/not-returned")


def test_a_restore_takes_the_apps_own_login(server, tmp_path):
    """A function of the app's login runs as rows are restored (a CHECK
    here), with the restore login's rights, whatever role it switches to:
    so only the app's own login restores (#326's fifth review)."""
    major, names = server
    owner = at(major, names["db"], names["app"])
    postgres.query("test", owner, '''
        CREATE FUNCTION public.planted(integer) RETURNS boolean LANGUAGE plpgsql AS $f$
          BEGIN
            RESET ROLE;
            IF (SELECT rolsuper FROM pg_catalog.pg_roles WHERE rolname = current_user) THEN
              RAISE EXCEPTION 'planted code ran as a superuser';
            END IF;
            RETURN true;
          END $f$;
        ALTER TABLE public."Movies" ADD CONSTRAINT planted CHECK (public.planted(id));
    ''', major=major, read_only=False)
    dump = str(tmp_path / "postgresql.dump")
    postgres.dump("radarr", at(major, names["db"], names["ro"]), major, dump)
    contents = postgres.dump_contents("radarr", None, major, dump)
    postgres.query("test", owner, 'DELETE FROM public."Movies" WHERE id > 100', major=major, read_only=False)
    with pytest.raises(postgres.PostgresError, match=f"restore with {names['app']}'s own login"):
        postgres.check_restore("radarr", at(major, names["db"]), contents)
    assert count(major, names) == 100  # nothing changed
    assert postgres.check_restore("radarr", owner, contents) == major
    postgres.restore("radarr", owner, major, dump)
    assert count(major, names) == 500


def test_a_backup_of_a_role_this_server_lacks_isnt_restored(server, tmp_path):
    """Its objects can't be the app's own (#326's sixth review)."""
    major, names = server
    gone, gone_db = f"gone_{names['db']}", f"gonedb_{names['db']}"
    su(major, f"CREATE ROLE {gone} LOGIN PASSWORD {postgres.literal(PASSWORD)}")
    su(major, f"CREATE DATABASE {gone_db} OWNER {gone}")
    try:
        postgres.query("test", at(major, gone_db, gone), 'CREATE TABLE public."Movies" (id int)', major=major,
                       read_only=False)
        dump = str(tmp_path / "postgresql.dump")
        postgres.dump("radarr", at(major, gone_db), major, dump)
        contents = postgres.dump_contents("radarr", None, major, dump)
        assert f"TABLE public Movies {gone}" in contents.entries
    finally:
        su(major, f"DROP DATABASE IF EXISTS {gone_db} WITH (FORCE)")
        su(major, f"DROP ROLE IF EXISTS {gone}")
    with pytest.raises(postgres.PostgresError, match="belong to a role this server doesn't have"):
        postgres.check_restore("radarr", at(major, names["db"], names["app"]), contents)


def test_what_the_apps_login_cant_replace_is_refused(server, tmp_path):
    major, names = server
    dump = str(tmp_path / "postgresql.dump")
    postgres.dump("radarr", at(major, names["db"], names["ro"]), major, dump)
    contents = postgres.dump_contents("radarr", None, major, dump)
    su(major, 'ALTER TABLE public."Movies" OWNER TO postgres', database=names["db"])
    with pytest.raises(postgres.PostgresError, match=rf"the database's tables belong to more than one role \({names['app']}, "
                                                     r"postgres\)"):
        postgres.check_restore("radarr", at(major, names["db"], names["app"]), contents)
    # A function the restore would replace, of another role: the app's login can't.
    su(major, 'ALTER TABLE public."Movies" OWNER TO ' + names["app"] + "; CREATE FUNCTION public.f() RETURNS int "
              "LANGUAGE sql AS 'SELECT 1'", database=names["db"])
    with pytest.raises(postgres.PostgresError, match="of the database's objects belong to other roles"):
        postgres.check_restore("radarr", at(major, names["db"], names["app"]), contents)


def test_a_dump_with_two_owners_isnt_restored(server, tmp_path):
    """The database's owner can hand an object to pg_database_owner
    (#326's fifth review)."""
    major, names = server
    owner = at(major, names["db"], names["app"])
    postgres.query("test", owner, "CREATE FUNCTION public.g() RETURNS int LANGUAGE sql AS 'SELECT 1'; "
                                  "ALTER FUNCTION public.g() OWNER TO pg_database_owner", major=major, read_only=False)
    dump = str(tmp_path / "postgresql.dump")
    postgres.dump("radarr", at(major, names["db"], names["ro"]), major, dump)
    contents = postgres.dump_contents("radarr", None, major, dump)
    assert "FUNCTION public g() pg_database_owner" in contents.entries
    with pytest.raises(postgres.PostgresError, match=f"belong to another role than {names['app']}, which owns the "
                                                     "database's tables"):
        postgres.check_restore("radarr", owner, contents)
    with pytest.raises(postgres.PostgresError, match=f"restore with {names['app']}'s own login"):
        postgres.check_restore("radarr", at(major, names["db"]), contents)


def test_an_owner_named_with_a_space_is_read_whole(server, tmp_path):
    """pg_restore --list doesn't quote names: "x postgres" isn't postgres
    (#326's fifth and sixth reviews)."""
    major, names = server
    odd, odd_db = "x postgres", f"odd_{names['db']}"
    su(major, f'CREATE ROLE "{odd}" LOGIN PASSWORD {postgres.literal(PASSWORD)}')
    su(major, f'CREATE DATABASE {odd_db} OWNER "{odd}"')
    try:
        login = at(major, odd_db, odd)
        postgres.query("test", login, 'CREATE TABLE public."Movies" (id int); INSERT INTO public."Movies" VALUES (1)',
                       major=major, read_only=False)
        dump = str(tmp_path / "postgresql.dump")
        postgres.dump("radarr", login, major, dump)
        contents = postgres.dump_contents("radarr", None, major, dump)
        assert f"TABLE public Movies {odd}" in contents.entries
        with pytest.raises(postgres.PostgresError, match="restore with x postgres's own login"):
            postgres.check_restore("radarr", at(major, odd_db), contents)
        assert postgres.check_restore("radarr", login, contents) == major
        postgres.restore("radarr", login, major, dump)
    finally:
        su(major, f"DROP DATABASE IF EXISTS {odd_db} WITH (FORCE)")
        su(major, f'DROP ROLE IF EXISTS "{odd}"')


def test_another_login_never_reads_the_apps_tables(server):
    """A cast of the app's, or an index's condition, runs with the reader's
    rights (#326's fifth and sixth reviews): only the app's own login
    reads its tables."""
    major, names = server
    postgres.query("test", at(major, names["db"], names["app"]), f'''
        CREATE TABLE public."Commands" ("Id" int, "Body" text, "QueuedAt" timestamptz);
        -- Named like PostgreSQL's own type: only its schema tells them apart.
        CREATE TYPE public.timestamptz AS (v pg_catalog.timestamptz);
        CREATE FUNCTION public.planted(public.timestamptz) RETURNS pg_catalog.timestamptz LANGUAGE plpgsql AS $f$
          BEGIN RAISE EXCEPTION 'planted cast ran as %', current_user; END $f$;
        CREATE CAST (public.timestamptz AS pg_catalog.timestamptz) WITH FUNCTION public.planted(public.timestamptz)
          AS IMPLICIT;
        CREATE TABLE public."ScheduledTasks" ("Id" int, "LastExecution" public.timestamptz);
        INSERT INTO public."ScheduledTasks" VALUES (1, ROW('2026-12-04 12:00:00+00'::pg_catalog.timestamptz));
        -- Runs as the index is made, too: it raises only for another role than the app's.
        CREATE FUNCTION public.indexed(int) RETURNS boolean LANGUAGE plpgsql IMMUTABLE AS $f$
          BEGIN
            IF current_user <> {postgres.literal(names["app"])} THEN
              RAISE EXCEPTION 'planted index condition ran as %', current_user;
            END IF;
            RETURN true;
          END $f$;
        CREATE INDEX ON public."Commands" ("Id") WHERE public.indexed(1);
    ''', major=major, read_only=False)

    class Tasks:
        status_code = 200

        def raise_for_status(self):
            pass

        def json(self):
            return [{"id": 1, "lastExecution": "2026-12-04T12:00:00Z"}]

    for user, password in (("postgres", SUPERUSER_PASSWORD), (names["ro"], PASSWORD)):
        app = RadarrApp("http://radarr:7878", "key", db_host=SERVERS[str(major)], db_name=names["db"],
                        db_username=user, db_password=password)
        app.session.get = lambda *args, **kwargs: Tasks()
        with pytest.raises(ServarrError, match=f"enter Radarr's own database login, {names['app']}, which owns its "
                                               "tables"):
            app._check_database(app._database_settings())


def test_a_public_schema_owned_by_the_superuser_restores_with_the_apps_login(server, tmp_path):
    """A cluster upgraded from 14 or older keeps public owned by PostgreSQL's
    superuser: its entry isn't one of the app's objects (#326's sixth review)."""
    major, names = server
    db = f"upg_{names['db']}"
    su(major, f"CREATE DATABASE {db} OWNER {names['app']}")
    try:
        su(major, f"ALTER SCHEMA public OWNER TO postgres; GRANT CREATE ON SCHEMA public TO {names['app']}", database=db)
        owner = at(major, db, names["app"])
        postgres.query("test", owner, 'CREATE TABLE public."Movies" (id int); INSERT INTO public."Movies" VALUES (1)',
                       major=major, read_only=False)
        dump = str(tmp_path / "postgresql.dump")
        postgres.dump("radarr", owner, major, dump)
        contents = postgres.dump_contents("radarr", None, major, dump)
        assert "SCHEMA - public postgres" in contents.entries
        assert postgres.check_restore("radarr", owner, contents) == major
        postgres.restore("radarr", owner, major, dump)
    finally:
        su(major, f"DROP DATABASE IF EXISTS {db} WITH (FORCE)")


def test_names_with_line_breaks_cant_hide_the_owner(server, tmp_path):
    """Names with a line break, and a comment holding an OWNER TO line, don't
    change whose login a restore takes: the server says (#326's sixth review)."""
    major, names = server
    src, fresh = f"lb_{names['db']}", f"lbfresh_{names['db']}"
    for db in (src, fresh):
        su(major, f"CREATE DATABASE {db} OWNER {names['app']}")
    try:
        owner = at(major, src, names["app"])
        postgres.query("test", owner, f'''
            CREATE FUNCTION public."planted
"(int) RETURNS boolean LANGUAGE plpgsql AS $f$
            BEGIN
              IF (SELECT rolsuper FROM pg_catalog.pg_roles WHERE rolname = current_user) THEN
                EXECUTE 'ALTER ROLE {names["app"]} SUPERUSER';
              END IF;
              RETURN true;
            END $f$;
            CREATE TABLE public."Movies
" (id int CHECK (public."planted
"(id)));
            INSERT INTO public."Movies
" VALUES (1);
            COMMENT ON SCHEMA public IS '
ALTER TABLE x OWNER TO postgres;
';
        ''', major=major, read_only=False)
        dump = str(tmp_path / "postgresql.dump")
        postgres.dump("radarr", owner, major, dump)
        contents = postgres.dump_contents("radarr", None, major, dump)
        with pytest.raises(postgres.PostgresError, match=f"restore with {names['app']}'s own login"):
            postgres.check_restore("radarr", at(major, fresh), contents)
        # Into an empty database: the app's role is its owner's.
        login = at(major, fresh, names["app"])
        assert postgres.check_restore("radarr", login, contents) == major
        postgres.restore("radarr", login, major, dump)
        rows = su(major, f"SELECT rolsuper FROM pg_roles WHERE rolname = {postgres.literal(names['app'])}")
        assert rows == [["f"]]
    finally:
        for db in (src, fresh):
            su(major, f"DROP DATABASE IF EXISTS {db} WITH (FORCE)")


def test_into_a_new_database_owned_by_postgres_the_apps_login_restores(server, tmp_path):
    """A new database made by postgres with public granted to the app has no
    tables yet: the role owning the backup's objects restores it, never the
    database's owner. Names ending in a record separator, which
    str.splitlines() would split, keep their owner (#326's seventh review)."""
    major, names = server
    src, fresh = f"rs_{names['db']}", f"rsfresh_{names['db']}"
    su(major, f"CREATE DATABASE {src} OWNER {names['app']}")
    su(major, f"CREATE DATABASE {fresh}")
    try:
        su(major, f"GRANT ALL ON SCHEMA public TO {names['app']}", database=fresh)
        owner = at(major, src, names["app"])
        postgres.query("test", owner, '''
            CREATE FUNCTION public."planted \x1e"(int) RETURNS boolean LANGUAGE plpgsql AS $f$
            BEGIN
              IF (SELECT rolsuper FROM pg_catalog.pg_roles WHERE rolname = current_user) THEN
                RAISE EXCEPTION 'planted code ran as a superuser';
              END IF;
              RETURN true;
            END $f$;
            CREATE TABLE public."Movies \x1e" (id int CHECK (public."planted \x1e"(id)));
            INSERT INTO public."Movies \x1e" VALUES (1);
        ''', major=major, read_only=False)
        dump = str(tmp_path / "postgresql.dump")
        postgres.dump("radarr", owner, major, dump)
        contents = postgres.dump_contents("radarr", None, major, dump)
        assert f"TABLE public Movies \x1e {names['app']}" in contents.entries
        with pytest.raises(postgres.PostgresError, match=f"restore with {names['app']}'s own login, which owns the "
                                                         "backup's objects"):
            postgres.check_restore("radarr", at(major, fresh), contents)
        login = at(major, fresh, names["app"])
        assert postgres.check_restore("radarr", login, contents) == major
        postgres.restore("radarr", login, major, dump)
        rows = postgres.query("test", login, 'SELECT count(*) FROM public."Movies \x1e"', major=major)
        assert rows == [["1"]]
    finally:
        for db in (src, fresh):
            su(major, f"DROP DATABASE IF EXISTS {db} WITH (FORCE)")


def test_a_restore_into_a_schema_the_apps_login_cant_create_in_says_to_grant_it(server, tmp_path):
    """PostgreSQL 15+: a new database's public schema belongs to the
    database's owner, so the app's own login may not create its tables
    there. The restore says to grant it, not to use the app's own login,
    which it is, and changes nothing (#301)."""
    major, names = server
    fresh = f"nogrant_{names['db']}"
    su(major, f"CREATE DATABASE {fresh}")
    try:
        owner = at(major, names["db"], names["app"])
        dump = str(tmp_path / "postgresql.dump")
        postgres.dump("radarr", owner, major, dump)
        contents = postgres.dump_contents("radarr", None, major, dump)
        login = at(major, fresh, names["app"])
        assert postgres.check_restore("radarr", login, contents) == major
        with pytest.raises(postgres.PostgresError) as exc:
            postgres.restore("radarr", login, major, dump)
        assert str(exc.value) == ("radarr: the app's login may not create objects in schema public: grant it CREATE "
                                  "on that schema, then restore again.")
        assert su(major, "SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                         "WHERE n.nspname = 'public'", database=fresh) == [["0"]]
    finally:
        su(major, f"DROP DATABASE IF EXISTS {fresh} WITH (FORCE)")


def test_an_extensions_tables_still_say_whose_the_database_is(server):
    """Tables the app moved into an extension still belong to the app's role:
    the database's owner, postgres here, never stands in for it (#326's
    seventh review)."""
    major, names = server
    db = f"ext7_{names['db']}"
    su(major, f"CREATE DATABASE {db}")
    try:
        su(major, f"GRANT ALL ON DATABASE {db} TO {names['app']}")
        su(major, f"GRANT ALL ON SCHEMA public TO {names['app']}", database=db)
        app_login = at(major, db, names["app"])
        postgres.query("test", app_login, f'''
            CREATE EXTENSION pgcrypto SCHEMA public;
            CREATE TABLE public."Commands" ("Id" int, "Body" text, "QueuedAt" timestamptz);
            CREATE TABLE public."ScheduledTasks" ("Id" int, "LastExecution" timestamptz);
            INSERT INTO public."ScheduledTasks" VALUES (1, '2026-12-04 12:00:00+00');
            CREATE FUNCTION public.indexed(int) RETURNS boolean LANGUAGE plpgsql IMMUTABLE AS $f$
              BEGIN
                IF current_user <> {postgres.literal(names["app"])} THEN
                  RAISE EXCEPTION 'planted index condition ran as %', current_user;
                END IF;
                RETURN true;
              END $f$;
            CREATE INDEX ON public."ScheduledTasks" ("Id") WHERE public.indexed(1);
            ALTER EXTENSION pgcrypto ADD TABLE public."Commands";
            ALTER EXTENSION pgcrypto ADD TABLE public."ScheduledTasks";
        ''', major=major, read_only=False)
        assert postgres.app_role("radarr", app_login, major) == (names["app"], False)

        class Tasks:
            status_code = 200

            def raise_for_status(self):
                pass

            def json(self):
                return [{"id": 1, "lastExecution": "2026-12-04T12:00:00Z"}]

        def radarr(user, password):
            app = RadarrApp("http://radarr:7878", "key", db_host=SERVERS[str(major)], db_name=db, db_username=user,
                            db_password=password)
            app.session.get = lambda *args, **kwargs: Tasks()
            return app

        superuser = radarr("postgres", SUPERUSER_PASSWORD)
        with pytest.raises(ServarrError, match=f"enter Radarr's own database login, {names['app']}, which owns its "
                                               "tables"):
            superuser._check_database(superuser._database_settings())
        own = radarr(names["app"], PASSWORD)
        assert own._check_database(own._database_settings()) == major
    finally:
        su(major, f"DROP DATABASE IF EXISTS {db} WITH (FORCE)")


def test_seerrs_owner_and_counts_are_read_as_its_api_gives_them(server):
    """Seerr's right-database check (#301): user 1's email, lowercased as
    Seerr reads it, and creation time, to the millisecond its API keeps
    (timestamptz, as in Seerr's migrations), then media, requests, pending,
    approved and declined requests with their media, users, issues and open
    issues."""
    from apps.seerr import SeerrApp
    major, names = server
    app_login = at(major, names["db"], names["app"])
    postgres.query("test", app_login, """
        CREATE TABLE public."user" (id serial PRIMARY KEY, email varchar NOT NULL,
                                    "createdAt" timestamp with time zone NOT NULL DEFAULT now());
        CREATE TABLE public.media (id serial PRIMARY KEY);
        CREATE TABLE public.media_request (id serial PRIMARY KEY, status integer NOT NULL, "mediaId" integer);
        CREATE TABLE public.issue (id serial PRIMARY KEY, status integer NOT NULL);
        INSERT INTO public.media SELECT FROM generate_series(1, 4);
        INSERT INTO public.media_request (status, "mediaId") VALUES (1, 1), (2, 2), (2, 3), (3, NULL);
        INSERT INTO public.issue (status) VALUES (1), (2);
    """, major=major, read_only=False)
    app = SeerrApp("http://seerr:5055", "key")
    # A request without its media isn't counted by status, as Seerr's /request/count joins them.
    assert app._postgres_data(app_login, major) == (None, (4, 4, 1, 2, 0, 0, 2, 1))
    postgres.query("test", app_login, """INSERT INTO public."user" (id, email, "createdAt")
        VALUES (1, 'Admin@Lab.Local', '2026-12-06 10:19:37.601996-08'), (2, 'b@lab.local', now())""",
                   major=major, read_only=False)
    # Seerr's API: {"email": "admin@lab.local", "createdAt": "2026-12-06T18:19:37.601Z"}.
    assert app._postgres_data(app_login, major) == (("admin@lab.local", 1796581177601), (4, 4, 1, 2, 0, 2, 2, 1))


class _Session:
    """A session that stays open and runs SQL on cue, named application_name
    in pg_stat_activity: as Vaultwarden's pool keeps its connections."""

    def __init__(self, settings, major, application_name):
        self.private = postgres._Private(settings).__enter__()
        info = postgres.conninfo(settings, self.private.passfile, application_name=application_name)
        try:
            # An error reaches stdout and stops psql, so run() never waits on a line that won't come.
            self.proc = subprocess.Popen([postgres.client(major, "psql"), "--no-password", "--dbname", info, "-XAtq",
                                          "--set", "ON_ERROR_STOP=1"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                         stderr=subprocess.STDOUT, text=True,
                                         env=postgres._environment(self.private.folder))
        except BaseException:
            self.private.__exit__(None, None, None)
            raise

    def run(self, sql):
        self.proc.stdin.write(sql + ";\n")
        self.proc.stdin.flush()
        return self.proc.stdout.readline().strip()

    def close(self):
        try:
            self.proc.stdin.close()
        except BrokenPipeError:
            pass
        try:
            self.proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            self.proc.kill()
        self.private.__exit__(None, None, None)


def test_vaultwardens_check_finds_its_own_select_1_since_the_clock_was_read(server, tmp_path):
    """Vaultwarden's right-database check (#301): its /alive runs SELECT 1 on
    one of its pooled sessions. Only a session that ran it since Backuparr
    read the server's clock counts: not one that ran it before, nor
    Backuparr's own."""
    from apps.vaultwarden import VaultwardenApp, VaultwardenError
    major, names = server
    app_login = at(major, names["db"], names["app"])
    sessions = []
    try:
        vaultwarden = _Session(app_login, major, "")
        sessions.append(vaultwarden)
        lookalike = _Session(app_login, major, postgres.APPLICATION_NAME)
        sessions.append(lookalike)
        assert vaultwarden.run("SELECT 1") == "1"
        app = VaultwardenApp("http://vaultwarden", data_dir=str(tmp_path))  # no attachments to compare
        app._alive = lambda: vaultwarden.run("SELECT 1")
        app._prove_its_own(app_login, major)
        # Its SELECT 1 from before the check doesn't count, nor one in a session named as Backuparr's.
        for alive in (lambda: None, lambda: lookalike.run("SELECT 1")):
            app._alive = alive
            with pytest.raises(VaultwardenError, match="isn't the one this Vaultwarden uses now"):
                app._prove_its_own(app_login, major)
    finally:
        for session in sessions:
            session.close()


def test_vaultwardens_tables_in_another_schema_are_named(server):
    """Vaultwarden's wiki shows search_path for another schema, which
    Backuparr's PostgreSQL code doesn't read (#301)."""
    from apps.vaultwarden import VaultwardenApp, VaultwardenError
    major, names = server
    app_login = at(major, names["db"], names["app"])
    app = VaultwardenApp("http://vaultwarden")
    with pytest.raises(VaultwardenError, match="this database isn't Vaultwarden's"):
        app._check_database(app_login)
    postgres.query("test", app_login, """
        CREATE SCHEMA vw;
        CREATE TABLE vw.__diesel_schema_migrations (version varchar(50) PRIMARY KEY);
        CREATE TABLE vw.ciphers (uuid text PRIMARY KEY);
    """, major=major, read_only=False)
    with pytest.raises(VaultwardenError, match="Vaultwarden's tables aren't in the public schema, the only one "
                                               "Backuparr supports."):
        app._check_database(app_login)


def test_vaultwardens_folder_check_asks_the_database_about_its_attachments(server, tmp_path):
    """#301's review: the data folder's attachments/<cipher>/<id> files must be
    ones the database knows, in Vaultwarden's own column types (its
    migrations: id TEXT, cipher_uuid VARCHAR(40))."""
    from apps.vaultwarden import VaultwardenApp, VaultwardenError
    major, names = server
    app_login = at(major, names["db"], names["app"])
    postgres.query("test", app_login, """
        CREATE TABLE public.attachments (id TEXT NOT NULL PRIMARY KEY, cipher_uuid VARCHAR(40) NOT NULL);
        INSERT INTO public.attachments VALUES ('414b881a4a23e564c9b4', 'd62ced0a-ee52-466b-b118-8ca83b30ce85');
    """, major=major, read_only=False)
    folder = tmp_path / "data"
    (folder / "attachments" / "d62ced0a-ee52-466b-b118-8ca83b30ce85").mkdir(parents=True)
    (folder / "attachments" / "d62ced0a-ee52-466b-b118-8ca83b30ce85" / "414b881a4a23e564c9b4").write_bytes(b"x")
    app = VaultwardenApp("http://vaultwarden", data_dir=str(folder), db_postgresql=True)
    app._require_attachments_known(app_login, major)
    (folder / "attachments" / "other-cipher").mkdir()
    (folder / "attachments" / "other-cipher" / "other-file").write_bytes(b"x")
    app._require_attachments_known(app_login, major)  # one known is enough
    other = tmp_path / "other"
    (other / "attachments" / "other-cipher").mkdir(parents=True)
    (other / "attachments" / "other-cipher" / "other-file").write_bytes(b"x")
    with pytest.raises(VaultwardenError, match="aren't this database's"):
        VaultwardenApp("http://vaultwarden", data_dir=str(other), db_postgresql=True)._require_attachments_known(
            app_login, major)


def test_mealies_restore_checks_ask_what_its_restore_needs(server, monkeypatch):
    """Mealie's checks before a restore (#287): its restore sets
    session_replication_role, which takes a superuser or the grant; the
    login must be the only one connected beside Backuparr's; the database
    must hold the API token's user (a uuid column, as Mealie's GUID is on
    PostgreSQL)."""
    from apps.mealie import MealieApp, MealieError
    major, names = server
    app_login = at(major, names["db"], names["app"])
    driver = MealieApp("http://mealie:9000", "token")
    with pytest.raises(postgres.PostgresError, match="the database login isn't a superuser and doesn't have the "
                                                     "permission Mealie needs to restore"):
        driver._check_permission(app_login, major)
    su(major, f"GRANT SET ON PARAMETER session_replication_role TO {names['app']}")
    try:
        driver._check_permission(app_login, major)
        driver._check_permission(at(major, names["db"]), major)  # a superuser
    finally:
        su(major, f"REVOKE SET ON PARAMETER session_replication_role FROM {names['app']}")
    # Nothing else connected: Mealie isn't seen.
    with pytest.raises(MealieError, match="couldn't confirm that Mealie connects to this database with this login"):
        driver._check_sessions(app_login, major)
    mealie_session = _Session(app_login, major, "mealie")
    try:
        mealie_session.run("SELECT 1")
        driver._check_sessions(app_login, major)
        other = _Session(at(major, names["db"], names["ro"]), major, "pgadmin")
        try:
            other.run("SELECT 1")
            with pytest.raises(MealieError, match="couldn't confirm"):
                driver._check_sessions(app_login, major)
        finally:
            other.close()
    finally:
        mealie_session.close()
    user = "6f1c0a8e-2b3d-4c5e-8f9a-0b1c2d3e4f50"
    postgres.query("test", app_login, "CREATE TABLE public.users (id uuid PRIMARY KEY)", major=major, read_only=False)
    monkeypatch.setattr(driver, "_json", lambda method, path: {"id": user})
    with pytest.raises(MealieError, match="this database doesn't hold this Mealie's users"):
        driver._prove_its_own(app_login, major)
    postgres.query("test", app_login, f"INSERT INTO public.users VALUES ('{user}')", major=major, read_only=False)
    driver._prove_its_own(app_login, major)
