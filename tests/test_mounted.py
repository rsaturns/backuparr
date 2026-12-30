"""apps.mounted: helpers shared by the drivers that work on a mounted folder."""
import errno
import io
import os
import shutil
import sqlite3
import stat
import types
import zipfile
import zlib

import pytest

from apps import mounted, sqlite_snapshot


class Boom(RuntimeError):
    pass


def test_require_dir_says_what_to_set_and_where_to_mount(tmp_path):
    with pytest.raises(Boom, match="^app: set the data folder - App's /config folder, mounted into this container$"):
        mounted.require_dir("", Boom, "app", "data folder", "App's /config folder", "mount it")
    with pytest.raises(Boom, match="doesn't exist in this container - mount it$"):
        mounted.require_dir(str(tmp_path / "nope"), Boom, "app", "data folder", "App's /config folder", "mount it")
    mounted.require_dir(str(tmp_path), Boom, "app", "data folder", "App's /config folder", "mount it")


def test_is_backup_zip_needs_every_name_and_a_sound_zip(tmp_path):
    path = tmp_path / "b.zip"
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("manifest.json", "{}")
        zf.writestr("db", "x")
    assert mounted.is_backup_zip(path, {"manifest.json", "db"})
    assert not mounted.is_backup_zip(path, {"manifest.json", "settings"})
    (tmp_path / "bad.zip").write_bytes(b"not a zip")
    assert not mounted.is_backup_zip(tmp_path / "bad.zip", {"manifest.json"})


def test_write_in_place_keeps_an_existing_files_mode_and_makes_a_new_one_readable(tmp_path):
    old_umask = os.umask(0o077)
    try:
        existing = tmp_path / "existing"
        existing.write_text("old")
        existing.chmod(0o600)
        mounted.write_in_place(io.BytesIO(b"new"), str(tmp_path), "existing", Boom, "app")
        mounted.write_in_place(io.BytesIO(b"fresh"), str(tmp_path), "created", Boom, "app")
    finally:
        os.umask(old_umask)
    assert existing.read_text() == "new" and stat.S_IMODE(existing.stat().st_mode) == 0o600
    assert (tmp_path / "created").read_text() == "fresh"
    assert stat.S_IMODE((tmp_path / "created").stat().st_mode) == 0o644


def test_write_in_place_sets_a_mode_before_emptying_the_file(tmp_path, monkeypatch):
    existing = tmp_path / "script.sh"
    existing.write_text("old")
    existing.chmod(0o644)
    sizes = []
    real_fchmod = os.fchmod

    def fchmod(fd, mode):
        sizes.append(os.fstat(fd).st_size)
        real_fchmod(fd, mode)
    monkeypatch.setattr(mounted.os, "fchmod", fchmod)
    assert mounted.write_in_place(io.BytesIO(b"new"), str(tmp_path), "script.sh", Boom, "app", mode=0o755) is True
    assert sizes == [3]  # the old contents were still there
    assert existing.read_text() == "new" and stat.S_IMODE(existing.stat().st_mode) == 0o755
    # Already that mode: not set again.
    assert mounted.write_in_place(io.BytesIO(b"newer"), str(tmp_path), "script.sh", Boom, "app", mode=0o755) is True
    assert sizes == [3]


def test_a_file_whose_mode_cant_be_changed_is_still_written_and_keeps_its_mode(tmp_path, monkeypatch, caplog):
    """An existing file Backuparr may write but doesn't own: changing its
    mode is refused, so it's replaced with its mode as it was, not left
    empty."""
    existing = tmp_path / "plugins/x/run.sh"
    existing.parent.mkdir(parents=True)
    existing.write_text("old")
    existing.chmod(0o644)

    def refused(fd, mode):
        raise PermissionError(1, "Operation not permitted")
    monkeypatch.setattr(mounted.os, "fchmod", refused)
    caplog.set_level("WARNING", logger="backuparr.apps.mounted")
    assert mounted.write_in_place(io.BytesIO(b"new"), str(tmp_path), "plugins/x/run.sh", Boom, "app",
                                  mode=0o755) is False
    assert existing.read_text() == "new" and stat.S_IMODE(existing.stat().st_mode) == 0o644
    assert ("app: couldn't set plugins/x/run.sh to mode 755, as Backuparr's user doesn't own it - it keeps mode 644"
            in caplog.text)


def test_a_new_files_and_folders_modes_can_be_given_and_never_change_what_is_there(tmp_path):
    """#290: Navidrome's plugin folders are private, and so can its settings file be."""
    (tmp_path / "plugins").mkdir(mode=0o750)
    (tmp_path / "plugins").chmod(0o750)
    (tmp_path / "there.toml").write_text("old")
    (tmp_path / "there.toml").chmod(0o640)
    old_umask = os.umask(0o077)
    try:
        for name in ("plugins/x/storage/kv", "there.toml", "new.toml"):
            assert mounted.write_in_place(io.BytesIO(b"new"), str(tmp_path), name, Boom, "app", new_mode=0o600,
                                          new_folder_mode=0o700) is True
    finally:
        os.umask(old_umask)

    def mode(name):
        return stat.S_IMODE((tmp_path / name).stat().st_mode)
    assert [mode(n) for n in ("plugins", "plugins/x", "plugins/x/storage", "plugins/x/storage/kv")] == \
        [0o750, 0o700, 0o700, 0o600]
    assert mode("there.toml") == 0o640 and mode("new.toml") == 0o600


@pytest.mark.parametrize("backed_up, restored", [(0o600, 0o600), (0o644, 0o644), (0o755, 0o755), (0o666, 0o644),
                                                 (0o777, 0o755), (0o4755, 0o755), (0, 0o644)])
