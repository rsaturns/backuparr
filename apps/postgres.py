"""Shared PostgreSQL code (#301) for the apps that can keep their data in
PostgreSQL: an app's driver uses it with the database settings from its own
card. There's no card for a database on its own.

It runs PostgreSQL's own clients (Alpine's, installed by the Dockerfile), one
per supported server version: a dump and its restore always use the client
of the server's major version, as pg_dump refuses a newer server and a dump
made by a newer client may not restore onto an older one
(https://www.postgresql.org/docs/18/app-pgdump.html).

How every connection is made:
- The password goes in a 0600 file in a private folder, named by the
  connection's passfile setting, and the folder is deleted as soon as the
  command ends: never in the command line or the environment, as
  PostgreSQL's docs advise against PGPASSWORD
  (https://www.postgresql.org/docs/18/libpq-envars.html).
- Every setting is quoted in the connection string, so a database name such
  as "x sslmode=disable" can't add a connection option of its own.
- Only SCRAM logins (require_auth=scram-sha-256): a server that asks for the
  password in plain text, an MD5 hash, or nothing at all is refused.
- TLS off: used if the server offers it, without checking its certificate
  (sslmode=prefer, PostgreSQL's default). TLS on: required, with a publicly
  trusted certificate matching the host name (verify-full with the system's
  CAs), or the self-signed certificate the user trusted, pinned: while the
  server presents it (its fingerprint, read first), libpq is given only that
  certificate to trust (verify-ca), so a different one is refused during the
  handshake. Any other certificate is checked as usual, and one that fails
  is refused as untrusted, or changed, with its details for Trust - the same
  rules as an app's own HTTPS (apps/cert_pin.py). The host name doesn't
  have to match a pinned certificate.
- PG* variables in Backuparr's own environment are left out, and HOME is the
  private folder, so nothing outside these settings (a PGPASSWORD, a
  ~/.pgpass, a client certificate) changes how it connects.
- Sessions are named "backuparr" in pg_stat_activity, and checks and
  backups only read (default_transaction_read_only).
- Nothing that touches the app's objects runs with more rights than the
  app's own login, whose role owns its database and could put code there
  (#326's reviews). Backups and restores both take the app's own login:
  the role owning the database's tables, as the server says (app_role()),
  or for a restore into a database without tables yet, the role owning
  every object of the backup (_backups_role()); any superuser's when that
  role is one. Fencing the app's code off in
  a login with more rights didn't hold: a cast, an index's condition or
  a RESET ROLE runs it anyway.
- Every session also looks names up in PostgreSQL's own catalog only
  (search_path), quotes strings the standard way and has row-level
  security off, whatever the database's own settings say: settings sent
  when connecting override those the database or a role sets (ALTER
  DATABASE/ROLE ... SET). The app's tables are named with their schema.

Errors never show the host, username or password.
"""
import hashlib
import ipaddress
import json
import logging
import os
import re
import secrets
import shutil
import socket
import ssl
import struct
import subprocess
import tempfile
import threading
import time
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timezone

import requests

from apps import cert_pin
from apps.base import AppError, poll_until

logger = logging.getLogger(f"backuparr.{__name__}")

# The server versions Backuparr has a client for. A version goes in the
# release after its end of life (https://www.postgresql.org/support/versioning/),
# or sooner when Alpine, which the image is built on, stops shipping its
# client: Alpine 3.25 has none for 15 or 16.
SUPPORTED_MAJORS = (17, 18, 19)
# Versions up to this one are past their end of life (14 ended 2026-11-12).
END_OF_LIFE_THROUGH = 14
NEWEST = SUPPORTED_MAJORS[-1]
CLIENT_DIR = "/usr/libexec/postgresql{major}"
TOOLS = ("psql", "pg_dump", "pg_restore")

DEFAULT_PORT = 5432
APPLICATION_NAME = "backuparr"
# Every session's own settings (the module's docstring): not the database's.
SESSION_SETTINGS = ("search_path=pg_catalog,pg_temp", "standard_conforming_strings=on", "row_security=off")
CONNECT_TIMEOUT_S = 10
# A check's queries; a dump or restore gets its own wait (at most 1 hour).
QUERY_TIMEOUT_S = 60
# PostgreSQL's limit for a database or role name, in bytes.
MAX_NAME_BYTES = 63
MAX_HOST = 253

_HOST = re.compile(r"[A-Za-z0-9._:-]+|\[[0-9A-Fa-f:.]+\]")


class PostgresError(AppError):
    pass


@dataclass(frozen=True)
class Settings:
    """A database's connection settings, from an app's card."""
    host: str
    port: int
    database: str
    username: str
    password: str = field(repr=False)
    tls: bool = False
    # The self-signed certificate the user trusted ({"sha256", "subject",
    # "not_after"}, as apps.cert_pin stores it), used only with TLS on.
    trusted_cert: dict | None = None


def _name_problem(value, what):
    if not isinstance(value, str) or not value:
        return f"enter the database's {what}"
    if "\0" in value or len(value.encode("utf-8")) > MAX_NAME_BYTES:
        return f"the database's {what} must be at most {MAX_NAME_BYTES} bytes"
    return None


def settings_problem(host, port, database, username, password):
    """Why these can't be a database's settings, as a phrase, or None."""
    if not isinstance(host, str) or not host:
        return "enter the database's host"
    if len(host) > MAX_HOST or not _HOST.fullmatch(host):
        return "the database's host must be a host name or an IP address"
    try:
        port = int(port)
    except (TypeError, ValueError):
        return "the database's port must be a number"
    if not 1 <= port <= 65535:
        return "the database's port must be from 1 to 65535"
    for value, what in ((database, "name"), (username, "username")):
        problem = _name_problem(value, what)
        if problem:
            return problem
    if not isinstance(password, str) or not password:
        return "enter the database's password"
    if "\0" in password or "\n" in password or "\r" in password:
        return "the database's password can't hold a line break"
    return None


def make_settings(label, host, port, database, username, password, tls=False, trusted_cert=None):
    """Settings from a card's fields, or a PostgresError saying what's wrong.
    label: the app or instance id that starts the message."""
    port = DEFAULT_PORT if port in (None, "") else port
    problem = settings_problem(host, port, database, username, password)
    if problem:
        raise PostgresError(f"{label}: {problem}.")
    return Settings(host, int(port), database, username, password, bool(tls),
                    trusted_cert if isinstance(trusted_cert, dict) and trusted_cert else None)


def _quote(value):
    """A connection-string value, quoted: libpq reads backslash escapes inside
    single quotes, so nothing in it can end the value early."""
    return "'" + str(value).replace("\\", "\\\\").replace("'", "\\'") + "'"


def _passfile_line(password):
    """A password file line for any host, port, database and user: ":" and
    "\\" in the password escaped, as the file's format needs."""
    return "*:*:*:*:" + password.replace("\\", "\\\\").replace(":", "\\:") + "\n"


def conninfo(settings, passfile, *, rootcert=None, options=(), application_name=APPLICATION_NAME):
    """The connection string for settings. rootcert: the file holding the
    trusted certificate, for TLS on with one pinned. options: server
    settings for the session, such as "default_transaction_read_only=on".
    application_name: the session's name in pg_stat_activity. Every
    session gets SESSION_SETTINGS first."""
    pairs = [
        ("host", settings.host.strip("[]")),
        ("port", settings.port),
        ("dbname", settings.database),
        ("user", settings.username),
        ("passfile", passfile),
        ("require_auth", "scram-sha-256"),
        ("application_name", application_name),
        ("connect_timeout", CONNECT_TIMEOUT_S),
    ]
    if not settings.tls:
        pairs.append(("sslmode", "prefer"))
    elif rootcert:
        pairs += [("sslmode", "verify-ca"), ("sslrootcert", rootcert)]
    else:
        pairs += [("sslmode", "verify-full"), ("sslrootcert", "system")]
    pairs.append(("options", " ".join(f"-c {option}" for option in (*SESSION_SETTINGS, *options))))
    return " ".join(f"{key}={_quote(value)}" for key, value in pairs)


