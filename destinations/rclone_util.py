import base64
import json
import logging
import os
import re
import secrets
import subprocess
import time

from core import atomic_file
from destinations.errors import StorageError

log = logging.getLogger("backuparr.rclone_util")


class RcloneError(StorageError):
    """str() is the full failed command line."""

    def __init__(self, message, detail=None, returncode=None):
        super().__init__(message, detail)
        self.returncode = returncode


# rclone's exit code for "directory not found".
_DIR_NOT_FOUND = 3

# The start of the name of every remote Cloud Storage keeps (s3_storage.py).
S3_REMOTE_PREFIX = "backuparr-s3-"
_NO_BUCKET = "the bucket wasn't found - check its name, endpoint and region"


SENSITIVE_FIELDS = {"client_secret", "token", "password", "pass", "access_key_id", "secret_access_key"}

# rclone logs one timestamped line per retry attempt (default 3 retries) on
# failure, each repeating the same underlying cause and often wrapping a
# full, unbroken API request URL - unreadable once shown as a single failed
# app's status line. "2026/09/14 03:02:00 ERROR : " / "... NOTICE: " prefix.
_LOG_PREFIX_RE = re.compile(r"^\d{4}/\d{2}/\d{2} \d{2}:\d{2}:\d{2}\s+(?:[A-Z]+\s*:\s*)?")
_URL_RE = re.compile(r'"https?://[^"]*"|`https?://[^`]*`', re.I)
# When rclone.conf can't be read, every command's error ends with the line
# that's wrong, and most of its lines hold a key or a token.
_CONF_LINE_RE = re.compile(r"(could not parse line:).*")


def _clean_stderr(stderr):
    """Collapses rclone's raw stderr into the single most useful line: the
    last one, since rclone always ends a failed command with its most
    complete NOTICE/Fatal summary line (earlier lines are just the same
    error repeated per retry attempt). Strips that line's timestamp/level
    prefix and collapses any embedded request URL, which carries no useful
    information for a human and is often long enough to overflow the UI, and
    hides a line of rclone.conf."""
    lines = [line.strip() for line in stderr.strip().splitlines() if line.strip()]
    if not lines:
        return "(no output)"
    last = _LOG_PREFIX_RE.sub("", lines[-1], count=1)
    return _URL_RE.sub('"<url>"', _CONF_LINE_RE.sub(r"\1 ***", last))


# rclone's own wording says what failed but not what to do about it. First
# match wins; matched against the already-cleaned last stderr line.
_HINTS = (
    (re.compile(r"read-only file system", re.I), "the destination is read-only"),
    (re.compile(r"permission denied", re.I), "the folder isn't writable by Backuparr's user (PUID:PGID)"),
    (re.compile(r"no space left|disk quota|insufficient storage|insufficient[ _]space|quota ?limit ?reached|storagequotaexceeded|out of space|quota.*exceeded", re.I), "the destination is out of space"),
    (re.compile(r"invalid_grant|expired or revoked|couldn't fetch token|unauthorized_client|401 unauthorized", re.I), "the connection to this destination has expired or been revoked - reconnect it in Settings"),
    # With KMS, AWS's ETag isn't the file's MD5, but rclone compares the two.
    (re.compile(r"hashes differ.*S3 bucket", re.I), "if the bucket uses KMS encryption, change its default encryption to SSE-S3"),
    (re.compile(r"no such host|lookup .* on .*:", re.I), "the destination's hostname couldn't be resolved - check this container's network and DNS"),
)


def _hint(cleaned):
    for pattern, hint in _HINTS:
        if pattern.search(cleaned):
            return f" ({hint})"
    return ""


# "gdrive:", "onedrive:folder/x" - a path on a remote, not a local one.
_REMOTE_PATH = re.compile(r"^[A-Za-z0-9_.-]+:")


def _env(args):
    """RCLONE_BWLIMIT is for the connection: a command that only touches
    local paths (Local storage) runs without it."""
    if "RCLONE_BWLIMIT" in os.environ and not any(_REMOTE_PATH.match(a) for a in args):
        return {k: v for k, v in os.environ.items() if k != "RCLONE_BWLIMIT"}
    return None


# Values to hide in the errors of any command on a remote, by its name.
# Cloud Storage's keys: a server can name the key ID it refused (Garage does).
_remote_secrets = {}


def hide_in_errors(name, secrets):
    """Adds to a remote's hidden values. Earlier ones stay: a command started
    before a key changed can still fail with the old one."""
    _remote_secrets.setdefault(name, set()).update(secrets)


