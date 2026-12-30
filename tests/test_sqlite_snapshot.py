"""Snapshots of a database in a folder whose name means something in a URI,
and the quick check that every SQLite database Backuparr copies goes through."""
import errno
import os
import sqlite3
import time

import pytest

from apps import mounted, sqlite_snapshot


@pytest.mark.parametrize("folder", ["media#2", "50%off", "what?", "plain", "spaces in it"])
@pytest.mark.parametrize("wal", [False, True])
def test_a_snapshot_reads_the_right_file_whatever_its_path(tmp_path, folder, wal):
    data = tmp_path / folder
    data.mkdir()
    src = data / "library.db"
    db = sqlite3.connect(src)
    if wal:
        db.execute("PRAGMA journal_mode=WAL")
    db.execute("CREATE TABLE t (v TEXT)")
    db.execute("INSERT INTO t VALUES ('marker')")
    db.commit()
    try:
        dest = tmp_path / "copy.db"
        assert sqlite_snapshot.snapshot(str(src), str(dest)) == []
        assert sqlite3.connect(dest).execute("SELECT v FROM t").fetchall() == [("marker",)]
    finally:
        db.close()


def retype(path, table, sql):
    """Gives table a new definition without touching its rows, the way a
    long-running app's database can end up holding values its column types
    wouldn't store today. Returns a new connection, which reads the new
    definition."""
    db = sqlite3.connect(path)
    db.execute("PRAGMA writable_schema=ON")
    db.execute("UPDATE sqlite_master SET sql = ? WHERE type = 'table' AND name = ?", (sql, table))
    db.commit()
    db.close()
    return sqlite3.connect(path)


def with_type_notes(path, rows=3):
    """A Sonarr-like SceneMappings table with whole numbers in its TEXT
    columns, and number-like text in an INTEGER one."""
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE SceneMappings (Id INTEGER PRIMARY KEY, SearchTerm, ParseTerm, TvdbId)")
    db.executemany("INSERT INTO SceneMappings (SearchTerm, ParseTerm, TvdbId) VALUES (?, ?, ?)",
                   [(1883 + i, 1883 + i, "42") for i in range(rows)])
    db.commit()
    db.close()
    return retype(path, "SceneMappings", "CREATE TABLE SceneMappings (Id INTEGER PRIMARY KEY, SearchTerm TEXT, "
                                         "ParseTerm TEXT, TvdbId INTEGER)")


def test_type_notes_are_not_problems(tmp_path):
    db = with_type_notes(tmp_path / "sonarr.db")
    try:
        rows = [row[0] for row in db.execute("PRAGMA quick_check")]
        assert "NUMERIC value in SceneMappings.SearchTerm" in rows
        assert "TEXT value in SceneMappings.TvdbId" in rows
        assert sqlite_snapshot.quick_check(db) == []
    finally:
        db.close()


def test_type_notes_are_logged_where_backuparrs_logs_go(tmp_path, caplog):
    # A run's log and backup.log hang off the "backuparr" logger.
    caplog.set_level("DEBUG", logger="backuparr")
    db = with_type_notes(tmp_path / "sonarr.db")
    try:
        sqlite_snapshot.quick_check(db)
    finally:
        db.close()
    assert any(r.name.startswith("backuparr.") and "type notes" in r.getMessage() for r in caplog.records)


def test_a_snapshot_of_a_database_with_type_notes_is_sound(tmp_path):
    with_type_notes(tmp_path / "sonarr.db").close()
    assert sqlite_snapshot.snapshot(str(tmp_path / "sonarr.db"), str(tmp_path / "copy.db")) == []


def test_real_problems_are_still_reported_beside_type_notes(tmp_path):
    db = with_type_notes(tmp_path / "sonarr.db")
    try:
        db.execute("CREATE TABLE t (v TEXT)")
        db.execute("INSERT INTO t VALUES (NULL)")
        db.commit()
        db.close()
        db = retype(tmp_path / "sonarr.db", "t", "CREATE TABLE t (v TEXT NOT NULL)")
        assert sqlite_snapshot.quick_check(db) == ["NULL value in t.v"]
    finally:
        db.close()


def test_type_notes_cannot_use_up_the_rows_quick_check_returns(tmp_path, monkeypatch):
    monkeypatch.setattr(sqlite_snapshot, "_MAX_ROWS", 5)
    db = with_type_notes(tmp_path / "sonarr.db", rows=10)
    try:
        assert sqlite_snapshot.quick_check(db) == ["over 5 type notes, so the rest wasn't checked"]
    finally:
        db.close()


@pytest.fixture
def local_disk(monkeypatch):
    """The test's folder as on a local disk, as a bind-mounted data folder
    is: where the tests run, /tmp can be an overlay or tmpfs."""
    monkeypatch.setattr(sqlite_snapshot, "filesystem_type", lambda path: "ext4")


def test_held_open_tells_a_database_in_use_and_never_drops_this_process_locks(tmp_path, local_disk):
    """#301: a moved app keeps its old database, which nothing holds open.
    The question is asked in a child process: closing any descriptor of the
    file here would drop this process's own SQLite locks on it (POSIX)."""
    path = tmp_path / "db.sqlite3"
    db = sqlite3.connect(path)
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("CREATE TABLE t (x)")
    db.commit()
    db.execute("SELECT * FROM t").fetchall()
    assert sqlite_snapshot.held_open(str(path)) is True
    assert sqlite_snapshot.held_open(str(path)) is True  # this process's lock is still there
    db.close()  # the last connection: SQLite removes the -shm
    assert sqlite_snapshot.held_open(str(path)) is False
    (tmp_path / "db.sqlite3-shm").write_bytes(b"\0" * 32768)  # as a stopped or moved app leaves it
    assert sqlite_snapshot.held_open(str(path)) is False
    rollback = sqlite3.connect(tmp_path / "rollback.sqlite3")
    rollback.execute("CREATE TABLE t (x)")
    rollback.commit()
    assert sqlite_snapshot.held_open(str(tmp_path / "rollback.sqlite3")) is None  # no sign outside WAL mode
    rollback.close()