def client(major, tool):
    """The path of a client tool for a server of this major version."""
    if major not in SUPPORTED_MAJORS:
        raise PostgresError(f"there's no PostgreSQL {major} client")
    if tool not in TOOLS:
        raise ValueError(f"unknown PostgreSQL tool {tool!r}")
    return os.path.join(CLIENT_DIR.format(major=major), tool)


def supported_text():
    """"17, 18 and 19"."""
    names = [str(major) for major in SUPPORTED_MAJORS]
    return ", ".join(names[:-1]) + " and " + names[-1] if len(names) > 1 else names[0]


def check_supported(label, major):
    """Refuses, in one sentence, a server version Backuparr has no client for."""
    if major in SUPPORTED_MAJORS:
        return
    upgrade = supported_text().replace(" and ", " or ")
    if major <= END_OF_LIFE_THROUGH:
        raise PostgresError(f"{label}: PostgreSQL {major} is past its end of life: upgrade it to {upgrade}.")
    if major < SUPPORTED_MAJORS[0]:
        raise PostgresError(f"{label}: PostgreSQL {major} isn't supported: upgrade it to {upgrade}.")
    raise PostgresError(f"{label}: PostgreSQL {major} isn't supported yet: Backuparr works with "
                        f"PostgreSQL {supported_text()}.")


def _environment(home):
    """Backuparr's environment without any PG* variable, with HOME in the
    command's private folder."""
    env = {key: value for key, value in os.environ.items() if not key.startswith("PG")}
    env["HOME"] = home
    return env


# What libpq and the tools say, and what the user is told instead: never
# the host, username or password. First match wins.
_MESSAGES = [
    (re.compile(r"password authentication failed|FATAL:\s+role \"[^\"]*\" does not exist"),
     "PostgreSQL refused the username or password"),
    (re.compile(r"no pg_hba\.conf entry"),
     "PostgreSQL doesn't accept this login from Backuparr's address: check its pg_hba.conf"),
    (re.compile(r"authentication method requirement|server requested a (cleartext|hashed) password|"
                r"server did not complete authentication"),
     "PostgreSQL didn't ask for a SCRAM password, which Backuparr requires: set password_encryption to "
     "scram-sha-256 and set the login's password again"),
    (re.compile(r"database \"[^\"]*\" does not exist"),
     "there's no database with that name: check it"),
    (re.compile(r"could not translate host name|Name or service not known|Name does not resolve"),
     "couldn't resolve the database's host: check it, and that this container can look it up"),
    (re.compile(r"Connection refused"),
     "PostgreSQL refused the connection: check the database's host and port"),
    (re.compile(r"timeout expired|timed out"),
     f"PostgreSQL didn't answer within {CONNECT_TIMEOUT_S} s: check the database's host and port"),
    (re.compile(r"server does not support SSL|SSL is not enabled on the server"),
     "PostgreSQL doesn't offer TLS: turn TLS on in PostgreSQL, or off in Backuparr's settings"),
    (re.compile(r"certificate verify failed|certificate does not match|server certificate for "),
     "PostgreSQL's certificate isn't trusted: check it in Backuparr's settings"),
    (re.compile(r"lock timeout"),
     "another session was using the database, so nothing was changed: stop the app and try again"),
    (re.compile(r"too many connections|remaining connection slots"),
     "PostgreSQL has no free connections: try again later"),
    (re.compile(r"the database system is (starting up|shutting down|in recovery mode)"),
     "PostgreSQL is starting up or shutting down: try again"),
    (re.compile(r"server version mismatch"),
     "the server's PostgreSQL version doesn't match the client Backuparr chose: test the connection again"),
]
# A restore's GRANT to a role the server doesn't have (not the login's own,
# which fails the connection with FATAL instead).
_MISSING_ROLE = re.compile(r"ERROR:\s+role \"([^\"]{1,128})\" does not exist")
_PERMISSION = re.compile(r"permission denied for (table|sequence|schema|large object|database|view|function) "
                         r"(\"[^\"]{1,128}\"|\S{1,128})")
_IPV4 = re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}\b")
_IPV6 = re.compile(r"\b(?:[0-9A-Fa-f]{0,4}:){2,7}[0-9A-Fa-f]{0,4}\b")
_QUOTED_AT = re.compile(r"(server at|server on socket|user|host) \"[^\"]*\"")


def _redact(text, settings):
    """text without the host, username or password, or any address. The
    host and username only as whole words: a login named "ro" leaves
    "row-level" alone. settings is None for a command that didn't connect."""
    if settings is None:
        return _IPV6.sub("...", _IPV4.sub("...", text))
    if settings.password:
        text = text.replace(settings.password, "...")
    for name in (settings.host.strip("[]"), settings.username):
        if name:
            text = re.sub(rf"(?<![\w.-]){re.escape(name)}(?![\w-])", "...", text)
    text = _QUOTED_AT.sub(lambda m: m.group(1), text)
    text = _IPV4.sub("...", text)
    return _IPV6.sub("...", text)


def describe_error(stderr, settings, messages=()):
    """One line for the user from a tool's error output, without the host,
    username or password. messages: (pattern, message) pairs tried first,
    for what one command's errors mean; a message can be a function of the
    match and settings, to name what the error names."""
    text = stderr or ""
    for pattern, message in (*messages, *_MESSAGES):
        match = pattern.search(text)
        if match:
            return message(match, settings) if callable(message) else message
    missing = _MISSING_ROLE.search(text)
    if missing:
        return (f"the backup gives access to the role {_redact(missing.group(1), settings)}, which doesn't exist on "
                "this server: create it, then restore again")
    denied = _PERMISSION.search(text)
    if denied:
        return f"the login can't read {denied.group(1)} {denied.group(2)}: use the app's own login"
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    useful = next((line for line in lines if re.search(r"\b(ERROR|FATAL|error):", line)), lines[0] if lines else "")
    useful = re.sub(r"^.*\b(?:ERROR|FATAL|error):\s*", "", useful)  # after the last one
    useful = _redact(useful, settings)[:300]
    return f"PostgreSQL said: {useful}" if useful else "PostgreSQL failed without saying why"


class DatabaseCertificateUntrusted(cert_pin.CertificateUntrusted):
    """The database's certificate failed normal verification and isn't the
    one the card trusts (apps.cert_pin.CertificateUntrusted's details).
    field: the card's setting Trust saves it to."""
    field = "db_trusted_cert"

    def __init__(self, label, certificate, trusted=None):
        super().__init__(label, certificate, trusted)
        text = cert_pin.CHANGED_TEXT if self.changed else cert_pin.UNTRUSTED_TEXT
        self.args = (f"{label}: " + text.format(whose="the database's"),)


# PostgreSQL's SSLRequest: a length of 8 and the code 1234 5679. The server
# answers S and starts TLS, or N without it
# (https://www.postgresql.org/docs/18/protocol-flow.html#PROTOCOL-FLOW-SSL).
_SSL_REQUEST = struct.pack("!ii", 8, 80877103)


def _is_ip(host):
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


