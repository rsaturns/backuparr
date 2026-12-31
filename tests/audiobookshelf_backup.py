"""An Audiobookshelf backup as POST /api/backups makes it (#284): its zip,
with the member names and the details entry 3.0.1 and 2.26.0 gave in the
lab, and a small SQLite database in place of its own."""
import os
import sqlite3
import tempfile
import zipfile

ID = "2026-12-22T0300"
CREATED = 1797908400123
ITEM = "metadata-items/7ac74470-00ff-41ca-93ac-bcc41a5752df/"


def database(changes=""):
    """A small absdatabase.sqlite's bytes, holding the key the tests' card has.
    changes: SQL run on it."""
    handle, path = tempfile.mkstemp(suffix=".sqlite")
    os.close(handle)
    try:
        db = sqlite3.connect(path)
        db.executescript("CREATE TABLE users (id UUID PRIMARY KEY, username VARCHAR(255), type VARCHAR(255), isActive "
                         "TINYINT(1)); CREATE TABLE apiKeys (id UUID PRIMARY KEY, name VARCHAR(255), isActive TINYINT(1), "
                         "userId UUID); INSERT INTO users VALUES ('u1', 'root', 'root', 1), ('u2', 'backuparr', 'admin', 1), "
                         "('u3', 'reader', 'user', 1); INSERT INTO apiKeys VALUES ('card', 'Backuparr', 1, 'u2');")
        db.executescript(changes)
        db.commit()
        db.close()
        with open(path, "rb") as f:
            return f.read()
    finally:
        os.remove(path)


def details(backup_id=ID, created=CREATED, version="3.0.1"):
    return f"{backup_id}\nsqlite\n{created}\n{version}".encode()


def make_backup(path, backup_id=ID, created=CREATED, version="3.0.1", members=None):
    """Writes the zip to path and returns it as a string. members: {name:
    bytes} replacing or adding to the usual ones (None leaves one out)."""
    files = {"details": details(backup_id, created, version), "absdatabase.sqlite": database(), ITEM: b"",
             f"{ITEM}cover.png": b"\x89PNG\r\n\x1a\n cover", f"{ITEM}metadata.json": b'{"title": "Persuasion"}',
             "metadata-authors/": b""}
    files.update(members or {})
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in files.items():
            if data is not None:
                archive.writestr(name, data)
    return str(path)