def test_the_filesystem_type_is_the_longest_mount_holding_the_path(tmp_path, monkeypatch):
    mountinfo = tmp_path / "mountinfo"
    mountinfo.write_text("\n".join([
        "40 21 0:50 / /mnt/user rw shared:20 - fuse.shfs shfs rw",
        "41 21 0:51 / /mnt/nas rw master:3 shared:4 - nfs4 nas:/export rw",
        "42 21 0:52 / /mnt/my\\040disk rw - xfs /dev/sdb1 rw",
        "21 1 0:36 / / rw,noatime - btrfs /dev/nvme0n1p2 rw",  # listed last: the longest mount wins, not the last
    ]) + "\n")
    monkeypatch.setattr(sqlite_snapshot, "_MOUNTINFO", str(mountinfo))
    monkeypatch.setattr(sqlite_snapshot.os.path, "realpath", lambda path: path)
    assert sqlite_snapshot.filesystem_type("/mnt/user/appdata/vaultwarden/db.sqlite3") == "fuse.shfs"
    assert sqlite_snapshot.filesystem_type("/mnt/nas/vw/db.sqlite3") == "nfs4"
    assert sqlite_snapshot.filesystem_type("/mnt/my disk/vw/db.sqlite3") == "xfs"
    assert sqlite_snapshot.filesystem_type("/mnt/username/db.sqlite3") == "btrfs"  # not under /mnt/user
    assert not sqlite_snapshot.shares_locks("/mnt/user/appdata/vaultwarden/db.sqlite3")
    monkeypatch.setattr(sqlite_snapshot, "filesystem_type", lambda path: "vboxsf")  # #301's third review
    assert not sqlite_snapshot.shares_locks("/media/sf_vaultwarden/db.sqlite3")
    monkeypatch.undo()
    monkeypatch.setattr(sqlite_snapshot, "_MOUNTINFO", str(mountinfo))
    monkeypatch.setattr(sqlite_snapshot.os.path, "realpath", lambda path: path)
    assert not sqlite_snapshot.shares_locks("/mnt/nas/vw/db.sqlite3")
    assert sqlite_snapshot.shares_locks("/mnt/my disk/vw/db.sqlite3")


def test_held_open_cant_tell_on_a_share_or_through_a_fifo(tmp_path, monkeypatch, local_disk):
    """#301's review: through a FUSE or network mount another path's lock
    isn't seen; a FIFO in place of the -shm mustn't hold the check up."""
    path = tmp_path / "db.sqlite3"
    db = sqlite3.connect(path)
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("CREATE TABLE t (x)")
    db.commit()
    db.close()
    os.mkfifo(tmp_path / "db.sqlite3-shm")
    started = time.monotonic()
    assert sqlite_snapshot.held_open(str(path)) is None
    assert time.monotonic() - started < sqlite_snapshot._HELD_OPEN_TIMEOUT_S / 3
    os.remove(tmp_path / "db.sqlite3-shm")
    monkeypatch.setattr(sqlite_snapshot, "filesystem_type", lambda p: "fuse.shfs")
    assert sqlite_snapshot.held_open(str(path)) is None


def test_a_lock_seen_on_a_share_still_shows_the_database_open(tmp_path, monkeypatch):
    """#301's review: a seen lock proves the file is open on any filesystem;
    only a free one can't be trusted on a share (Unraid's /mnt/user: a lock
    taken through it sits on the share's own inode)."""
    monkeypatch.setattr(sqlite_snapshot, "filesystem_type", lambda p: "fuse.shfs")
    path = tmp_path / "db.sqlite3"
    db = sqlite3.connect(path)
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("CREATE TABLE t (x)")
    db.commit()
    db.execute("SELECT * FROM t").fetchall()
    try:
        assert sqlite_snapshot.held_open(str(path)) is True
    finally:
        db.close()


# folder_files() (#292) -------------------------------------------------------

class CopyFailed(RuntimeError):
    pass


def _database(path, wal, value="marker"):
    db = sqlite3.connect(path)
    if wal:
        db.execute("PRAGMA journal_mode=WAL")
    db.execute("CREATE TABLE t (v TEXT)")
    db.execute("INSERT INTO t VALUES (?)", (value,))
    db.commit()
    return db


def _given(root, folder, work, **kwargs):
    """{relative: (bytes, mode)} of what folder_files() gives."""
    return {relative: (src.read(), mode)
            for relative, src, mode in sqlite_snapshot.folder_files(str(root), folder, str(work), "app", "App",
                                                                    CopyFailed, **kwargs)}


def test_a_folder_copy_gives_files_as_they_are_and_databases_as_checked_copies(tmp_path):
    root = tmp_path / "data"
    data = root / "plugins/_data/epg-helper"
    data.mkdir(parents=True)
    script = root / "plugins/epg-helper/run.sh"
    script.parent.mkdir(parents=True)
    script.write_text("#!/bin/sh\n")
    script.chmod(0o755)
    (data / "settings.json").write_text("{}")
    # Open while copied, in WAL mode: its newest row is still only in the -wal.
    live = _database(data / "cache.db", wal=True)
    live.execute("PRAGMA wal_autocheckpoint=0")
    live.execute("INSERT INTO t VALUES ('in the wal')")
    live.commit()
    assert (data / "cache.db-wal").exists() and (data / "cache.db-shm").exists()
    # Rollback-journal mode, and a name that doesn't say it's a database.
    _database(data / "store.bin", wal=False).close()
    try:
        given = _given(root, "plugins", tmp_path / "work")
    finally:
        live.close()
    assert sorted(given) == ["plugins/_data/epg-helper/cache.db", "plugins/_data/epg-helper/settings.json",
                             "plugins/_data/epg-helper/store.bin", "plugins/epg-helper/run.sh"]
    assert given["plugins/epg-helper/run.sh"] == (b"#!/bin/sh\n", 0o755)
    for name, rows in (("cache.db", [("marker",), ("in the wal",)]), ("store.bin", [("marker",)])):
        copy = tmp_path / f"copy-{name}"
        copy.write_bytes(given[f"plugins/_data/epg-helper/{name}"][0])
        assert sqlite3.connect(copy).execute("SELECT v FROM t").fetchall() == rows
    assert os.listdir(tmp_path / "work") == []  # each copy deleted once given


