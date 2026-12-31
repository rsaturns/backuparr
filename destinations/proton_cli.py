"""Runs Proton's own Drive CLI, /usr/local/bin/proton-drive (#299). The
Dockerfile builds it from Proton's source, so its requests name Backuparr.

One command at a time, whoever asks: two at once can each refresh the
session, and Proton then ends it. So everything goes through session(), which
holds the lock.

session() runs the CLI's own shell, one process for several commands. Starting
one takes a second or two, a listing in it a third of a second, and one full
listing of the backups needs a command for each app.

Everything the CLI keeps is in one private folder beside config.json: its
session, encrypted (proton_pass), its caches, which it encrypts itself, and
its log. None of it is in Backuparr's own backup."""
import contextlib
import json
import logging
import os
import re
import select
import shutil
import signal
import subprocess
import tempfile
import threading
import time

from core import config_store, secrets_crypto
from destinations import proton_pass
from destinations.errors import StorageError

log = logging.getLogger("backuparr.proton")

CLI = "proton-drive"
BIN = os.path.join(os.path.dirname(os.path.abspath(__file__)), "proton_bin")
# How long a command that moves no file may take, as rclone_util.TIMEOUT.
TIMEOUT = 300
# How long to wait for the command before: a run waits for a long download
# from History, but a page can't wait for a long upload.
RUN_WAIT = 3600
PAGE_WAIT = 30
# How long a download may bring nothing. The CLI ends a request that isn't
# answered, but not one whose data stops coming. (An upload is all requests.)
STALLED = 1800
_LOOK_AGAIN = 30
_PROMPT = b"proton-drive> "
_LOCK = threading.Lock()
_running = None  # the CLI's process, by whoever holds the lock

# What the CLI gets of Backuparr's environment, beside what _env() sets: the
# time zone, and how to reach the internet from this network.
_PASSED_ON = ("TZ", "SSL_CERT_FILE", "SSL_CERT_DIR", "NODE_EXTRA_CA_CERTS",
              "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy",
              "BACKUPARR_SECRETS_KEY")  # for proton_pass


class ProtonDriveError(StorageError):
    """permanent: trying again can't help."""

    def __init__(self, detail, permanent=False):
        super().__init__(f"Proton Drive: {detail}", detail)
        self.permanent = permanent


class ProtonBusyError(ProtonDriveError):
    pass


NOT_CONNECTED = "Proton Drive isn't connected - connect it in Settings"
SESSION_ENDED = "Proton ended the session - connect Proton Drive again in Settings"


def folder():
    return os.path.join(os.path.dirname(config_store.CONFIG_PATH), "proton-drive")


def session_path():
    return os.path.join(folder(), "session")


def connected():
    """Whether there's a session that this install's key opens."""
    try:
        with open(session_path(), encoding="utf-8") as f:
            stored = f.read()
    except OSError:
        return False
    return stored.startswith(secrets_crypto.PREFIX) and not secrets_crypto.undecryptable(stored)


def forget():
    """Deletes the session and all else the CLI keeps. Hold the lock."""
    shutil.rmtree(folder(), ignore_errors=True)


def kill(process):
    """Ends the CLI and any `pass` it started, which could still save the
    session after it."""
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def end(process):
    """kill(), and waits until both are gone."""
    kill(process)
    process.wait()
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:  # In the container Backuparr is the first process, so it gets the orphans.
            os.waitpid(-process.pid, os.WNOHANG)
        except ChildProcessError:
            pass
        try:
            os.killpg(process.pid, 0)
        except ProcessLookupError:
            return
        time.sleep(0.01)


def forget_now():
    """For Backuparr's reset: ends a command that's still running, which
    could save a refreshed session after it, then forget()."""
    process = _running
    if process is not None and process.poll() is None:
        kill(process)
    try:
        with locked(PAGE_WAIT):
            forget()
    except ProtonBusyError:
        forget()


def _env():
    home = folder()
    return {
        **{name: os.environ[name] for name in _PASSED_ON if name in os.environ},
        "PATH": os.pathsep.join((BIN, os.environ.get("PATH", os.defpath))),
        "HOME": home,
        "PROTON_DRIVE_CACHE_DIR": home,
        "PROTON_DRIVE_CREDENTIALS_STORE": "pass",
        "PROTON_DRIVE_LOG_LEVEL": "WARNING",
        proton_pass.SESSION_ENV: session_path(),
        "BACKUPARR_SECRETS_KEY_PATH": secrets_crypto.KEY_PATH,
    }