def test_a_restored_mode_is_the_backed_up_one_never_group_or_world_writable(backed_up, restored):
    info = zipfile.ZipInfo("data/plugins/_data/x/creds.json")
    info.external_attr = (stat.S_IFREG | backed_up) << 16 if backed_up else 0
    assert mounted.restored_mode(info) == restored


def test_a_file_zipped_from_a_folder_keeps_its_contents_time_and_mode(tmp_path):
    (tmp_path / "run.sh").write_text("#!/bin/sh\n")
    (tmp_path / "run.sh").chmod(0o750)
    os.utime(tmp_path / "run.sh", (0, 0))  # before 1980, which zip can't hold
    with zipfile.ZipFile(tmp_path / "b.zip", "w") as zf, open(tmp_path / "run.sh", "rb") as src:
        assert mounted.zip_open_file(zf, "data/run.sh", src, 0o750, zipfile.ZIP_STORED) == 10
    with zipfile.ZipFile(tmp_path / "b.zip") as zf:
        info = zf.getinfo("data/run.sh")
        assert zf.read(info) == b"#!/bin/sh\n" and info.date_time[0] == 1980
        assert info.external_attr >> 16 == stat.S_IFREG | 0o750 and info.compress_type == zipfile.ZIP_STORED


@pytest.mark.parametrize("name, safe", [("a", True), ("a/b.txt", True), ("a/../b", False), ("./a", False),
                                        ("a//b", False), ("", False), ("a\\b", False), ("a\0b", False), ("/a", False)])
def test_only_plain_names_stay_inside_a_folder(name, safe, caplog):
    assert mounted.safe_parts(name.split("/")) is safe
    assert mounted.cant_keep(name, "app") is not safe


def test_what_a_restore_couldnt_write_is_named(tmp_path):
    if os.geteuid() == 0:
        pytest.skip("root writes every file")
    (tmp_path / "closed").mkdir()
    (tmp_path / "file").write_text("x")
    assert mounted.unwritable(str(tmp_path), ["file", "new/deep/file"]) is None
    (tmp_path / "file").chmod(0o444)
    (tmp_path / "closed").chmod(0o500)
    try:
        assert mounted.unwritable(str(tmp_path), ["new", "file"]) == str(tmp_path / "file")
        assert mounted.unwritable(str(tmp_path), ["closed/a/b"]) == str(tmp_path / "closed")
        (tmp_path / "closed").chmod(0o600)  # writable, but it can't be entered
        assert mounted.unwritable(str(tmp_path), ["closed/a/b"]) == str(tmp_path / "closed")
    finally:
        (tmp_path / "closed").chmod(0o755)


def test_only_what_a_restore_makes_is_given_away_and_a_refusal_doesnt_stop_it(tmp_path, monkeypatch, caplog):
    """#290's second review: Backuparr as root, the app as another user."""
    (tmp_path / "there").mkdir()
    (tmp_path / "there/old").write_text("old")
    given = []

    def fchown(fd, uid, gid):
        given.append((os.path.relpath(os.readlink(f"/proc/self/fd/{fd}"), tmp_path), uid, gid))
        if len(given) == 3:
            raise PermissionError(1, "Operation not permitted")
    monkeypatch.setattr(mounted.os, "fchown", fchown)
    for name in ("there/old", "there/sub/new", "there/sub/refused"):
        mounted.write_in_place(io.BytesIO(b"x"), str(tmp_path), name, Boom, "app", new_owner=(1000, 100))
    assert given == [("there/sub", 1000, 100), ("there/sub/new", 1000, 100), ("there/sub/refused", 1000, 100)]
    assert (tmp_path / "there/sub/refused").read_bytes() == b"x"
    assert "app: couldn't give there/sub/refused to user 1000 (Operation not permitted)" in caplog.text


def test_a_folder_where_a_file_goes_is_refused_before_anything_is_written(tmp_path):
    (tmp_path / "a/folder").mkdir(parents=True)
    (tmp_path / "file").write_text("x")
    os.mkfifo(tmp_path / "pipe")
    mounted.refuse_not_files(str(tmp_path), ["file", "new", "new/deeper", "file/below"], Boom, "app")
    for name in ("a/folder", "pipe"):
        with pytest.raises(Boom, match=f"^app: {name} in .* isn't a file - Backuparr won't write over it$"):
            mounted.refuse_not_files(str(tmp_path), ["file", name], Boom, "app")


def test_claim_database_is_refused_while_another_connection_writes(tmp_path):
    path = str(tmp_path / "app.db")
    db = sqlite3.connect(path, isolation_level=None)
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("CREATE TABLE t (x)")
    db.execute("BEGIN IMMEDIATE")
    try:
        with pytest.raises(Boom, match="^app: stop App before restoring - its database is in use"):
            mounted.claim_database(path, Boom, "app", "App")
    finally:
        db.execute("ROLLBACK")
        db.close()
    mounted.claim_database(path, Boom, "app", "App")
    assert not os.path.exists(path + "-wal")


def test_remove_journal_files(tmp_path):
    (tmp_path / "db").mkdir()
    for suffix in ("-wal", "-shm"):
        (tmp_path / f"db/app.db{suffix}").write_text("")
    mounted.remove_journal_files(str(tmp_path), "db/app.db")
    mounted.remove_journal_files(str(tmp_path), "db/app.db")  # nothing left to remove
    mounted.remove_journal_files(str(tmp_path), "gone/app.db")
    assert list((tmp_path / "db").iterdir()) == []