def test_a_folder_copy_never_follows_a_link(tmp_path, caplog):
    root = tmp_path / "data"
    (root / "logos").mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("not the app's")
    _database(outside / "other.db", wal=False).close()
    (root / "logos/a.png").write_bytes(b"png")
    (root / "logos/secret.txt").symlink_to(outside / "secret.txt")
    (root / "logos/other.db").symlink_to(outside / "other.db")
    (root / "logos/elsewhere").symlink_to(outside, target_is_directory=True)
    caplog.set_level("WARNING", logger="backuparr.apps.sqlite_snapshot")
    assert list(_given(root, "logos", tmp_path / "work")) == ["logos/a.png"]
    for name in ("elsewhere", "other.db", "secret.txt"):
        assert f"app: left out logos/{name} - it's a link, which Backuparr doesn't follow" in caplog.text
    # A folder that is itself a link gives nothing.
    (root / "scripts").symlink_to(outside, target_is_directory=True)
    assert _given(root, "scripts", tmp_path / "work") == {}


def test_a_database_swapped_for_a_link_while_its_copied_is_left_out(tmp_path, monkeypatch, caplog):
    """SQLite must hold the very file checked not to be a link: one swapped
    in between the check and SQLite opening it is caught."""
    root = tmp_path / "data"
    (root / "plugins").mkdir(parents=True)
    _database(root / "plugins/kv.db", wal=False, value="the app's").close()
    _database(tmp_path / "other.db", wal=False, value="another app's").close()
    real_connect = sqlite3.connect

    def swapped(database, *args, **kwargs):
        if "kv.db" in str(database):
            os.remove(root / "plugins/kv.db")
            os.symlink(tmp_path / "other.db", root / "plugins/kv.db")
        return real_connect(database, *args, **kwargs)
    monkeypatch.setattr(sqlite_snapshot.sqlite3, "connect", swapped)
    caplog.set_level("WARNING", logger="backuparr.apps.sqlite_snapshot")
    assert _given(root, "plugins", tmp_path / "work") == {}
    assert "app: left out plugins/kv.db - it became a link or went away while backing up" in caplog.text


def test_a_folder_copy_leaves_out_what_its_told_and_journals_only_beside_a_database(tmp_path):
    root = tmp_path / "data"
    (root / "plugins").mkdir(parents=True)
    (root / "plugins/.reload_token").write_text("")
    (root / "plugins/notes-wal").write_text("not a database's")  # no "notes" database beside it
    _database(root / "plugins/kv.db", wal=False).close()
    (root / "plugins/kv.db-journal").write_bytes(b"")  # left after a commit (journal_mode=TRUNCATE)
    given = _given(root, "plugins", tmp_path / "work", leave_out=lambda relative: relative == "plugins/.reload_token")
    assert sorted(given) == ["plugins/kv.db", "plugins/notes-wal"]


def test_a_folder_copy_gives_a_database_as_it_is_when_told_its_journals_too(tmp_path):
    """#290: a Navidrome plugin's storage folder, where a damaged database mustn't stop the backup."""
    root = tmp_path / "data"
    (root / "plugins/x/storage").mkdir(parents=True)
    (root / "plugins/x/storage/own.db").write_bytes(sqlite_snapshot.HEADER + b"damaged")
    (root / "plugins/x/storage/own.db-wal").write_bytes(b"its log")
    _database(root / "plugins/x/kv.db", wal=False).close()
    (root / "plugins/x/kv.db-journal").write_bytes(b"")
    given = _given(root, "plugins", tmp_path / "work", as_is=lambda relative: "/storage/" in relative)
    assert sorted(given) == ["plugins/x/kv.db", "plugins/x/storage/own.db", "plugins/x/storage/own.db-wal"]
    assert given["plugins/x/storage/own.db"][0] == sqlite_snapshot.HEADER + b"damaged"


def test_a_folder_left_out_is_never_opened(tmp_path):
    root = tmp_path / "data"
    (root / "artwork/hashed/aa").mkdir(parents=True)
    (root / "artwork/artist").mkdir()
    (root / "artwork/artist/a.png").write_bytes(b"png")
    (root / "artwork/hashed/aa/b").write_bytes(b"cache")
    (root / "artwork/hashed").chmod(0)  # listing it would stop the copy
    try:
        assert list(_given(root, "artwork", tmp_path / "work",
                           leave_out_folder=lambda relative: relative == "artwork/hashed")) == ["artwork/artist/a.png"]
    finally:
        (root / "artwork/hashed").chmod(0o755)


def test_a_single_databases_copy_says_its_mode_and_never_follows_a_link(tmp_path):
    root = tmp_path / "data"
    root.mkdir()
    _database(root / "app.db", wal=True).close()
    (root / "app.db").chmod(0o640)
    (root / "link.db").symlink_to(root / "app.db")
    dest = str(tmp_path / "copy.db")
    assert sqlite_snapshot.copy_database(str(root), "app.db", dest, "app", CopyFailed) == 0o640
    assert _rows(dest) == [("marker",)]
    assert sqlite_snapshot.copy_database(str(root), "link.db", dest, "app", CopyFailed) is None
    assert sqlite_snapshot.copy_database(str(root), "gone.db", dest, "app", CopyFailed) is None