def fetch_certificate(host, port, timeout=CONNECT_TIMEOUT_S):
    """The certificate (DER) a PostgreSQL server presents, read without
    verifying it and without logging in. Raises PostgresError (as a bare
    reason) when the server doesn't offer TLS, OSError when it can't be
    reached."""
    host = host.strip("[]")
    with socket.create_connection((host, port), timeout=timeout) as sock:
        sock.sendall(_SSL_REQUEST)
        answer = sock.recv(1)
        if answer != b"S":
            raise PostgresError("PostgreSQL doesn't offer TLS: turn TLS on in PostgreSQL, or off in Backuparr's settings")
        context = ssl.create_default_context()
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        with context.wrap_socket(sock, server_hostname=None if _is_ip(host) else host) as tls:
            return tls.getpeercert(binary_form=True)


def _presented(label, settings):
    """The certificate the server presents, described, or None if it can't
    be read."""
    try:
        return cert_pin.describe(fetch_certificate(settings.host, settings.port))
    except (OSError, ValueError, PostgresError):
        return None


def pinned_certificate(label, settings):
    """The PEM of the card's trusted certificate while the server presents
    it, for run()'s rootcert_pem; None when TLS is off, nothing is pinned,
    or the server presents another certificate, which then has to pass
    normal verification."""
    trusted = settings.trusted_cert
    if not settings.tls or not trusted or not cert_pin.valid_trusted_cert(trusted):
        return None
    try:
        der = fetch_certificate(settings.host, settings.port)
    except PostgresError as exc:
        raise PostgresError(f"{label}: {exc}.") from None
    except OSError:
        return None  # unreachable: the connection itself says why
    if hashlib.sha256(der).hexdigest() != trusted["sha256"]:
        return None
    return ssl.DER_cert_to_PEM_cert(der)


_CERTIFICATE_FAILED = re.compile(r"certificate verify failed|certificate does not match|server certificate for ")
_NAME_MISMATCH = re.compile(r"does not match host name|certificate does not match")


def _expired(certificate):
    try:
        return datetime.fromisoformat(certificate["not_after"]) < datetime.now(timezone.utc)
    except (KeyError, TypeError, ValueError):
        return False


def _certificate_error(label, settings, stderr):
    """Why the database's certificate was refused. Trust is offered only for
    a self-signed certificate that hasn't expired: libpq checks a trusted
    certificate's dates, and accepts one as the only one it trusts only when
    it's self-signed, so trusting any other could never work."""
    presented = _presented(label, settings)
    trusted = settings.trusted_cert or None
    if presented is None:
        return DatabaseCertificateUntrusted(label, None, trusted)
    if _expired(presented):
        return PostgresError(f"{label}: the database's certificate expired on {presented['not_after'][:10]}: renew it "
                             "in PostgreSQL, then test the connection again.")
    if not presented.get("self_signed"):
        if _NAME_MISMATCH.search(stderr or ""):
            return PostgresError(f"{label}: the database's certificate doesn't match its host: enter the name on the "
                                 "certificate as the database's host.")
        return PostgresError(f"{label}: the database's certificate is signed by a private CA, which Backuparr doesn't "
                             "accept: use a publicly trusted or self-signed certificate, or turn off Require TLS.")
    if trusted and presented["sha256"] == trusted.get("sha256"):
        return PostgresError(f"{label}: PostgreSQL's client refused the trusted certificate: check the certificate in "
                             "PostgreSQL.")
    return DatabaseCertificateUntrusted(label, presented, trusted)