@pytest.fixture
def two_folders(tmp_path):
    """(the app's folder, another folder with files of the same names)."""
    app, other = tmp_path / "app", tmp_path / "other"
    for folder in (app / "data/playlists/b", other):
        folder.mkdir(parents=True)
        for name in ("auth.json", "app.db-wal"):
            (folder / name).write_text("")
    return app, other


def test_nothing_is_deleted_in_a_linked_folder(two_folders):
    app, other = two_folders
    (app / "linked").symlink_to(other)
    for delete in (lambda: mounted.remove_in_place(str(app), "linked/auth.json"),
                   lambda: mounted.remove_journal_files(str(app), "linked/app.db"),
                   lambda: mounted.remove_others(str(app), "linked", set())):
        with pytest.raises(OSError):
            delete()
    assert sorted(os.listdir(other)) == ["app.db-wal", "auth.json"]


def test_a_link_is_deleted_itself_never_the_file_it_leads_to(two_folders):
    app, other = two_folders
    for name in ("data/playlists/link", "data/playlists/b/link"):
        (app / name).symlink_to(other / "auth.json")
    mounted.remove_in_place(str(app), "data/playlists/link")
    mounted.remove_others(str(app), "data/playlists", {"data/playlists/b/auth.json"})
    assert os.listdir(app / "data/playlists/b") == ["auth.json"] and (other / "auth.json").exists()


def test_a_folder_that_stays_neednt_be_deletable(tmp_path):
    """One whose parent Backuparr can't write in: Linux says that before it
    says the folder isn't empty."""
    (tmp_path / "p/kept").mkdir(parents=True)
    for name in ("kept.json", "new.json"):
        (tmp_path / "p/kept" / name).write_text("")
    (tmp_path / "p").chmod(0o555)
    try:
        mounted.remove_others(str(tmp_path), "p", {"p/kept/kept.json"})
    finally:
        (tmp_path / "p").chmod(0o755)
    assert os.listdir(tmp_path / "p/kept") == ["kept.json"]


def test_a_whole_folder_thats_gone_isnt_a_file_thats_gone(tmp_path):
    """A backup leaves out a file that's gone, but fails without its folder."""
    assert mounted.open_in_place(str(tmp_path), "gone.json") is None and mounted.open_in_place(str(tmp_path), "gone/a.json") is None
    with pytest.raises(FileNotFoundError):
        mounted.open_in_place(str(tmp_path / "unmounted"), "a.json")


def test_what_a_backup_doesnt_hold_is_removed_with_the_folders_left_empty(tmp_path):
    for name in ("p/kept.json", "p/new.json", "p/empty/deep/new.json", "p/half/kept.json", "p/half/new.json", "q/new.json"):
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text("")
    (tmp_path / "p/linked").symlink_to(tmp_path / "q")
    mounted.remove_others(str(tmp_path), "p", {"p/kept.json", "p/half/kept.json"})
    mounted.remove_others(str(tmp_path), "never/made", set())
    left = sorted(str(p.relative_to(tmp_path)) for p in tmp_path.rglob("*"))
    assert left == ["p", "p/half", "p/half/kept.json", "p/kept.json", "p/linked", "q", "q/new.json"]



# --- write_archive (#196) -----------------------------------------------------

JPEG = b"\xff\xd8\xff\xe0" + b"\0" * 300
PNG = b"\x89PNG\r\n\x1a\n" + b"\0" * 300
WEBP = b"RIFF\0\0\0\0WEBP" + b"\0" * 300


def app_folder(root):
    (root / "metadata/library/aa").mkdir(parents=True)
    (root / "metadata/library/aa/poster.jpg").write_bytes(JPEG)
    (root / "metadata/library/aa/logo.png").write_bytes(PNG)
    (root / "metadata/library/aa/backdrop").write_bytes(WEBP)  # Plex's images have no extension.
    (root / "metadata/library/aa/item.nfo").write_text("<nfo>" + "x" * 300 + "</nfo>")
    (root / "config").mkdir()
    (root / "config/system.xml").write_text("<cfg/>")
    return root


def test_write_archive_takes_staged_files_then_the_apps_files_read_where_they_are(tmp_path):
    root = app_folder(tmp_path / "app")
    (tmp_path / "stage/data").mkdir(parents=True)
    (tmp_path / "stage/data/library.db").write_bytes(b"snapshot")
    (tmp_path / "stage/backuparr-app.json").write_text("{}")
    added = mounted.write_archive(str(tmp_path / "out.zip"), str(tmp_path / "stage"),
                                  [(str(root / "metadata"), "metadata"), (str(root / "config/system.xml"), "config/system.xml"),
                                   (str(root / "missing"), "missing")], str(root), Boom, "app", "App")
    with zipfile.ZipFile(tmp_path / "out.zip") as zf:
        assert zf.testzip() is None
        assert zf.namelist() == ["backuparr-app.json", "data/library.db", "metadata/library/aa/backdrop",
                                 "metadata/library/aa/item.nfo", "metadata/library/aa/logo.png",
                                 "metadata/library/aa/poster.jpg", "config/system.xml"]
        assert zf.read("metadata/library/aa/poster.jpg") == JPEG
        kinds = {i.filename: i.compress_type for i in zf.infolist()}
    assert added == 5
    # Images are compressed already: stored as they are; anything else is deflated.
    assert {n: kinds[n] for n in kinds if n.startswith("metadata/")} == {
        "metadata/library/aa/backdrop": zipfile.ZIP_STORED, "metadata/library/aa/logo.png": zipfile.ZIP_STORED,
        "metadata/library/aa/poster.jpg": zipfile.ZIP_STORED, "metadata/library/aa/item.nfo": zipfile.ZIP_DEFLATED}