@pytest.mark.parametrize("answers, nothing", [([False, False, False], True), ([False, True], False),
                                              ([False, None], False), ([None], False)])
def test_nothing_holds_a_database_only_when_every_look_says_so(monkeypatch, answers, nothing):
    looks = iter(answers)
    monkeypatch.setattr(sqlite_snapshot, "HELD_WAIT_S", 0)
    monkeypatch.setattr(sqlite_snapshot, "held_open", lambda path: next(looks))
    assert sqlite_snapshot.nothing_holds("app.db") is nothing
    assert list(looks) == []


def test_reading_the_mode_leaves_a_running_backups_lock_alone(tmp_path):
    """#290's review: closing any descriptor of a file drops every lock this
    process holds on it, SQLite's too, and Test connection can run during a
    backup."""
    _database(tmp_path / "app.db", wal=True).close()
    reader = sqlite3.connect(tmp_path / "app.db", isolation_level=None)
    reader.execute("BEGIN")
    reader.execute("SELECT * FROM t").fetchall()
    inode = os.stat(tmp_path / "app.db").st_ino

    def locks():
        with open("/proc/locks", encoding="utf-8") as f:
            return [line for line in f if f":{inode} " in line and f" {os.getpid()} " in line]
    try:
        if not locks():
            pytest.skip("this system doesn't show the lock")
        assert sqlite_snapshot.in_wal_mode(str(tmp_path), "app.db") is True
        assert locks()
    finally:
        reader.close()


def test_a_mode_that_cant_be_read_is_an_error_not_an_answer(tmp_path, monkeypatch):
    _database(tmp_path / "app.db", wal=True).close()
    if os.geteuid() != 0:
        (tmp_path / "app.db").chmod(0)
        with pytest.raises(PermissionError):
            sqlite_snapshot.in_wal_mode(str(tmp_path), "app.db")
    monkeypatch.setattr(sqlite_snapshot, "_HEADER_OF", "raise SystemExit(3)")
    with pytest.raises(OSError, match="app.db couldn't be read"):
        sqlite_snapshot.in_wal_mode(str(tmp_path), "app.db")


def test_wal_mode_is_read_from_the_header(tmp_path):
    _database(tmp_path / "wal.db", wal=True).close()
    _database(tmp_path / "plain.db", wal=False).close()
    (tmp_path / "text").write_text("not a database")
    (tmp_path / "link.db").symlink_to(tmp_path / "wal.db")
    (tmp_path / "empty.db").write_bytes(b"")
    assert sqlite_snapshot.in_wal_mode(str(tmp_path), "empty.db") is None  # nor is it one that can't be read
    assert [sqlite_snapshot.in_wal_mode(str(tmp_path), name)
            for name in ("wal.db", "plain.db", "text", "link.db", "gone.db")] == [True, False, None, None, None]


def test_a_database_that_fails_the_check_stops_the_copy_naming_it(tmp_path):
    root = tmp_path / "data"
    (root / "plugins/_data/x").mkdir(parents=True)
    _database(root / "plugins/_data/x/kv.db", wal=False).close()
    db = sqlite3.connect(root / "plugins/_data/x/kv.db")
    db.execute("INSERT INTO t VALUES (NULL)")
    db.commit()
    db.close()
    retype(root / "plugins/_data/x/kv.db", "t", "CREATE TABLE t (v TEXT NOT NULL)").close()
    with pytest.raises(CopyFailed, match=r"^app: the copy of plugins/_data/x/kv.db failed SQLite's integrity check "
                                         r"\(NULL value in t.v\)$"):
        _given(root, "plugins", tmp_path / "work")
    assert os.listdir(tmp_path / "work") == []


def test_a_file_or_folder_the_copy_cant_read_stops_it_naming_it(tmp_path):
    if os.geteuid() == 0:
        pytest.skip("root reads every file")
    root = tmp_path / "data"
    (root / "plugins/x").mkdir(parents=True)
    (root / "plugins/x/a.txt").write_text("a")
    (root / "plugins/x/a.txt").chmod(0)
    try:
        with pytest.raises(CopyFailed, match=r"^app: can't read plugins/x/a.txt in .* \(Permission denied\) - run "
                                             r"Backuparr with App's PUID:PGID, or give it read access to App's files$"):
            _given(root, "plugins", tmp_path / "work")
    finally:
        (root / "plugins/x/a.txt").chmod(0o644)
    (root / "plugins/x").chmod(0)
    try:
        with pytest.raises(CopyFailed, match=r"^app: can't read plugins/x in "):
            _given(root, "plugins", tmp_path / "work")
    finally:
        (root / "plugins/x").chmod(0o755)


# restore_in_place() (#292) ---------------------------------------------------

def _rows(path):
    db = sqlite3.connect(path)
    try:
        return db.execute("SELECT v FROM t ORDER BY v").fetchall()
    finally:
        db.close()


@pytest.fixture
def held(tmp_path):
    """A plugin's database in WAL, held open with a row only in its -wal,
    and a backup's copy without it."""
    root = tmp_path / "data"
    (root / "plugins/_data/x").mkdir(parents=True)
    live = _database(root / "plugins/_data/x/kv.db", wal=True, value="in the backup")
    backup = tmp_path / "backup.db"
    live.execute("VACUUM INTO ?", (str(backup),))
    live.execute("PRAGMA wal_autocheckpoint=0")
    live.execute("INSERT INTO t VALUES ('added since')")
    live.commit()
    assert (root / "plugins/_data/x/kv.db-wal").stat().st_size > 0
    yield root, backup, live
    live.close()


