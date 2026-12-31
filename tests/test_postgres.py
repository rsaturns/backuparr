"""apps/postgres.py (#301) without a server: the commands it runs, the
connection string, the password file, TLS, versions and error messages.
tests/test_postgres_server.py runs it against real PostgreSQL servers."""
import datetime
import hashlib
import os
import re
import socket
import ssl
import stat
import struct
import subprocess
import threading
import time

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from apps import postgres

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PASSWORD = "p:a\\ss'w rd"


def settings(**changes):
    values = dict(host="db.lan", port=5432, database="radarr-main", username="radarr_ro", password=PASSWORD)
    values.update(changes)
    return postgres.Settings(**values)


# Every session's own search path and quoting (#326's review), then any of its own.
SESSION = "-c search_path=pg_catalog,pg_temp -c standard_conforming_strings=on -c row_security=off"
READ_ONLY = SESSION + " -c default_transaction_read_only=on"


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
    postgres.run("radarr", settings(), 19, "psql", [], timeout=5)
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


def self_signed(name, days=365, issuer=None):
    """A certificate: (PEM, private key PEM, DER). Self-signed unless issuer
    is (name, key) of a CA; days below 0 makes one that's expired."""
    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    issuer_name, issuer_key = (x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, issuer[0])]), issuer[1]) if issuer else (subject, key)
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(subject).issuer_name(issuer_name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - datetime.timedelta(days=400))
            .not_valid_after(now + datetime.timedelta(days=days)).sign(issuer_key, hashes.SHA256()))
    return (cert.public_bytes(serialization.Encoding.PEM).decode(),
            key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                              serialization.NoEncryption()).decode(),
            cert.public_bytes(serialization.Encoding.DER))