def test_write_archive_follows_symlinks_only_inside_the_mounted_folder(tmp_path):
    root = app_folder(tmp_path / "app")
    (tmp_path / "secret").write_text("Backuparr's own file")
    links = root / "metadata/links"
    links.mkdir()
    (links / "inside").symlink_to(root / "metadata/library/aa/poster.jpg")
    (links / "outside").symlink_to(tmp_path / "secret")
    (links / "dangling").symlink_to(root / "gone")
    (root / "metadata/out-dir").symlink_to(tmp_path, target_is_directory=True)
    (tmp_path / "stage").mkdir()
    mounted.write_archive(str(tmp_path / "out.zip"), str(tmp_path / "stage"), [(str(root / "metadata"), "metadata")],
                          str(root), Boom, "app", "App")
    with zipfile.ZipFile(tmp_path / "out.zip") as zf:
        names = zf.namelist()
        assert zf.read("metadata/links/inside") == JPEG
    assert "metadata/links/outside" not in names and "metadata/links/dangling" not in names
    assert not any("secret" in n or n.startswith("metadata/out-dir") for n in names)


def test_write_archive_skips_a_file_the_app_removed_meanwhile(tmp_path, monkeypatch):
    root = app_folder(tmp_path / "app")
    (tmp_path / "stage").mkdir()
    real = zipfile.ZipFile.write

    def write(self, filename, *args, **kwargs):
        if filename.endswith("logo.png"):
            raise FileNotFoundError(2, "No such file or directory", filename)
        return real(self, filename, *args, **kwargs)

    monkeypatch.setattr(zipfile.ZipFile, "write", write)
    added = mounted.write_archive(str(tmp_path / "out.zip"), str(tmp_path / "stage"), [(str(root / "metadata"), "metadata")],
                                  str(root), Boom, "app", "App")
    with zipfile.ZipFile(tmp_path / "out.zip") as zf:
        assert "metadata/library/aa/logo.png" not in zf.namelist()
    assert added == 3


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads any file")
def test_write_archive_stops_at_a_file_or_folder_it_cant_read(tmp_path):
    root = app_folder(tmp_path / "app")
    (tmp_path / "stage").mkdir()
    poster = root / "metadata/library/aa/poster.jpg"
    poster.chmod(0)
    try:
        with pytest.raises(Boom, match=r"^app: can't read metadata/library/aa/poster.jpg in .* run Backuparr with App's PUID:PGID"):
            mounted.write_archive(str(tmp_path / "out.zip"), str(tmp_path / "stage"), [(str(root / "metadata"), "metadata")],
                                  str(root), Boom, "app", "App")
    finally:
        poster.chmod(0o644)
    folder = root / "metadata/library"
    folder.chmod(0)
    try:
        with pytest.raises(Boom, match=r"^app: can't read metadata/library in "):
            mounted.write_archive(str(tmp_path / "out.zip"), str(tmp_path / "stage"), [(str(root / "metadata"), "metadata")],
                                  str(root), Boom, "app", "App")
    finally:
        folder.chmod(0o755)


def test_write_files_makes_folders_readable_and_check_writable_refuses_first(tmp_path, monkeypatch):
    archive = tmp_path / "b.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("metadata/library/aa/poster.jpg", JPEG)
    root = tmp_path / "app"
    root.mkdir()
    with zipfile.ZipFile(archive) as zf:
        members = zf.infolist()
        old_umask = os.umask(0o077)
        try:
            mounted.check_writable(members, str(root), Boom, "app", "App")
            mounted.write_files(zf, members, str(root), Boom, "app")
        finally:
            os.umask(old_umask)
        assert (root / "metadata/library/aa/poster.jpg").read_bytes() == JPEG
        assert stat.S_IMODE((root / "metadata/library").stat().st_mode) == 0o755
        monkeypatch.setattr(mounted.os, "access", lambda path, mode: False)
        with pytest.raises(Boom, match=r"^app: can't write metadata/library/aa/poster.jpg in .* give it write access to App's files$"):
            mounted.check_writable(members, str(root), Boom, "app", "App")


# --- never through a link (GHSA-r2gf-f7v8-j7g2) ------------------------------

@pytest.fixture
def outside(tmp_path):
    """A file and a folder outside the app's folder, as Backuparr's own
    auth.json and config folder would be."""
    secret = tmp_path / "outside" / "auth.json"
    secret.parent.mkdir()
    secret.write_text("Backuparr's login")
    root = tmp_path / "app"
    root.mkdir()
    return root, secret


def test_a_link_at_the_file_is_refused_and_its_target_left_alone(outside):
    root, secret = outside
    (root / "settings.json").symlink_to(secret)
    with pytest.raises(Boom, match=r"^app: settings.json in .*/app is a link - Backuparr won't write through it$"):
        mounted.write_in_place(io.BytesIO(b"attacker"), str(root), "settings.json", Boom, "app")
    assert secret.read_text() == "Backuparr's login"


def test_a_dangling_link_makes_no_file_where_it_points(outside):
    root, secret = outside
    (root / "settings.json").symlink_to(secret.parent / "new.json")
    with pytest.raises(Boom, match="is a link"):
        mounted.copy_in_place(str(secret), str(root), "settings.json", Boom, "app")
    assert not (secret.parent / "new.json").exists()