def test_a_database_held_open_is_restored_through_sqlite_not_over_its_wal(held):
    root, backup, live = held
    assert sqlite_snapshot.restore_in_place(str(backup), str(root), "plugins/_data/x/kv.db", CopyFailed, "app") is True
    assert _rows(root / "plugins/_data/x/kv.db") == [("in the backup",)]
    # The app that holds it open sees the restored database too.
    assert live.execute("SELECT v FROM t").fetchall() == [("in the backup",)]


def test_a_database_written_as_a_plain_file_would_get_its_old_wal_back(held):
    """Why restore_in_place() exists: the -wal the app has open is replayed
    over a database written as a file."""
    root, backup, _live = held
    (root / "plugins/_data/x/kv.db").write_bytes(backup.read_bytes())
    assert ("added since",) in _rows(root / "plugins/_data/x/kv.db")


def test_restore_in_place_leaves_other_files_to_the_caller(tmp_path):
    root = tmp_path / "data"
    (root / "plugins").mkdir(parents=True)
    backup = tmp_path / "backup.db"
    _database(backup, wal=False).close()
    assert sqlite_snapshot.restore_in_place(str(backup), str(root), "plugins/new.db", CopyFailed, "app") is False
    assert sqlite_snapshot.restore_in_place(str(backup), str(root), "missing/new.db", CopyFailed, "app") is False
    (root / "plugins/notes.db").write_text("not a database")
    assert sqlite_snapshot.restore_in_place(str(backup), str(root), "plugins/notes.db", CopyFailed, "app") is False
    assert (root / "plugins/notes.db").read_text() == "not a database"


def test_restore_in_place_never_writes_through_a_link(tmp_path, monkeypatch):
    root = tmp_path / "data"
    (root / "plugins").mkdir(parents=True)
    backup = tmp_path / "backup.db"
    _database(backup, wal=False, value="the backup's").close()
    _database(tmp_path / "other.db", wal=False, value="another app's").close()
    (root / "plugins/kv.db").symlink_to(tmp_path / "other.db")
    with pytest.raises(CopyFailed, match="plugins/kv.db in .* is a link - Backuparr won't write through it"):
        sqlite_snapshot.restore_in_place(str(backup), str(root), "plugins/kv.db", CopyFailed, "app")
    # Swapped for a link between the check and SQLite opening it.
    (root / "plugins/kv.db").unlink()
    _database(root / "plugins/kv.db", wal=False, value="the app's").close()
    real_connect = sqlite3.connect

    def swapped(database, *args, **kwargs):
        if str(database).endswith("/kv.db"):
            os.remove(root / "plugins/kv.db")
            os.symlink(tmp_path / "other.db", root / "plugins/kv.db")
        return real_connect(database, *args, **kwargs)
    monkeypatch.setattr(sqlite_snapshot.sqlite3, "connect", swapped)
    with pytest.raises(CopyFailed, match="is a link - Backuparr won't write through it"):
        sqlite_snapshot.restore_in_place(str(backup), str(root), "plugins/kv.db", CopyFailed, "app")
    monkeypatch.setattr(sqlite_snapshot.sqlite3, "connect", real_connect)
    assert _rows(tmp_path / "other.db") == [("another app's",)]


def _unlocked_reads_change_the_database(monkeypatch, path, times):
    """The first `times` reads without locks of path see the app write to it
    meanwhile, as a plugin opening it to write would."""
    real_connect = sqlite3.connect
    seen = []

    def connect(database, *args, **kwargs):
        connection = real_connect(database, *args, **kwargs)
        if "immutable=1" in str(database) and len(seen) < times:
            seen.append(1)
            writer = real_connect(path)
            writer.execute("INSERT INTO t VALUES (?)", (f"written during copy {len(seen)}",))
            writer.commit()
            writer.close()  # checkpoints into the database and removes its -wal
        return connection
    monkeypatch.setattr(sqlite_snapshot.sqlite3, "connect", connect)
    return seen


def test_a_database_read_without_locks_is_copied_again_if_it_changed(tmp_path, monkeypatch, caplog):
    """In WAL mode with no -wal, it's read without SQLite's locks (#292's
    review): a copy only counts if the database is as it was afterwards."""
    root = tmp_path / "data"
    (root / "plugins").mkdir(parents=True)
    _database(root / "plugins/kv.db", wal=True).close()
    assert not (root / "plugins/kv.db-wal").exists()
    seen = _unlocked_reads_change_the_database(monkeypatch, root / "plugins/kv.db", times=1)
    caplog.set_level("INFO", logger="backuparr.apps.sqlite_snapshot")
    given = _given(root, "plugins", tmp_path / "work")
    copy = tmp_path / "copy.db"
    copy.write_bytes(given["plugins/kv.db"][0])
    assert len(seen) == 1 and _rows(copy) == [("marker",), ("written during copy 1",)]
    assert "app: plugins/kv.db changed while it was copied - copying it again" in caplog.text


def test_a_database_that_keeps_changing_stops_the_copy(tmp_path, monkeypatch):
    root = tmp_path / "data"
    (root / "plugins").mkdir(parents=True)
    _database(root / "plugins/kv.db", wal=True).close()
    _unlocked_reads_change_the_database(monkeypatch, root / "plugins/kv.db", times=99)
    with pytest.raises(CopyFailed, match=r"^app: plugins/kv.db kept changing while it was copied, 3 times - back up "
                                         r"again$"):
        _given(root, "plugins", tmp_path / "work")


def test_a_held_database_whose_lock_isnt_seen_from_here_is_refused(held, monkeypatch):
    """Its -wal shows it's open, but Backuparr can't see the app's lock (an
    Unraid path mix, #292's review): SQLite's locks can't keep it safe."""
    root, backup, live = held
    asked = []
    monkeypatch.setattr(sqlite_snapshot, "held_open", lambda path: asked.append(path) or None)
    with pytest.raises(CopyFailed, match=r"^app: plugins/_data/x/kv.db may be open in the app \(it has a -wal\), and "
                                         r"Backuparr can't see a lock on it from here .* copy it from the backup by hand "
                                         r"with the app stopped$"):
        sqlite_snapshot.restore_in_place(str(backup), str(root), "plugins/_data/x/kv.db", CopyFailed, "app")
    assert asked == [str(root / "plugins/_data/x/kv.db")]
    assert ("added since",) in _rows(root / "plugins/_data/x/kv.db")  # left as it was