class TLSServer:
    """Answers PostgreSQL's SSLRequest with S (or answer) and a TLS handshake
    with its certificate, then hangs up: all fetch_certificate() needs."""

    def __init__(self, tmp_path, answer=b"S", **certificate):
        pem, key, self.der = self_signed("db.lan", **certificate)
        (tmp_path / "c.pem").write_text(pem)
        (tmp_path / "k.pem").write_text(key)
        self.context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.context.load_cert_chain(tmp_path / "c.pem", tmp_path / "k.pem")
        self.answer, self.requests = answer, []
        self.sock = socket.create_server(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            with conn:
                self.requests.append(conn.recv(8))
                conn.sendall(self.answer)
                if self.answer == b"S":
                    try:
                        with self.context.wrap_socket(conn, server_side=True):
                            pass
                    except (ssl.SSLError, OSError):
                        pass

    def details(self):
        return {"sha256": hashlib.sha256(self.der).hexdigest(), "subject": "db.lan", "not_after": "2099-01-01T00:00:00+00:00"}

    def close(self):
        self.sock.close()


@pytest.fixture
def tls_server(tmp_path):
    server = TLSServer(tmp_path)
    yield server
    server.close()


def at(server, **changes):
    return settings(host="127.0.0.1", port=server.port, **changes)


def test_the_certificate_is_read_after_an_ssl_request(tls_server):
    assert postgres.fetch_certificate("127.0.0.1", tls_server.port) == tls_server.der
    assert tls_server.requests == [struct.pack("!ii", 8, 80877103)]


def test_a_server_without_tls_says_so(tmp_path):
    server = TLSServer(tmp_path, answer=b"N")
    try:
        with pytest.raises(postgres.PostgresError, match="doesn't offer TLS"):
            postgres.fetch_certificate("127.0.0.1", server.port)
    finally:
        server.close()


def test_tls_on_with_the_pinned_certificate_trusts_only_it(fake, tls_server):
    postgres.run("radarr", at(tls_server, tls=True, trusted_cert=tls_server.details()), 18, "psql", [], timeout=5)
    call = fake.calls[0]
    assert call["conninfo"]["sslmode"] == "verify-ca"
    assert call["rootcert"] == ssl.DER_cert_to_PEM_cert(tls_server.der)
    assert os.path.dirname(call["conninfo"]["sslrootcert"]) == os.path.dirname(call["conninfo"]["passfile"])


def test_another_certificate_than_the_pinned_one_must_pass_normal_checks(fake, tls_server):
    other = {**tls_server.details(), "sha256": "0" * 64}
    postgres.run("radarr", at(tls_server, tls=True, trusted_cert=other), 18, "psql", [], timeout=5)
    info = fake.calls[0]["conninfo"]
    assert (info["sslmode"], info["sslrootcert"]) == ("verify-full", "system")


def test_with_tls_off_the_pin_is_never_fetched(fake, tls_server):
    postgres.run("radarr", at(tls_server, tls=False, trusted_cert=tls_server.details()), 18, "psql", [], timeout=5)
    assert fake.calls[0]["conninfo"]["sslmode"] == "prefer"
    assert tls_server.requests == []


def test_an_untrusted_certificate_comes_back_with_its_details(fake, tls_server):
    fake.returncode = 2
    fake.stderr = ('psql: error: connection to server at "127.0.0.1", port 5432 failed: SSL error: certificate '
                   'verify failed')
    with pytest.raises(postgres.DatabaseCertificateUntrusted) as exc:
        postgres.run("radarr", at(tls_server, tls=True), 18, "psql", [], timeout=5)
    assert str(exc.value) == "radarr: the database's certificate isn't trusted. Check it and trust it in Settings to back it up."
    assert exc.value.certificate["sha256"] == hashlib.sha256(tls_server.der).hexdigest()
    assert exc.value.field == "db_trusted_cert" and not exc.value.changed


def test_a_changed_certificate_says_so(fake, tls_server):
    fake.returncode = 2
    fake.stderr = 'psql: error: server certificate for "db.lan" does not match host name "127.0.0.1"'
    pinned = {**tls_server.details(), "sha256": "1" * 64}
    with pytest.raises(postgres.DatabaseCertificateUntrusted) as exc:
        postgres.run("radarr", at(tls_server, tls=True, trusted_cert=pinned), 18, "psql", [], timeout=5)
    assert exc.value.changed and exc.value.trusted == pinned
    assert str(exc.value).startswith("radarr: the database's certificate changed.")


def test_queries_only_read_unless_asked(fake):
    postgres.query("radarr", settings(), "SELECT 1")
    assert fake.calls[0]["conninfo"]["options"] == READ_ONLY
    postgres.query("radarr", settings(), "SELECT 1", read_only=False)
    assert fake.calls[1]["conninfo"]["options"] == SESSION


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
    (14, "radarr: PostgreSQL 14 is past its end of life: upgrade it to 17, 18 or 19."),
    (13, "radarr: PostgreSQL 13 is past its end of life: upgrade it to 17, 18 or 19."),
    # Still supported upstream, but Alpine 3.25 has no client for them.
    (16, "radarr: PostgreSQL 16 isn't supported: upgrade it to 17, 18 or 19."),
    (15, "radarr: PostgreSQL 15 isn't supported: upgrade it to 17, 18 or 19."),
    (20, "radarr: PostgreSQL 20 isn't supported yet: Backuparr works with PostgreSQL 17, 18 and 19."),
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


# The start of a real contents list (Bookshelf's database, PostgreSQL 18.7,
# from #301's lab trial), with an extension and its comment added, and an
# owner changed.
LISTING = """;
; Archive created at 2026-12-04 05:35:03 UTC
;     dbname: readarr-main
;     TOC Entries: 318
;     Compression: gzip
;     Dump Version: 1.16-0
;     Format: CUSTOM
;     Integer: 4 bytes
;     Offset: 8 bytes
;     Dumped from database version: 18.7
;     Dumped by pg_dump version: 18.7
;
;
; Selected TOC Entries:
;
2; 3079 16385 EXTENSION - pg_trgm<sp>
4235; 0 0 COMMENT - EXTENSION pg_trgm<sp>
233; 1259 17142 TABLE public AuthorMetadata bookshelf
232; 1259 17141 SEQUENCE public AuthorMetadata_Id_seq bookshelf
3957; 0 0 SEQUENCE OWNED BY public AuthorMetadata_Id_seq bookshelf
225; 1259 17024 TABLE public Authors bookshelf
3888; 0 17142 TABLE DATA public AuthorMetadata bookshelf
3880; 0 17024 TABLE DATA public Authors bookshelf
3725; 2606 17136 FK CONSTRAINT public SeriesBookLink FK_SeriesBookLink_BookId_Books_Id other_owner
3631; 1259 17158 INDEX public IX_AuthorMetadata_ForeignAuthorId bookshelf
""".replace("<sp>", " ")  # pg_restore ends these lines with a space


def test_dump_contents_from_a_real_listing(fake):
    fake.stdout = LISTING
    contents = postgres.dump_contents("bookshelf", settings(), 18, "/work/x.dump")
    assert (contents.server_version, contents.client_version, contents.major) == ("18.7", "18.7", 18)
    # Each entry after its ids, the owner last; one without an owner ends with a space.
    assert "TABLE public AuthorMetadata bookshelf" in contents.entries
    assert "EXTENSION - pg_trgm " in contents.entries and len(contents.entries) == 10
    assert contents.extensions == {"pg_trgm"}
    assert fake.calls[0]["command"][-2:] == ["--list", "/work/x.dump"] and len(fake.calls) == 1
    assert "--dbname" not in fake.calls[0]["command"]


def test_a_name_with_a_record_separator_keeps_its_owner(fake):
    """str.splitlines() would split "\x1e" too, cutting the owner off
    (#326's seventh review): lines end with "\n" only."""
    fake.stdout = ";\n218; 1259 16390 TABLE public Movies \x1e app\n219; 1255 16391 FUNCTION public f\u2028() app\n"
    entries = postgres.dump_contents("radarr", None, 17, "/work/x.dump").entries
    assert entries == ("TABLE public Movies \x1e app", "FUNCTION public f\u2028() app")


def test_the_dump_is_custom_format_read_only_and_waits_for_locks_at_most_5_minutes(fake):
    postgres.dump("radarr", settings(), 19, "/work/radarr/postgresql.dump")
    call = fake.calls[0]
    assert call["command"][0] == "/usr/libexec/postgresql19/pg_dump"
    assert call["command"][-4:] == ["--format=custom", "--lock-wait-timeout=300000", "--file",
                                    "/work/radarr/postgresql.dump"]
    assert call["conninfo"]["options"] == READ_ONLY
    assert call["timeout"] == 3600


def test_the_dump_check_reads_all_of_it_without_connecting(fake):
    postgres.check_dump("radarr", settings(), 17, "/work/radarr/postgresql.dump")
    call = fake.calls[0]
    assert call["command"] == ["/usr/libexec/postgresql17/pg_restore", "--no-password", "--file", os.devnull,
                               "/work/radarr/postgresql.dump"]
    assert call["timeout"] == 3600


@pytest.mark.parametrize("answer, message", [
    ("3\x1f0\x1f0", "radarr: the database login can't read 3 of its tables: use the app's own login."),
    ("0\x1f2\x1f0", "radarr: the database has large objects this login can't read, so use the app's own login."),
    ("0\x1f0\x1f1", "radarr: the database has tables with row-level security this login can't read in full, so use "
                    "the app's own login."),
])
def test_what_the_backup_login_cant_read_is_refused(monkeypatch, answer, message):
    answers = iter(["170012\0", answer + "\0"])
    run = FakeRun()
    monkeypatch.setattr(postgres.subprocess, "run", lambda command, **kw: (
        setattr(run, "stdout", next(answers)), run(command, **kw))[1])
    with pytest.raises(postgres.PostgresError) as exc:
        postgres.check_readable("radarr", settings())
    assert str(exc.value) == message
    # Both read-only, the second with the server's own client.
    assert [call["command"][0] for call in run.calls] == ["/usr/libexec/postgresql19/psql",
                                                          "/usr/libexec/postgresql17/psql"]
    assert all(call["conninfo"]["options"] == READ_ONLY for call in run.calls)


def test_a_readable_database_gives_its_major(monkeypatch):
    answers = iter(["190000\0", "0\x1f0\x1f0\0"])
    run = FakeRun()
    monkeypatch.setattr(postgres.subprocess, "run", lambda command, **kw: (
        setattr(run, "stdout", next(answers)), run(command, **kw))[1])
    assert postgres.check_readable("radarr", settings()) == 19


def test_an_old_server_is_refused_before_the_read_check(fake):
    fake.stdout = "140019\0"
    with pytest.raises(postgres.PostgresError, match="past its end of life"):
        postgres.check_readable("radarr", settings())
    assert len(fake.calls) == 1


def test_a_short_username_is_only_removed_as_a_word():
    message = postgres.describe_error('pg_dump: error: query failed: ERROR:  query would be affected by row-level '
                                      'security policy for table "Movies" (user ro)', settings(username="ro"))
    assert message == 'PostgreSQL said: query would be affected by row-level security policy for table "Movies" (user ...)'


class Answers(FakeRun):
    """FakeRun answering each command in turn."""

    def __init__(self, *stdouts):
        super().__init__()
        self.answers = list(stdouts)

    def __call__(self, command, **kwargs):
        self.stdout = self.answers.pop(0)
        return super().__call__(command, **kwargs)


def contents(major=17, owner="radarr", extensions=(), tables=(("public", "Movies"),), entries=()):
    lines = [f"TABLE {schema} {name} {owner}" for schema, name in tables]
    lines += [f"TABLE DATA {schema} {name} {owner}" for schema, name in tables]
    lines += [f"EXTENSION - {name} " for name in extensions]
    return postgres.DumpContents(f"{major}.12", f"{major}.12", tuple(lines) + tuple(entries), frozenset(extensions))


def restore_check(monkeypatch, *answers, dumped=None):
    run = Answers(*answers)
    monkeypatch.setattr(postgres.subprocess, "run", run)
    return postgres.check_restore("radarr", settings(), dumped or contents()), run


# The answers of the checks about logins: the role owning the database's
# tables (name, superuser), the server's roles (the same), and the login.
ROLE = "radarr\x1ff\0"
ROLES = "radarr\x1ff\0postgres\x1ft\0pg_database_owner\x1ff\0"
START = ("170012\0", "0\0", ROLE, ROLES, ROLE)


def test_a_restore_that_can_go_ahead(monkeypatch):
    major, run = restore_check(monkeypatch, *START, "0\0", "", "", "")
    assert major == 17
    sql = [call["command"][call["command"].index("--command") + 1] for call in run.calls]
    # The app's own role comes from the server, not the backup (#326's sixth review),
    # an extension's tables too (#326's seventh review).
    assert "relowner" in sql[2] and "pg_depend" not in sql[2] and "FROM pg_roles" in sql[3] and "session_user" in sql[4]
    assert "pg_has_role(current_user, o.owner, 'USAGE')" in sql[5]
    assert "relispartition" in sql[6] and "('public', 'Movies')" in sql[7] and "pg_rewrite" in sql[8]
    assert all(call["conninfo"]["options"] == READ_ONLY for call in run.calls)


def test_another_major_version_is_refused_first(monkeypatch):
    with pytest.raises(postgres.PostgresError) as exc:
        restore_check(monkeypatch, "180007\0")
    assert str(exc.value) == ("radarr: this backup's database is from PostgreSQL 17 and the server runs PostgreSQL 18: "
                              "restore it onto PostgreSQL 17.")


@pytest.mark.parametrize("answers, message", [
    (("170012\0", "1\0"), "1 other session is using the database: stop the app, and anything else using it, then "
                          "restore again."),
    (("170012\0", "3\0"), "3 other sessions are using the database"),
    (("170012\0", "0\0", "app\x1ff\0radarr\x1ff\0"), "the database's tables belong to more than one role (app, radarr), "
                                                     "so the app's own can't be told: give them all to the app's role."),
    # A superuser's login, or another one, would run the dump's code with its rights (#326's fifth review).
    (("170012\0", "0\0", ROLE, ROLES, "postgres\x1ft\0"), "restore with radarr's own login, which owns the database's "
                                                          "tables: a login with other rights would run the backup's "
                                                          "code with them."),
    (("170012\0", "0\0", ROLE, ROLES, "backuparr\x1ff\0"), "restore with radarr's own login"),
    ((*START, "12\0"), "12 of the database's objects belong to other roles, so the restore can't replace them: restore "
                       "into the database the backup came from, or an empty one."),
    # Another app's database, or a newer table with a foreign key into a restored one (#326's review).
    ((*START, "0\0", "", "Series\0"),
     "the database has a table the backup doesn't (Series), so it isn't the one the backup came from: check its "
     "name, or restore into an empty database."),
    # What PostgreSQL's own error wouldn't explain (#385's review).
    ((*START, "0\0", "LiteLLM_SpendLogs\0"),
     "the database's LiteLLM_SpendLogs table is split into partitions, which PostgreSQL can't replace in place: "
     "restore into an empty database."),
    ((*START, "0\0", "", "", "Extra\0Usage\0"),
     "the database has views the backup doesn't, which stop its tables from being replaced: drop them, then restore "
     "again (Extra, Usage)."),
])
def test_what_stops_a_restore_before_it_changes_anything(monkeypatch, answers, message):
    with pytest.raises(postgres.PostgresError) as exc:
        restore_check(monkeypatch, *answers)
    assert message in str(exc.value)


@pytest.mark.parametrize("entry, roles, message", [
    # The app's login handed a function to another role (#326's fifth review).
    ("FUNCTION public g() pg_database_owner", ROLES, "some of this backup's objects belong to another role than radarr, "
                                                     "which owns the database's tables, so it isn't restored"),
    ("TABLE public Movies gone", "radarr\x1ff\0", "some of this backup's objects belong to a role this server doesn't have"),
    # Only an extension, a comment and a permission name no owner (#326's seventh review).
    ("FUNCTION public f() ", ROLES, "an object in this backup names no owner, so it isn't restored."),
])
def test_a_backup_holding_another_roles_objects_isnt_restored(monkeypatch, entry, roles, message):
    with pytest.raises(postgres.PostgresError, match=message):
        restore_check(monkeypatch, "170012\0", "0\0", ROLE, roles, ROLE, dumped=contents(entries=(entry,)))


def test_the_public_schemas_own_entry_permissions_and_comments_name_no_owner_to_check(monkeypatch):
    """A cluster upgraded from 14 or older keeps public owned by PostgreSQL's
    superuser; a public schema granted to the app lists pg_database_owner
    on its permission (#326's sixth review)."""
    dumped = contents(entries=("SCHEMA - public postgres", "ACL - SCHEMA public pg_database_owner",
                               "COMMENT - SCHEMA public postgres"))
    assert restore_check(monkeypatch, *START, "0\0", "", "", "", dumped=dumped)[0] == 17


def test_into_a_database_without_tables_the_backups_role_restores(monkeypatch):
    """No table says whose the database is: the role every object of the
    backup belongs to, never the database's owner (#326's seventh review)."""
    major, run = restore_check(monkeypatch, "170012\0", "0\0", "", ROLES, ROLE, "0\0", "", "", "")
    sql = [call["command"][call["command"].index("--command") + 1] for call in run.calls]
    assert major == 17 and not any("datdba" in query for query in sql)


@pytest.mark.parametrize("answers, dumped, message", [
    (("170012\0", "0\0", "", ROLES, "postgres\x1ft\0"), None,
     "restore with radarr's own login, which owns the backup's objects: a login with other rights would run the "
     "backup's code with them."),
    (("170012\0", "0\0", "", ROLES), contents(tables=()), "this backup's database holds nothing to restore."),
    (("170012\0", "0\0", "", ROLES), contents(entries=("FUNCTION public f() postgres",)),
     "the database has no tables yet, and this backup's objects don't all belong to one role this server has"),
    # "Movies" of "x postgres", or "Movies x" of the superuser: refused.
    (("170012\0", "0\0", "", "postgres\x1ft\0x postgres\x1ff\0"), contents(owner="x postgres"),
     "the database has no tables yet, and this backup's objects don't all belong to one role this server has"),
])
def test_into_a_database_without_tables_another_login_is_refused(monkeypatch, answers, dumped, message):
    with pytest.raises(postgres.PostgresError, match=re.escape(message)):
        restore_check(monkeypatch, *answers, dumped=dumped)


def test_an_extension_another_role_owns(monkeypatch):
    with pytest.raises(postgres.PostgresError, match="the extension pg_trgm belongs to another role, so the restore"):
        restore_check(monkeypatch, *START, "0\0", "f\0", dumped=contents(extensions=("pg_trgm",)))


def test_a_superuser_restores_what_a_superuser_owns(monkeypatch):
    """The Servarr wiki's setup: the app's login is PostgreSQL's superuser."""
    major, run = restore_check(monkeypatch, "170012\0", "0\0", "postgres\x1ft\0", "postgres\x1ft\0admin\x1ft\0",
                               "admin\x1ft\0", "", "", "", dumped=contents(owner="postgres"))
    assert major == 17 and len(run.calls) == 8


@pytest.mark.parametrize("role, superuser, refused", [
    ("postgres", "t", True),  # "Movies x" of the superuser, or "Movies" of "x postgres"? Refused.
    ("x postgres", "f", False),  # a login without more rights than the role: nothing to gain
])
def test_a_name_ending_like_another_roles(monkeypatch, role, superuser, refused):
    """--list doesn't quote names: with a superuser's login, an entry that
    could belong to two roles isn't restored (#326's sixth review)."""
    answers = ("170012\0", "0\0", f"{role}\x1f{superuser}\0", f"postgres\x1ft\0x postgres\x1f{superuser}\0",
               f"{role}\x1f{superuser}\0")
    dumped = contents(owner="x postgres")
    if refused:
        with pytest.raises(postgres.PostgresError, match="belong to a role whose name ends like another role's"):
            restore_check(monkeypatch, *answers, dumped=dumped)
    else:
        _major, run = restore_check(monkeypatch, *answers, "0\0", "", "", "", dumped=dumped)
        sql = run.calls[-1]["command"][run.calls[-1]["command"].index("--command") + 1]
        assert "('public', 'Movies')" in sql


def test_names_in_the_checks_are_quoted(monkeypatch):
    _major, run = restore_check(monkeypatch, "170012\0", "0\0", "o'wner\x1ff\0", "o'wner\x1ff\0", "o'wner\x1ff\0", "0\0", "", "", "",
                                dumped=contents(owner="o'wner", tables=(("public", "it's"),)))
    sql = [call["command"][call["command"].index("--command") + 1] for call in run.calls]
    assert "('public', 'it''s')" in sql[7] and "('public', 'it''s')" in sql[8]


def test_the_restore_is_all_or_nothing_under_a_name_of_its_own(fake, monkeypatch):
    monkeypatch.setattr(postgres, "query", lambda *args, **kwargs: [])
    postgres.restore("radarr", settings(), 17, "/work/radarr/postgresql.dump")
    call = fake.calls[0]
    assert call["command"][0] == "/usr/libexec/postgresql17/pg_restore"
    assert call["command"][-5:] == ["--clean", "--if-exists", "--single-transaction", "--exit-on-error",
                                    "/work/radarr/postgresql.dump"]
    # The dump's own script sets lock_timeout to 0, so none is passed (#326's review).
    assert call["conninfo"]["options"] == SESSION
    assert re.fullmatch(r"backuparr-restore-[0-9a-f]{12}", call["conninfo"]["application_name"])
    assert call["timeout"] == 3600


def test_the_restore_never_switches_roles(fake, monkeypatch):
    """The dump's code could switch back (#326's fifth review): the login
    itself is the app's own."""
    monkeypatch.setattr(postgres, "query", lambda *args, **kwargs: [])
    postgres.restore("radarr", settings(), 17, "/work/radarr/postgresql.dump")
    assert not any(arg.startswith("--role") for arg in fake.calls[0]["command"])


def test_a_restore_waiting_on_a_lock_is_cancelled_and_says_so(monkeypatch):
    """The watcher cancels the restore's own session once it has waited
    RESTORE_LOCK_WAIT_S on a lock; the single transaction changes nothing."""
    monkeypatch.setattr(postgres, "_WATCH_EVERY_S", 0.01)
    watched, names = [], []

    def query(label, settings, sql, **kwargs):
        watched.append(sql)
        time.sleep(0.2)  # pg_restore fails before this answer comes back, as on a fast machine
        return [["t"]]  # pg_cancel_backend() cancelled it

    def run(label, settings, major, tool, args, **kwargs):
        names.append(kwargs["application_name"])
        for _ in range(500):
            if watched:
                break
            time.sleep(0.01)
        raise postgres.PostgresError("radarr: PostgreSQL said: canceling statement due to user request.")

    monkeypatch.setattr(postgres, "query", query)
    monkeypatch.setattr(postgres, "run", run)
    with pytest.raises(postgres.PostgresError) as exc:
        postgres.restore("radarr", settings(), 17, "/work/x.dump")
    assert str(exc.value) == ("radarr: another session held a lock on the database for over 30 s, so the restore "
                              "stopped and nothing was changed: stop the app, and anything else using it, then "
                              "restore again.")
    assert f"application_name = '{names[0]}'" in watched[0]
    assert "NOT l.granted" in watched[0] and "interval '30 seconds'" in watched[0]


def test_a_restore_that_fails_on_its_own_keeps_its_reason(monkeypatch):
    monkeypatch.setattr(postgres, "_WATCH_EVERY_S", 0.01)
    monkeypatch.setattr(postgres, "query", lambda *args, **kwargs: [])

    def run(*args, **kwargs):
        time.sleep(0.05)
        raise postgres.PostgresError("radarr: PostgreSQL said: something else.")

    monkeypatch.setattr(postgres, "run", run)
    with pytest.raises(postgres.PostgresError, match=r"^radarr: PostgreSQL said: something else\.$"):
        postgres.restore("radarr", settings(), 17, "/work/x.dump")


def test_a_dump_is_read_without_any_settings(fake):
    fake.returncode, fake.stderr = 1, "pg_restore: error: could not read from input file: end of file"
    with pytest.raises(postgres.PostgresError, match=r"^radarr: PostgreSQL said: could not read from input file: end of file\.$"):
        postgres.check_dump("radarr", None, 18, "/work/x.dump")
    assert fake.calls[0]["command"][:2] == ["/usr/libexec/postgresql18/pg_restore", "--no-password"]
    with pytest.raises(ValueError):
        postgres.run("radarr", None, 18, "psql", [], timeout=5)



VERIFY_FAILED = 'psql: error: connection to server at "127.0.0.1", port 5432 failed: SSL error: certificate verify failed'


@pytest.mark.parametrize("certificate, says", [
    ({"days": -30}, "the database's certificate expired on "),
    ({"issuer": ("private-ca", ec.generate_private_key(ec.SECP256R1()))},
     "the database's certificate is signed by a private CA, which Backuparr doesn't accept"),
])
def test_trust_isnt_offered_for_a_certificate_that_couldnt_be_trusted(fake, tmp_path, certificate, says):
    """libpq checks a trusted certificate's dates and needs it self-signed, so
    Trust would never work for these (#326's review)."""
    server = TLSServer(tmp_path, **certificate)
    try:
        fake.returncode, fake.stderr = 2, VERIFY_FAILED
        for pinned in (None, {"sha256": hashlib.sha256(server.der).hexdigest(), "subject": "db.lan", "not_after": "x"}):
            with pytest.raises(postgres.PostgresError) as exc:
                postgres.run("radarr", at(server, tls=True, trusted_cert=pinned), 18, "psql", [], timeout=5)
            assert not isinstance(exc.value, postgres.DatabaseCertificateUntrusted)
            assert says in str(exc.value)
    finally:
        server.close()


def test_a_public_certificate_for_another_name_says_so(fake, tmp_path):
    server = TLSServer(tmp_path, issuer=("Some Public CA", ec.generate_private_key(ec.SECP256R1())))
    try:
        fake.returncode = 2
        fake.stderr = 'psql: error: server certificate for "db.lan" does not match host name "127.0.0.1"'
        with pytest.raises(postgres.PostgresError, match="doesn't match its host: enter the name on the certificate"):
            postgres.run("radarr", at(server, tls=True), 18, "psql", [], timeout=5)
    finally:
        server.close()


def test_a_trusted_certificate_still_refused_isnt_offered_again(fake, tls_server):
    fake.returncode, fake.stderr = 2, VERIFY_FAILED
    with pytest.raises(postgres.PostgresError) as exc:
        postgres.run("radarr", at(tls_server, tls=True, trusted_cert=tls_server.details()), 18, "psql", [], timeout=5)
    assert not isinstance(exc.value, postgres.DatabaseCertificateUntrusted)
    assert "refused the trusted certificate" in str(exc.value)


def test_a_role_the_login_lacks_and_one_the_backup_grants_to_are_told_apart():
    login = 'psql: error: connection to server at "db.lan" (10.0.0.5), port 5432 failed: FATAL:  role "radarr_ro" does not exist'
    assert postgres.describe_error(login, settings()) == "PostgreSQL refused the username or password"
    grant = 'pg_restore: error: could not execute query: ERROR:  role "gone" does not exist\nCommand was: GRANT SELECT ON TABLE public."Movies" TO gone;'
    assert postgres.describe_error(grant, settings()) == (
        "the backup gives access to the role gone, which doesn't exist on this server: create it, then restore again")


def test_a_restore_into_a_schema_the_apps_login_cant_create_in_says_to_grant_it():
    """A new database's public schema on PostgreSQL 15 and later belongs to the
    database's owner: the app's own login is already the right one (#301)."""
    stderr = ('pg_restore: error: could not execute query: ERROR:  permission denied for schema public\n'
              'Command was: CREATE TABLE public."Movies" ("Id" integer);')
    assert postgres.describe_error(stderr, settings(), postgres._RESTORE_MESSAGES) == (
        "the app's login may not create objects in schema public: grant it CREATE on that schema, then restore again")
    # Elsewhere it's still a login that can't read: a backup's read check.
    assert postgres.describe_error(stderr, settings()) == "the login can't read schema public: use the app's own login"
    # The schema's name is shown without the host or username in it.
    named = stderr.replace("schema public", "schema radarr_ro")
    assert "radarr_ro" not in postgres.describe_error(named, settings(), postgres._RESTORE_MESSAGES)


def test_a_restores_errors_are_told_by_the_restores_own_messages(fake, monkeypatch):
    fake.returncode, fake.stderr = 1, "pg_restore: error: could not execute query: ERROR:  permission denied for schema public"
    with pytest.raises(postgres.PostgresError) as exc:
        postgres.restore("radarr", settings(), 17, "/work/x.dump")
    assert str(exc.value) == ("radarr: the app's login may not create objects in schema public: grant it CREATE on "
                              "that schema, then restore again.")


def test_a_dump_that_waited_too_long_for_a_lock_says_so(fake):
    fake.returncode, fake.stderr = 1, "pg_dump: error: query failed: ERROR:  canceling statement due to statement timeout"
    with pytest.raises(postgres.PostgresError) as exc:
        postgres.dump("radarr", settings(), 17, "/work/x.dump")
    assert str(exc.value) == ("radarr: another session held a lock on one of its tables for over 5 minutes, so the "
                              "dump stopped: try again later.")


def test_only_client_sessions_count(fake):
    fake.stdout = "0\0"
    postgres.other_sessions("radarr", settings(), 17)
    sql = fake.calls[0]["command"][fake.calls[0]["command"].index("--command") + 1]
    assert "backend_type = 'client backend'" in sql
    # Another role's session hides its type but not its role (#326's third review).
    assert "backend_type IS NULL AND usesysid IS NOT NULL" in sql


@pytest.mark.parametrize("version, major", [("18.7", 18), ("18beta3", 18), ("16.16", 16), ("", None), (None, None), ("x1", None)])
def test_a_pre_release_servers_major(version, major):
    assert postgres.info_major({"server_version": version}) == major
    assert postgres.DumpContents(version, None, (), frozenset()).major == major


def test_a_failed_write_leaves_no_folder_behind(monkeypatch, tmp_path):
    monkeypatch.setattr(postgres.tempfile, "tempdir", str(tmp_path))
    real_fdopen, calls = os.fdopen, []

    def fdopen(fd, *args, **kwargs):
        calls.append(fd)
        if len(calls) == 2:  # the certificate, after the password file
            os.close(fd)
            raise OSError(28, "No space left on device")
        return real_fdopen(fd, *args, **kwargs)

    monkeypatch.setattr(postgres.os, "fdopen", fdopen)
    with pytest.raises(OSError):
        with postgres._Private(settings(), rootcert_pem="PEM"):
            pass
    assert os.listdir(tmp_path) == []



def test_the_watcher_keeps_watching_after_any_error(monkeypatch):
    """A certificate read that timed out, say: the 30 s limit still holds
    (#326's third review)."""
    monkeypatch.setattr(postgres, "_WATCH_EVERY_S", 0.01)
    answers = iter([OSError("no space left"), postgres.DatabaseCertificateUntrusted("radarr", None), [["t"]]])
    calls = []

    def query(*args, **kwargs):
        calls.append(1)
        answer = next(answers, [["t"]])
        if isinstance(answer, Exception):
            raise answer
        return answer

    def run(*args, **kwargs):
        for _ in range(500):
            if len(calls) >= 3:
                break
            time.sleep(0.01)
        raise postgres.PostgresError("radarr: PostgreSQL said: canceling statement due to user request.")

    monkeypatch.setattr(postgres, "query", query)
    monkeypatch.setattr(postgres, "run", run)
    with pytest.raises(postgres.PostgresError, match="another session held a lock on the database"):
        postgres.restore("radarr", settings(), 17, "/work/x.dump")


def test_a_missing_client_says_whose_restore_it_was(fake):
    with pytest.raises(postgres.PostgresError, match=r"^radarr: there's no PostgreSQL 16 client\.$"):
        postgres.run("radarr", settings(), 16, "pg_dump", [], timeout=5)