def test_a_linked_folder_on_the_way_is_refused(outside):
    root, secret = outside
    (root / "db").symlink_to(secret.parent)
    with pytest.raises(Boom, match=r"^app: db in .*/app is a link - Backuparr won't write through it$"):
        mounted.write_in_place(io.BytesIO(b"attacker"), str(root), "db/auth.json", Boom, "app")
    with pytest.raises(Boom, match="^app: db in .* is a link"):
        mounted.write_in_place(io.BytesIO(b"x"), str(root), "db/sub/new.json", Boom, "app")
    assert secret.read_text() == "Backuparr's login" and os.listdir(secret.parent) == ["auth.json"]


def test_something_other_than_a_file_or_folder_is_refused(outside):
    root, _secret = outside
    os.mkfifo(root / "pipe")  # would block an ordinary open for writing
    (root / "folder").mkdir()
    (root / "file").write_text("x")
    with pytest.raises(Boom, match="^app: pipe in .* isn't a file - Backuparr won't write over it$"):
        mounted.write_in_place(io.BytesIO(b"x"), str(root), "pipe", Boom, "app")
    with pytest.raises(Boom, match="^app: folder in .* isn't a file"):
        mounted.write_in_place(io.BytesIO(b"x"), str(root), "folder", Boom, "app")
    with pytest.raises(Boom, match="^app: file in .* isn't a folder"):
        mounted.write_in_place(io.BytesIO(b"x"), str(root), "file/x", Boom, "app")


def test_a_mounted_folder_that_is_itself_a_link_is_written_into(tmp_path):
    """Where the folder is mounted is the admin's setting."""
    real = tmp_path / "real"
    real.mkdir()
    (tmp_path / "mount").symlink_to(real)
    mounted.write_in_place(io.BytesIO(b"ok"), str(tmp_path / "mount"), "sub/file", Boom, "app", mode=0o640)
    assert (real / "sub/file").read_bytes() == b"ok" and stat.S_IMODE((real / "sub/file").stat().st_mode) == 0o640


def test_refuse_links_checks_before_anything_is_written(outside):
    root, secret = outside
    (root / "data").mkdir()
    (root / "data" / "library.db").symlink_to(secret)
    mounted.refuse_links(str(root), ["settings.json", "new/folder/file", "data/other.db"], Boom, "app")  # missing is fine
    with pytest.raises(Boom, match=r"^app: data/library.db in .* is a link"):
        mounted.refuse_links(str(root), ["settings.json", "data/library.db"], Boom, "app")
    archive = root.parent / "b.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("data/a.db", "a")
        zf.writestr("data/library.db", "b")
    with zipfile.ZipFile(archive) as zf:
        with pytest.raises(Boom, match="is a link"):
            mounted.check_writable(zf.infolist(), str(root), Boom, "app", "App")
    assert not (root / "data" / "a.db").exists() and secret.read_text() == "Backuparr's login"


def test_a_link_swapped_in_after_the_check_is_still_refused(outside, monkeypatch):
    """The folders and the file are opened without following a link, not
    just checked first."""
    root, secret = outside
    (root / "db").mkdir()
    mounted.refuse_links(str(root), ["db/db.sqlite3"], Boom, "app")
    (root / "db").rmdir()
    (root / "db").symlink_to(secret.parent)
    with pytest.raises(Boom, match="is a link"):
        mounted.write_in_place(io.BytesIO(b"x"), str(root), "db/auth.json", Boom, "app")
    assert secret.read_text() == "Backuparr's login"


def test_open_in_place_reads_a_file_but_never_through_a_link(tmp_path):
    """#301's review: a file listed for a backup and swapped for a link, or a
    folder on its way swapped for one, can't take Backuparr's files in."""
    root = tmp_path / "app"
    (root / "attachments" / "c1").mkdir(parents=True)
    (root / "attachments" / "c1" / "f1").write_bytes(b"attachment")
    outside = tmp_path / "outside"
    (outside / "c1").mkdir(parents=True)
    (outside / "c1" / "f1").write_bytes(b"Backuparr's own")
    with mounted.open_in_place(str(root), "attachments/c1/f1") as f:
        assert f.read() == b"attachment"
    os.remove(root / "attachments" / "c1" / "f1")
    os.symlink(outside / "c1" / "f1", root / "attachments" / "c1" / "f1")
    assert mounted.open_in_place(str(root), "attachments/c1/f1") is None
    shutil.rmtree(root / "attachments")
    os.symlink(outside, root / "attachments")
    assert mounted.open_in_place(str(root), "attachments/c1/f1") is None
    assert mounted.open_in_place(str(root), "gone/f1") is None and mounted.open_in_place(str(root), "gone") is None
    os.mkfifo(root / "fifo")
    assert mounted.open_in_place(str(root), "fifo") is None


# ---- lock_held (#294: AdGuard Home's sessions.db, a bbolt database) ----------