def test_a_database_nothing_holds_open_is_restored_without_asking(tmp_path, monkeypatch):
    root = tmp_path / "data"
    (root / "plugins").mkdir(parents=True)
    _database(root / "plugins/kv.db", wal=True, value="old").close()
    backup = tmp_path / "backup.db"
    _database(backup, wal=False, value="restored").close()
    monkeypatch.setattr(sqlite_snapshot, "held_open", lambda path: pytest.fail("asked with no -wal"))
    assert sqlite_snapshot.restore_in_place(str(backup), str(root), "plugins/kv.db", CopyFailed, "app") is True
    assert _rows(root / "plugins/kv.db") == [("restored",)]


def _writes_that_ignore_the_lock(monkeypatch, path, times):
    """The first `times` copies of the rollback-journal database at path see
    it written meanwhile, as an app whose locks aren't seen from Backuparr's
    path (an Unraid path mix) could: its file changes under the SHARED lock."""
    real_connect = sqlite3.connect
    seen = []

    def connect(database, *args, **kwargs):
        if str(database).endswith("sqlite-copy") and len(seen) < times:
            seen.append(1)
            info = os.stat(path)
            os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns + 1_000_000_000))
        return real_connect(database, *args, **kwargs)
    monkeypatch.setattr(sqlite_snapshot.sqlite3, "connect", connect)
    return seen


def test_a_rollback_journal_database_changed_under_the_lock_is_copied_again(tmp_path, monkeypatch, caplog):
    root = tmp_path / "data"
    (root / "plugins").mkdir(parents=True)
    _database(root / "plugins/kv.db", wal=False).close()
    seen = _writes_that_ignore_the_lock(monkeypatch, root / "plugins/kv.db", times=1)
    caplog.set_level("INFO", logger="backuparr.apps.sqlite_snapshot")
    assert list(_given(root, "plugins", tmp_path / "work")) == ["plugins/kv.db"]
    assert len(seen) == 1 and "app: plugins/kv.db changed while it was copied - copying it again" in caplog.text
    seen.clear()
    _writes_that_ignore_the_lock(monkeypatch, root / "plugins/kv.db", times=99)
    with pytest.raises(CopyFailed, match="kept changing while it was copied, 3 times"):
        _given(root, "plugins", tmp_path / "work")


def test_a_rollback_journal_database_is_read_under_its_shared_lock(tmp_path):
    """The lock is taken before the copy and held to its end: a writer
    waits, so the copy can't be torn when the locks are seen."""
    root = tmp_path / "data"
    (root / "plugins").mkdir(parents=True)
    _database(root / "plugins/kv.db", wal=False).close()
    given = _given(root, "plugins", tmp_path / "work")
    copy = tmp_path / "copy.db"
    copy.write_bytes(given["plugins/kv.db"][0])
    assert _rows(copy) == [("marker",)]


def test_a_folder_copy_skips_sockets_and_pipes_and_can_be_of_the_whole_folder(tmp_path, monkeypatch, caplog):
    """#338: a socket in a plugin's folder stopped Dispatcharr's and Navidrome's backups too."""
    import socket
    root = tmp_path / "data"
    (root / "plugins" / "empty").mkdir(parents=True)
    (root / "plugins" / "x.py").write_text("x")
    (root / "top").write_text("x")
    os.mkfifo(root / "plugins" / "pipe")
    monkeypatch.chdir(root / "plugins")  # a socket's path has to be short
    with socket.socket(socket.AF_UNIX) as listening:
        listening.bind("s")
        caplog.set_level("INFO", logger="backuparr.apps.sqlite_snapshot")
        assert list(_given(root, "plugins", tmp_path / "work")) == ["plugins/x.py"]
        folders = []
        assert list(_given(root, "", tmp_path / "work", on_folder=folders.append)) == ["top", "plugins/x.py"]
    assert folders == ["plugins", "plugins/empty"]
    assert "app: skipped plugins/s - it's a socket, pipe or device" in caplog.text and "skipped plugins/pipe" in caplog.text


def test_a_databases_copy_has_its_time(tmp_path):
    root = tmp_path / "data"
    root.mkdir()
    _database(root / "app.db", wal=True).close()
    os.utime(root / "app.db", (1_600_000_001, 1_600_000_001))
    sqlite_snapshot.copy_database(str(root), "app.db", str(tmp_path / "copy.db"), "app", CopyFailed)
    assert os.stat(tmp_path / "copy.db").st_mtime == 1_600_000_001


def test_a_schema_only_the_app_can_read_is_an_error_unless_told(tmp_path):
    root = tmp_path / "data"
    root.mkdir()
    db = sqlite3.connect(root / "app.db")
    db.create_collation("theirs", lambda a, b: 0)
    db.execute("CREATE TABLE t (v TEXT COLLATE theirs)")
    db.execute("CREATE INDEX i ON t (v)")
    db.commit()
    db.close()
    dest = str(tmp_path / "copy.db")
    with pytest.raises(CopyFailed, match="no such collation sequence"):
        sqlite_snapshot.copy_database(str(root), "app.db", dest, "app", CopyFailed)
    assert sqlite_snapshot.copy_database(str(root), "app.db", dest, "app", CopyFailed, any_app=True) == 0o644


# ---- where the app's locks can't be seen (#338) ---------------------------------

