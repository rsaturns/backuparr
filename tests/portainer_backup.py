"""Portainer backups for the tests (#283), made the way Portainer 2.45.5 and
2.21.0 made them in the lab: a tar.gz whose members have absolute names
(/portainer.db, /export-<unix>.json, /certs/cert.pem, ...), the database a
BoltDB file (its meta page: magic 0xED0CDAED, version 2, 4096-byte pages),
and with a backup password "AES256-GCM", a salt, a nonce and the tar.gz
sealed 1 MiB at a time (api/crypto/aes.go at 93a0aa0759fb)."""
import io
import json
import os
import tarfile
import time

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.argon2 import Argon2id

PASSWORD = "Backup Passw0rd"
INSTANCE_ID = "6648357e-b28f-4440-9008-5e959d8b1acf"


def bolt(pages=6, page=4096):
    """A BoltDB file's bytes: page 0 a meta page, the rest zeros."""
    meta = bytes(16) + (0xED0CDAED).to_bytes(4, "little") + (2).to_bytes(4, "little") + page.to_bytes(4, "little")
    return meta.ljust(page * pages, b"\0")


def export(version="2.45.5", edition=1, as_text=False):
    record = {"SchemaVersion": version, "MigratorCount": 0, "Edition": edition, "InstanceID": INSTANCE_ID}
    return {"settings": {"AuthenticationMethod": 1},
            "users": [{"Id": 1, "Username": "admin", "Password": "$2a$10$hash", "Role": 1}],
            "version": {"VERSION": json.dumps(record)} if as_text else record}


def tar_gz(members):
    """A tar.gz of {name: bytes}, names kept as given (Portainer's are absolute)."""
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w:gz") as tar:
        for name, data in members.items():
            info = tarfile.TarInfo(name)
            info.size, info.mtime, info.mode = len(data), int(time.time()), 0o600
            tar.addfile(info, io.BytesIO(data))
    return out.getvalue()


def encrypt(data, password=PASSWORD, salt=None, nonce=None):
    """Portainer's AesEncrypt (aesEncryptGCM)."""
    salt = salt or os.urandom(16)
    nonce = bytearray(nonce or (os.urandom(1) + bytes(11)))
    key = Argon2id(salt=salt, length=32, iterations=3, lanes=1, memory_cost=12 * 1024).derive(password.encode())
    out = bytearray(b"AES256-GCM" + salt + bytes(nonce))
    gcm = AESGCM(key)
    for start in range(0, len(data), 1024 * 1024):
        out += gcm.encrypt(bytes(nonce), data[start:start + 1024 * 1024], None)
        for i in reversed(range(12)):
            nonce[i] = (nonce[i] + 1) % 256
            if nonce[i]:
                break
    return bytes(out)


def members(version="2.45.5", edition=1, encrypted_database=False, with_export=True, as_text=False, extra=None):
    found = {
        "/certs/cert.pem": b"-----BEGIN CERTIFICATE-----\n",
        "/certs/key.pem": b"-----BEGIN EC PRIVATE KEY-----\n",
        "/chisel/private-key.pem": b"-----BEGIN EC PRIVATE KEY-----\n",
        "/portainer.edb" if encrypted_database else "/portainer.db": bolt(),
        "/portainer.key": b"-----BEGIN EC PRIVATE KEY-----\n",
        "/portainer.pub": b"-----BEGIN PUBLIC KEY-----\n",
        "/compose/1/docker-compose.yml": b"services:\n  web:\n    image: nginx\n",
    }
    if with_export:
        found["/export-1797400969.json"] = json.dumps(export(version, edition, as_text), indent=2).encode()
    found.update(extra or {})
    return found


def make_backup(path, password=None, **kwargs):
    """Writes a Portainer backup to path (str or Path) and returns it as str."""
    data = tar_gz(members(**kwargs))
    with open(path, "wb") as f:
        f.write(encrypt(data, password) if password else data)
    return str(path)
