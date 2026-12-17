"""A TrueNAS configuration backup as config.save makes it (#293): an
uncompressed tar, written by Python's tarfile (so padded to a 10 KiB
record), of freenas-v1.db, pwenc_secret and the accounts' authorized_keys -
the members and order 25.10.9 gave in the lab; 27 adds snmp_engine_id."""
import io
import os
import sqlite3
import tarfile
import tempfile


def make_database(path):
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
        db.execute("INSERT INTO alembic_version VALUES ('bcbd10d931bc')")
        db.execute("CREATE TABLE account_bsdusers (id INTEGER PRIMARY KEY, bsdusr_username VARCHAR(16))")
        db.execute("INSERT INTO account_bsdusers (bsdusr_username) VALUES ('truenas_admin'), ('backuparr')")
    db.close()


def make_backup(path, members=None, snmp=False):
    """Writes the tar to path and returns path. members: {name: bytes} to
    use instead of the usual ones (None leaves one out)."""
    with tempfile.TemporaryDirectory() as work:
        database = os.path.join(work, "freenas-v1.db")
        make_database(database)
        files = {
            "freenas-v1.db": open(database, "rb").read(),
            "pwenc_secret": os.urandom(32),
            "truenas_admin_authorized_keys": b"ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIlab lab-truenas_admin\n",
            "root_authorized_keys": b"ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIlab lab-root\n",
        }
        if snmp:
            files["snmp_engine_id"] = b"engineID 0x80001f8803525400123456\n"
        for name, data in (members or {}).items():
            if data is None:
                files.pop(name, None)
            else:
                files[name] = data
        with tarfile.open(path, "w") as tar:
            for name, data in files.items():
                info = tarfile.TarInfo(name)
                info.size = len(data)
                info.mode = 0o600
                tar.addfile(info, io.BytesIO(data))
    return path
