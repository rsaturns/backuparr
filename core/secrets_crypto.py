"""Encrypts secret values inside config.json at rest, transparently, at
the load_config()/save_config() boundary in config_store.py.

The key is a Fernet key, generated once and persisted in its own file -
separate from config.json and auth.json/secret_key. It can't be derived
from the admin login password: scheduled backups run unattended with
nobody logged in and still need to decrypt these values.

Protects against a *partial* leak (config.json alone, without the key
file). Override BACKUPARR_SECRETS_KEY to keep the key off the volume
entirely for stronger protection.
"""
import base64
import logging
import os
import threading

from cryptography.fernet import Fernet, InvalidToken

from core import atomic_file

log = logging.getLogger("backuparr.secrets_crypto")

PREFIX = "enc:v1:"

KEY_PATH = os.environ.get("BACKUPARR_SECRETS_KEY_PATH", "/config/backuparr/secrets.key")
_fernet = None
_key = None  # the key _fernet was made with
_loading = threading.Lock()  # one request at a time: with no key yet, two would make two


class SecretsKeyError(RuntimeError):
    """The encryption key set or kept isn't one. The message says where it's
    from and what to do, never the key."""


def _load_or_create_key():
    env_key = os.environ.get("BACKUPARR_SECRETS_KEY")
    if env_key:
        return env_key.encode("utf-8", "surrogateescape")  # any bytes: what isn't a key is said by _load()
    try:
        with open(KEY_PATH, "rb") as f:
            return f.read().strip()
    except FileNotFoundError:
        pass  # any other error is raised: a new key would replace the one that's there
    key = Fernet.generate_key()
    atomic_file.write_private(KEY_PATH, key)
    return key


def _load():
    """(Fernet, its key), from the first use on."""
    global _fernet, _key
    with _loading:
        if _fernet is None:
            key = _load_or_create_key()
            try:
                _fernet = Fernet(key)
            except ValueError:
                given = bool(os.environ.get("BACKUPARR_SECRETS_KEY"))
                raise SecretsKeyError(
                    f"{'BACKUPARR_SECRETS_KEY' if given else 'secrets.key'} isn't an encryption key (44 characters, the last one =): "
                    + ("check it was copied whole, or remove it to use secrets.key" if given else "put back the one you saved")) from None
            _key = key
        return _fernet, _key


def _get_fernet():
    return _load()[0]


def key_problem():
    """Why the key set or kept can't be used, or None. Never makes one."""
    try:
        if os.environ.get("BACKUPARR_SECRETS_KEY") or os.path.exists(KEY_PATH):
            _get_fernet()
    except (SecretsKeyError, OSError) as exc:
        return str(exc)
    return None


def forget_key():
    """Reset deleted the key file: the next use makes a new key, instead of
    carrying on with the old one, which nothing could read after a restart."""
    global _fernet, _key
    with _loading:
        _fernet = _key = None


def encrypt(value):
    """Encrypts a single string for storage. Empty values pass through."""
    if not value:
        return value
    token = _get_fernet().encrypt(value.encode("utf-8")).decode("ascii")
    return PREFIX + token


def undecryptable(value):
    """True for a stored encrypted value the current key can't open - one
    written with another key, kept as is until the right key is back."""
    if not value or not value.startswith(PREFIX):
        return False
    try:
        _get_fernet().decrypt(value[len(PREFIX):].encode("ascii"))
        return False
    except InvalidToken:
        return True


def decrypt(value):
    """Reverses encrypt(). A value without the enc:v1: prefix is legacy
    plaintext, returned unchanged - save_config() re-encrypts it next run.

    If the key has changed, the field can't be recovered - logs a
    warning and returns "" instead of crashing, so a lost key only locks
    out the fields it can't decrypt."""
    if not value or not value.startswith(PREFIX):
        return value
    token = value[len(PREFIX):]
    try:
        return _get_fernet().decrypt(token.encode("ascii")).decode("utf-8")
    except InvalidToken:
        log.warning("could not decrypt a stored secret - the encryption key may have changed; treating it as unset")
        return ""


def current_key():
    """The key in use, as text: shown once so the user can keep it (#110).
    It unlocks every stored secret and Backuparr's own backup - never log it."""
    return _load()[1].decode("ascii")


def key_bytes(key=None):
    """The 32 random bytes of this install's key, or of the key text given
    (archive_crypto derives each archive's key from all of them). Raises
    ValueError for text that isn't a key."""
    if key is None:
        text = _load()[1]
    else:
        text = key.strip().encode("ascii") if isinstance(key, str) else key.strip()
    try:
        raw = base64.urlsafe_b64decode(text)
    except (ValueError, TypeError):
        raise ValueError("not an encryption key") from None
    if len(raw) != 32 or base64.urlsafe_b64encode(raw) != text:
        raise ValueError("not an encryption key")
    return raw
