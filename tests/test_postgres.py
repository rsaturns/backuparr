"""apps/postgres.py (#301) without a server: the commands it runs, the
connection string, the password file, TLS, versions and error messages.
tests/test_postgres_server.py runs it against real PostgreSQL servers."""
import os
import re
import stat
import subprocess

import pytest

from apps import postgres

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PASSWORD = "p:a\\ss'w rd"


def settings(**changes):
    values = dict(host="db.lan", port=5432, database="radarr-main", username="radarr_ro", password=PASSWORD)
    values.update(changes)
    return postgres.Settings(**values)


def parse_conninfo(text):
    """A connection string's settings, read as libpq reads them: key=value
    pairs, a value either single-quoted (backslash escapes) or running to
    the next space."""
    pairs, i = {}, 0
    while i < len(text):
        while i < len(text) and text[i].isspace():
            i += 1
        if i >= len(text):
            break
        key_end = text.index("=", i)
        key = text[i:key_end].strip()
        i = key_end + 1
        value = []
        if text[i] == "'":
            i += 1
            while text[i] != "'":
                if text[i] == "\\":
                    i += 1
                value.append(text[i])
                i += 1
            i += 1
        else:
            while i < len(text) and not text[i].isspace():
                if text[i] == "\\":
                    i += 1
                value.append(text[i])
                i += 1
        assert key not in pairs, f"{key} set twice"
        pairs[key] = "".join(value)
    return pairs


class FakeRun:
    """Stands in for subprocess.run: records each command, and what its
    password file held while it ran."""

    def __init__(self, stdout="", stderr="", returncode=0, raises=None):
        self.stdout, self.stderr, self.returncode, self.raises = stdout, stderr, returncode, raises
        self.calls = []

    def __call__(self, command, **kwargs):
        call = {"command": command, **kwargs}
        if "--dbname" in command:
            info = parse_conninfo(command[command.index("--dbname") + 1])
            call["conninfo"] = info
            passfile = info["passfile"]
            call["passfile_mode"] = stat.S_IMODE(os.stat(passfile).st_mode)
            call["folder_mode"] = stat.S_IMODE(os.stat(os.path.dirname(passfile)).st_mode)
            with open(passfile, encoding="utf-8") as f:
                call["passfile"] = f.read()
            if info.get("sslrootcert", "system") != "system":
                with open(info["sslrootcert"], encoding="ascii") as f:
                    call["rootcert"] = f.read()
        self.calls.append(call)
        if self.raises:
            raise self.raises
        return subprocess.CompletedProcess(command, self.returncode, self.stdout, self.stderr)


@pytest.fixture
def fake(monkeypatch):
    run = FakeRun()
    monkeypatch.setattr(postgres.subprocess, "run", run)
    return run


def test_the_connection_string_quotes_every_value(fake):
    postgres.run("radarr", settings(database="x sslmode=disable host=evil", username="o'brien\\"), 17, "psql", [],
                 timeout=5)
    info = fake.calls[0]["conninfo"]
    assert info["dbname"] == "x sslmode=disable host=evil"
    assert info["user"] == "o'brien\\"
    assert info["host"] == "db.lan" and info["sslmode"] == "prefer"


def test_every_connection_needs_scram_and_is_named_backuparr(fake):
    postgres.run("radarr", settings(), 16, "psql", [], timeout=5)
    info = fake.calls[0]["conninfo"]
    assert info["require_auth"] == "scram-sha-256"
    assert info["application_name"] == "backuparr"
    assert info["connect_timeout"] == "10"
    assert info["port"] == "5432"


def test_the_password_is_only_in_a_private_file_deleted_afterwards(fake, monkeypatch):
    monkeypatch.setenv("PGPASSWORD", "leaked")
    monkeypatch.setenv("PGSSLMODE", "disable")
    postgres.run("radarr", settings(), 18, "pg_dump", ["-Fc"], timeout=5)
    call = fake.calls[0]
    assert call["passfile_mode"] == 0o600 and call["folder_mode"] == 0o700
    # ":" and "\" escaped, as the password file's format needs.
    assert call["passfile"] == "*:*:*:*:p\\:a\\\\ss'w rd\n"
    assert not any(PASSWORD in part for part in call["command"])
    assert not any(PASSWORD in value for value in call["env"].values())
    assert not any(key.startswith("PG") for key in call["env"])
    assert call["env"]["HOME"] == os.path.dirname(call["conninfo"]["passfile"])
    assert not os.path.exists(os.path.dirname(call["conninfo"]["passfile"]))


