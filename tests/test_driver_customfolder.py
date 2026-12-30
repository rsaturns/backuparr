"""Custom folder (#338): any one mounted folder, backed up and restored whole."""
import errno
import logging
import os
import re
import socket
import sqlite3
import stat
import subprocess
import sys
import time
import zipfile

import pytest

from apps import customfolder, mounted, sqlite_snapshot
from apps.customfolder import CustomFolderApp, CustomFolderError, leave_out_paths
from backups import archive_check, backup, manifest, restore_actions, restore_version
from conftest import load_webui, record_made
from core import config_store

OLD = 1_600_000_001  # an odd second: zip's own times are in steps of two


@pytest.fixture
def folder(tmp_path):
    """An app's folder: settings, a private key, a script, a read-only file,
    an empty folder and a SQLite database."""
    root = tmp_path / "app"
    for name, data, mode in (("config.yml", b"port: 80\n", 0o644), ("secret.key", b"k" * 32, 0o600),
                             ("run.sh", b"#!/bin/sh\n", 0o755), ("data/deep/Grüße 日本.txt", b"hi", 0o644),
                             ("data/object", b"git", 0o444), ("cache/big", b"c" * 5000, 0o644)):
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        path.chmod(mode)
        os.utime(path, (OLD, OLD))
    (root / "empty").mkdir(mode=0o750)
    os.utime(root / "empty", (OLD, OLD))
    database(root / "data" / "app.db").close()
    return root


def database(path, wal=True, rows=(42,)):
    db = sqlite3.connect(path)
    if wal:
        db.execute("PRAGMA journal_mode=WAL")
    db.execute("CREATE TABLE t(a)")
    db.executemany("INSERT INTO t VALUES(?)", ((row,) for row in rows))
    db.commit()
    return db


def rows(path):
    db = sqlite3.connect(path)
    try:
        return [row[0] for row in db.execute("SELECT a FROM t")]
    finally:
        db.close()


def make(folder, tmp_path, name="made", **settings):
    """A backup of folder, checked as one is before it's uploaded."""
    path = CustomFolderApp(str(folder), **settings).backup(str(tmp_path / name))
    archive_check._check("customfolder", path)
    return path


def names(path):
    with zipfile.ZipFile(path) as archive:
        return set(archive.namelist())


def restore(path, folder, **settings):
    return CustomFolderApp(str(folder), **settings).restore_from_file(path)


def refusal(act):
    with pytest.raises(CustomFolderError) as exc:
        act()
    return str(exc.value)


# ---- what's in a backup ---------------------------------------------------------

def test_a_backup_and_restore_bring_the_whole_folder_back(folder, tmp_path):
    made = make(folder, tmp_path)
    assert names(made) == {"cache/", "cache/big", "config.yml", "data/", "data/app.db", "data/deep/",
                           "data/deep/Grüße 日本.txt", "data/object", "empty/", "run.sh", "secret.key"}
    new = tmp_path / "new"
    new.mkdir()
    assert restore(made, new) == {"files": 7, "kept": 0, "new_owner": None}
    for name in ("config.yml", "secret.key", "run.sh", "data/deep/Grüße 日本.txt", "data/object"):
        was, now = os.stat(folder / name), os.stat(new / name)
        assert (new / name).read_bytes() == (folder / name).read_bytes()
        assert stat.S_IMODE(now.st_mode) == stat.S_IMODE(was.st_mode), name
        assert now.st_mtime == OLD, name
    assert rows(new / "data" / "app.db") == [42]
    empty = os.stat(new / "empty")
    assert stat.S_IMODE(empty.st_mode) == 0o750 and empty.st_mtime == OLD


def test_unzip_puts_the_times_back_too(folder, tmp_path):
    """A backup downloaded from History and unzipped by hand, in another time zone."""
    made = make(folder, tmp_path)
    try:
        about = subprocess.run(["unzip", "-v"], capture_output=True, text=True).stdout
    except FileNotFoundError:
        about = ""
    if "Info-ZIP" not in about:  # Alpine's own knows only zip's local time
        pytest.skip("no Info-ZIP unzip here")
    subprocess.run(["unzip", "-q", made, "-d", str(tmp_path / "by-hand")], check=True, env={**os.environ, "TZ": "Asia/Tokyo"})
    assert os.stat(tmp_path / "by-hand" / "config.yml").st_mtime == OLD


def test_a_database_is_copied_while_the_app_writes_to_it(folder, tmp_path):
    db = sqlite3.connect(folder / "data" / "app.db")
    db.execute("INSERT INTO t VALUES(43)")
    db.commit()  # in the -wal only
    assert (folder / "data" / "app.db-wal").stat().st_size
    made = make(folder, tmp_path)
    assert not {name for name in names(made) if name.endswith(("-wal", "-shm"))}
    db.close()
    new = tmp_path / "new"
    new.mkdir()
    restore(made, new)
    assert rows(new / "data" / "app.db") == [42, 43]


def test_leave_out_skips_names_and_paths_from_the_top(folder, tmp_path):
    (folder / "data" / "cache").mkdir()
    (folder / "data" / "cache" / "kept").write_text("x")
    made = names(make(folder, tmp_path, leave_out="cache, /data/deep/ ,secret.key,, nothing"))
    assert "data/cache/kept" in made and "config.yml" in made
    assert not {name for name in made if name.startswith(("cache", "data/deep", "secret"))}


def test_a_left_out_databases_journals_are_left_out_too(folder, tmp_path):
    """A -wal alone would be replayed over the database that's there at a restore."""
    db = sqlite3.connect(folder / "data" / "app.db")
    db.execute("INSERT INTO t VALUES(43)")
    db.commit()
    made = names(make(folder, tmp_path, leave_out="data/app.db"))
    db.close()
    assert not {name for name in made if "app.db" in name}


@pytest.mark.parametrize("text, paths", [
    ("", []), (None, []), (" , ,", []), ("cache", ["cache"]), ("cache, logs", ["cache", "logs"]),
    ("./cache/, /data//logs", ["cache", "data/logs"]), ("a b,a b", ["a b"]), ("*.log", ["*.log"])])
def test_what_leave_out_lists(text, paths):
    assert leave_out_paths(text) == paths


@pytest.mark.parametrize("text", ["..", "../other", "data/../..", "/", ".", "a\\b", "cache, ../x"])
def test_leave_out_never_leads_out_of_the_folder(text, folder):
    assert "in Leave out isn't a name or path in the folder" in refusal(CustomFolderApp(str(folder), text).test_connection)


def test_links_are_left_out_counted_and_named(folder, tmp_path, caplog):
    outside = tmp_path / "outside"
    outside.write_text("Backuparr's")
    (folder / "live").mkdir()
    (folder / "live" / "cert.pem").symlink_to("../config.yml")
    (folder / "passwd").symlink_to(outside)
    (folder / "elsewhere").symlink_to(tmp_path)
    assert "3 links left out, as Backuparr doesn't follow links" in CustomFolderApp(str(folder)).test_connection()
    made = make(folder, tmp_path)
    assert not {"live/cert.pem", "passwd", "elsewhere"} & names(made) and "live/" in names(made)
    for name in ("live/cert.pem", "passwd", "elsewhere"):
        assert f"left out {name} - it's a link" in caplog.text


def test_sockets_and_pipes_dont_stop_a_backup(folder, tmp_path, caplog, monkeypatch):
    monkeypatch.chdir(folder)  # a socket's path has to be short
    with socket.socket(socket.AF_UNIX) as listening:
        listening.bind("app.sock")
        os.mkfifo(folder / "pipe")
        made = names(make(folder, tmp_path))
    assert "config.yml" in made and not {"app.sock", "pipe"} & made
    assert "skipped app.sock" in caplog.text and "skipped pipe" in caplog.text


def test_names_a_zip_cant_hold_are_left_out(folder, tmp_path, caplog):
    for name in (b"bad\xff", b"back\\slash"):
        (open(os.path.join(os.fsencode(folder), name), "wb")).close()
    os.mkdir(os.path.join(os.fsencode(folder), b"dir\xfe"))
    (open(os.path.join(os.fsencode(folder), b"dir\xfe", b"in it"), "wb")).close()
    assert "3 file or folder names a backup can't hold" in CustomFolderApp(str(folder)).test_connection()
    assert "config.yml" in names(make(folder, tmp_path))
    assert r"left out bad\udcff" in caplog.text and "left out back\\slash" in caplog.text


# ---- files that change ------------------------------------------------------------

