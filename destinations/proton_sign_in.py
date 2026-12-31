"""Signing in to Proton Drive from Settings (#299). Proton's CLI gives a link
to Proton's own page, where the user signs in, on any device: Backuparr never
sees the password. The CLI waits for it, 10 minutes at most, then keeps the
session (proton_pass).

The link holds the key the session comes back encrypted with, so it's only
shown to the signed-in user who asked for it, and never logged."""
import json
import logging
import os
import select
import subprocess
import tempfile
import threading
import time

from core import secrets_crypto
from destinations import proton_cli, proton_drive
from destinations.proton_cli import ProtonDriveError

log = logging.getLogger("backuparr.proton")

# Where the link must lead: it's opened in the user's browser.
SIGN_IN_PAGE = "https://account.proton.me/"
_LINK_WAIT = 60
# Longer than the CLI's own 10 minutes.
_SIGN_IN_WAIT = 660
_lock = threading.Lock()
_current = None


class _SignIn:
    def __init__(self, on_connected):
        self.url = None
        self.state = "waiting"  # then "connected", "failed" or "cancelled"
        self.error = None
        self._on_connected = on_connected
        self._process = None
        self._cancelled = threading.Event()
        self._link = threading.Event()

    def start(self):
        threading.Thread(target=self._run, name="proton-sign-in", daemon=True).start()
        self._link.wait(proton_cli.PAGE_WAIT + _LINK_WAIT + 5)

    def cancel(self):
        self._cancelled.set()
        process = self._process
        if process is not None and process.poll() is None:
            proton_cli.kill(process)

    def _run(self):
        try:
            with proton_cli.locked(proton_cli.PAGE_WAIT):
                if proton_cli.connected():
                    raise ProtonDriveError("already connected - disconnect first")
                # What an earlier account or a sign-in that stopped partway left.
                proton_cli.forget()
                proton_drive.forget_listing()
                secrets_crypto.current_key()  # proton_pass doesn't make one
                try:
                    self._sign_in()
                    if self._cancelled.is_set():
                        raise ProtonDriveError("cancelled")
                    self._on_connected()
                except BaseException:
                    proton_cli.forget()
                    raise
            self.state = "connected"
            log.info("proton: connected")
        except ProtonDriveError as exc:
            self._failed(exc.detail)
        except Exception as exc:
            log.exception("proton: the sign-in failed")
            self._failed(f"unexpected {type(exc).__name__} - see the log")
        finally:
            self.url = None
            self._link.set()

    def _failed(self, detail):
        if self._cancelled.is_set():
            self.state = "cancelled"
            return
        self.state, self.error = "failed", detail
        log.warning("proton: the sign-in failed: %s", detail)

    def _sign_in(self):
        with tempfile.TemporaryFile() as errors:
            process = self._process = proton_cli.start(("auth", "login", "--json"), stdin=subprocess.DEVNULL,
                                                       stdout=subprocess.PIPE, stderr=errors)
            try:
                if self._cancelled.is_set():
                    raise ProtonDriveError("cancelled")
                self.url = self._read_link(process, errors)
                self._link.set()
                try:
                    code = process.wait(_SIGN_IN_WAIT)
                except subprocess.TimeoutExpired:
                    raise ProtonDriveError("nobody signed in within 10 minutes - connect again") from None
                if code:
                    raise self._why(errors)
                if not proton_cli.connected():
                    raise ProtonDriveError("Proton's CLI didn't keep the session - connect again")
            finally:
                proton_cli.end(process)  # before forget(): `pass` may still be saving
                process.stdout.close()

    @staticmethod
    def _why(errors):
        errors.seek(0)
        exc = proton_cli.explain(errors.read(1024 * 1024).decode("utf-8", "replace"))
        if "timed out" in exc.detail.lower():
            return ProtonDriveError("nobody signed in within 10 minutes - connect again")
        return exc

    def _read_link(self, process, errors):
        """The CLI's first line, {"signInUrl": "https://account.proton.me/..."}."""
        deadline = time.monotonic() + _LINK_WAIT
        line = b""
        while not line.endswith(b"\n") and len(line) < 16384:
            if not select.select([process.stdout], [], [], max(0, deadline - time.monotonic()))[0]:
                raise ProtonDriveError("Proton didn't answer - try again later")
            part = os.read(process.stdout.fileno(), 4096)
            if not part:
                process.wait()
                raise self._why(errors)
            line += part
        try:
            url = json.loads(line)["signInUrl"]
        except (ValueError, KeyError, TypeError):
            url = None
        if not isinstance(url, str) or not url.startswith(SIGN_IN_PAGE):
            raise ProtonDriveError("Proton's CLI didn't give a sign-in link")
        return url


def start(on_connected):
    """Starts a sign-in, in place of one still waiting; status() after its
    link is there, or it failed. on_connected() is called once it worked,
    before anything else can use the session."""
    global _current
    with _lock:
        if _current is not None and _current.state == "waiting":
            _current.cancel()
        _current = mine = _SignIn(on_connected)
    mine.start()  # without the lock, so it can be cancelled meanwhile
    return status()


def status():
    """{"state", "url", "error"}. "none" with no sign-in since the start."""
    current = _current
    if current is None:
        return {"state": "none", "url": None, "error": None}
    return {"state": current.state, "url": current.url, "error": current.error}


def cancel():
    """Stops one that's waiting, and forgets how the last one ended."""
    global _current
    with _lock:
        if _current is not None:
            _current.cancel()
            _current = None