def test_the_folder_goes_when_the_command_fails(fake):
    fake.returncode, fake.stderr = 1, "psql: error: FATAL:  password authentication failed for user \"radarr_ro\""
    with pytest.raises(postgres.PostgresError):
        postgres.run("radarr", settings(), 17, "psql", [], timeout=5)
    assert not os.path.exists(os.path.dirname(fake.calls[0]["conninfo"]["passfile"]))


@pytest.mark.parametrize("major", postgres.SUPPORTED_MAJORS)
def test_each_major_uses_its_own_client(fake, major):
    postgres.run("radarr", settings(), major, "pg_dump", [], timeout=5)
    assert fake.calls[0]["command"][0] == f"/usr/libexec/postgresql{major}/pg_dump"
    assert fake.calls[0]["command"][1] == "--no-password"


def test_no_client_for_an_unsupported_major(fake):
    with pytest.raises(postgres.PostgresError):
        postgres.run("radarr", settings(), 15, "pg_dump", [], timeout=5)
    assert not fake.calls


def test_tls_off_uses_it_if_offered(fake):
    postgres.run("radarr", settings(tls=False), 18, "psql", [], timeout=5)
    assert fake.calls[0]["conninfo"]["sslmode"] == "prefer"
    assert "sslrootcert" not in fake.calls[0]["conninfo"]


def test_tls_on_needs_a_public_certificate_for_the_host(fake):
    postgres.run("radarr", settings(tls=True), 18, "psql", [], timeout=5)
    info = fake.calls[0]["conninfo"]
    assert (info["sslmode"], info["sslrootcert"]) == ("verify-full", "system")


def test_tls_on_with_a_pinned_certificate_trusts_only_it(fake):
    pem = "-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----\n"
    postgres.run("radarr", settings(tls=True), 18, "psql", [], timeout=5, rootcert_pem=pem)
    call = fake.calls[0]
    assert call["conninfo"]["sslmode"] == "verify-ca"
    assert call["rootcert"] == pem
    assert os.path.dirname(call["conninfo"]["sslrootcert"]) == os.path.dirname(call["conninfo"]["passfile"])


def test_queries_only_read_unless_asked(fake):
    postgres.query("radarr", settings(), "SELECT 1")
    assert fake.calls[0]["conninfo"]["options"] == "-c default_transaction_read_only=on"
    postgres.query("radarr", settings(), "SELECT 1", read_only=False)
    assert "options" not in fake.calls[1]["conninfo"]


def test_query_rows_and_nulls(fake):
    fake.stdout = "1\x1fradarr\0" + "2\x1f\x1dNULL\x1d\0"
    assert postgres.query("radarr", settings(), "SELECT") == [["1", "radarr"], ["2", None]]
    command = fake.calls[0]["command"]
    assert "--no-psqlrc" in command and command[command.index("--command") + 1] == "SELECT"


def test_a_dump_can_be_read_without_connecting(fake):
    postgres.run("radarr", settings(), 17, "pg_restore", ["--file", "/dev/null", "x.dump"], timeout=5, connect=False)
    assert "--dbname" not in fake.calls[0]["command"]


def test_server_major(fake):
    fake.stdout = "170012\0"
    assert postgres.server_major("radarr", settings()) == 17
    assert fake.calls[0]["command"][0] == f"/usr/libexec/postgresql{postgres.NEWEST}/psql"


def test_a_command_that_runs_too_long(fake):
    fake.raises = subprocess.TimeoutExpired("pg_dump", 3600)
    with pytest.raises(postgres.PostgresError, match=r"^radarr: the dump didn't finish within 60 minutes\.$"):
        postgres.run("radarr", settings(), 18, "pg_dump", [], timeout=3600, what="the dump")
    assert not os.path.exists(os.path.dirname(fake.calls[0]["conninfo"]["passfile"]))


@pytest.mark.parametrize("major, message", [
    (14, "radarr: PostgreSQL 14 is past its end of life: upgrade it to 16, 17 or 18."),
    (13, "radarr: PostgreSQL 13 is past its end of life: upgrade it to 16, 17 or 18."),
    (15, "radarr: PostgreSQL 15 isn't supported yet: Backuparr works with PostgreSQL 16, 17 and 18."),
    (19, "radarr: PostgreSQL 19 isn't supported yet: Backuparr works with PostgreSQL 16, 17 and 18."),
])
def test_unsupported_versions_are_refused_in_one_sentence(major, message):
    with pytest.raises(postgres.PostgresError) as exc:
        postgres.check_supported("radarr", major)
    assert str(exc.value) == message


@pytest.mark.parametrize("major", postgres.SUPPORTED_MAJORS)
def test_supported_versions_pass(major):
    postgres.check_supported("radarr", major)


