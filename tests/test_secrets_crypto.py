"""Tests for secrets_crypto.encrypt()/decrypt() round-trip and the
documented "wrong key -> return empty string, don't crash" behavior."""
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from conftest import io_error_once
from core import secrets_crypto


@pytest.fixture(autouse=True)
def isolated_key(tmp_path, monkeypatch):
    """Point KEY_PATH at a fresh tmp_path per test and clear the cached
    Fernet instance so each test gets its own independent key context."""
    monkeypatch.delenv("BACKUPARR_SECRETS_KEY", raising=False)
    monkeypatch.setattr(secrets_crypto, "KEY_PATH", str(tmp_path / "secrets.key"))
    monkeypatch.setattr(secrets_crypto, "_fernet", None)
    yield
    monkeypatch.setattr(secrets_crypto, "_fernet", None)


def test_encrypt_decrypt_roundtrip():
    original = "super-secret-api-key"
    encrypted = secrets_crypto.encrypt(original)

    assert encrypted != original
    assert encrypted.startswith(secrets_crypto.PREFIX)
    assert secrets_crypto.decrypt(encrypted) == original


def test_requests_at_once_on_a_first_start_make_one_key():
    # As the page's first requests do: with two, what one encrypted is lost.
    together = threading.Barrier(8)

    def ask(_number):
        together.wait()
        return secrets_crypto.current_key()

    with ThreadPoolExecutor(8) as requests:
        keys = set(requests.map(ask, range(8)))
    with open(secrets_crypto.KEY_PATH) as kept:
        assert keys == {kept.read()}


def test_a_key_that_cant_be_read_for_a_moment_isnt_replaced(monkeypatch):
    # A new key over it would lose every stored secret and encrypted backup.
    token = secrets_crypto.encrypt("the app's key")
    secrets_crypto.forget_key()  # as after a restart
    with monkeypatch.context() as patch:
        io_error_once(patch, secrets_crypto.KEY_PATH)
        with pytest.raises(OSError):
            secrets_crypto.decrypt(token)
    assert secrets_crypto.decrypt(token) == "the app's key"


def test_empty_string_passes_through_unchanged():
    assert secrets_crypto.encrypt("") == ""
    assert secrets_crypto.decrypt("") == ""


def test_decrypt_with_different_key_returns_empty_string(tmp_path, monkeypatch):
    encrypted = secrets_crypto.encrypt("secret-value")

    # Switch to a brand new key file/context - simulates a lost/rotated key.
    monkeypatch.setattr(secrets_crypto, "KEY_PATH", str(tmp_path / "other" / "secrets.key"))
    monkeypatch.setattr(secrets_crypto, "_fernet", None)

    assert secrets_crypto.decrypt(encrypted) == ""


@pytest.mark.parametrize("key", ["not-a-key", "x" * 44, "clé", "\udcff\udc80" * 16])  # the last: bytes that aren't text
def test_a_key_that_isnt_one_is_named_never_shown(monkeypatch, tmp_path, key):
    monkeypatch.setenv("BACKUPARR_SECRETS_KEY", key)
    with pytest.raises(secrets_crypto.SecretsKeyError) as caught:
        secrets_crypto.encrypt("x")
    assert str(caught.value) == ("BACKUPARR_SECRETS_KEY isn't an encryption key (44 characters, the last one =): check it was copied "
                                 "whole, or remove it to use secrets.key")
    assert secrets_crypto.key_problem() == str(caught.value)  # as the start logs it
    monkeypatch.delenv("BACKUPARR_SECRETS_KEY")
    (tmp_path / "secrets.key").write_bytes(key.encode("utf-8", "surrogateescape"))
    with pytest.raises(secrets_crypto.SecretsKeyError, match="^secrets.key isn't an encryption key") as caught:
        secrets_crypto.current_key()
    assert key not in str(caught.value) and "put back the one you saved" in str(caught.value)