def start(args, cwd=None, **streams):
    """The CLI's process. Hold the lock. cwd must be a folder only Backuparr
    writes to: the CLI's runtime (Bun) also takes settings, and code to run,
    from a .env or bunfig.toml there."""
    global _running
    try:
        os.makedirs(folder(), mode=0o700, exist_ok=True)
        os.chmod(folder(), 0o700)
        # Its own lock against a second one, which can't be running. A file cut
        # off by a power failure or a full disk would stop every command.
        with contextlib.suppress(FileNotFoundError):
            os.remove(os.path.join(folder(), "events.lock"))
        _running = subprocess.Popen([CLI, *args], cwd=cwd or folder(), env=_env(), umask=0o077,
                                    start_new_session=True, **streams)  # a group of its own, for kill()
    except OSError as exc:
        if isinstance(exc, FileNotFoundError) and shutil.which(CLI) is None:
            raise ProtonDriveError("Proton's CLI isn't in this image", permanent=True) from None
        raise ProtonDriveError(f"couldn't start Proton's CLI: {exc.strerror or type(exc).__name__}") from exc
    return _running


@contextlib.contextmanager
def disk_errors():
    """A full disk or the like here is this destination's failure: the run
    goes on with the others."""
    try:
        yield
    except OSError as exc:
        raise ProtonDriveError(f"{exc.strerror or type(exc).__name__} on this server", permanent=True) from exc


@contextlib.contextmanager
def locked(wait):
    if not _LOCK.acquire(timeout=wait):
        raise ProtonBusyError("Proton Drive is busy with another transfer - try again when it's done")
    try:
        yield
    finally:
        _LOCK.release()


# ------------------------------------------------------------- errors ----
# Lines the CLI writes beside an error.
_NOTICE = re.compile(r"^Update (?:needed|required|recommended):")
_ERROR_LINE = re.compile(r"^(?:Trace: )?((?:\w*Error: ).*)")
_ERROR_NAMES = re.compile(r"^(?:\w*Error: )+")
_URL = re.compile(r"\"?https?://\S+", re.I)
_ID = re.compile(r"[\w=-]{16,}~[\w=~-]{16,}")

# What to do about it, and whether trying again can help. First match wins.
_HINTS = (
    (re.compile(r"need to login first", re.I), SESSION_ENDED, True),
    (re.compile(r"storage (?:quota|space|limit)|insufficient (?:quota|space|storage)|not enough (?:space|storage)|quota exceeded", re.I),
     "your Proton storage is full", True),
    (re.compile(r"verify the nodeKey", re.I), "this server's clock may be ahead - check its time", True),
    (re.compile(r"too many (?:server )?requests", re.I), "Proton is limiting requests - try again later", False),
    (re.compile(r"captcha|human verification", re.I), "Proton wants to check that you're human - connect again in Settings", True),
    (re.compile(r"(?:app|client|version).*(?:no longer supported|out ?of ?date|must be updated|update required)|unsupported feature", re.I),
     "update Backuparr", True),
    (re.compile(r"unable to connect|fetch failed|ENOTFOUND|EAI_AGAIN|ECONNREFUSED|ECONNRESET|connection.*(?:closed|reset|refused)", re.I),
     "check this container's network and DNS", False),
)


def explain(text):
    """A ProtonDriveError from what the CLI wrote: its one useful line, with
    no address or ID in it, and what to do about it."""
    lines = [line.strip() for line in text.splitlines()]
    lines = [line for line in lines if line and not _NOTICE.match(line)]
    named = next((match.group(1) for match in map(_ERROR_LINE.match, lines) if match), None)
    line = _ERROR_NAMES.sub("", named or (lines[-1] if lines else "")) or "Proton's CLI stopped without saying why"
    line = _ID.sub("<id>", _URL.sub("<url>", line))
    if len(line) > 300:
        line = line[:299] + "…"
    for pattern, hint, permanent in _HINTS:
        if pattern.search(line):
            return ProtonDriveError(hint if hint == SESSION_ENDED else f"{line} ({hint})", permanent)
    return ProtonDriveError(line)