# How long a listing, a delete or a change to rclone.conf may take (#229).
# rclone's own --contimeout and --timeout end most stalls, but with its
# retries a listing can still take many minutes, and a web request (History,
# Restore, Test) waits for all of it. A copy has no limit: a large upload on
# a slow connection takes as long as it takes.
TIMEOUT = 300


def _run(args, redact=(), timeout=TIMEOUT, env_overrides=None, typed=None):
    """typed: what the command asks for on its standard input."""
    hidden = {*redact}
    for arg in args:
        hidden |= _remote_secrets.get(arg.partition(":")[0], set())

    def redacted(text):
        # Longest first: one inside another (minio, minio123) would leave
        # the rest of the longer one showing.
        for secret in sorted(filter(None, hidden), key=len, reverse=True):
            text = text.replace(secret, "***")
        return text

    env = _env(args)
    if env_overrides is not None:
        env = {**(os.environ if env is None else env), **env_overrides}
    # stdin closed so an inherited TTY (e.g. manual docker exec) can't hang.
    stdin = {"stdin": subprocess.DEVNULL} if typed is None else {"input": typed}
    try:
        proc = subprocess.run(["rclone", *args], capture_output=True, text=True, env=env, timeout=timeout, **stdin)
    except subprocess.TimeoutExpired:  # rclone has been stopped
        detail = f"the destination didn't answer within {timeout // 60} minutes - check its connection and try again"
        raise RcloneError(redacted(f"rclone {' '.join(args)} failed: {detail}"), detail) from None
    if proc.returncode != 0:
        cleaned = _clean_stderr(proc.stderr)
        detail = redacted(f"{cleaned}{_hint(cleaned)}")
        raise RcloneError(redacted(f"rclone {' '.join(args)} failed: {detail}"), detail, proc.returncode)
    return proc.stdout


def reset_config():
    """For Reset: deletes rclone.conf and starts it over encrypted with a new
    password, as the entrypoint does at a first start. rclone keeps a file
    the way it finds it, so with none there, the next destination connected
    would be stored in plain text until a restart. The next start has to find
    the same password: one in RCLONE_CONFIG_PASS, or in a file that can't be
    changed (a Docker secret), is used again. Returns what it couldn't do, or
    None: an error mustn't stop a reset halfway."""
    path = os.environ.get("RCLONE_CONFIG", "/config/backuparr/rclone.conf")
    password = os.environ.get("RCLONE_CONFIG_PASS")
    password_file = os.environ.get("BACKUPARR_RCLONE_PASS_FILE")  # set by the entrypoint when it's from there
    problem = _delete(path)
    if problem:  # it still needs its password
        return f"delete {path} ({problem}), which can hold your cloud destinations' logins - delete it by hand"
    if password_file:
        password, problem = _new_password(password_file, password)
    else:  # one that isn't used any more, so it may stay
        _delete(os.environ.get("RCLONE_CONFIG_PASS_FILE", "/config/backuparr/rclone.pass"))
    if password:
        try:
            _run(["config", "encryption", "set"], redact=(password,), typed=f"{password}\n{password}\n")
        except (OSError, RcloneError) as exc:
            problem = getattr(exc, "detail", None) or getattr(exc, "strerror", None) or type(exc).__name__
    return problem and f"make a new rclone.conf ({problem}): restart Backuparr before connecting a cloud destination"


def _delete(path):
    """Why it couldn't be deleted, or None."""
    try:
        os.remove(path)
    except FileNotFoundError:
        pass
    except OSError as exc:
        return exc.strerror or type(exc).__name__
    return None


def _new_password(path, current):
    """Saves a new password at path, then returns (the one the next start will
    find there, None): still the old one if the file can't be changed. With
    none there, (None, why). A file only root can read, as the entrypoint
    does, holds current."""
    problem = None
    try:
        atomic_file.write_private(path, base64.b64encode(secrets.token_bytes(32)).decode("ascii") + "\n")
    except OSError as exc:
        problem = exc.strerror or type(exc).__name__
    try:
        with open(path, encoding="utf-8") as f:
            password = f.read().strip()
    except FileNotFoundError:
        password = None
    except (OSError, ValueError):
        password = current
    if not password:
        return None, f"no password could be saved in {path}: {problem}"
    if problem:
        log.info("reset: rclone.conf keeps the password in %s, which can't be changed (%s)", path, problem)
    os.environ["RCLONE_CONFIG_PASS"] = password
    return password, None


def config_dump():
    """Every remote currently in rclone.conf, as {name: {key: value, ...}}."""
    return json.loads(_run(["config", "dump"]))


