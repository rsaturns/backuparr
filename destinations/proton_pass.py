"""A small stand-in for `pass`, the password store Proton's CLI keeps its
session in on a server (#299): one file, encrypted with this install's key
(core.secrets_crypto). The real one needs GPG and a key that would sit
unprotected beside it, since backups run with nobody there.

The CLI calls it in three ways (cli/src/credentials/passCredentialsStore.ts):

    pass show <name>            the session, on stdout
    pass insert -f -m <name>    the session, on stdin
    pass rm -f <name>

For a name that isn't there, it looks for "is not in the password store" in
the error. Any other call is refused, so a CLI that starts to use `pass` in
another way fails its first command instead of losing a session. Look at that
file before moving to a newer CLI."""
import os
import sys

from core import atomic_file, secrets_crypto

NAME = "ch.proton.drive/drive-sdk-cli/auth-session"
SESSION_ENV = "BACKUPARR_PROTON_SESSION"  # the file, from proton_cli
MAX_SESSION = 1024 * 1024


def _fail(message, code=1):
    print(f"Error: {message}", file=sys.stderr)
    return code


def _show(path):
    try:
        with open(path, encoding="utf-8") as f:
            stored = f.read()
    except FileNotFoundError:
        return _fail(f"{NAME} is not in the password store.")
    # Never what secrets_crypto takes for an old plain value.
    if not stored.startswith(secrets_crypto.PREFIX) or secrets_crypto.undecryptable(stored):
        return _fail("the saved session can't be read with this encryption key")
    sys.stdout.write(secrets_crypto.decrypt(stored))
    return 0


def _insert(path):
    session = sys.stdin.read(MAX_SESSION + 1)
    if not session.strip() or len(session) > MAX_SESSION:
        return _fail("that isn't a session")
    atomic_file.write_private(path, secrets_crypto.encrypt(session))
    return 0


def _remove(path):
    try:
        os.remove(path)
    except FileNotFoundError:
        return _fail(f"{NAME} is not in the password store.")
    return 0


def main(args):
    path = os.environ.get(SESSION_ENV)
    if not path:
        return _fail("this is Backuparr's own, for Proton's CLI", 2)
    # Without this, a key that's missing would be made here, by secrets_crypto.
    if not os.environ.get("BACKUPARR_SECRETS_KEY") and not os.path.exists(secrets_crypto.KEY_PATH):
        return _fail("Backuparr's encryption key is missing")
    calls = {("show", NAME): _show, ("insert", "-f", "-m", NAME): _insert, ("rm", "-f", NAME): _remove}
    call = calls.get(tuple(args))
    if call is None:
        return _fail("Backuparr doesn't know this call", 2)
    try:
        return call(path)
    except OSError as exc:
        return _fail(exc.strerror or type(exc).__name__)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