def test_a_file_that_changes_while_its_copied_is_copied_again(folder, tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(mounted, "SETTLE_S", 0)
    real, done = mounted.zip_open_file, []

    def changing(zf, arcname, src, *args, **kwargs):
        size = real(zf, arcname, src, *args, **kwargs)
        if arcname == "config.yml" and len(done) < 2:
            done.append(arcname)
            (folder / "config.yml").write_text("port: 443, and now it's longer\n" if len(done) == 1 else "port: 8\n")
        return size
    monkeypatch.setattr(mounted, "zip_open_file", changing)
    made = make(folder, tmp_path)
    with zipfile.ZipFile(made) as archive:
        assert archive.read("config.yml") == b"port: 8\n"
        assert archive.namelist().count("config.yml") == 1
        assert archive.testzip() is None
    assert len(done) == 2 and "kept changing" not in caplog.text


def test_a_file_that_keeps_changing_keeps_its_last_copy(folder, tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(mounted, "SETTLE_S", 0)
    real, copies = mounted.zip_open_file, []

    def changing(zf, arcname, src, *args, **kwargs):
        size = real(zf, arcname, src, *args, **kwargs)
        if arcname == "secret.key":  # the last file, so a shorter copy ends the zip
            copies.append(size)
            (folder / "secret.key").write_bytes(b"x" * (9000 - 1000 * len(copies)))
        return size
    monkeypatch.setattr(mounted, "zip_open_file", changing)
    made = make(folder, tmp_path)
    with zipfile.ZipFile(made) as archive:
        assert archive.read("secret.key") == b"x" * 7000 and archive.testzip() is None
    assert copies == [32, 8000, 7000]
    assert "secret.key kept changing while it was copied, so its copy may not be whole" in caplog.text


def test_a_file_that_keeps_growing_doesnt_hold_the_backup_up(folder, tmp_path, monkeypatch):
    """It's written to as fast as it's read, so one read to its end would go on for as long as that does."""
    monkeypatch.setattr(mounted, "SETTLE_S", 0)
    log, lines, real = folder / "app.log", b"line\n" * 250_000, customfolder._Reader.read
    log.write_bytes(lines)

    def read(reader, size):
        data = real(reader, size)
        if os.fstat(reader.fileno()).st_ino == log.stat().st_ino and log.stat().st_size < 50 * len(lines):
            with open(log, "ab") as f:
                f.write(lines)
        return data
    monkeypatch.setattr(customfolder._Reader, "read", read)
    size = 0
    with zipfile.ZipFile(make(folder, tmp_path)) as archive, archive.open("app.log") as copied:
        while part := copied.read(len(lines)):
            assert part == lines[:len(part)]
            size += len(part)
    assert len(lines) <= size < 20 * len(lines) and size % len(b"line\n") == 0


def test_images_and_archives_are_stored_and_text_is_compressed(folder, tmp_path):
    (folder / "video.mkv").write_bytes(os.urandom(300_000))
    (folder / "app.log").write_bytes(b"a line of a log\n" * 20_000)
    (folder / "image.raw").write_bytes(os.urandom(150_000) + bytes(150_000))
    with zipfile.ZipFile(make(folder, tmp_path)) as archive:
        kinds = {name: archive.getinfo(name).compress_type for name in ("video.mkv", "app.log", "image.raw")}
    assert kinds == {"video.mkv": zipfile.ZIP_STORED, "app.log": zipfile.ZIP_DEFLATED, "image.raw": zipfile.ZIP_DEFLATED}


# ---- databases --------------------------------------------------------------------

def app_schema(path, kind):
    """A database only its app can fully read: its own collation or tokenizer."""
    db = sqlite3.connect(path)
    if kind == "collation":
        db.create_collation("icu_root", lambda a, b: (a > b) - (a < b))
        db.execute("CREATE TABLE c(a TEXT COLLATE icu_root)")
        db.execute("CREATE INDEX i ON c(a)")
        db.execute("INSERT INTO c VALUES('b'), ('a')")
    else:
        db.execute(f"CREATE VIRTUAL TABLE f USING {kind}(a, tokenize=porter)")
        db.execute("INSERT INTO f VALUES('hello')")
    db.execute("CREATE TABLE t(a)")
    db.execute("INSERT INTO t VALUES(42)")
    db.commit()
    if kind != "collation":
        db.execute("PRAGMA writable_schema=ON")
        db.execute("UPDATE sqlite_master SET sql = replace(sql, 'porter', 'theirs')")
        db.commit()
    db.close()


@pytest.mark.parametrize("kind", ["collation", "fts4", "fts5"])
def test_a_database_only_its_app_can_read_whole_is_still_backed_up(kind, folder, tmp_path):
    app_schema(folder / "theirs.db", kind)
    made = make(folder, tmp_path)
    new = tmp_path / "new"
    new.mkdir()
    restore(made, new)
    # All but the header, where SQLite counts changes.
    assert (new / "theirs.db").read_bytes()[100:] == (folder / "theirs.db").read_bytes()[100:]


def test_a_damaged_database_is_named_with_what_to_do(folder, tmp_path):
    path = folder / "data" / "app.db"
    data = bytearray(path.read_bytes())
    data[4096:4096 + 200] = b"\xff" * 200
    path.write_bytes(data)
    said = refusal(lambda: make(folder, tmp_path))
    assert "data/app.db" in said and said.endswith("If you don't need it, add it to Leave out")
    assert "data/app.db" not in names(make(folder, tmp_path, "again", leave_out="data/app.db"))


@pytest.mark.archive_check
def test_the_archive_check_finds_damage(folder, tmp_path):
    made = make(folder, tmp_path)
    data = bytearray(open(made, "rb").read())
    with zipfile.ZipFile(made) as archive:
        at = archive.getinfo("cache/big").header_offset + 60
    data[at] ^= 0xff
    broken = tmp_path / "broken.zip"
    broken.write_bytes(data)
    with pytest.raises(archive_check.ArchiveCheckError, match="the backup failed its check"):
        archive_check.check("customfolder", str(broken))


@pytest.mark.parametrize("name, kind", [
    ("../out", 0o100644), ("/etc/passwd", 0o100644), ("a/../../b", 0o100644), ("link", 0o120777), ("a\\b", 0o100644)])
def test_only_what_backuparr_puts_there_is_restored(name, kind, folder, tmp_path):
    crafted = tmp_path / "crafted.zip"
    with zipfile.ZipFile(crafted, "w") as zf:
        info = zipfile.ZipInfo(name)
        info.external_attr = kind << 16
        zf.writestr(info, "x")
    before = sorted(str(p) for p in tmp_path.rglob("*"))
    for act in (lambda: restore(str(crafted), folder),
                lambda: customfolder.check_backup(str(crafted), lambda db: None)):
        assert "isn't a file Backuparr backs up" in refusal(act)
    assert sorted(str(p) for p in tmp_path.rglob("*")) == before


@pytest.mark.parametrize("marker, server", [("PG_VERSION", "PostgreSQL"), ("ibdata1", "MySQL or MariaDB"),
                                            ("WiredTiger", "MongoDB")])
def test_a_database_servers_folder_is_refused_unless_its_left_out(marker, server, folder, tmp_path, caplog):
    inside = folder / "db" / "18" / "docker"
    inside.mkdir(parents=True)
    (inside / marker).write_text("18")
    app = CustomFolderApp(str(folder))
    for act in (app.test_connection, lambda: app.backup(str(tmp_path / "x"))):
        assert refusal(act) == (
            f"customfolder: db/18/docker in {folder} is a {server} database's folder, which can't be copied safely while "
            "it runs - back the database up another way, and add db/18/docker to Leave out")
    left = CustomFolderApp(str(folder), "db")
    assert f"Not in the backup, as Leave out lists it: db/18/docker ({server})" in left.test_connection()
    assert not {name for name in names(left.backup(str(tmp_path / "y"))) if name.startswith("db")}
    assert f"db/18/docker ({server}) isn't in the backup" in caplog.text
    assert refusal(CustomFolderApp(str(inside)).test_connection).endswith("- back the database up another way")


# ---- folders that are refused ---------------------------------------------------

def test_an_empty_or_missing_folder_fails(tmp_path):
    empty = tmp_path / "empty"
    (empty / "only" / "folders").mkdir(parents=True)
    app = CustomFolderApp(str(empty))
    for act in (app.test_connection, lambda: app.backup(str(tmp_path / "x"))):
        assert f"there are no files to back up in {empty}" in refusal(act)
    missing = CustomFolderApp(str(tmp_path / "missing"))
    for act in (missing.test_connection, missing.check_restore_target):
        assert "doesn't exist in this container" in refusal(act)
    assert "set the folder" in refusal(CustomFolderApp("").test_connection)
    assert "full path" in refusal(CustomFolderApp("mnt/app").test_connection)


@pytest.fixture
def own(tmp_path, monkeypatch):
    """Backuparr's own folder and its Local Storage folder."""
    config, local = tmp_path / "host" / "backuparr", tmp_path / "host" / "backups"
    for path in (config / "tls", local / "radarr"):
        path.mkdir(parents=True)
    (config / "config.json").write_text('{"destinations": {"local": {"path": "%s"}}}' % local)
    (config / "settings.txt").write_text("x")
    (local / "radarr" / "file").write_text("x")
    monkeypatch.setattr(config_store, "CONFIG_PATH", str(config / "config.json"))
    return config, local


def refused_everywhere(folder, tmp_path, **settings):
    app = CustomFolderApp(str(folder), **settings)
    said = {refusal(act) for act in (app.test_connection, lambda: app.backup(str(tmp_path / "x")), app.check_restore_target,
                                     lambda: app.restore_from_file("never read"))}
    assert len(said) == 1
    return said.pop()


def test_backuparrs_own_folders_are_refused_for_backups_and_restores(own, tmp_path):
    config, local = own
    assert f"{config} is Backuparr's own folder" in refused_everywhere(config, tmp_path)
    assert "is inside Backuparr's own folder" in refused_everywhere(config / "tls", tmp_path)
    assert "holds Backuparr's own folder" in refused_everywhere(config.parent, tmp_path)
    assert "holds Backuparr's own folder" in refused_everywhere(config.parent, tmp_path, leave_out="backuparr, backups")
    assert f"{local} is the Local Storage folder" in refused_everywhere(local, tmp_path)
    assert "is inside the Local Storage folder" in refused_everywhere(local / "radarr", tmp_path)
    link = tmp_path / "link"
    link.symlink_to(config)
    assert "is Backuparr's own folder" in refused_everywhere(link, tmp_path)


def test_a_local_storage_folder_that_isnt_there_yet_is_refused_by_its_path(folder, tmp_path, monkeypatch):
    monkeypatch.setattr(config_store, "stored_setting", lambda key: {"local": {"path": str(folder / "backups" / "here")}})
    assert "holds the Local Storage folder" in refused_everywhere(folder, tmp_path)


@pytest.mark.parametrize("path", ["/", "/proc", "/proc/self", "/sys", "/etc", "/dev/shm", "/usr/share"])
def test_system_folders_are_refused(path, tmp_path):
    if os.path.isdir(path):
        assert re.search("(is|is inside|holds) (a system folder|Backuparr's)", refused_everywhere(path, tmp_path))


def test_the_same_folder_mounted_twice_is_noticed(own, folder, tmp_path, monkeypatch):
    """The host's appdata mounted here holds Backuparr's own folder under
    another path: the same device and inode, as a bind mount gives."""
    config, local = own
    for inside, what in ((config, "Backuparr's own folder"), (local, "the Local Storage folder")):
        again = folder / inside.name
        again.mkdir()
        (again / "x").write_text("x")
        real = customfolder._identity
        monkeypatch.setattr(customfolder, "_identity", lambda path, again=again, inside=inside: real(
            str(inside) if str(path) == str(again) else path))
        assert f"holds {what} ({inside.name})" in refused_everywhere(folder, tmp_path)
        assert f"holds {what} ({inside.name})" in refused_everywhere(folder, tmp_path, leave_out=inside.name)
        monkeypatch.setattr(customfolder, "_identity", real)
        (again / "x").unlink()
        again.rmdir()


@pytest.mark.parametrize("files", [
    ["config.json", "secrets.key", "rclone.conf"],
    ["config.json", "auth.json", "rclone.conf", "secret_key"]])  # with BACKUPARR_SECRETS_KEY and RCLONE_CONFIG_PASS set
def test_backuparrs_folders_are_known_by_whats_in_them(files, folder, tmp_path):
    """Where one folder has two devices, as Unraid's /mnt/user beside a disk's path."""
    (folder / "backuparr").mkdir()
    for name in files:
        (folder / "backuparr" / name).write_text("x")
    assert "holds a Backuparr folder (backuparr)" in refused_everywhere(folder, tmp_path)
    assert "is a Backuparr folder" in refused_everywhere(folder / "backuparr", tmp_path)
    for name in files[2:]:
        (folder / "backuparr" / name).unlink()
    CustomFolderApp(str(folder)).test_connection()  # another app can have a config.json and an auth.json
    from destinations import destination_util
    (folder / "backuparr" / destination_util.WAKE_FILE).write_text("x")
    assert "holds a Local Storage folder (backuparr)" in refused_everywhere(folder, tmp_path)


def test_the_temporary_files_a_backup_is_made_in_are_refused(folder, tmp_path, monkeypatch):
    """The backup would hold itself."""
    import tempfile
    (folder / "tmp").mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(folder / "tmp"))
    assert "holds Backuparr's temporary files" in refused_everywhere(folder, tmp_path)


def test_the_hosts_proc_mounted_here_is_refused(folder, tmp_path, monkeypatch):
    monkeypatch.setattr(sqlite_snapshot, "filesystem_type", lambda path: "proc")
    assert "is a system folder" in refused_everywhere(folder, tmp_path)


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads everything")
def test_what_backuparr_cant_read_is_named(folder, tmp_path):
    app = CustomFolderApp(str(folder))
    (folder / "secret.key").chmod(0o000)
    for act in (app.test_connection, lambda: app.backup(str(tmp_path / "x"))):
        said = refusal(act)
        assert "can't read secret.key" in said and "PUID:PGID" in said and said.endswith("add it to Leave out")
    (folder / "data" / "deep").chmod(0o000)
    try:
        app = CustomFolderApp(str(folder), "secret.key")
        for act in (app.test_connection, lambda: app.backup(str(tmp_path / "x"))):
            assert "can't read data/deep" in refusal(act)
        assert "config.yml" in names(make(folder, tmp_path, leave_out="secret.key, data/deep"))
    finally:
        (folder / "data" / "deep").chmod(0o755)
    folder.chmod(0o000)
    try:
        assert "Leave out" not in refusal(app.test_connection)
    finally:
        folder.chmod(0o755)


# ---- room ---------------------------------------------------------------------------

@pytest.mark.parametrize("encrypted, free, fits", [(True, 50_100_000, False), (True, 50_400_000, True),
                                                   (False, 50_100_000, True), (False, 49_000_000, False)])
def test_a_backup_stops_before_it_fills_the_disk(encrypted, free, fits, folder, tmp_path, monkeypatch):
    """An encrypted copy is made beside the zip, so it needs its size again."""
    (folder / "data" / "app.db").unlink()  # the room for a database is looked at on its own
    for number in range(3):
        (folder / f"video{number}").write_bytes(os.urandom(100_000))
    monkeypatch.setattr(os, "statvfs", lambda path: os.statvfs_result(
        (4096, 1, 10**9, free, free, 0, 0, 0, 0, 255)))
    app = CustomFolderApp(str(folder), encrypted=encrypted)
    if fits:
        app.backup(str(tmp_path / "x"))
    else:
        assert "there isn't room to make this backup" in refusal(lambda: app.backup(str(tmp_path / "x")))


def test_the_driver_knows_whether_its_backups_are_encrypted():
    assert backup.build_app("customfolder", {"data_dir": "/mnt/x"}).encrypted is True
    assert backup.build_app("customfolder-a", {"data_dir": "/mnt/x", "encrypt": False}).encrypted is False


# ---- restores -----------------------------------------------------------------------

def test_a_restore_replaces_whats_there_and_leaves_the_rest(folder, tmp_path):
    made = make(folder, tmp_path)
    (folder / "config.yml").write_text("port: 9999, changed since\n")
    (folder / "added-since").write_text("mine")
    (folder / "run.sh").chmod(0o600)
    db = sqlite3.connect(folder / "data" / "app.db")
    db.execute("DELETE FROM t")
    db.commit()
    db.close()
    inode = os.stat(folder / "config.yml").st_ino
    restore(made, folder)
    assert (folder / "config.yml").read_text() == "port: 80\n" and os.stat(folder / "config.yml").st_ino == inode
    assert (folder / "added-since").read_text() == "mine"
    assert stat.S_IMODE(os.stat(folder / "run.sh").st_mode) == 0o755
    assert rows(folder / "data" / "app.db") == [42]


def test_read_only_files_and_folders_can_be_restored_over(folder, tmp_path):
    (folder / "data" / "deep").chmod(0o555)
    try:
        made = make(folder, tmp_path)
        new = tmp_path / "new"
        new.mkdir()
        for _again in range(2):
            restore(made, new)
            assert stat.S_IMODE(os.stat(new / "data" / "object").st_mode) == 0o444
            assert stat.S_IMODE(os.stat(new / "data" / "deep").st_mode) == 0o555
            assert (new / "data" / "deep" / "Grüße 日本.txt").read_text() == "hi"
    finally:
        (folder / "data" / "deep").chmod(0o755)
        (tmp_path / "new" / "data" / "deep").chmod(0o755)


def test_nothing_is_made_writable_by_everyone(folder, tmp_path):
    (folder / "config.yml").chmod(0o666)
    (folder / "run.sh").chmod(0o4777)
    (folder / "empty").chmod(0o2777)
    made = make(folder, tmp_path)
    new = tmp_path / "new"
    new.mkdir()
    restore(made, new)
    modes = {name: stat.S_IMODE(os.stat(new / name).st_mode) for name in ("config.yml", "run.sh", "empty")}
    assert modes == {"config.yml": 0o664, "run.sh": 0o775, "empty": 0o2775}
    restore(made, folder)  # there already: the app may need it as it is
    assert stat.S_IMODE(os.stat(folder / "config.yml").st_mode) == 0o666


def test_a_restore_is_refused_while_a_database_is_in_use(folder, tmp_path):
    made = make(folder, tmp_path)
    (folder / "config.yml").write_text("changed\n")
    holder = "import sqlite3, sys; d = sqlite3.connect(sys.argv[1]); d.execute('SELECT * FROM t').fetchall(); print('up', flush=True); sys.stdin.read()"
    for name in ("data/app.db", "other.db"):  # the second isn't in the backup
        if name == "other.db":
            database(folder / name).close()
        with subprocess.Popen([sys.executable, "-c", holder, str(folder / name)], stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE) as app:
            app.stdout.readline()
            assert refusal(lambda: restore(made, folder)) == f"customfolder: stop the app before restoring - {name} is in use"
            app.stdin.close()
        assert (folder / "config.yml").read_text() == "changed\n"
    restore(made, folder)
    assert (folder / "config.yml").read_text() == "port: 80\n"


@pytest.mark.parametrize("share, shm", [(True, False), (False, True)])
def test_a_restore_never_opens_a_database_an_app_out_of_sight_may_use(folder, tmp_path, monkeypatch, share, shm):
    """SQLite would empty the -shm of an app whose lock it can't see, which stops that app."""
    made = make(folder, tmp_path)
    if shm:
        (folder / "data" / "app.db-shm").write_bytes(b"left by a crash")
    monkeypatch.setattr(sqlite_snapshot, "may_be_shared", lambda path: share)
    monkeypatch.setattr(sqlite_snapshot, "claim_to_replace", lambda *args: pytest.fail("opened"))
    restore(made, folder)
    assert rows(folder / "data" / "app.db") == [42]


def test_a_damaged_database_is_replaced_with_its_journals(folder, tmp_path):
    made = make(folder, tmp_path)
    (folder / "data" / "app.db").write_bytes(sqlite_snapshot.HEADER + b"\xff" * 5000)
    (folder / "data" / "app.db-wal").write_bytes(b"left behind")
    restore(made, folder)
    assert not (folder / "data" / "app.db-wal").exists() and rows(folder / "data" / "app.db") == [42]


def test_a_restore_never_writes_through_a_link(folder, tmp_path):
    made = make(folder, tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "file").write_text("Backuparr's")
    for name, target in (("config.yml", outside / "file"), ("empty", outside)):
        new = tmp_path / f"new-{name}"
        new.mkdir()
        (new / name).symlink_to(target)
        assert "is a link" in refusal(lambda new=new: restore(made, new))
        assert [p.name for p in new.iterdir()] == [name]  # nothing was written
    assert (outside / "file").read_text() == "Backuparr's" and len(list(outside.iterdir())) == 1


@pytest.mark.parametrize("name, as_folder", [("config.yml", True), ("empty", False), ("data", False)])
def test_a_folder_where_the_backup_has_a_file_stops_it_first(name, as_folder, folder, tmp_path):
    made = make(folder, tmp_path)
    new = tmp_path / "new"
    new.mkdir()
    (new / name).mkdir() if as_folder else (new / name).write_text("x")
    assert "Backuparr won't write over it" in refusal(lambda: restore(made, new))
    assert [p.name for p in new.iterdir()] == [name]


@pytest.mark.skipif(os.geteuid() == 0, reason="root writes everywhere")
def test_a_folder_backuparr_cant_write_is_refused(folder, tmp_path):
    made = make(folder, tmp_path)
    folder.chmod(0o555)
    try:
        app = CustomFolderApp(str(folder))
        assert "backups work but restores won't" in app.test_connection()
        for act in (app.check_restore_target, lambda: app.restore_from_file(made)):
            assert "can't write in" in refusal(act) and "read-write" in refusal(act)
    finally:
        folder.chmod(0o755)


def test_another_users_file_that_cant_be_written_is_refused_first(folder, tmp_path, monkeypatch):
    made = make(folder, tmp_path)
    (folder / "config.yml").write_text("changed\n")
    monkeypatch.setattr(os, "geteuid", lambda: 12345)
    monkeypatch.setattr(mounted, "unwritable", lambda root, names: os.path.join(root, names[0]) if names == ["run.sh"] else None)
    said = refusal(lambda: restore(made, folder))
    assert "can't write" in said and "run.sh" in said and "PUID:PGID" in said
    assert (folder / "config.yml").read_text() == "changed\n"


def test_no_room_is_refused_before_anything_is_written(folder, tmp_path, no_room):
    made = make(folder, tmp_path)
    new = tmp_path / "new"
    new.mkdir()
    no_room()
    assert "so nothing was restored" in refusal(lambda: restore(made, new))
    assert list(new.iterdir()) == []


def test_a_restore_that_stopped_partway_can_be_done_again(folder, tmp_path, restored_again):
    made = make(folder, tmp_path)
    assert "data/app.db" in restored_again(lambda: restore(made, folder), folder)


def test_new_files_of_another_owner_are_said(folder, tmp_path, monkeypatch, caplog):
    made = make(folder, tmp_path)
    new = tmp_path / "new"
    new.mkdir()
    real = os.stat

    def owned(path, *args, **kwargs):
        info = real(path, *args, **kwargs)
        if str(path) == str(new):
            info = os.stat_result((*info[:4], 4321, *info[5:]))
        return info
    monkeypatch.setattr(os, "stat", owned)
    result = restore(made, new)
    assert result["new_owner"] == os.geteuid() and f"new files belong to user {os.geteuid()} and the folder to user 4321" in caplog.text
    done = restore_actions._customfolder_done(result)
    assert f"the new files belong to user {os.geteuid()}" in done


def test_modes_and_times_another_user_owns_are_kept(folder, tmp_path, monkeypatch, caplog):
    made = make(folder, tmp_path)
    monkeypatch.setattr(os, "utime", lambda *args, **kwargs: (_ for _ in ()).throw(PermissionError(1, "Operation not permitted")))
    result = restore(made, folder)
    assert result["kept"] == 7 and "7 files kept their own mode or time" in caplog.text
    assert "7 file(s) kept their own permissions or time" in restore_actions._customfolder_done(result)
    assert (folder / "config.yml").read_text() == "port: 80\n"


# ---- in Backuparr -------------------------------------------------------------------

def card(folder, **settings):
    return {"enabled": True, "name": "Paperless", "data_dir": str(folder), "leave_out": "", "encrypt": True, **settings}


def save(client, **apps):
    return client.post("/api/config", json={"apps": {app.replace("_", "-"): values for app, values in apps.items()}})


@pytest.fixture
def client(tmp_path, monkeypatch, isolated_webui):
    """Signed in, with Backuparr's own files beside the app's folder, not above it."""
    own = tmp_path / "own"
    own.mkdir()
    monkeypatch.setattr(config_store, "CONFIG_PATH", str(own / "config.json"))
    monkeypatch.setattr(config_store, "DEFAULT_LOCAL_DIR", str(own / "backups"))
    module = load_webui()
    signed_in = module.app.test_client()
    assert signed_in.post("/api/setup", json={"username": "admin", "password": "test-password"}).status_code == 200
    signed_in.module = module
    return signed_in


def test_the_card_needs_a_name_and_a_folder_but_no_url(client, folder):
    assert save(client, customfolder=card(folder, name="  ")).get_json()["error"] == \
        "customfolder: a name of 1-64 characters is required"
    assert save(client, customfolder=card(folder, name="x" * 65)).status_code == 400
    assert save(client, customfolder=card("")).get_json()["error"] == "customfolder: Folder is required to enable it"
    assert save(client, customfolder={**card(""), "enabled": False, "name": ""}).status_code == 200
    assert save(client, customfolder=card(folder)).status_code == 200
    cfg = config_store.load_config()
    assert cfg["apps"]["customfolder"]["name"] == "Paperless"
    assert config_store.app_label("customfolder", cfg["apps"]["customfolder"]) == "Custom folder (Paperless)"
    assert config_store.app_label("customfolder", {}) == "Custom folder"
    assert config_store.app_label("radarr", {"name": "x"}) == "Radarr"


def test_each_folder_belongs_to_one_card(client, folder, tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    assert save(client, customfolder=card(folder), customfolder_notes=card(other, name="Notes")).status_code == 200
    refused = save(client, customfolder_notes=card(folder / "data", name="Notes"))
    assert refused.status_code == 400 and "Custom folder (Paperless)'s Folder too" in refused.get_json()["error"]


def test_test_connection_needs_no_url(client, folder):
    body = client.post("/api/test/customfolder", json=card(folder, leave_out="cache, gone")).get_json()
    assert body == {"ok": True, "message": "Custom folder: 6 files, 9 kB. Leave out lists gone, which isn't in the folder"} \
        or re.fullmatch(r"Custom folder: \d files, \d+ kB\. Leave out lists gone, which isn't in the folder", body["message"])


def test_headers_for_every_app_dont_stop_it(client, folder):
    """Service Authentication goes to an app's URL, which this one hasn't."""
    headers = [{"name": "X-Proxy", "value": "secret"}]
    assert client.post("/api/config", json={"request_headers": headers, "apps": {"customfolder": card(folder)}}).status_code == 200
    assert client.post("/api/test/customfolder", json=card(folder)).get_json()["ok"] is True


@pytest.mark.version_check
@pytest.mark.archive_check
@pytest.mark.parametrize("encrypt", [True, False])
def test_a_run_and_a_restore_from_the_web_ui(client, folder, tmp_path, monkeypatch, encrypt, caplog):
    import shutil
    from destinations import storage
    monkeypatch.setattr(storage, "copyto", lambda src, dst, *a, **k: (os.makedirs(os.path.dirname(dst), exist_ok=True),
                                                                     shutil.copyfile(src, dst)))
    monkeypatch.setattr(storage, "lsf", lambda path, *a, **k: sorted(os.listdir(path)) if os.path.isdir(path) else [])
    monkeypatch.setattr(backup, "apply_retention", lambda *a, **k: None)
    from destinations import destination_util
    monkeypatch.setattr(destination_util, "DEFAULT_LOCAL_DIR", config_store.DEFAULT_LOCAL_DIR)
    assert save(client, customfolder=card(folder, encrypt=encrypt)).status_code == 200
    ok, failed = backup.run_backup(config_store.load_config())
    assert (ok, failed) == (["customfolder"], [])
    assert "version" not in caplog.text  # there's none to miss
    (file,) = os.listdir(os.path.join(config_store.DEFAULT_LOCAL_DIR, "customfolder"))
    assert file.endswith(".zip.enc" if encrypt else ".zip")
    entry = manifest.get("customfolder", file)
    assert entry["app_version"] is None and entry["backuparr_version"] and entry["encrypted"] is encrypt

    check = client.post("/api/restore/local/customfolder/check", json={"file": file}).get_json()
    assert check["status"] == "recorded" and check["message"] == \
        "Backuparr can't ask Paperless for its version: use the version this backup came from."
    (folder / "config.yml").write_text("changed\n")
    body = {"file": file, "confirm": True}
    refused = client.post("/api/restore/local/customfolder", json=body)
    assert refused.status_code == 400 and refused.get_json()["error"] == \
        'Custom folder (Paperless): tick "The app is stopped" first'
    body["restore_fields"] = {"app_stopped": True}
    trial = tmp_path / "trial"
    trial.mkdir()
    for override, target in (({"data_dir": str(trial)}, trial), (None, folder)):
        started = client.post("/api/restore/local/customfolder", json={**body, **({"override": override} if override else {})})
        assert started.status_code == 200, started.get_json()
        state = wait(client)
        assert state["ok"], state
        assert (target / "config.yml").read_text() == "port: 80\n"
        if override:
            assert (folder / "config.yml").read_text() == "changed\n"
    assert state["message"] == "Custom folder (Paperless) restore complete, start the app again"


def wait(client):
    for _ in range(200):
        state = client.get("/api/restore/status").get_json()
        if not state["running"] and state["finished_at"]:
            return state
        time.sleep(0.05)
    raise AssertionError("the restore didn't end")


@pytest.mark.version_check
def test_only_a_recorded_backup_is_restored(folder, tmp_path):
    cfg = card(folder)
    file = "customfolder_20261230_030000.zip"
    with pytest.raises(restore_version.BackupRefused, match="no record of making this backup"):
        restore_version.check("customfolder", file, cfg)
    made = make(folder, tmp_path)
    record_made("customfolder", file, made, app_version=None)
    assert restore_version.check("customfolder", file, cfg)["status"] == "recorded"
    restore_version.verify_checksum("customfolder", file, made)
    with open(made, "ab") as f:
        f.write(b"x")
    with pytest.raises(restore_version.RestoreVersionError, match="doesn't match the checksum"):
        restore_version.verify_checksum("customfolder", file, made)
    # Any other app's backup still needs its version.
    record_made("radarr", "radarr_20261230_030000.zip", made, app_version=None)
    with pytest.raises(restore_version.BackupRefused, match="which Radarr version"):
        restore_version.recorded("radarr", "radarr_20261230_030000.zip")


@pytest.mark.version_check
def test_the_restore_tab_refuses_a_folder_it_cant_restore_to(folder, tmp_path):
    file = "customfolder_20261230_030000.zip"
    record_made("customfolder", file, make(folder, tmp_path), app_version=None)
    with pytest.raises(restore_version.RestoreVersionError, match="doesn't exist in this container"):
        restore_version.check("customfolder", file, card(tmp_path / "gone"))
    (tmp_path / "empty").mkdir()
    assert restore_version.check("customfolder", file, card(tmp_path / "empty"))["status"] == "recorded"


def test_the_logs_name_no_file_twice(folder, tmp_path, caplog):
    caplog.set_level(logging.INFO, logger="backuparr")
    make(folder, tmp_path)
    assert "customfolder: copying 7 files" in caplog.text and "customfolder: backed up 7 files" in caplog.text


# ---- found in review --------------------------------------------------------------

def test_leave_out_never_hides_a_database_in_use_from_a_restore(folder, tmp_path):
    """The folder was put in Leave out after the backup was made."""
    made = make(folder, tmp_path)
    app = sqlite3.connect(folder / "data" / "app.db")
    app.execute("INSERT INTO t VALUES(43)")
    app.commit()
    for leave_out in ("data", "data/app.db"):
        assert refusal(lambda leave_out=leave_out: restore(made, folder, leave_out=leave_out)) == \
            "customfolder: stop the app before restoring - data/app.db is in use"
    assert app.execute("SELECT count(*) FROM t").fetchone() == (2,)
    app.close()


def test_a_journal_a_crash_left_is_rolled_back_in_the_copy(folder, tmp_path):
    """The app was killed in the middle of a change and not started since."""
    path = folder / "crashed.db"
    database(path, wal=False, rows=["old" * 1000] * 50).close()
    code = ("import os, sqlite3, sys; d = sqlite3.connect(sys.argv[1], isolation_level=None); d.execute('PRAGMA cache_size=1'); "
            "d.execute('BEGIN'); d.execute('UPDATE t SET a = ?', ('new' * 1000,)); os._exit(1)")
    subprocess.run([sys.executable, "-c", code, str(path)], check=False)
    before = {name: (folder / name).read_bytes() for name in ("crashed.db", "crashed.db-journal")}
    new = tmp_path / "new"
    new.mkdir()
    restore(make(folder, tmp_path), new)
    assert set(rows(new / "crashed.db")) == {"old" * 1000}
    assert {name: (folder / name).read_bytes() for name in before} == before


@pytest.fixture
def small_disk(monkeypatch):
    """small_disk(folder, size): a disk with that many bytes free but for what's in folder."""
    def make_it(folder, size):
        def free(path):
            used = sum(os.path.getsize(os.path.join(here, name)) for here, _dirs, files in os.walk(folder) for name in files)
            left = max(size - used, 0)
            most.append(used)
            return os.statvfs_result((4096, 1, 10**9, left, left, 0, 0, 0, 0, 255))
        monkeypatch.setattr(os, "statvfs", free)
        return most
    most = []
    return make_it


@pytest.mark.parametrize("room, fits", [(2.2, True), (1.8, False)])
def test_a_large_database_needs_the_room_the_docs_say(folder, tmp_path, small_disk, monkeypatch, room, fits):
    """Twice the backup's size: the copy a database is zipped from goes before it's encrypted."""
    monkeypatch.setattr(customfolder, "ROOM_KEPT", 0)
    monkeypatch.setattr(customfolder, "_CHECK_ROOM_EVERY", 1)
    db = sqlite3.connect(folder / "large.db")
    db.execute("CREATE TABLE t(a)")
    db.executemany("INSERT INTO t VALUES(?)", ((os.urandom(50_000),) for _ in range(80)))
    db.commit()
    db.close()
    work = tmp_path / "work"
    work.mkdir()
    small_disk(work, room * os.path.getsize(folder / "large.db"))
    app = CustomFolderApp(str(folder))
    if fits:
        app.backup(str(work))
    else:
        assert "there isn't room to make this backup" in refusal(lambda: app.backup(str(work)))


def test_a_database_is_never_copied_to_a_disk_without_room_for_it(folder, tmp_path, small_disk):
    db = sqlite3.connect(folder / "large.db")
    db.execute("CREATE TABLE t(a)")
    db.executemany("INSERT INTO t VALUES(?)", ((os.urandom(50_000),) for _ in range(80)))
    db.commit()
    db.close()
    work = tmp_path / "work"
    work.mkdir()
    most = small_disk(work, customfolder.ROOM_KEPT + 1_000_000)
    assert "there isn't room" in refusal(lambda: CustomFolderApp(str(folder)).backup(str(work)))
    assert max(most) < 1_000_000


WAL, JOURNAL = b"\x37\x7f\x06\x82" + b"w" * 60, b"\xd9\xd5\x05\xf9\x20\xa1\x63\xd7" + b"j" * 60


def test_a_journal_beside_a_database_that_doesnt_look_like_one_goes_too(folder, tmp_path):
    """An encrypted SQLite database (SQLCipher) has no header, but its journals do."""
    (folder / "secret.db").write_bytes(b"\x8f" * 5000)
    (folder / "notes").write_text("notes")
    made = make(folder, tmp_path)
    for name, data in (("secret.db-wal", WAL), ("secret.db-shm", b"index"), ("secret.db-journal", JOURNAL),
                       ("notes-wal", b"not SQLite's"), ("notes-shm", b"mine"), ("other-wal", WAL)):
        (folder / name).write_bytes(data)
    restore(made, folder)
    left = {p.name for p in folder.iterdir()}
    assert not {name for name in left if name.startswith("secret.db-")}
    assert {"notes-wal", "notes-shm", "other-wal"} <= left


def test_a_journal_in_the_backup_is_put_back(folder, tmp_path):
    """One of a database only its app can read, copied as the file it is."""
    (folder / "secret.db").write_bytes(b"\x8f" * 5000)
    (folder / "secret.db-wal").write_bytes(WAL)
    made = make(folder, tmp_path)
    (folder / "secret.db-wal").write_bytes(WAL + b"newer")
    restore(made, folder)
    assert (folder / "secret.db-wal").read_bytes() == WAL


def test_a_sticky_folder_stays_sticky(folder, tmp_path):
    (folder / "tmp").mkdir()
    (folder / "tmp").chmod(0o1777)
    made = make(folder, tmp_path)
    restore(made, folder)
    assert stat.S_IMODE(os.stat(folder / "tmp").st_mode) == 0o1777
    new = tmp_path / "new"
    new.mkdir()
    restore(made, new)
    assert stat.S_IMODE(os.stat(new / "tmp").st_mode) == 0o1775


def test_a_file_read_again_is_read_from_the_disk(tmp_path):
    path = tmp_path / "f"
    path.write_bytes(b"a" * 100)
    with mounted.open_in_place(str(tmp_path), "f") as src:
        reader = customfolder._Reader(src.raw, lambda: None)
        real = reader.size
        reader.size = lambda: (real(), path.write_bytes(b"b" * 150))[0]  # it grows just after its size is looked at
        reader.read(1000)
        reader.size = real
        path.write_bytes(b"c" * 150)
        reader.seek(0)
        assert reader.read(1000) == b"c" * 150


@pytest.mark.skipif(os.geteuid() == 0, reason="root writes everywhere")
def test_a_folder_whose_journals_cant_be_removed_is_refused_first(folder, tmp_path, monkeypatch):
    """Removing a journal takes write access to its folder, not to it."""
    made = make(folder, tmp_path)
    (folder / "data" / "app.db-wal").write_bytes(b"left")
    (folder / "config.yml").write_text("changed\n")
    real = os.access
    monkeypatch.setattr(os, "access", lambda path, mode: not (str(path).rstrip("/.") == str(folder / "data") and mode & os.W_OK)
                        and real(path, mode))
    monkeypatch.setattr(os, "geteuid", lambda: 12345)
    said = refusal(lambda: restore(made, folder))
    assert "can't write" in said and str(folder / "data") in said
    assert (folder / "config.yml").read_text() == "changed\n"


def test_what_backs_up_can_be_restored_whatever_is_deep_in_leave_out(folder, tmp_path):
    """A backup looks only so far into a folder in Leave out, and a restore no further."""
    from destinations import destination_util
    near, far = folder / "tools" / "a" / "store", folder / "tools" / "a" / "b" / "c" / "store"
    for store in (far, near):
        store.mkdir(parents=True)
        (store / destination_util.WAKE_FILE).write_text("x")
        app = CustomFolderApp(str(folder), "tools")
        if store is far:
            app.test_connection()
            made = make(folder, tmp_path, leave_out="tools")
            app.check_restore_target()
            restore(made, folder, leave_out="tools")
        else:
            assert "holds a Local Storage folder (tools/a/store)" in refused_everywhere(folder, tmp_path, leave_out="tools")


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads everything")
def test_a_file_with_no_permissions_can_be_restored_over(folder, tmp_path):
    made = make(folder, tmp_path)
    (folder / "config.yml").write_text("changed\n")
    (folder / "run.sh").chmod(0o000)
    (folder / "data" / "deep").chmod(0o300)  # it can be entered but not listed
    restore(made, folder)
    assert (folder / "run.sh").read_text() == "#!/bin/sh\n" and stat.S_IMODE(os.stat(folder / "run.sh").st_mode) == 0o755
    assert stat.S_IMODE(os.stat(folder / "data" / "deep").st_mode) == 0o755
    assert (folder / "config.yml").read_text() == "port: 80\n"


def test_a_private_folder_is_private_while_its_restored(folder, tmp_path, monkeypatch):
    (folder / "private").mkdir(mode=0o700)
    (folder / "private" / "token").write_text("t")
    made = make(folder, tmp_path)
    new = tmp_path / "new"
    new.mkdir()
    real, modes = mounted.write_in_place, []

    def write(src, root, name, *args, **kwargs):
        modes.extend(stat.S_IMODE(p.stat().st_mode) for p in new.rglob("*") if p.is_dir())
        return real(src, root, name, *args, **kwargs)
    monkeypatch.setattr(mounted, "write_in_place", write)
    restore(made, new)
    assert modes and set(modes) == {0o700}
    assert stat.S_IMODE((new / "private").stat().st_mode) == 0o700 and stat.S_IMODE((new / "data").stat().st_mode) == 0o755


# ---- found in the third review, and over SMB ------------------------------------------

def test_a_folder_named_as_a_journal_of_whats_left_out_is_backed_up(folder, tmp_path):
    (folder / "sync").mkdir()
    (folder / "sync-journal").mkdir()
    for name in ("sync/a", "sync-journal/b"):
        (folder / name).write_text("x")
    CustomFolderApp(str(folder), "sync").test_connection()
    made = names(make(folder, tmp_path, leave_out="sync"))
    assert "sync-journal/b" in made and not {name for name in made if name.startswith("sync/")}


@pytest.mark.parametrize("title, shared", [("Б" * 125, False), ("x" * 250, False), ("x" * 250, True)])
def test_very_long_names_come_back(title, shared, folder, tmp_path, monkeypatch):
    """A journal beside one would have a longer name than a disk takes."""
    monkeypatch.setattr(sqlite_snapshot, "may_be_shared", lambda path: shared)
    (folder / title).write_text("long")
    database(folder / "db.db", wal=False).close()
    (folder / "db.db").rename(folder / f"{title[:-1]}y")
    made = make(folder, tmp_path)
    new = tmp_path / "new"
    new.mkdir()
    for _again in range(2):
        restore(made, new)
    assert (new / title).read_text() == "long" and rows(str(new / f"{title[:-1]}y")) == [42]


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads everything")
def test_another_users_folder_that_cant_be_listed_is_refused_first(folder, tmp_path, monkeypatch):
    made = make(folder, tmp_path)
    (folder / "config.yml").write_text("changed\n")
    (folder / "data" / "deep").chmod(0o311)
    monkeypatch.setattr(os, "geteuid", lambda: 12345)
    try:
        said = refusal(lambda: restore(made, folder))
    finally:
        (folder / "data" / "deep").chmod(0o755)
    assert "can't open" in said and "data/deep" in said and (folder / "config.yml").read_text() == "changed\n"


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads everything")
def test_a_journal_that_cant_be_read_stops_the_restore_first(folder, tmp_path):
    (folder / "secret.db").write_bytes(b"\x8f" * 5000)
    made = make(folder, tmp_path)
    (folder / "config.yml").write_text("changed\n")
    (folder / "secret.db-wal").write_bytes(WAL)
    (folder / "secret.db-wal").chmod(0o000)
    said = refusal(lambda: restore(made, folder))
    assert "secret.db-wal" in said and "can't tell" in said and (folder / "config.yml").read_text() == "changed\n"


def test_room_is_kept_for_the_check_of_the_largest_database(folder, tmp_path, small_disk, monkeypatch):
    """The archive check copies each database out of the zip, which can be many times larger there."""
    monkeypatch.setattr(customfolder, "ROOM_KEPT", 0)
    db = sqlite3.connect(folder / "large.db")
    db.execute("CREATE TABLE t(a)")
    db.executemany("INSERT INTO t VALUES(?)", (("the same again " * 4000,) for _ in range(80)))
    db.commit()
    db.close()
    (folder / "zz-video").write_bytes(os.urandom(2_000_000))  # after it, so it takes the room
    large = os.path.getsize(folder / "large.db")
    for number, (size, fits) in enumerate(((large + 1_500_000, False), (large + 2_500_000, True))):
        work = tmp_path / f"work{number}"
        work.mkdir()
        small_disk(work, size)
        app = CustomFolderApp(str(folder), encrypted=False)
        if fits:
            app.backup(str(work))
        else:
            assert "there isn't room" in refusal(lambda app=app, work=work: app.backup(str(work)))


def test_ordinary_file_names_dont_make_a_folder_backuparrs(folder, tmp_path):
    (folder / "ext").mkdir()
    for name in ("config.json", "auth.json", "manifest.json", "sessions.json"):
        (folder / "ext" / name).write_text("{}")
    assert "ext/auth.json" in names(make(folder, tmp_path))
    (folder / "ext" / "run_logs.json").write_text("{}")
    assert "holds a Backuparr folder (ext)" in refusal(CustomFolderApp(str(folder)).test_connection)


def test_a_new_folder_of_another_owner_is_said_too(folder, tmp_path, monkeypatch):
    made = make(folder, tmp_path)
    (folder / "empty").rmdir()
    real = os.stat

    def owned(path, *args, **kwargs):
        info = real(path, *args, **kwargs)
        return os.stat_result((*info[:4], 4321, *info[5:])) if str(path) == str(folder) else info
    monkeypatch.setattr(os, "stat", owned)
    assert restore(made, folder)["new_owner"] == os.geteuid()


@pytest.mark.parametrize("name", ["BACKUPARR_SECRET_KEY_PATH", "RCLONE_CONFIG_PASS_FILE", "sessions"])
def test_each_of_backuparrs_secrets_is_refused_wherever_its_kept(name, folder, tmp_path, monkeypatch):
    from core import session_store
    kept = folder / "keys" / "one"
    kept.parent.mkdir()
    kept.write_text("secret")
    if name == "sessions":
        monkeypatch.setattr(session_store, "SESSIONS_PATH", str(kept))
    else:
        monkeypatch.setenv(name, str(kept))
    assert "holds Backuparr's own files" in refused_everywhere(folder, tmp_path)


class Share:
    """What Linux's SMB client can do with a file that grew on the server (kernel 7.4, 75 of 75 times): an ordinary read
    gives zeros where it grew, and only one past the cache (O_DIRECT) asks the server."""

    def __init__(self, monkeypatch, takes_direct=True):
        self.direct, self.opened, real_open, real_read = set(), 0, os.open, os.preadv
        monkeypatch.setattr(sqlite_snapshot, "may_be_shared", lambda path: True)

        def opening(path, flags, *args, **kwargs):
            if flags & os.O_DIRECT:
                self.opened += 1
                if takes_direct == "never":
                    raise OSError(22, "Invalid argument")
                fd = real_open(path, flags & ~os.O_DIRECT, *args, **kwargs)
                self.direct.add(fd)
                return fd
            return real_open(path, flags, *args, **kwargs)

        def reading(fd, buffers, offset, *args):
            if fd in self.direct and takes_direct == "not to read":
                raise OSError(22, "Invalid argument")
            return real_read(fd, buffers, offset, *args)
        monkeypatch.setattr(os, "open", opening)
        monkeypatch.setattr(os, "preadv", reading)


@pytest.mark.parametrize("takes_direct", [True, "never", "not to read"])
def test_a_share_is_read_past_this_machines_cache(folder, tmp_path, monkeypatch, takes_direct):
    (folder / "video").write_bytes(os.urandom(3 * 1024 * 1024 + 123))
    share = Share(monkeypatch, takes_direct)
    made = make(folder, tmp_path)
    assert share.opened == 2 * 8  # each file, the database too: its first bytes, then all of it
    with zipfile.ZipFile(made) as archive:
        for name in ("video", "config.yml", "cache/big"):
            assert archive.read(name) == (folder / name).read_bytes()
    new = tmp_path / "new"
    new.mkdir()
    restore(made, new)
    assert rows(new / "data" / "app.db") == [42]


def test_a_local_folder_is_read_as_usual(folder, tmp_path, monkeypatch):
    share = Share(monkeypatch)
    monkeypatch.setattr(sqlite_snapshot, "may_be_shared", lambda path: False)
    make(folder, tmp_path)
    assert share.opened == 0


def test_a_journal_on_a_share_is_known_by_what_its_server_has(folder, tmp_path, monkeypatch):
    """An ordinary read can give zeros for one that just grew, and a journal missed is replayed over the restored file."""
    (folder / "secret.db").write_bytes(b"\x8f" * 5000)
    made = make(folder, tmp_path)
    (folder / "secret.db-wal").write_bytes(WAL)
    share = Share(monkeypatch)
    restore(made, folder)
    assert share.opened == 1 and not (folder / "secret.db-wal").exists()


def short_names(monkeypatch, longest):
    """A disk whose names are shorter than most disks' 255 bytes (143 on an encrypted folder of a Synology NAS)."""
    def limited(real):
        def call(path, *args, **kwargs):
            if isinstance(path, (str, os.PathLike)) and len(os.fsencode(os.path.basename(path))) > longest:
                raise OSError(errno.ENAMETOOLONG, os.strerror(errno.ENAMETOOLONG), path)
            return real(path, *args, **kwargs)
        return call
    for name in ("lstat", "stat", "open", "unlink"):
        monkeypatch.setattr(os, name, limited(getattr(os, name)))


def test_a_disk_with_shorter_names_takes_its_own_backup_back(folder, tmp_path, monkeypatch):
    title = "x" * 140
    (folder / title).write_text("long")
    database(folder / f"{title[:-1]}y", wal=False).close()
    made = make(folder, tmp_path)
    (folder / title).write_text("changed")
    short_names(monkeypatch, 143)
    restore(made, folder)
    assert (folder / title).read_text() == "long" and rows(folder / f"{title[:-1]}y") == [42]


@pytest.mark.parametrize("leave_out", [None, "plain.db-shm"])
def test_a_folder_named_as_a_databases_journal_isnt_one(folder, tmp_path, leave_out):
    database(folder / "plain.db", wal=False).close()
    (folder / "plain.db-shm").mkdir()
    (folder / "plain.db-shm" / "mine").write_text("mine")
    made = make(folder, tmp_path, leave_out=leave_out)
    new = tmp_path / "new"
    new.mkdir()
    for there in (folder, new):
        restore(made, there)
        assert rows(there / "plain.db") == [42]
    assert (folder / "plain.db-shm" / "mine").read_text() == "mine"
    assert (new / "plain.db-shm" / "mine").exists() is (leave_out is None)


def test_a_databases_large_wal_doesnt_hold_room_after_its_copied(folder, tmp_path, small_disk, monkeypatch):
    """The copy in the backup is the database alone, which is what the archive check copies out again."""
    monkeypatch.setattr(customfolder, "ROOM_KEPT", 0)
    db = database(folder / "busy.db")
    db.execute("PRAGMA wal_autocheckpoint=0")
    for again in range(80):
        db.execute("UPDATE t SET a = ?", (str(again % 10) * 50_000,))
        db.commit()
    wal = os.path.getsize(folder / "busy.db-wal")
    assert wal > 4_000_000
    (folder / "zz-video").write_bytes(os.urandom(2_000_000))  # after it, so it takes the room
    work = tmp_path / "work"
    work.mkdir()
    small_disk(work, wal + 1_000_000)
    CustomFolderApp(str(folder), encrypted=False).backup(str(work))
    db.close()


# ---- found in the fifth review ----------------------------------------------------

def test_a_change_within_the_same_second_is_seen_on_a_disk_with_such_times(folder, tmp_path, monkeypatch):
    """ext3 or FAT behind a share: a write in the second of the one before leaves the time as it was."""
    monkeypatch.setattr(sqlite_snapshot, "may_be_shared", lambda path: True)
    monkeypatch.setattr(sqlite_snapshot, "BUSY_WAIT_S", 0)
    real, today, waited = mounted.as_it_is, int(time.time() - 3600) * 1_000_000_000, []

    def as_it_is(path, inside=None):
        inode, size, _time = real(path, inside)
        return inode, size, today

    monkeypatch.setattr(mounted, "as_it_is", as_it_is)
    monkeypatch.setattr(sqlite_snapshot.time, "sleep", waited.append)
    make(folder, tmp_path)
    assert max(waited) > 2  # FAT's own steps, the longest
    waited.clear()
    today -= 5 * 86_400 * 1_000_000_000  # not written to for days: no write can share its second
    make(folder, tmp_path, "old")
    assert max(waited, default=0) < 0.1


def test_a_file_just_written_is_given_longer_on_such_a_disk(tmp_path, monkeypatch):
    path, waits = tmp_path / "f", []
    path.write_bytes(b"x")
    monkeypatch.setattr(mounted.time, "sleep", waits.append)
    for when, longest in ((int(time.time()), 2.1), (int(time.time()) - 60, None), (time.time() - 0.01, 0.1)):
        os.utime(path, (when, when))
        waits.clear()
        with zipfile.ZipFile(tmp_path / "z.zip", "w") as zf, open(path, "rb") as src:
            mounted.zip_steady_file(zf, "f", src, 0o644)
        assert waits == ([longest] if longest else []), when


@pytest.mark.parametrize("suffix", ["-wal", "-journal"])
def test_an_encrypted_database_changed_before_its_journal_is_copied_is_named(folder, tmp_path, monkeypatch, caplog, suffix):
    """SQLCipher's has no header, so it and its journal are copied as two files: one from before the change, one after."""
    (folder / "secret.db").write_bytes(b"\x8f" * 5000)
    (folder / f"secret.db{suffix}").write_bytes(WAL if suffix == "-wal" else JOURNAL)
    make(folder, tmp_path, "still")
    assert "secret.db" not in caplog.text
    real = mounted.zip_steady_file

    def zip_it(zf, name, *args, **kwargs):
        done = real(zf, name, *args, **kwargs)
        if name == "secret.db":
            (folder / "secret.db").write_bytes(b"\x9f" * 6000)
            if suffix == "-journal":
                (folder / "secret.db-journal").unlink()  # the change is finished
        return done
    monkeypatch.setattr(mounted, "zip_steady_file", zip_it)
    make(folder, tmp_path, "changed")
    assert f"secret.db changed before secret.db{suffix} was copied, so its copy may not be whole" in caplog.text


@pytest.mark.parametrize("suffix", ["-wal", "-journal"])
def test_whats_named_as_a_journal_and_isnt_one_doesnt_lose_the_database(folder, tmp_path, monkeypatch, suffix):
    monkeypatch.setattr(sqlite_snapshot, "may_be_shared", lambda path: True)
    beside = folder / "data" / f"app.db{suffix}"
    beside.mkdir()
    assert "data/app.db" in names(make(folder, tmp_path))
    beside.rmdir()
    beside.symlink_to("elsewhere")
    said = refusal(lambda: CustomFolderApp(str(folder)).backup(str(tmp_path / "link")))
    assert "data/app.db" in said and f"app.db{suffix} beside it is a link" in said


@pytest.mark.parametrize("what, error", [
    *((what, error) for what in ("a file", "a database", "a folder") for error in (errno.EACCES, errno.ESTALE)),
    ("a file being read", errno.ESTALE), ("a file being read", errno.ENOENT)])
def test_what_goes_away_during_a_backup_is_left_out(folder, tmp_path, monkeypatch, caplog, what, error):
    """A share can answer with another error than "not found" for it."""
    gone = folder / "zz-temporary"
    if what == "a folder":
        gone.mkdir()
    elif what == "a database":
        database(gone).close()
    else:
        gone.write_bytes(b"t" * 5000)
    def goes(path):
        if gone.exists():
            gone.rmdir() if gone.is_dir() else gone.unlink()
        raise OSError(error, os.strerror(error), str(path))
    app = CustomFolderApp(str(folder))
    seen = app._look_to_back_up()
    monkeypatch.setattr(app, "_look_to_back_up", lambda: seen)
    if what == "a file":
        real = mounted.open_in_place
        monkeypatch.setattr(mounted, "open_in_place", lambda root, name: goes(name) if name == gone.name else real(root, name))
    elif what == "a database":
        real = sqlite_snapshot.copy_database
        monkeypatch.setattr(sqlite_snapshot, "copy_database",
                            lambda root, name, *args: goes(name) if name == gone.name else real(root, name, *args))
    elif what == "a folder":
        real = os.scandir
        monkeypatch.setattr(os, "scandir", lambda path=".": goes(path) if str(path) == str(gone) else real(path))
    else:
        real = mounted.zip_open_file
        monkeypatch.setattr(mounted, "zip_open_file", lambda zf, name, src, *args: (
            zf.writestr(name, b"half"), goes(name)) if name == gone.name else real(zf, name, src, *args))
    made = app.backup(str(tmp_path / "made"))
    archive_check._check("customfolder", made)
    assert "config.yml" in names(made) and gone.name not in {name.rstrip("/") for name in names(made)} - {f"{gone.name}/"}


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads everything")
def test_what_cant_be_read_still_fails_the_backup(folder, tmp_path):
    app = CustomFolderApp(str(folder))
    seen = app._look_to_back_up()
    app._look_to_back_up = lambda: seen
    (folder / "secret.key").chmod(0)
    assert "can't read secret.key" in refusal(lambda: app.backup(str(tmp_path / "made")))


@pytest.mark.parametrize("how", ["renamed", "unmounted", "emptied"])
def test_the_whole_folder_going_away_fails_the_backup(folder, tmp_path, monkeypatch, how):
    """Not a backup of the files copied so far, which would push older whole ones out."""
    app, real, copied = CustomFolderApp(str(folder)), mounted.zip_steady_file, []

    def zip_it(zf, name, *args, **kwargs):
        done = real(zf, name, *args, **kwargs)
        copied.append(name)
        if len(copied) == 2 and how == "emptied":  # the server's own disk is gone from behind its share
            for path in list(folder.iterdir()):
                path.rename(tmp_path / f"was-{path.name}")
        elif len(copied) == 2:
            folder.rename(tmp_path / "elsewhere")
            if how == "unmounted":  # the folder it was mounted on, on another disk
                folder.mkdir()
                (folder / "not mounted").write_text("")
                fstat, under = os.fstat, os.stat(folder).st_ino

                def other_disk(fd):
                    info = fstat(fd)
                    return os.stat_result((*info[:2], info.st_dev + 1, *info[3:])) if info.st_ino == under else info
                monkeypatch.setattr(os, "fstat", other_disk)
        return done
    monkeypatch.setattr(mounted, "zip_steady_file", zip_it)
    said = refusal(lambda: app.backup(str(tmp_path / "made")))
    assert said == f"customfolder: {folder} went away, or was emptied, while it was copied - check that it's still mounted"


def test_an_automounted_share_stays_mounted_and_isnt_taken_for_another(folder, tmp_path, monkeypatch):
    """stat() gives the automounter's own device while nothing has such a share open."""
    real, held = os.stat, []

    def idle(path, *args, **kwargs):
        info = real(path, *args, **kwargs)
        if str(path) != str(folder):
            return info
        held.append(str(folder) in [os.path.realpath(f"/proc/self/fd/{fd}") for fd in os.listdir("/proc/self/fd")])
        return os.stat_result((*info[:2], info.st_dev + len(held), *info[3:]))
    zip_it = mounted.zip_steady_file
    monkeypatch.setattr(mounted, "zip_steady_file", lambda *args, **kwargs: (os.stat(str(folder)), zip_it(*args, **kwargs))[1])
    monkeypatch.setattr(os, "stat", idle)
    assert "config.yml" in names(CustomFolderApp(str(folder)).backup(str(tmp_path / "made")))
    assert held[-1] and str(folder) not in [os.path.realpath(f"/proc/self/fd/{fd}") for fd in os.listdir("/proc/self/fd")]


def test_a_journals_own_journal_isnt_taken_for_an_encrypted_databases(folder, tmp_path):
    database(folder / "a.db", wal=False).close()
    for name in ("a.db-journal", "a.db-journal-journal", "a.db-wal-journal"):
        (folder / name).write_bytes(b"")
    made = names(make(folder, tmp_path))
    assert {"a.db", "a.db-journal-journal", "a.db-wal-journal"} <= made


@pytest.mark.parametrize("what", ["a journal", "a folder"])
def test_what_comes_and_goes_is_no_error(folder, tmp_path, monkeypatch, what):
    """Gone when it's looked at, and back when it's asked whether it's gone: an app writing all the time."""
    path = folder / "zz-journal"
    path.mkdir() if what == "a folder" else path.write_text("")
    name = "scandir" if what == "a folder" else "lstat"
    real, asked = getattr(os, name), []

    def at_first_not(where=".", *args, **kwargs):
        if str(where) == str(path) and (what == "a folder" or sys._getframe(1).f_code.co_name == "_see"):
            asked.append(where)
            raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), str(where))
        return real(where, *args, **kwargs)
    monkeypatch.setattr(os, name, at_first_not)
    CustomFolderApp(str(folder)).test_connection()
    assert asked