def config_set(name, backend_type, fields, force=False):
    """Creates or updates a remote to match `fields`. Uses `create` (full
    rewrite) only for a new remote or force=True; otherwise `update`,
    which only touches the given keys - preserves fields like an
    already-rotated OAuth token that `create` would discard.

    Always adds config_refresh_token=false, or rclone attempts its own
    token refresh as a side effect of touching any field."""
    existing = False if force else name in config_dump()
    args = ["config", "create" if (force or not existing) else "update", name]
    if force or not existing:
        args.append(backend_type)
    for key, value in fields.items():
        args += [key, value]
    args += ["config_refresh_token", "false", "--non-interactive"]
    # End flag parsing (--) before the remote name, type and key/value pairs,
    # so none of them can be read as a flag. A remote restored from a backup
    # (self_restore) could otherwise carry a key or value like
    # --password-command, which Cobra would treat as a flag and rclone would
    # run as a command. config_refresh_token/false stay an ordinary key/value.
    args = [*args[:2], "--non-interactive", "--", *args[2:-1]]
    _run(args, redact=[v for k, v in fields.items() if k in SENSITIVE_FIELDS])


def config_delete(name):
    _run(["config", "delete", name])


def connected_remote(name, connected, remotes=None):
    """name's section in rclone.conf, or None. remotes is a config_dump()
    the caller already has. When its destination isn't connected the remote
    is removed, if it's there, and None returned."""
    remote = (config_dump() if remotes is None else remotes).get(name)
    if not connected and remote is not None:
        config_delete(name)
        return None
    return remote


# How hard rclone tries when an S3 server is down. By default it makes each
# request 20 times, waiting longer after each one, and up to a minute every
# time when nothing answers. One upload then takes over 11 minutes to fail, or
# far longer, and the run goes on to the next app's. With these it's 6 times,
# and 15 seconds, as in Test.
_S3_FLAGS = ("--low-level-retries", "3", "--contimeout", "15s")
# That alone is too few for a copy. Each time the connection drops, a file
# sent in one request starts again, and a download uses up one of its
# retries, so both go in small pieces with retries of their own.
_S3_COPY_FLAGS = (*_S3_FLAGS, "--s3-upload-cutoff", "16Mi",
                  "--multi-thread-cutoff", "16Mi", "--multi-thread-chunk-size", "8Mi")
# An upload also waits between its tries when the server is down, in case it's
# restarting: with 20s, 6 of 20 failed when it was down for a minute. rclone's
# own --retries-sleep also waits after the last try, and whatever the error,
# so each upload and download with a key that's refused took 90 seconds.
_S3_WAIT = 30
# The errors to wait for: no answer (0), busy, or one from a proxy in front of
# a server that's down, which can be a 404. A certificate that isn't trusted
# is a 0 too, and a missing bucket a 404. Anything else can't be put right by
# waiting: a key that's refused, a full disk, a remote removed during the run.
_S3_DOWN = re.compile(r"StatusCode: (?:0|404|408|429|50[0234]|52\d|530)\b(?!.*(?:NoSuchBucket|x509:))")


def _s3_flags(*paths, flags=_S3_FLAGS):
    return flags if any(path.startswith(S3_REMOTE_PREFIX) for path in paths) else ()


def copyto(source, target):
    """Copies one file, to a destination or from it."""
    if target.startswith(S3_REMOTE_PREFIX):
        return _upload_s3(source, target)
    _run(["copyto", *_s3_flags(source, flags=_S3_COPY_FLAGS), source, target], timeout=None)
    # S3 has no real folders, so rclone takes a file that's gone for an empty
    # one, copies nothing and doesn't fail.
    if source.startswith(S3_REMOTE_PREFIX) and not os.path.isfile(target):
        detail = f"{source.rpartition('/')[2]} isn't in Cloud Storage any more"
        raise RcloneError(f"rclone copyto failed: {detail}", detail)


def _upload_s3(source, target):
    """3 tries, as rclone makes itself, with a wait when the server is down.
    A download doesn't wait: someone is usually there to try it again."""
    # A try that fails can leave a file that was never checked, or that failed
    # rclone's check and couldn't be deleted. The next try skips a file that's
    # already there and succeeds, by default when its size and date match.
    # With --checksum its MD5 has to match, so a bad one is uploaded again.
    for tries_left in (2, 1, 0):
        try:
            return _run(["copyto", *_S3_COPY_FLAGS, "--retries", "1", "--checksum", source, target], timeout=None)
        except RcloneError as exc:
            if not tries_left:
                raise
            if _S3_DOWN.search(exc.detail):
                time.sleep(_S3_WAIT)


def delete_file(remote_path):
    """Deletes a single remote file, unlike `delete` which targets a dir."""
    _run(["deletefile", *_s3_flags(remote_path), remote_path])


