"""Navidrome's data folder and Backuparr's zip of it (#290), laid out as
v0.66.0 writes them, with a small SQLite database in place of its own."""
import json
import os
import sqlite3
import stat
import tempfile
import zipfile

VERSION = "0.66.0"


def make_db(path, users=("alice",), plugins=("lyrics",), wal=True):
    """A small navidrome.db, closed. plugins: the ids its plugin table lists;
    None for a version without that table (before 0.60)."""
    db = open_db(path, users, plugins, wal)
    db.close()


def open_db(path, users=("alice",), plugins=("lyrics",), wal=True):
    db = sqlite3.connect(path)
    if wal:
        db.execute("PRAGMA journal_mode=WAL")
    db.execute("CREATE TABLE user (user_name TEXT)")
    db.executemany("INSERT INTO user VALUES (?)", [(user,) for user in users])
    if plugins is not None:
        db.execute("CREATE TABLE plugin (id TEXT, path TEXT)")
        db.executemany("INSERT INTO plugin VALUES (?, ?)", [(name, f"/data/plugins/{name}.ndp") for name in plugins])
    db.commit()
    return db


def make_kv(path, value="marker", wal=True):
    """A plugin's kvstore.db or sqlite.db, open."""
    db = sqlite3.connect(path)
    if wal:
        db.execute("PRAGMA journal_mode=WAL")
    db.execute("CREATE TABLE kvstore (value TEXT)")
    db.execute("INSERT INTO kvstore VALUES (?)", (value,))
    db.commit()
    return db


def rows(path, table="user"):
    db = sqlite3.connect(path)
    try:
        return [row[0] for row in db.execute(f"SELECT * FROM {table} ORDER BY 1")]
    finally:
        db.close()


def db_bytes(**kwargs):
    """A small navidrome.db's bytes; kv=<value> for a plugin's database's."""
    handle, path = tempfile.mkstemp(suffix=".db")
    os.close(handle)
    try:
        if "kv" in kwargs:
            make_kv(path, kwargs["kv"]).close()
        else:
            make_db(path, **kwargs)
        with open(path, "rb") as f:
            return f.read()
    finally:
        os.remove(path)


def make_backup(path, members=None, version=VERSION, elsewhere=(), modes=None):
    """Backuparr's zip of a Navidrome data folder, written to path and
    returned as a string. members: {name: bytes} replacing or adding to the
    usual ones (None leaves one out). modes: {name: mode}, else 0644."""
    files = {
        "navidrome.db": db_bytes(users=("restored",)),
        "navidrome.toml": b'PasswordEncryptionKey = "lab"\n',
        "artwork/artist/a1_cover.png": b"\x89PNG artist",
        "resources/i18n/en.json": b"{}",
        "plugins/lyrics.ndp": b"PK plugin",
        "plugins/lyrics/kvstore.db": db_bytes(kv="restored"),
        "plugins/lyrics/storage/note.txt": b"restored note",
        "backuparr-navidrome.json": json.dumps({"navidrome_version": version, "plugins": ["lyrics"],
                                                "plugin_files_elsewhere": list(elsewhere)}).encode(),
    }
    files.update(members or {})
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in files.items():
            if data is not None:
                info = zipfile.ZipInfo(name, (2026, 12, 22, 3, 0, 0))
                info.external_attr = (stat.S_IFREG | (modes or {}).get(name, 0o644)) << 16
                archive.writestr(info, data)
    return str(path)