@pytest.fixture
def on_a_share(monkeypatch, tmp_path):
    """The app's folder is where another computer can write to it. SQLite may
    only open the copy there: it would empty a -shm it thinks nobody uses."""
    monkeypatch.setattr(sqlite_snapshot, "may_be_shared", lambda path: True)
    monkeypatch.setattr(sqlite_snapshot, "BUSY_WAIT_S", 0)
    real, copy = sqlite3.connect, str(tmp_path / "copy.db")

    def connect(path, *args, **kwargs):
        assert str(path) == copy, f"SQLite opened {path}"
        return real(path, *args, **kwargs)
    monkeypatch.setattr(sqlite_snapshot.sqlite3, "connect", connect)
    return real, copy


def _copy_any(root, copy):
    return sqlite_snapshot.copy_database(str(root), "app.db", copy, "app", CopyFailed, any_app=True)


@pytest.mark.parametrize("wal", [True, False])
def test_on_a_share_the_apps_own_files_are_only_read(tmp_path, on_a_share, wal):
    connect, copy = on_a_share
    root = tmp_path / "data"
    root.mkdir()
    db = connect(root / "app.db")
    db.execute(f"PRAGMA journal_mode={'WAL' if wal else 'DELETE'}")
    db.execute("CREATE TABLE t (v TEXT)")
    db.execute("INSERT INTO t VALUES ('marker')")
    db.commit()  # with WAL, in the -wal alone, and the app has it open
    was = {p.name: (p.read_bytes(), p.stat().st_mtime_ns, p.stat().st_ino) for p in root.iterdir()}
    assert ("app.db-shm" in was) is wal
    assert _copy_any(root, copy) == 0o644
    assert {p.name: (p.read_bytes(), p.stat().st_mtime_ns, p.stat().st_ino) for p in root.iterdir()} == was
    assert not os.path.exists(f"{copy}-wal") and connect(copy).execute("SELECT v FROM t").fetchall() == [("marker",)]
    db.execute("INSERT INTO t VALUES ('goes on')")
    db.close()


def test_on_a_share_a_change_the_app_didnt_finish_isnt_in_the_copy(tmp_path, on_a_share):
    connect, copy = on_a_share
    root = tmp_path / "data"
    root.mkdir()
    db = connect(root / "app.db", isolation_level=None)
    db.execute("CREATE TABLE t (v TEXT)")
    db.executemany("INSERT INTO t VALUES (?)", (("old" * 1000,) for _ in range(50)))
    db.execute("PRAGMA cache_size=1")  # so half of it is in the database already
    db.execute("BEGIN")
    db.execute("UPDATE t SET v = ?", ("new" * 1000,))
    assert (root / "app.db-journal").stat().st_size
    assert _copy_any(root, copy) == 0o644
    assert set(connect(copy).execute("SELECT v FROM t")) == {("old" * 1000,)}
    db.close()


@pytest.mark.parametrize("name", ["app.db", "app.db-wal"])
@pytest.mark.parametrize("changes, copied", [(1, True), (4, True), (5, False)])
def test_on_a_share_a_write_meanwhile_means_another_copy(tmp_path, on_a_share, monkeypatch, name, changes, copied):
    connect, copy = on_a_share
    root = tmp_path / "data"
    root.mkdir()
    db = connect(root / "app.db")
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("CREATE TABLE t (v TEXT)")
    db.commit()
    real, copies = sqlite_snapshot.shutil.copyfileobj, []

    def copying(src, dst, *args):
        real(src, dst, *args)
        if dst.name == copy:
            copies.append(1)
            if len(copies) <= changes:
                os.utime(root / name, ns=(0, len(copies)))  # as a write by the server shows
    monkeypatch.setattr(sqlite_snapshot.shutil, "copyfileobj", copying)
    if copied:
        assert _copy_any(root, copy) == 0o644
    else:
        with pytest.raises(CopyFailed, match="app.db kept changing while it was copied, 5 times"):
            _copy_any(root, copy)
    db.close()


def test_on_a_share_a_journal_thats_a_link_is_never_followed(tmp_path, on_a_share):
    connect, copy = on_a_share
    root = tmp_path / "data"
    root.mkdir()
    db = connect(root / "app.db")
    db.execute("CREATE TABLE t (v TEXT)")
    db.close()
    (tmp_path / "secret").write_text("Backuparr's")
    (root / "app.db-wal").symlink_to(tmp_path / "secret")
    with pytest.raises(CopyFailed, match="app.db-wal beside it is a link"):
        _copy_any(root, copy)
    assert not os.path.exists(f"{copy}-wal")


def test_which_locks_can_be_relied_on(tmp_path, monkeypatch):
    kinds = {"ext4": False, "btrfs": False, "tmpfs": False, "overlay": False, "fuse.shfs": False, "fuse.mergerfs": False,
             "cifs": True, "smb3": True, "nfs4": True, "9p": True, "fuse.sshfs": True, None: True}
    for kind, shared in kinds.items():
        monkeypatch.setattr(sqlite_snapshot, "filesystem_type", lambda path, kind=kind: kind)
        assert sqlite_snapshot.may_be_shared("x") is shared, kind
        for held in (True, False, None):
            monkeypatch.setattr(sqlite_snapshot, "held_open", lambda path, held=held: held)
            assert sqlite_snapshot._locks_seen("x", True) is (not shared and held is True)
            assert sqlite_snapshot._locks_seen("x", False) is (not shared)