def _log_notices(text):
    for line in text.splitlines():
        if _NOTICE.match(line.strip()):
            log.warning("proton: Proton's CLI says: %s", line.strip()[:300])


# -------------------------------------------------------------- shell ----
# All that's ever sent: the commands, IDs, Backuparr's own file names and ".".
# So nothing needs quoting, and no name can be a pattern or an option.
_ARGUMENT = re.compile(r"(?:--?[a-z][a-z-]*|[A-Za-z0-9/.][A-Za-z0-9/._~=-]*)")


def can_send(argument):
    return _ARGUMENT.fullmatch(argument) is not None


class Shell:
    """The CLI's shell. Use it through session()."""

    def __init__(self, cwd=None):
        with disk_errors():
            self._errors = tempfile.TemporaryFile()
        self._said_until = 0
        self._process = start((), cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self._errors)
        self._read(TIMEOUT)

    def _said(self):
        """What it has written to stderr since the last call."""
        # pread: the CLI writes where this file's own position is.
        text = os.pread(self._errors.fileno(), 1024 * 1024, self._said_until)
        self._said_until += len(text)
        return text.decode("utf-8", "replace")

    def _read(self, timeout, progress=None):
        """Its answer to the last command: all up to the next prompt. That's
        at the start of a line, or right after a listing that broke off
        partway, and then nothing follows it. (A file's name could hold the
        same text, but not after a line break, and more would follow.)

        timeout: how long it may take, or with progress() how long that may
        stay the same."""
        deadline = None if timeout is None else time.monotonic() + timeout
        last = progress() if progress else None
        out = self._process.stdout.fileno()
        answer = b""
        while answer != _PROMPT and not answer.endswith(b"\n" + _PROMPT):
            if answer.endswith(_PROMPT) and not select.select([out], [], [], 1)[0]:
                break
            left = None if deadline is None else max(0, deadline - time.monotonic())
            if progress:
                left = min(left, _LOOK_AGAIN)
            if not select.select([out], [], [], left)[0]:
                now = progress() if progress else None
                if now != last:
                    last, deadline = now, time.monotonic() + timeout
                    continue
                if time.monotonic() < deadline:
                    continue
                self.stop()
                raise ProtonDriveError(f"Proton didn't answer within {timeout // 60} minutes - try again later")
            part = os.read(out, 1024 * 1024)
            if not part:
                self.stop()
                raise explain(self._said())
            answer += part
        return answer[:-len(_PROMPT)]

    def run(self, *args, timeout=TIMEOUT, progress=None):
        """The JSON one command answers. A transfer's has its failures in it.
        timeout and progress as in _read()."""
        bad = next((a for a in args if not can_send(a)), None)
        if bad is not None:
            raise ValueError(f"not something to send Proton's CLI: {bad!r}")
        if self._process.stdout.closed:
            raise ProtonDriveError("Proton's CLI has stopped")
        self._said()
        try:
            self._process.stdin.write(" ".join((*args, "--json")).encode() + b"\n")
            self._process.stdin.flush()
        except OSError:  # it has stopped: _read() says why
            pass
        answer = self._read(timeout, progress)
        said = self._said()
        _log_notices(said)
        try:
            return json.loads(answer)
        except ValueError:
            raise explain(said) from None

    def close(self):
        """Lets it end by itself, so its caches are closed properly."""
        try:
            self._process.stdin.close()
            self._process.wait(30)
        except (OSError, subprocess.TimeoutExpired):
            pass
        self.stop()

    def stop(self):
        if self._process.poll() is None:
            end(self._process)
        self._process.stdout.close()


@contextlib.contextmanager
def session(wait=RUN_WAIT, cwd=None):
    """A Shell, once no other command is running. An error in it that came
    from the session's end says so."""
    with locked(wait):
        if not connected():
            raise ProtonDriveError(NOT_CONNECTED, permanent=True)
        try:
            shell = Shell(cwd)
            try:
                yield shell
            finally:
                shell.close()
        except ProtonDriveError:
            # The CLI deletes the session when Proton refuses to refresh it.
            if not connected():
                raise ProtonDriveError(SESSION_ENDED, permanent=True) from None
            raise