def test_a_flock_held_by_another_open_file_is_seen_and_never_kept(tmp_path):
    import fcntl
    (tmp_path / "data").mkdir()
    db = tmp_path / "data" / "sessions.db"
    db.write_bytes(b"bbolt")
    assert mounted.lock_held(str(tmp_path), "data/sessions.db") is False
    # Nothing kept: an exclusive lock, as bbolt takes, is still free to take.
    with open(db, "rb") as app:
        fcntl.flock(app.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert mounted.lock_held(str(tmp_path), "data/sessions.db") is True
        fcntl.flock(app.fileno(), fcntl.LOCK_UN)
    # A shared lock (a read-only bbolt) doesn't stop a shared one either.
    with open(db, "rb") as app:
        fcntl.flock(app.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
        assert mounted.lock_held(str(tmp_path), "data/sessions.db") is False


def test_a_lock_cant_be_told_without_a_regular_file(tmp_path):
    import os
    (tmp_path / "data").mkdir()
    assert mounted.lock_held(str(tmp_path), "data/sessions.db") is None  # missing
    (tmp_path / "elsewhere.db").write_bytes(b"x")
    os.symlink(tmp_path / "elsewhere.db", tmp_path / "data" / "sessions.db")
    assert mounted.lock_held(str(tmp_path), "data/sessions.db") is None  # a link
    os.remove(tmp_path / "data" / "sessions.db")
    os.mkfifo(tmp_path / "data" / "sessions.db")
    assert mounted.lock_held(str(tmp_path), "data/sessions.db") is None  # not a file, and no hang


def test_a_filesystem_that_refuses_flock_cant_tell(tmp_path, monkeypatch):
    import errno
    (tmp_path / "sessions.db").write_bytes(b"x")

    def refuse(fd, operation):
        raise OSError(errno.ENOLCK, "No locks available")
    monkeypatch.setattr(mounted.fcntl, "flock", refuse)
    assert mounted.lock_held(str(tmp_path), "sessions.db") is None


# --- the disk a restore writes on -------------------------------------------

@pytest.fixture
def ext4(monkeypatch):
    monkeypatch.setattr(sqlite_snapshot, "filesystem_type", lambda path: "ext4")


@pytest.fixture
def disk(monkeypatch, ext4):
    def with_free(free, blocks=1000):
        monkeypatch.setattr(mounted.os, "statvfs", lambda path: type("Disk", (), {"f_blocks": blocks, "f_bavail": free, "f_frsize": 1_000_000}))
    return with_free


def test_a_restore_that_wont_fit_is_refused(tmp_path, disk):
    with open(tmp_path / "app.db", "wb") as f:
        f.truncate(400_000_000)
    disk(free=100)
    mounted.require_room([(str(tmp_path), {"app.db": 500_000_000})], Boom, "app")  # the old file makes room for the new one
    with pytest.raises(Boom, match=rf"^app: the restore needs 1200 MB of free space in {tmp_path}, which has 100 MB, so nothing was "
                                   "restored - free some space first$"):
        mounted.require_room([(str(tmp_path), {"app.db": 500_000_000, "new/file": 1_100_000_000})], Boom, "app")


def test_room_is_counted_in_the_order_the_files_are_written(tmp_path, disk):
    with open(tmp_path / "app.db", "wb") as f:
        f.truncate(400_000_000)
    disk(free=100)
    mounted.require_room([(str(tmp_path), {"app.db": 100_000_000, "new": 350_000_000})], Boom, "app")
    with pytest.raises(Boom, match="needs 350 MB of free space"):
        mounted.require_room([(str(tmp_path), {"new": 350_000_000, "app.db": 100_000_000})], Boom, "app")


@pytest.fixture
def mounts(monkeypatch, ext4):
    """mounts({folder: MB free}): a disk of its own is mounted at each folder."""
    def mount(free):
        def disk_of(path):
            inside = [folder for folder in map(str, free) if f"{path}/".startswith(f"{folder}/")]
            return max(inside, key=len, default=None)

        def on_its_disk(real):
            def call(path, **kwargs):
                info, disk = real(path, **kwargs), disk_of(path)
                return types.SimpleNamespace(st_dev=disk, st_size=info.st_size) if disk else info
            return call
        monkeypatch.setattr(mounted.os, "stat", on_its_disk(os.stat))
        monkeypatch.setattr(mounted.os, "lstat", on_its_disk(os.lstat))
        monkeypatch.setattr(mounted.os, "statvfs", lambda path: types.SimpleNamespace(
            f_blocks=1000, f_bavail={str(folder): left for folder, left in free.items()}[disk_of(path)], f_frsize=1_000_000))
    return mount


def test_folders_on_one_disk_share_its_room(tmp_path, mounts):
    """AdGuard Home's two folders: each fits on its own, but not both."""
    work, conf = tmp_path / "work", tmp_path / "conf"
    places = [(str(work), {"stats.db": 60_000_000}), (str(conf), {"AdGuardHome.yaml": 60_000_000})]
    work.mkdir()
    conf.mkdir()
    mounts({work: 100, conf: 100})
    mounted.require_room(places, Boom, "app")
    mounts({tmp_path: 100})
    with pytest.raises(Boom, match=rf"needs 120 MB of free space in {work}, which has 100 MB"):
        mounted.require_room(places, Boom, "app")


def test_a_disk_mounted_inside_the_apps_folder_has_room_of_its_own(tmp_path, mounts):
    """Plex's metadata, say, on a disk other than its database's."""
    metadata = tmp_path / "Metadata"
    (metadata / "Movies").mkdir(parents=True)
    sizes = {"Metadata/Movies/new/poster.jpg": 20_000_000, "Metadata/Shows/new.jpg": 5_000_000, "app.db": 1_000_000}
    mounts({tmp_path: 5, metadata: 500})
    mounted.require_room([(f"{tmp_path}/", sizes)], Boom, "app")
    mounts({tmp_path: 500, metadata: 5})
    with pytest.raises(Boom, match=rf"needs 25 MB of free space in {metadata}, which has 5 MB"):
        mounted.require_room([(str(tmp_path), sizes)], Boom, "app")
    # A single file can be mounted too.
    (tmp_path / "app.db").write_bytes(b"")
    mounts({tmp_path: 500, metadata: 500, tmp_path / "app.db": 0})
    with pytest.raises(Boom, match=rf"needs 1 MB of free space in {tmp_path}/app.db, which has 0 MB"):
        mounted.require_room([(str(tmp_path), sizes)], Boom, "app")


@pytest.mark.parametrize("kind, refused", [
    ("ext4", True), ("xfs", True), ("btrfs", False), ("zfs", False), ("nfs4", False), ("fuse.shfs", False), (None, False)])
def test_a_disk_that_can_compress_the_files_isnt_refused(tmp_path, disk, monkeypatch, caplog, kind, refused):
    """A database can take a third of its size there. What doesn't fit after
    all stops partway, and says so."""
    asked = []
    disk(free=4000)
    monkeypatch.setattr(sqlite_snapshot, "filesystem_type", lambda path: asked.append(path) or kind)
    short = f"app: the restore needs 6000 MB of free space in {tmp_path}, which has 4000 MB"
    if refused:
        with pytest.raises(Boom, match=f"^{short}, so nothing was restored - free some space first$"):
            mounted.require_room([(str(tmp_path), {"library.db": 6_000_000_000})], Boom, "app")
    else:
        mounted.require_room([(str(tmp_path), {"library.db": 6_000_000_000})], Boom, "app")
        assert f"{short}: it's tried all the same, as that disk may compress the files" in caplog.text
    assert asked == [str(tmp_path)]


def test_root_can_use_what_a_disk_keeps_for_it(tmp_path, ext4, monkeypatch):
    """5% of an ext4 disk by default, 50 GB of a 1 TB one, once it's full for
    everyone else."""
    monkeypatch.setattr(mounted.os, "statvfs", lambda path: types.SimpleNamespace(f_blocks=1000, f_bavail=0, f_bfree=50, f_frsize=1_000_000))
    with pytest.raises(Boom, match="which has 0 MB"):
        mounted.require_room([(str(tmp_path), {"app.db": 40_000_000})], Boom, "app")
    monkeypatch.setattr(mounted.os, "geteuid", lambda: 0)
    mounted.require_room([(str(tmp_path), {"app.db": 40_000_000})], Boom, "app")
    with pytest.raises(Boom, match="needs 60 MB of free space in .*, which has 50 MB"):
        mounted.require_room([(str(tmp_path), {"app.db": 60_000_000})], Boom, "app")


def test_a_disk_that_cant_say_what_is_free_isnt_refused(tmp_path, disk, monkeypatch):
    disk(free=0, blocks=0)  # some network and FUSE folders
    mounted.require_room([(str(tmp_path), {"app.db": 500})], Boom, "app")

    def unknown(path):
        raise OSError(errno.ENOSYS, "Function not implemented")
    monkeypatch.setattr(mounted.os, "statvfs", unknown)
    mounted.require_room([(str(tmp_path), {"app.db": 500})], Boom, "app")


@pytest.mark.parametrize("error, reason", [
    (OSError(errno.ENOSPC, "No space left on device"), "No space left on device"),
    (Boom("app: db in /x is a link"), "db in /x is a link"),
    (zipfile.BadZipFile("Bad CRC-32 for file 'db'"), "the backup is damaged"), (zlib.error("invalid block type"), "the backup is damaged"),
    (NotImplementedError("That compression method is not supported"), "the backup is damaged"),
    (UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte"), "the backup is damaged")])
def test_an_error_among_a_restores_writes_says_what_to_do(error, reason):
    # A file is emptied before it's filled, so the app is left with part of each.
    with pytest.raises(Boom) as caught:
        with mounted.writing(Boom, "app", "App"):
            raise error
    assert str(caught.value) == f"app: the restore stopped partway ({reason}) - restore again before starting App"


# ---- a folder whole: times, empty folders, read-only files (#338) -------------

def _zipped(path, build):
    with zipfile.ZipFile(path, "w") as zf:
        build(zf)
    return zipfile.ZipFile(path)


@pytest.mark.parametrize("when", [1_600_000_001, 0, -86_400, 2**31 - 1])
def test_a_files_time_is_kept_to_the_second_and_put_back(tmp_path, when):
    """Zip's own time is local, in steps of 2 s, and starts in 1980."""
    source = tmp_path / "file"
    source.write_text("x")
    os.utime(source, (when, when))
    with open(source, "rb") as src, _zipped(tmp_path / "b.zip", lambda zf: mounted.zip_open_file(zf, "f", src, 0o644)) as zf:
        info = zf.getinfo("f")
    assert mounted.zipped_time(info) == when
    (tmp_path / "app").mkdir()
    assert mounted.write_in_place(io.BytesIO(b"y" * 100), str(tmp_path / "app"), "f", Boom, "app",
                                  mtime=mounted.zipped_time(info)) is True
    assert os.stat(tmp_path / "app/f").st_mtime == when


def test_a_time_the_zip_cant_hold_is_left_to_zips_own(tmp_path):
    source = tmp_path / "file"
    source.write_text("x")
    os.utime(source, (2**31, 2**31))
    with open(source, "rb") as src, _zipped(tmp_path / "b.zip", lambda zf: mounted.zip_open_file(zf, "f", src, 0o644)) as zf:
        assert mounted.zipped_time(zf.getinfo("f")) is None


@pytest.mark.parametrize("extra", [b"", b"UT", b"UT\x05\x00", b"UT\x05\x00\x01\x00", b"UT\x01\x00\x02", b"\xff\xff\xff\xff"])
def test_a_damaged_time_field_is_no_time(extra):
    info = zipfile.ZipInfo("f")
    info.extra = extra
    assert mounted.zipped_time(info) is None


def test_the_time_is_found_after_another_programs_field():
    info = zipfile.ZipInfo("f")
    info.extra = b"\x75\x70\x02\x00ab" + mounted._time_field(1_600_000_001)
    assert mounted.zipped_time(info) == 1_600_000_001


def test_a_read_only_file_is_only_written_over_when_asked(tmp_path):
    if os.geteuid() == 0:
        pytest.skip("root writes everywhere")
    existing = tmp_path / "object"
    existing.write_text("old")
    existing.chmod(0o444)
    with pytest.raises(PermissionError):
        mounted.write_in_place(io.BytesIO(b"new"), str(tmp_path), "object", Boom, "app")
    assert existing.read_text() == "old"
    assert mounted.write_in_place(io.BytesIO(b"new"), str(tmp_path), "object", Boom, "app", mode=0o444, read_only=True) is True
    assert existing.read_text() == "new" and stat.S_IMODE(existing.stat().st_mode) == 0o444


def test_a_folder_is_made_opened_up_and_finished(tmp_path):
    (tmp_path / "closed").mkdir()
    (tmp_path / "closed").chmod(0o500)
    for name in ("new", "new/inner", "closed"):
        mounted.make_folder(str(tmp_path), name, Boom, "app")
        assert os.access(tmp_path / name, os.W_OK)
    assert mounted.finish_folder(str(tmp_path), "new/inner", 0o750, 1_600_000_001, "app") is True
    info = os.stat(tmp_path / "new/inner")
    assert stat.S_IMODE(info.st_mode) == 0o750 and info.st_mtime == 1_600_000_001
    (tmp_path / "link").symlink_to(tmp_path / "new")
    with pytest.raises(Boom, match="is a link"):
        mounted.make_folder(str(tmp_path), "link", Boom, "app")
    with pytest.raises(OSError):
        mounted.finish_folder(str(tmp_path), "link", 0o777, None, "app")
    assert stat.S_IMODE(os.stat(tmp_path / "new").st_mode) == 0o700  # private until it's finished
    (tmp_path / "file").write_text("x")
    with pytest.raises(Boom, match="isn't a folder"):
        mounted.make_folder(str(tmp_path), "file", Boom, "app")


def test_an_entry_taken_back_leaves_no_trace(tmp_path):
    def build(zf):
        zf.writestr("first", b"1")
        start = zf.start_dir
        zf.writestr("again", os.urandom(50_000))
        mounted._take_back(zf, start)
        zf.writestr("again", b"short")
    with _zipped(tmp_path / "b.zip", build) as zf:
        assert zf.testzip() is None and zf.namelist() == ["first", "again"] and zf.read("again") == b"short"
    assert os.path.getsize(tmp_path / "b.zip") < 400


def test_a_socket_is_not_a_file_to_open(tmp_path, monkeypatch):
    import socket
    monkeypatch.chdir(tmp_path)  # a socket's path has to be short
    with socket.socket(socket.AF_UNIX) as listening:
        listening.bind("s")
        assert mounted.open_in_place(str(tmp_path), "s") is None


def test_a_files_state_is_asked_of_its_server(tmp_path, monkeypatch):
    """#338: over SMB, os.stat() answers from this machine's memory for a second or more."""
    (tmp_path / "f").write_text("x")
    info = os.stat(tmp_path / "f")
    want = (info.st_ino, info.st_size, info.st_mtime_ns)
    folder = os.open(tmp_path, os.O_RDONLY)
    try:
        with open(tmp_path / "f") as f:
            asked = []
            if hasattr(os, "statx"):
                real = os.statx
                monkeypatch.setattr(os, "statx", lambda *a, **k: asked.append(k["flags"]) or real(*a, **k))
            assert mounted.as_it_is(f.fileno()) == mounted.as_it_is("f", folder) == want
            # Without the second flag, SMB's client says for a second that a new file isn't there (#338).
            assert asked == ([os.AT_STATX_FORCE_SYNC | os.AT_NO_AUTOMOUNT] * 2 if hasattr(os, "statx") else [])

            def refused(*args, **kwargs):  # an old kernel, or Docker's filter
                raise OSError(38, "Function not implemented")
            for name in ("AT_STATX_FORCE_SYNC", "AT_NO_AUTOMOUNT", "STATX_BASIC_STATS"):
                monkeypatch.setattr(os, name, 0, raising=False)
            monkeypatch.setattr(os, "statx", refused, raising=False)
            assert mounted.as_it_is(f.fileno()) == mounted.as_it_is("f", folder) == want
        (tmp_path / "link").symlink_to("f")
        assert mounted.as_it_is("link", folder) != want
        with pytest.raises(FileNotFoundError):
            mounted.as_it_is("gone", folder)
    finally:
        os.close(folder)


def test_a_file_just_written_is_given_a_moment_first(tmp_path, monkeypatch):
    """Two writes within a tick of the kernel's clock have one time, so the first look waits for the second."""
    path, waits = tmp_path / "f", []
    path.write_bytes(b"")  # emptied, and about to be filled

    def wait(seconds):
        waits.append(seconds)
        path.write_bytes(b"filled")
    monkeypatch.setattr(mounted.time, "sleep", wait)
    with _zipped(tmp_path / "b.zip", lambda zf: mounted.zip_steady_file(zf, "f", open(path, "rb"), 0o644)) as zf:
        assert zf.read("f") == b"filled"
    assert waits == [mounted._MOMENT_S]
    os.utime(path, (0, 0))
    with _zipped(tmp_path / "c.zip", lambda zf: mounted.zip_steady_file(zf, "f", open(path, "rb"), 0o644)):
        assert len(waits) == 1