def test_on_a_share_a_change_to_two_databases_at_once_isnt_guessed_at(tmp_path, on_a_share):
    """Its journal ends with the path of another file, which says whether it was finished."""
    connect, copy = on_a_share
    root = tmp_path / "data"
    root.mkdir()
    db = connect(root / "app.db", isolation_level=None)
    db.execute("CREATE TABLE t (v TEXT)")
    db.executemany("INSERT INTO t VALUES (?)", (("old" * 1000,) for _ in range(50)))
    db.execute("PRAGMA cache_size=1")
    db.execute("BEGIN")
    db.execute("UPDATE t SET v = ?", ("new" * 1000,))
    name = b"/data/app.db-mj0123AB9CD"  # the app's own path, in its container
    with open(root / "app.db-journal", "ab") as f:
        f.write(b"\x00\x04\x00\x01" + name + len(name).to_bytes(4) + sum(name).to_bytes(4) + sqlite_snapshot._JOURNAL_HEADERS[-1])
    with pytest.raises(CopyFailed, match="kept changing"):
        _copy_any(root, copy)
    os.truncate(root / "app.db-journal", 5)  # nor does one too short to say
    assert sqlite_snapshot._of_several(str(root / "app.db-journal")) is False
    db.close()


def test_a_change_finished_between_two_looks_isnt_missed(tmp_path, monkeypatch):
    """An app writes its journal, the database, then deletes the journal. Copied halfway, a look at the database first and
    the journal after would find neither changed: the one before the change ended, the other after it."""
    path = tmp_path / "app.db"
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE t(a)")
    db.execute("INSERT INTO t VALUES('half')")
    db.commit()
    db.close()
    looks, real = [], mounted.as_it_is

    def as_it_is(name, folder=None):
        looks.append(name)
        try:
            return real(name, folder)
        finally:
            if len(looks) == 7:  # the first question after the copy: the app finishes its change just after it
                with sqlite3.connect(path) as app:
                    app.execute("UPDATE t SET a = 'whole'")
                app.close()
    monkeypatch.setattr(mounted, "as_it_is", as_it_is)
    monkeypatch.setattr(sqlite_snapshot, "may_be_shared", lambda path: True)
    monkeypatch.setattr(sqlite_snapshot, "BUSY_WAIT_S", 0)
    assert sqlite_snapshot.copy_database(str(tmp_path), "app.db", str(tmp_path / "copy"), "x", ValueError, any_app=True)
    copy = sqlite3.connect(tmp_path / "copy")
    assert copy.execute("SELECT a FROM t").fetchall() == [("whole",)]
    copy.close()


def test_a_database_that_goes_as_its_copied_isnt_an_empty_one(tmp_path, monkeypatch):
    path = tmp_path / "app.db"
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE t(a)")
    db.close()

    def as_it_is(name, folder=None):
        raise FileNotFoundError(2, "No such file or directory", name)
    monkeypatch.setattr(mounted, "as_it_is", as_it_is)
    monkeypatch.setattr(sqlite_snapshot, "may_be_shared", lambda path: True)
    assert sqlite_snapshot.copy_database(str(tmp_path), "app.db", str(tmp_path / "copy"), "x", ValueError, any_app=True) is None


@pytest.mark.parametrize("any_app", [False, True])
def test_a_folder_copy_fails_when_the_whole_folder_goes_away(tmp_path, any_app):
    """A share unmounted halfway: Dispatcharr's and Navidrome's too."""
    root = tmp_path / "data"
    (root / "plugins").mkdir(parents=True)
    for name in ("a", "b", "c"):
        (root / "plugins" / name).write_text(name)
    files = sqlite_snapshot.folder_files(str(root), "plugins", str(tmp_path / "work"), "app", "App", CopyFailed, any_app=any_app)
    assert next(files)[0] == "plugins/a"
    root.rename(tmp_path / "elsewhere")
    with pytest.raises(CopyFailed, match="data went away, or was emptied, while it was copied"):
        list(files)


def test_a_folder_copy_of_nothing_is_nothing(tmp_path):
    for root, folder in ((tmp_path / "none", "plugins"), (tmp_path, "plugins")):
        assert not list(sqlite_snapshot.folder_files(str(root), folder, str(tmp_path / "work"), "app", "App", CopyFailed))


def _plugins(tmp_path, *names):
    root = tmp_path / "data"
    (root / "plugins").mkdir(parents=True)
    for name in names:
        (root / "plugins" / name).write_text(name)
    return root, sqlite_snapshot.folder_files(str(root), "plugins", str(tmp_path / "work"), "app", "App", CopyFailed)


def test_a_folder_that_cant_be_opened_at_first_isnt_copied_unwatched(tmp_path, monkeypatch):
    root, files = _plugins(tmp_path, "a")
    real = os.open

    def once(path, *args, **kwargs):
        if path == str(root):
            raise OSError(errno.ESTALE, os.strerror(errno.ESTALE), path)
        return real(path, *args, **kwargs)
    monkeypatch.setattr(os, "open", once)
    with pytest.raises(OSError, match="Stale"):
        list(files)


def test_a_folder_replaced_on_its_server_is_still_there(tmp_path, monkeypatch):
    """NFS: what's open of the old one is stale, but its path leads to the new one."""
    root, files = _plugins(tmp_path, "a", "b")
    assert next(files)[0] == "plugins/a"
    real, old = os.fstat, os.stat(root).st_ino
    root.rename(tmp_path / "old")
    (root / "plugins").mkdir(parents=True)

    def stale(fd):
        info = real(fd)
        if info.st_ino == old:
            raise OSError(errno.ESTALE, os.strerror(errno.ESTALE))
        return info
    monkeypatch.setattr(os, "fstat", stale)
    assert list(files) == []


def test_a_folder_its_app_empties_for_a_moment_is_still_there(tmp_path, monkeypatch):
    root = tmp_path / "exports"
    root.mkdir()
    (root / "old.zip").write_text("old")
    files = sqlite_snapshot.folder_files(str(root), "", str(tmp_path / "work"), "app", "App", CopyFailed)
    assert next(files)[0] == "old.zip"
    (root / "old.zip").unlink()
    monkeypatch.setattr(sqlite_snapshot.time, "sleep", lambda seconds: (root / "new.zip").write_text("new"))
    assert list(files) == []
