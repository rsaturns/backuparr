"""Snapshots of a database in a folder whose name means something in a URI,
and the quick check that every SQLite database Backuparr copies goes through."""
import os
import sqlite3
import time

import pytest

from apps import sqlite_snapshot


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