def delete_if_there(remote_path):
    """delete_file, where a file that's already gone is fine. On S3 "object
    not found" can also be a 404 for the bucket itself, or from a proxy in
    front of a server that's down, so there it's only gone when its folder
    can be listed and it isn't in it."""
    try:
        delete_file(remote_path)
    except RcloneError as exc:
        if "object not found" not in exc.detail:
            raise
        if remote_path.startswith(S3_REMOTE_PREFIX):
            folder, _, name = remote_path.rpartition("/")
            if name in lsf(folder):
                raise


def _list(args):
    """A listing's output, or "" when the directory (args' last) doesn't
    exist yet. Any other failure - an expired token, say - raises, so it
    can't pass for an empty destination."""
    if args[-1].startswith(S3_REMOTE_PREFIX):
        return _list_s3(args)
    try:
        return _run(args)
    except RcloneError as exc:
        if exc.returncode == _DIR_NOT_FOUND:
            return ""
        raise


def _list_s3(args, **kwargs):
    """A listing's output on S3, where a prefix with nothing in it lists as
    empty. There "directory not found" is a 404 for the bucket itself, or
    from a proxy in front of a server that's down, so it raises too: taken
    for an empty destination, retention would drop its backups' records."""
    # The / says it's a folder. Without it rclone first asks whether it's a
    # file, and when that fails (the server is down, or refused the key) takes
    # it for one: History's error was then "can't limit to single files".
    args = [*args[:-1], args[-1].rstrip("/") + "/"]
    try:
        return _run(args, **kwargs)
    except RcloneError as exc:
        if exc.returncode != _DIR_NOT_FOUND:
            raise
        raise RcloneError(f"rclone {args[0]} failed: {_NO_BUCKET}", _NO_BUCKET, exc.returncode) from None


def lsf(remote_dir):
    out = _list(["lsf", *_s3_flags(remote_dir), remote_dir])
    return [line.strip() for line in out.splitlines() if line.strip()]


# On S3, rclone asks for each object's own modification time and MIME type
# with one more request per object, one at a time. These use the upload time
# the listing already has, and leave out the MIME type, which isn't used.
# One without the other still makes those requests.
_S3_LIST_FLAGS = ("--use-server-modtime", "--no-mimetype")


def lsjson(remote_dir, recursive=False, include=()):
    """include: rclone --include patterns; a recursive listing with them
    never opens a folder they can't match."""
    args = ["lsjson", *_s3_flags(remote_dir), *(["--recursive"] if recursive else [])]
    if remote_dir.startswith(S3_REMOTE_PREFIX):
        args += _S3_LIST_FLAGS
    for pattern in include:
        args += ["--include", pattern]
    out = _list([*args, remote_dir])
    return json.loads(out) if out.strip() else []


# How long the Overview waits for a destination's free space: one quick
# call for a cloud, a statfs for Local storage.
ABOUT_TIMEOUT = 60


def about(remote):
    """A destination's space from `rclone about`: {"total", "free"} in bytes,
    each None when the backend doesn't say (an account with no quota has no
    total). For a cloud it's the whole account's, not one folder's."""
    data = json.loads(_run(["about", "--json", remote], timeout=ABOUT_TIMEOUT) or "{}")
    data = data if isinstance(data, dict) else {}

    def number(key):
        value = data.get(key)
        return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None

    return {"total": number("total"), "free": number("free")}


def check_remote(remote_dir):
    """Raises RcloneError if the remote can't be reached. Checks just the
    remote's own root, not any folder in the path - rclone creates that
    lazily."""
    name, colon, _path = remote_dir.partition(":")
    remote_root = name + ":" if colon else remote_dir.split("/", 1)[0] + ":"
    _run(["lsd", "--max-depth", "1", remote_root])


# How long Cloud Storage's Test may take. Its endpoint is typed in, so a
# mistake in it has to show soon: rclone's retries of an address nothing
# answers at would take all of TIMEOUT.
TEST_TIMEOUT = 120
_TEST_FLAGS = ("--retries", "1", "--low-level-retries", "1", "--contimeout", "15s")


def check_bucket(root, fields):
    """Lists a bucket prefix with temporary credentials and no config writes."""
    name = root.split(":", 1)[0].upper()
    env = {f"RCLONE_CONFIG_{name}_{key.upper()}": value
           for key, value in {"type": "s3", **fields}.items()}
    _list_s3(["lsf", "--max-depth", "1", *_TEST_FLAGS, root], timeout=TEST_TIMEOUT, env_overrides=env,
             redact=[v for k, v in fields.items() if k in SENSITIVE_FIELDS])