@pytest.mark.parametrize("stderr, expected", [
    ('psql: error: connection to server at "db.lan" (10.0.0.5), port 5432 failed: FATAL:  password authentication '
     'failed for user "radarr_ro"', "PostgreSQL refused the username or password"),
    ('psql: error: connection to server at "db.lan" (10.0.0.5), port 5432 failed: FATAL:  no pg_hba.conf entry for '
     'host "10.0.0.9", user "radarr_ro", database "radarr-main", no encryption', "pg_hba.conf"),
    ('psql: error: connection to server at "db.lan" (10.0.0.5), port 5432 failed: authentication method '
     'requirement "scram-sha-256" failed: server requested a cleartext password', "SCRAM"),
    ('psql: error: connection to server at "db.lan" (10.0.0.5), port 5432 failed: FATAL:  database "radarr-man" '
     'does not exist', "there's no database with that name"),
    ('psql: error: could not translate host name "db.lan" to address: Name does not resolve', "couldn't resolve"),
    ('psql: error: connection to server at "db.lan" (10.0.0.5), port 5433 failed: Connection refused',
     "refused the connection"),
    ('psql: error: connection to server at "db.lan" (10.0.0.5), port 5432 failed: timeout expired', "didn't answer"),
    ('psql: error: connection to server at "db.lan" (10.0.0.5), port 5432 failed: server does not support SSL, but '
     'SSL was required', "doesn't offer TLS"),
    ('psql: error: connection to server at "db.lan" (10.0.0.5), port 5432 failed: SSL error: certificate verify '
     'failed', "certificate isn't trusted"),
    ("pg_restore: error: could not execute query: ERROR:  canceling statement due to lock timeout",
     "another session was using the database"),
    ('pg_dump: error: query failed: ERROR:  permission denied for table "Movies"',
     "the login can't read table \"Movies\": use the app's own login"),
])
def test_errors_are_told_without_the_host_user_or_address(stderr, expected):
    message = postgres.describe_error(stderr, settings())
    assert expected in message
    for secret in ("db.lan", "10.0.0", "radarr_ro", PASSWORD):
        assert secret not in message


def test_an_unknown_error_is_shown_with_the_host_user_and_addresses_removed():
    stderr = ('psql: error: connection to server at "db.lan" (10.0.0.5), port 5432 failed: FATAL:  something new '
              'about user "radarr_ro" from 10.0.0.9 and fe80::1:2:3')
    message = postgres.describe_error(stderr, settings())
    assert message.startswith("PostgreSQL said: something new")
    for secret in ("db.lan", "10.0.0", "radarr_ro", "fe80"):
        assert secret not in message


@pytest.mark.parametrize("fields, problem", [
    (("", 5432, "d", "u", "p"), "enter the database's host"),
    (("db lan", 5432, "d", "u", "p"), "host name or an IP address"),
    (("db.lan", "x", "d", "u", "p"), "port must be a number"),
    (("db.lan", 0, "d", "u", "p"), "from 1 to 65535"),
    (("db.lan", 65536, "d", "u", "p"), "from 1 to 65535"),
    (("db.lan", 5432, "", "u", "p"), "enter the database's name"),
    (("db.lan", 5432, "d" * 64, "u", "p"), "at most 63 bytes"),
    (("db.lan", 5432, "d", "é" * 32, "p"), "at most 63 bytes"),
    (("db.lan", 5432, "d", "u", ""), "enter the database's password"),
    (("db.lan", 5432, "d", "u", "a\nb"), "line break"),
])
def test_bad_settings_are_refused(fields, problem):
    assert problem in postgres.settings_problem(*fields)


@pytest.mark.parametrize("host", ["postgres", "db.lan", "10.0.0.5", "fe80::1", "[fe80::1]", "my-db_1"])
def test_good_settings(host):
    assert postgres.settings_problem(host, "5432", "radarr-main", "radarr", "secret") is None


def test_make_settings_defaults_the_port_and_drops_an_empty_pin():
    made = postgres.make_settings("radarr", "db.lan", "", "radarr-main", "radarr", "secret", tls=True, trusted_cert={})
    assert (made.port, made.tls, made.trusted_cert) == (5432, True, None)
    assert "secret" not in repr(made)
    with pytest.raises(postgres.PostgresError, match=r"^radarr: enter the database's host\.$"):
        postgres.make_settings("radarr", "", 5432, "d", "u", "p")


def test_the_image_installs_a_client_for_each_supported_version():
    with open(os.path.join(ROOT, "Dockerfile"), encoding="utf-8") as f:
        dockerfile = f.read()
    with open(os.path.join(ROOT, "scripts", "test_in_image.sh"), encoding="utf-8") as f:
        test_image = f.read()
    for text in (dockerfile, test_image):
        installed = {int(m) for m in re.findall(r"postgresql(\d+)-client", text)}
        assert installed == set(postgres.SUPPORTED_MAJORS)