class _Private:
    """A private folder with the password file (and the trusted certificate,
    if any), deleted when the command ends."""

    def __init__(self, settings, rootcert_pem=None):
        self.settings = settings
        self.rootcert_pem = rootcert_pem

    def __enter__(self):
        self.folder = tempfile.mkdtemp(prefix="backuparr-pg-")  # 0700
        try:
            self.passfile = None
            if self.settings is not None:
                self.passfile = os.path.join(self.folder, "pgpass")
                fd = os.open(self.passfile, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    f.write(_passfile_line(self.settings.password))
            self.rootcert = None
            if self.rootcert_pem:
                self.rootcert = os.path.join(self.folder, "root.crt")
                fd = os.open(self.rootcert, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "w", encoding="ascii") as f:
                    f.write(self.rootcert_pem)
        except BaseException:
            # A full disk, say: the folder (with the password file) goes now,
            # as __exit__ won't run.
            shutil.rmtree(self.folder, ignore_errors=True)
            raise
        return self

    def __exit__(self, *exc):
        shutil.rmtree(self.folder, ignore_errors=True)


def run(label, settings, major, tool, args, *, timeout, options=(), connect=True, what="PostgreSQL", messages=(),
        application_name=APPLICATION_NAME):
    """Runs a client tool of this major version for settings and returns its
    output, or raises PostgresError with a message for the user
    (DatabaseCertificateUntrusted for a certificate it can't trust). args
    come after the connection; connect=False runs it without one
    (pg_restore reading a dump). what names the work in a timeout's
    message. settings may be None when it doesn't connect. messages: what
    this command's errors mean, tried before the shared ones."""
    if connect and settings is None:
        raise ValueError("a connection needs settings")
    try:
        path = client(major, tool)
    except PostgresError as exc:
        raise PostgresError(f"{label}: {exc}.") from None
    rootcert_pem = pinned_certificate(label, settings) if connect else None
    with _Private(settings, rootcert_pem) as private:
        command = [path, "--no-password"]
        if connect:
            command += ["--dbname", conninfo(settings, private.passfile, rootcert=private.rootcert, options=options,
                                             application_name=application_name)]
        command += list(args)
        try:
            result = subprocess.run(command, capture_output=True, text=True, timeout=timeout,
                                    env=_environment(private.folder), cwd=private.folder, stdin=subprocess.DEVNULL)
        except subprocess.TimeoutExpired:
            raise PostgresError(f"{label}: {what} didn't finish within {_duration(timeout)}.") from None
        except FileNotFoundError:
            raise PostgresError(f"{label}: this image has no PostgreSQL {major} client.") from None
    if result.returncode != 0:
        logger.debug("%s: %s exited with %d", label, tool, result.returncode)
        if settings is not None and settings.tls and _CERTIFICATE_FAILED.search(result.stderr or ""):
            raise _certificate_error(label, settings, result.stderr)
        raise PostgresError(f"{label}: {describe_error(result.stderr, settings, messages)}.")
    return result.stdout


def _duration(seconds):
    if seconds >= 120:
        return f"{seconds // 60} minutes"
    return f"{seconds} s"


_FIELD = "\x1f"
# How psql shows NULL: control characters, never in a name or a version.
_NULL = "\x1dNULL\x1d"


def query(label, settings, sql, *, major=NEWEST, read_only=True, timeout=QUERY_TIMEOUT_S, options=(), messages=()):
    """Rows of sql's result, each a list of text values (None for NULL),
    through psql of this major version. Read-only unless read_only=False.
    options: more session settings, such as "TimeZone=UTC". messages: what
    this query's errors mean (run())."""
    options = (("default_transaction_read_only=on",) if read_only else ()) + tuple(options)
    output = run(label, settings, major, "psql",
                 ["--no-psqlrc", "--no-align", "--tuples-only", "--quiet", "--set", "ON_ERROR_STOP=1",
                  "--field-separator", _FIELD, "--record-separator-zero", "--pset", f"null={_NULL}",
                  "--command", sql],
                 timeout=timeout, options=options, messages=messages)
    rows = []
    for record in output.split("\0"):
        record = record.rstrip("\n")
        if not record:
            continue
        rows.append([None if value == _NULL else value for value in record.split(_FIELD)])
    return rows


def server_major(label, settings):
    """The server's major version, asked with the newest client (which
    connects to every supported version)."""
    rows = query(label, settings, "SHOW server_version_num")
    try:
        return int(rows[0][0]) // 10000
    except (IndexError, TypeError, ValueError):
        raise PostgresError(f"{label}: PostgreSQL didn't say its version.") from None


# A dump and a restore each get at most an hour (#301's waits), padded for a
# large database on a slow disk; pg_dump waits at most 5 minutes for a lock
# another session holds.
DUMP_TIMEOUT_S = 60 * 60
RESTORE_TIMEOUT_S = 60 * 60
CHECK_DUMP_TIMEOUT_S = 60 * 60
DUMP_LOCK_WAIT_MS = 5 * 60 * 1000

_OWN_LOGIN = "use the app's own login"
# Relations outside PostgreSQL's own schemas: tables, views, materialized
# views and sequences (what pg_dump reads).
_USER_RELATIONS = """
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE c.relkind IN ('r', 'p', 'v', 'm', 'S')
  AND n.nspname NOT IN ('pg_catalog', 'information_schema') AND n.nspname NOT LIKE 'pg_toast%'
  AND n.nspname NOT LIKE 'pg_temp%'
"""
_READ_CHECK = f"""
SELECT
  (SELECT count(*) {_USER_RELATIONS} AND NOT has_table_privilege(c.oid, 'SELECT')),
  (SELECT count(*) FROM pg_largeobject_metadata
    WHERE NOT (SELECT rolsuper FROM pg_roles WHERE rolname = current_user) AND NOT pg_has_role(lomowner, 'USAGE')),
  (SELECT count(*) {_USER_RELATIONS} AND c.relrowsecurity
    AND NOT (SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname = current_user)
    AND (c.relforcerowsecurity OR NOT pg_has_role(c.relowner, 'USAGE')))
"""


def check_readable(label, settings):
    """Checks the server's version, and that this login can read everything
    pg_dump will: every table, view and sequence; no large object or table
    with row-level security it can't read in full. Changes nothing. Returns
    the server's major version."""
    major = server_major(label, settings)
    check_supported(label, major)
    rows = query(label, settings, _READ_CHECK, major=major)
    try:
        unreadable, objects, secured = (int(value) for value in rows[0])
    except (IndexError, TypeError, ValueError):
        raise PostgresError(f"{label}: PostgreSQL didn't answer the read check.") from None
    if unreadable:
        raise PostgresError(f"{label}: the database login can't read {unreadable} of its tables: {_OWN_LOGIN}.")
    if objects:
        raise PostgresError(f"{label}: the database has large objects this login can't read, so {_OWN_LOGIN}.")
    if secured:
        raise PostgresError(f"{label}: the database has tables with row-level security this login can't read in full, "
                            f"so {_OWN_LOGIN}.")
    return major


def table_names(label, settings, major=NEWEST, schema="public"):
    """The names of the tables in one schema."""
    rows = query(label, settings, "SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                                  f"WHERE c.relkind IN ('r', 'p') AND n.nspname = {literal(schema)}", major=major)
    return {row[0] for row in rows}


def literal(value):
    """A SQL string literal (standard_conforming_strings, which every session
    sets: SESSION_SETTINGS)."""
    return "'" + str(value).replace("'", "''") + "'"


# pg_dump's --lock-wait-timeout ends with a statement timeout.
_DUMP_MESSAGES = ((re.compile(r"statement timeout|lock timeout|could not obtain lock"),
                   f"another session held a lock on one of its tables for over {DUMP_LOCK_WAIT_MS // 60000} minutes, "
                   "so the dump stopped: try again later"),)


def dump(label, settings, major, path):
    """pg_dump -Fc of the settings' database into path, with this server's
    own client, only reading. Raises PostgresError."""
    run(label, settings, major, "pg_dump",
        ["--format=custom", f"--lock-wait-timeout={DUMP_LOCK_WAIT_MS}", "--file", path],
        timeout=DUMP_TIMEOUT_S, options=("default_transaction_read_only=on",), what="the database's dump",
        messages=_DUMP_MESSAGES)


def check_dump(label, settings, major, path):
    """Reads the whole dump at path, without connecting: pg_restore --list
    alone passes dumps with half their data missing (#301's tests). settings
    (or None) only names what errors leave out."""
    run(label, settings, major, "pg_restore", ["--file", os.devnull, path], timeout=CHECK_DUMP_TIMEOUT_S,
        connect=False, what="the check of the database's dump")


_TOC_HEADER = re.compile(r"^;\s+Dumped (from database|by pg_dump) version:\s*(\S+)", re.M)
# An entry of pg_restore --list: its ids, then its kind, schema, name and
# owner, on one line (line breaks in a name are replaced), the owner last.
# Names aren't quoted, so the owner is told apart by the server's roles
# (_tables_owned_by()). One without an owner ends with a space.
_TOC_ENTRY = re.compile(r"^\d+; \d+ \d+ (.*)$")
_TOC_TABLE = re.compile(r"^TABLE (?!DATA )(\S+) (.+)$")
_TOC_VIEW = re.compile(r"^(?:MATERIALIZED )?VIEW (?!DATA )(\S+) (.+)$")
_TOC_EXTENSION = re.compile(r"^EXTENSION - (\S+) *$")
# Entries whose owner isn't one of the app's objects': a permission's and
# a comment's (a public schema granted to the app lists pg_database_owner).
_TOC_NOT_OWNED = re.compile(r"^(?:ACL|COMMENT) ")
# The public schema's own entry: its owner is the database's, PostgreSQL's
# superuser in a cluster upgraded from 14 or older, and restoring it is a
# no-op (#326's sixth review).
_TOC_PUBLIC = "SCHEMA - public "


@dataclass(frozen=True)
class DumpContents:
    server_version: str | None
    client_version: str | None
    entries: tuple  # each entry's kind, schema, name and owner (_TOC_ENTRY)
    extensions: frozenset

    @property
    def major(self):
        return _leading_number(self.server_version)


def dump_contents(label, settings, major, path):
    """What pg_restore --list says of a dump: the versions it was made from
    and with, its entries and its extensions. settings may be None: it
    doesn't connect."""
    listing = run(label, settings, major, "pg_restore", ["--list", path], timeout=QUERY_TIMEOUT_S, connect=False,
                  what="reading the database's dump")
    versions = {kind: value for kind, value in _TOC_HEADER.findall(listing)}
    # Lines end with "\n" only: str.splitlines() would also split a name
    # holding "\x1e" or "\u2028", which pg_restore leaves as they are, and
    # cut its owner off (#326's seventh review).
    entries = tuple(entry.group(1) for entry in map(_TOC_ENTRY.match, listing.split("\n")) if entry)
    extensions = frozenset(match.group(1) for match in map(_TOC_EXTENSION.match, entries) if match)
    return DumpContents(versions.get("from database"), versions.get("by pg_dump"), entries, extensions)


# A restore with the app's own login (check_restore) into a schema that
# login may not create objects in, such as a new database's public schema
# on PostgreSQL 15 and later, owned by the database's owner: the fix is a
# grant, not another login (#301).
_RESTORE_MESSAGES = (
    (re.compile(r"permission denied for schema (\"[^\"]{1,128}\"|\S{1,128})"),
     lambda match, settings: f"the app's login may not create objects in schema {_redact(match.group(1), settings)}: "
                             "grant it CREATE on that schema, then restore again"),
)

# How long a restore waits for a lock: a session that turns up after the
# check makes it fail, changing nothing, instead of waiting. A lock_timeout
# setting can't do it: the dump's own script sets it to 0 (#326's review),
# so a watcher cancels the restore's session instead.
RESTORE_LOCK_WAIT_S = 30
_WATCH_EVERY_S = 2

def _not_extension_member(catalog, oid):
    """SQL: the object isn't part of an extension, which the extension check
    covers as one (#326's review: citext's 48 objects)."""
    return (f"NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.classid = '{catalog}'::regclass "
            f"AND d.objid = {oid} AND d.deptype = 'e')")


def _unreplaceable(role):
    """SQL counting the objects a restore with --clean can drop or replace -
    relations, types, functions and schemas outside PostgreSQL's own -
    whose owner role (SQL naming a role) can't act as."""
    return f"""
SELECT count(*) FROM (
  SELECT c.relowner AS owner FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
   WHERE n.nspname NOT IN ('pg_catalog', 'information_schema') AND n.nspname NOT LIKE 'pg_toast%'
     AND n.nspname NOT LIKE 'pg_temp%' AND {_not_extension_member('pg_class', 'c.oid')}
  UNION ALL SELECT t.typowner FROM pg_type t JOIN pg_namespace n ON n.oid = t.typnamespace
   WHERE n.nspname NOT IN ('pg_catalog', 'information_schema') AND n.nspname NOT LIKE 'pg_toast%'
     AND t.typrelid = 0 AND t.typelem = 0 AND {_not_extension_member('pg_type', 't.oid')}
  UNION ALL SELECT p.proowner FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
   WHERE n.nspname NOT IN ('pg_catalog', 'information_schema') AND {_not_extension_member('pg_proc', 'p.oid')}
  UNION ALL SELECT n.nspowner FROM pg_namespace n
   WHERE n.nspname NOT IN ('pg_catalog', 'information_schema', 'public') AND n.nspname NOT LIKE 'pg_toast%'
     AND n.nspname NOT LIKE 'pg_temp%' AND {_not_extension_member('pg_namespace', 'n.oid')}
) o WHERE NOT pg_has_role({role}, o.owner, 'USAGE')
"""


def _count(label, settings, sql, major):
    rows = query(label, settings, sql, major=major)
    try:
        return int(rows[0][0])
    except (IndexError, TypeError, ValueError):
        raise PostgresError(f"{label}: PostgreSQL didn't answer the check before the restore.") from None


def other_sessions(label, settings, major=NEWEST):
    """How many client sessions besides this one are on the settings'
    database. Every login sees each session's database and role, but not
    the type of another role's session, which counts (#326's review).
    Autovacuum workers, which have no role, don't: a restore's locks cancel
    them."""
    return _count(label, settings, "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
                                   "AND pid <> pg_backend_pid() AND (backend_type = 'client backend' "
                                   "OR (backend_type IS NULL AND usesysid IS NOT NULL))", major)


def app_role(label, settings, major):
    """The app's own role on the settings' database, as (name, superuser):
    the one role owning its tables, views and sequences, an extension's
    too, or None while it has none. It comes from the server, so the app's
    login can't make it a superuser: it can't give its tables to one, and
    neither an extension's tables nor the database's owner are left to
    stand in (#326's sixth and seventh reviews). Raises PostgresError when
    more than one role owns them."""
    rows = query(label, settings, """
        SELECT DISTINCT r.rolname, r.rolsuper FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
          JOIN pg_roles r ON r.oid = c.relowner
        WHERE c.relkind IN ('r', 'p', 'v', 'm', 'S', 'f') AND n.nspname NOT IN ('pg_catalog', 'information_schema')
          AND n.nspname NOT LIKE 'pg_toast%' AND n.nspname NOT LIKE 'pg_temp%'""", major=major)
    if len(rows) > 1:
        raise PostgresError(f"{label}: the database's tables belong to more than one role "
                            f"({', '.join(sorted(row[0] for row in rows))}), so the app's own can't be told: give "
                            "them all to the app's role.")
    if not rows:
        return None
    try:
        name, superuser = rows[0]
    except (IndexError, ValueError):
        raise PostgresError(f"{label}: PostgreSQL didn't say who owns the database.") from None
    return name, superuser == "t"


def login_role(label, settings, major):
    """The settings' own login, as (name, superuser)."""
    rows = query(label, settings, "SELECT session_user, (SELECT rolsuper FROM pg_roles WHERE rolname = session_user)",
                 major=major)
    try:
        name, superuser = rows[0]
    except (IndexError, ValueError):
        raise PostgresError(f"{label}: PostgreSQL didn't say who the login is.") from None
    return name, superuser == "t"


def is_apps_login(login, role):
    """Whether login (login_role()) is the app's own: role's (app_role()),
    or any superuser's when role is a superuser."""
    return login[0] == role[0] or (role[1] and login[1])


def _server_roles(label, settings, major):
    """The server's roles: {name: superuser}."""
    return {row[0]: row[1] == "t" for row in query(label, settings, "SELECT rolname, rolsuper FROM pg_roles",
                                                   major=major) if len(row) == 2}


def _owned_entries(label, contents, roles):
    """The dump's entries that name an owner of the app's objects: all but a
    permission's, a comment's, an extension's and the public schema's own.
    Each ends with its owner, which --list puts last, so a crafted name
    can't hide it. Raises PostgresError for another one without an owner
    (#326's seventh review)."""
    owned = []
    for entry in contents.entries:
        if _TOC_NOT_OWNED.match(entry) or _TOC_EXTENSION.match(entry) or (
                entry.startswith(_TOC_PUBLIC) and entry[len(_TOC_PUBLIC):] in roles):
            continue
        if entry.endswith(" "):
            raise PostgresError(f"{label}: an object in this backup names no owner, so it isn't restored.")
        owned.append(entry)
    return owned


def _backups_role(label, contents, roles):
    """For a database without tables yet: the one role of this server that
    every object of the backup belongs to, as pg_dump recorded them, as
    (name, superuser) (#326's seventh review). Raises PostgresError when
    there's no such role, or more than one fits."""
    owned = _owned_entries(label, contents, roles)
    if not owned:
        raise PostgresError(f"{label}: this backup's database holds nothing to restore.")
    common = set(roles)
    for entry in owned:
        common &= {role for role in roles if entry.endswith(" " + role)}
    if len(common) != 1:
        raise PostgresError(f"{label}: the database has no tables yet, and this backup's objects don't all belong to "
                            "one role this server has, so it isn't restored.")
    name = common.pop()
    return name, roles[name]


def _tables_owned_by(label, contents, role, roles):
    """The dump's tables, as (schema, name), once every entry of it that
    has an owner is found to belong to role, the app's: its line ends with
    role's name, and when role is a superuser, with no other role's
    (#326's sixth and seventh reviews). Raises PostgresError otherwise."""
    name, superuser = role
    tables = set()
    for entry in _owned_entries(label, contents, roles):
        fits = {other for other in roles if entry.endswith(" " + other)}
        if not fits:
            raise PostgresError(f"{label}: some of this backup's objects belong to a role this server doesn't have, so "
                                "it isn't restored: restore into the database the backup came from.")
        if name not in fits:
            raise PostgresError(f"{label}: some of this backup's objects belong to another role than {name}, which "
                                "owns the database's tables, so it isn't restored: restore into the database the "
                                "backup came from.")
        if superuser and len(fits) > 1:
            raise PostgresError(f"{label}: this backup's objects belong to a role whose name ends like another "
                                "role's, so it isn't restored with a superuser's login.")
        table = _TOC_TABLE.match(entry)
        if table:
            tables.add((table.group(1), table.group(2)[:-len(name) - 1]))
    return tables


def _values(names):
    return "VALUES " + ", ".join(f"({literal(schema)}, {literal(name)})" for schema, name in sorted(names))


def _check_partitions(label, settings, major):
    """Refuses a database with a partitioned table: the restore starts by
    dropping each partition's primary key, and PostgreSQL refuses that for one
    inherited from the partitioned table (#385's review, LiteLLM's logs)."""
    rows = query(label, settings, """
        SELECT DISTINCT parent.relname FROM pg_constraint k JOIN pg_class c ON c.oid = k.conrelid
          JOIN pg_inherits i ON i.inhrelid = c.oid JOIN pg_class parent ON parent.oid = i.inhparent
        WHERE c.relispartition AND k.contype IN ('p', 'u') AND k.conparentid <> 0 ORDER BY 1 LIMIT 1""", major=major)
    if rows:
        raise PostgresError(f"{label}: the database's {rows[0][0]} table is split into partitions, which PostgreSQL "
                            "can't replace in place: restore into an empty database.")


def _check_views(label, settings, major, tables, views):
    """Refuses a view the backup doesn't have that uses one of the backup's
    tables or views: PostgreSQL then won't drop those, and its error doesn't
    name the view (#385's review)."""
    if not tables:
        return
    known = f"AND (vn.nspname, v.relname) NOT IN ({_values(views)})" if views else ""
    rows = query(label, settings, f"""
        SELECT DISTINCT v.relname FROM pg_depend d JOIN pg_rewrite r ON r.oid = d.objid
          JOIN pg_class v ON v.oid = r.ev_class JOIN pg_namespace vn ON vn.oid = v.relnamespace
          JOIN pg_class used ON used.oid = d.refobjid JOIN pg_namespace un ON un.oid = used.relnamespace
        WHERE d.classid = 'pg_rewrite'::regclass AND d.refclassid = 'pg_class'::regclass AND used.oid <> v.oid
          AND v.relkind IN ('v', 'm') AND (un.nspname, used.relname) IN ({_values(tables | views)}) {known}
        ORDER BY 1""", major=major)
    if rows:
        raise PostgresError(f"{label}: the database has views the backup doesn't, which stop its tables from being "
                            f"replaced: drop them, then restore again ({', '.join(row[0] for row in rows)}).")


def check_restore(label, settings, contents):
    """The checks before a restore, which change nothing: the server runs
    the dump's major version, no other session is on the database, the
    login is the app's own (app_role(), or for a database without tables
    yet _backups_role(); is_apps_login()) - a restore runs the dump's code
    with the login's rights, so another login, a superuser's say, would run
    it with more (#326's fifth to seventh reviews) - every object of the
    dump belongs to that role, the login can
    replace every object the restore would drop and its extensions, the
    database has no table the dump doesn't: it's the one the backup came
    from, or an empty one - and nothing in it that PostgreSQL would refuse
    the restore for (_check_partitions(), _check_views()). Raises PostgresError saying why,
    else returns the server's major version."""
    major = server_major(label, settings)
    check_supported(label, major)
    if contents.major != major:
        raise PostgresError(f"{label}: this backup's database is from PostgreSQL {contents.major or '?'} and the "
                            f"server runs PostgreSQL {major}: restore it onto PostgreSQL {contents.major or '?'}.")
    sessions = other_sessions(label, settings, major)
    if sessions:
        raise PostgresError(f"{label}: {sessions} other session{'s are' if sessions > 1 else ' is'} using the "
                            "database: stop the app, and anything else using it, then restore again.")
    role = app_role(label, settings, major)
    roles = _server_roles(label, settings, major)
    owns = "the database's tables"
    if role is None:
        role, owns = _backups_role(label, contents, roles), "the backup's objects"
    login = login_role(label, settings, major)
    if not is_apps_login(login, role):
        raise PostgresError(f"{label}: restore with {role[0]}'s own login, which owns {owns}: a login with other "
                            "rights would run the backup's code with them.")
    tables = _tables_owned_by(label, contents, role, roles)
    if not login[1]:
        unreplaceable = _count(label, settings, _unreplaceable("current_user"), major)
        if unreplaceable:
            raise PostgresError(f"{label}: {unreplaceable} of the database's objects belong to other roles, so the "
                                "restore can't replace them: restore into the database the backup came from, or an "
                                "empty one.")
        for extension in sorted(contents.extensions):
            rows = query(label, settings, "SELECT pg_has_role(current_user, extowner, 'USAGE') FROM pg_extension "
                                          f"WHERE extname = {literal(extension)}", major=major)
            if rows and rows[0][0] != "t":
                raise PostgresError(f"{label}: the extension {extension} belongs to another role, so the restore "
                                    "can't replace it: restore into an empty database.")
    # Only the database the backup came from, or an empty one: any table the
    # backup doesn't have means another database, such as another app's on
    # the same server, which a restore would leave half replaced (#326's
    # review). It also catches a newer table with a foreign key into a
    # restored one, which would make the restore fail. The version check
    # already ensures the app's own tables are the backup's, all but the
    # partitions made since of one the backup has (_check_partitions()).
    outside = f"""AND (n.nspname, c.relname) NOT IN ({_values(tables)}) AND NOT (c.relispartition AND EXISTS (
            SELECT 1 FROM pg_inherits i JOIN pg_class parent ON parent.oid = i.inhparent
              JOIN pg_namespace pn ON pn.oid = parent.relnamespace
            WHERE i.inhrelid = c.oid AND (pn.nspname, parent.relname) IN ({_values(tables)})))""" if tables else ""
    rows = query(label, settings, f"""
        SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE c.relkind IN ('r', 'p') AND n.nspname NOT IN ('pg_catalog', 'information_schema')
          AND n.nspname NOT LIKE 'pg_toast%' AND n.nspname NOT LIKE 'pg_temp%' {outside}
          AND {_not_extension_member('pg_class', 'c.oid')}
        ORDER BY 1 LIMIT 1""", major=major)
    if rows:
        raise PostgresError(f"{label}: the database has a table the backup doesn't ({rows[0][0]}), so it isn't the one "
                            "the backup came from: check its name, or restore into an empty database.")
    # Only now is it the database the backup came from: what these two say to
    # empty or drop must never be another app's.
    _check_partitions(label, settings, major)
    _check_views(label, settings, major, tables, {(view.group(1), view.group(2)[:-len(role[0]) - 1])
                                                  for view in map(_TOC_VIEW.match, contents.entries) if view})
    return major


def restore(label, settings, major, path):
    """Replaces the settings' database with the dump at path, all or
    nothing: pg_restore --clean --if-exists --single-transaction with the
    server's own client, with the app's own login (check_restore()). Once
    it has waited RESTORE_LOCK_WAIT_S for a lock another session holds, a
    watcher cancels it (pg_cancel_backend on its own session, found by a
    name of its own), and the single transaction changes nothing. Run
    check_restore() first."""
    name = f"{APPLICATION_NAME}-restore-{secrets.token_hex(6)}"
    stop, cancelled = threading.Event(), threading.Event()
    watch_sql = (f"SELECT pg_cancel_backend(a.pid) FROM pg_stat_activity a WHERE a.application_name = {literal(name)} "
                 "AND EXISTS (SELECT 1 FROM pg_locks l WHERE l.pid = a.pid AND NOT l.granted "
                 f"AND l.waitstart < now() - interval '{int(RESTORE_LOCK_WAIT_S)} seconds')")

    def watch():
        while not stop.wait(_WATCH_EVERY_S):
            try:
                rows = query(label, settings, watch_sql, major=major)
            except Exception:  # noqa: BLE001 - a certificate read or a full disk too: try again
                logger.debug("%s: the restore's lock watcher couldn't look this time", label, exc_info=True)
                continue  # the restore goes on meanwhile
            if any(row and row[0] == "t" for row in rows):
                cancelled.set()
                return

    watcher = threading.Thread(target=watch, name="backuparr-restore-watch", daemon=True)
    watcher.start()
    try:
        run(label, settings, major, "pg_restore",
            ["--clean", "--if-exists", "--single-transaction", "--exit-on-error", path],
            timeout=RESTORE_TIMEOUT_S, what="the database's restore", application_name=name,
            messages=_RESTORE_MESSAGES)
    except PostgresError:
        # pg_restore can fail before the watcher's own query has returned
        # and noted the cancel: let that query finish first.
        stop.set()
        watcher.join(QUERY_TIMEOUT_S)
        if cancelled.is_set():
            raise PostgresError(f"{label}: another session held a lock on the database for over {RESTORE_LOCK_WAIT_S} "
                                "s, so the restore stopped and nothing was changed: stop the app, and anything else "
                                "using it, then restore again.") from None
        raise
    finally:
        stop.set()
        watcher.join(QUERY_TIMEOUT_S)


# A backup of an app on PostgreSQL (#301) is a zip of the app's own backup,
# unchanged, with the dump and this file beside it.
DUMP_NAME = "postgresql.dump"
INFO_NAME = "backuparr-postgresql.json"


def archive_info(contents):
    """INFO_NAME's content for a dump: the versions of the server it came
    from and of the client that made it."""
    return {"server_version": contents.server_version, "client_version": contents.client_version}


def info_major(info):
    """The server's major version from INFO_NAME's content, or None."""
    return _leading_number(info.get("server_version") if isinstance(info, dict) else None)


def backup_folder(label, app_label, settings, major, own_backup, dest_dir):
    """A folder in dest_dir holding the app's own backup (moved there,
    unchanged), the database's dump and INFO_NAME: what a backup run zips.
    app_label: the app's name as people know it, for the log."""
    folder = os.path.join(dest_dir, "postgresql-backup")
    os.makedirs(folder)
    shutil.move(own_backup, os.path.join(folder, os.path.basename(own_backup)))
    path = os.path.join(folder, DUMP_NAME)
    logger.info("%s: dumping %s's database (PostgreSQL %d)...", label, app_label, major)
    dump(label, settings, major, path)
    contents = dump_contents(label, settings, major, path)
    with open(os.path.join(folder, INFO_NAME), "w", encoding="utf-8") as f:
        json.dump(archive_info(contents), f, indent=2)
    logger.info("%s: dumped the database (%d bytes)", label, os.path.getsize(path))
    return folder


def unpack_backup(archive, work_dir):
    """(the app's own backup, the dump, INFO_NAME's content) from a backup
    with a PostgreSQL dump, extracted into work_dir. Raises PostgresError
    for an archive that isn't exactly what backup_folder() makes."""
    with zipfile.ZipFile(archive) as zf:
        names = [info.filename for info in zf.infolist() if not info.is_dir()]
        inner = [name for name in names if name not in (INFO_NAME, DUMP_NAME)]
        if DUMP_NAME not in names or INFO_NAME not in names or len(inner) != 1 \
                or "/" in inner[0] or not inner[0].endswith(".zip"):
            raise PostgresError("this backup isn't one with a PostgreSQL database that Backuparr made")
        try:
            info = json.loads(zf.read(INFO_NAME))
        except ValueError:
            raise PostgresError(f"{INFO_NAME} in this backup isn't valid JSON") from None
        own = os.path.join(work_dir, os.path.basename(inner[0]))
        dump_path = os.path.join(work_dir, DUMP_NAME)
        for name, target in ((inner[0], own), (DUMP_NAME, dump_path)):
            with zf.open(name) as src, open(target, "wb") as dst:
                shutil.copyfileobj(src, dst, 1024 * 1024)
    return own, dump_path, info


def _leading_number(version):
    """A version's major number: 18 for "18.7" and for a pre-release's
    "18beta3"."""
    match = re.match(r"\d+", str(version or ""))
    return int(match.group(0)) if match else None


# What the drivers of apps that can keep their data in PostgreSQL share
# (#301). Each passes its own errors, messages and hooks, so an app adds only
# how it says it uses PostgreSQL, its tables, its proof that a database is
# this install's, and how its own settings come back.

class AppDatabase:
    """What the driver of an app that can keep its data in PostgreSQL
    inherits: its card's database settings, the login-required refusal,
    Test connection's database clause and the shared checks. The driver sets
    name (its app or instance id), label (the app's name), _db (the card's
    database fields, as card_settings() takes them), db_error (its error
    class), db_login_required (that error with needs_database) and
    db_not_theirs (what to say of a database that isn't the app's), and
    defines _uses_postgresql(status), _tables_problem(tables) (why these
    tables aren't the app's, or None) and _prove_its_own(settings, major)
    (refuses another install's database)."""

    def _database_settings(self):
        """The card's database settings, or None when none are filled in."""
        return card_settings(self.name, self._db)

    def _postgres_for(self, status):
        """The card's settings when the app's status says it keeps its data in
        PostgreSQL, None when it doesn't. With PostgreSQL and no database
        login, Test connection and backups fail."""
        return settings_for(self.name, self.label, self._uses_postgresql(status), self._db, self.db_login_required)

    def _check_database(self, settings):
        """check_app_database() with the app's own checks. Returns the
        server's major version."""
        return check_app_database(self.name, self.label, settings, self.db_error, self._tables_problem,
                                  self.db_not_theirs, self._prove_its_own)

    def _database_clause(self, status):
        """Test connection's clause about the database; shows the card's
        database fields when the app uses PostgreSQL."""
        clause, card_info = describe_database(self._postgres_for(status), self._check_database, self._db)
        if card_info:
            self.card_info = card_info
        return clause


def card_settings(label, fields):
    """Settings from a card's database fields (host, port, name, username,
    password, tls, trusted certificate), or None when none of the first five
    is filled in."""
    host, port, name, username, password, tls, trusted = fields
    if not any((host, port, name, username, password)):
        return None
    return make_settings(label, host, port, name, username, password, tls, trusted)


def settings_for(label, app_label, uses_postgresql, fields, login_required):
    """The card's settings when the app keeps its data in PostgreSQL, None
    when it doesn't. With PostgreSQL and no login, raises login_required, the
    driver's error with needs_database: Test connection and backups fail."""
    if not uses_postgresql:
        return None
    settings = card_settings(label, fields)
    if settings is None:
        raise login_required(f"{label}: {app_label} uses PostgreSQL: add its database login.")
    return settings


def check_app_database(label, app_label, settings, error, tables_problem, not_theirs, prove):
    """Test connection's and each backup's checks, changing nothing: the
    login can read the whole database (check_readable()); its tables are the
    app's (tables_problem(tables) says why not, or None); the login is the
    app's own, the role owning them, as what the app put in its database runs
    with the reader's rights (#326's sixth review); and prove(settings, major)
    refuses another install's database. not_theirs: what to say when no role
    owns any table. Raises error. Returns the server's major version."""
    major = check_readable(label, settings)
    problem = tables_problem(table_names(label, settings, major))
    if problem:
        raise error(f"{label}: {problem}")
    role = app_role(label, settings, major)
    if role is None:
        raise error(f"{label}: {not_theirs}")
    if not is_apps_login(login_role(label, settings, major), role):
        raise error(f"{label}: enter {app_label}'s own database login, {role[0]}, which owns its tables: Backuparr "
                    "reads the database with no other.")
    prove(settings, major)
    return major


def describe_database(settings, check, fields):
    """What Test connection says about the database, and the card info that
    shows its fields: (clause, card_info). settings: the card's, when the app
    uses PostgreSQL (settings_for()), else None; check(settings) runs the
    app's checks and returns the server's major version; fields: the card's
    database fields (card_settings())."""
    if settings is not None:
        return f", its PostgreSQL {check(settings)} database readable", {"database": "postgresql"}
    if any(fields[:5]):
        return "; it keeps its data in SQLite, so the database settings aren't used", None
    return "", None


def backup_with_database(label, app_label, settings, dest_dir, check, own_backup, prove=None, on_sqlite=None):
    """A backup run of an app that can keep its data in PostgreSQL. With
    PostgreSQL (settings), the database is checked first (check(settings)
    returns the major version), then the app makes its own backup
    (own_backup() returns its path), prove(settings, major), if given,
    refuses a database without this run's record, and the dump goes beside
    the app's backup: a folder is returned (backup_folder()). On SQLite
    (settings None), the app's own backup is returned, after on_sqlite(path)
    if given."""
    major = check(settings) if settings is not None else None
    path = own_backup()
    if settings is None:
        if on_sqlite:
            on_sqlite(path)
        return path
    if prove:
        prove(settings, major)
    return backup_folder(label, app_label, settings, major, path, dest_dir)


def restore_with_database(label, app_label, archive, work_dir, settings, *, error, still_running, answering,
                          start_wait, poll, uses_postgresql, elsewhere, names_database, restore_settings):
    """A restore of a backup with a PostgreSQL dump, database first: the
    database (restore_first()), then the app's own settings, through
    restore_settings(own, status), which returns the rest of the result
    ({"settings": ..., ...}). They're left as they were when the app didn't
    start in time, came back without PostgreSQL (uses_postgresql(status)),
    or, for a different target (elsewhere), when they name a database
    (names_database(own)): they'd point the app at the original one. An
    error from restore_settings means they weren't restored; the database
    is, and the result says so.

    Returns {"database": True, "settings": "not_started" | "not_postgresql"
    | "names_database" | "upload_failed" (with "upload_error", the
    exception) | what restore_settings says, "restart_unanswered": bool,
    "key_changed": bool, ...}."""
    own, status = restore_first(label, app_label, archive, work_dir, settings, error, still_running, answering,
                                start_wait, poll)
    result = {"database": True, "restart_unanswered": False, "key_changed": False}
    if status is None:
        return {**result, "settings": "not_started"}
    if not uses_postgresql(status):
        return {**result, "settings": "not_postgresql"}
    if elsewhere and names_database(own):
        return {**result, "settings": "names_database"}
    try:
        return {**result, **restore_settings(own, status)}
    except (requests.RequestException, AppError, OSError) as exc:
        # The database is restored: say so, with why its settings aren't.
        logger.warning("%s: the database is restored, but %s's settings couldn't be restored", label, app_label)
        return {**result, "settings": "upload_failed", "upload_error": exc}


# How often a restore while stopped looks for other sessions before it
# writes the app's settings (_sessions_left()).
_SESSIONS_TRIES = 5
_SESSIONS_WAIT_S = 2


def restore_while_stopped(label, app_label, archive, work_dir, settings, *, error, still_running, ready,
                          restore_settings):
    """A restore of a backup with a PostgreSQL dump for an app whose own
    files Backuparr writes while it's stopped (Seerr), database first:
    ready(own) refuses before anything changes, such as settings that can't
    be written; the database is checked and replaced, all or nothing
    (restore_database()); then restore_settings(own) puts the app's own
    settings back from own, its own backup, extracted into work_dir, unless
    the app may have started again by then: it answers (still_running()),
    or another session is on its database, as while it starts, before it
    answers (#332's review). It would keep its old settings and write them
    back. The user starts the app afterwards. An error from
    restore_settings means they weren't restored; the database is, and the
    result says so, or that they may be damaged when the error has
    settings_damaged set.

    Returns {"database": True, "settings": "restored" | "app_running" |
    "upload_failed" | "damaged" (both with "upload_error", the exception),
    "restart_unanswered": False, "key_changed": False, "start": app_label}:
    the app to start."""
    own = restore_database(label, app_label, archive, work_dir, settings, error, still_running, ready)
    result = {"database": True, "restart_unanswered": False, "key_changed": False, "start": app_label}
    if still_running() or _sessions_left(label, settings):
        logger.warning("%s: the database is restored, but %s may have started again before its settings were "
                       "written", label, app_label)
        return {**result, "settings": "app_running"}
    try:
        restore_settings(own)
    except (AppError, OSError, ValueError, zipfile.BadZipFile) as exc:
        logger.warning("%s: the database is restored, but %s's settings couldn't be restored", label, app_label)
        damaged = getattr(exc, "settings_damaged", False)
        return {**result, "settings": "damaged" if damaged else "upload_failed", "upload_error": exc}
    return {**result, "settings": "restored"}


def _sessions_left(label, settings):
    """Whether another session is on the database once it's restored, or
    that can't be told. Read up to _SESSIONS_TRIES times, _SESSIONS_WAIT_S
    apart: the restore's own sessions can be listed for a moment after
    they close."""
    for attempt in range(_SESSIONS_TRIES):
        try:
            if other_sessions(label, settings) == 0:
                return False
        except (AppError, OSError):  # PostgresError, or a certificate it can't read or trust
            return True
        if attempt + 1 < _SESSIONS_TRIES:
            time.sleep(_SESSIONS_WAIT_S)
    return True


def restore_database(label, app_label, archive, work_dir, settings, error, still_running, ready=None):
    """Restores the database of a backup with a PostgreSQL dump, with the
    app stopped (still_running() says whether it isn't): ready(own), if
    given, refuses before anything changes, own being the app's own backup;
    then the database is checked and replaced, all or nothing
    (check_restore(), restore()). Returns the app's own backup, extracted
    into work_dir. Raises error, or PostgresError from the checks."""
    own, dump_path, info = unpack_backup(archive, work_dir)
    if still_running():
        raise error(f"{label}: stop {app_label} before restoring its database: it's still answering.")
    major = info_major(info)
    if major is None:
        raise error(f"{label}: this backup doesn't say which PostgreSQL version its database is from.")
    check_supported(label, major)
    if ready:
        ready(own)
    contents = dump_contents(label, settings, major, dump_path)
    check_restore(label, settings, contents)
    logger.info("%s: restoring %s's database (PostgreSQL %d)...", label, app_label, major)
    restore(label, settings, major, dump_path)
    return own


def restore_first(label, app_label, archive, work_dir, settings, error, still_running, answering, start_wait, poll):
    """The first half of restoring a backup with a PostgreSQL dump: with the
    app stopped, its database is restored (restore_database()); then the
    user starts the app, waited for up to start_wait seconds, polling every
    poll (answering() returns its status, or None). Returns (the app's own
    backup, extracted into work_dir, and its status - None when it didn't
    start in time). Raises error, or PostgresError from the checks."""
    own = restore_database(label, app_label, archive, work_dir, settings, error, still_running)
    logger.info("%s: the database is restored. Start %s now: Backuparr waits up to %d minutes to restore its "
                "settings", label, app_label, start_wait // 60)

    def waiting(seconds):
        logger.info("%s: waiting for %s to start (%ds)...", label, app_label, seconds)

    return own, poll_until(answering, start_wait, poll, on_wait=waiting)
