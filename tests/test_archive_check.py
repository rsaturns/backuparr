"""The pre-upload check (#107): an archive is only uploaded once it opens,
reads back intact, its SQLite databases pass a quick check and the files
the app's restore needs are there."""
import gzip
import io
import json
import os
import sqlite3
import tarfile
import zipfile
from pathlib import Path

import pytest
from adguardhome_backup import api_backup as adguardhome_api_backup, folder_backup as adguardhome_folder_backup
from audiobookshelf_backup import make_backup as audiobookshelf_backup
from ha_backup import make_ha_backup
from jellystat_backup import make_backup as jellystat_backup
from navidrome_backup import make_backup as navidrome_backup
from silverbullet_backup import make_backup as silverbullet_backup
from gitlab_backup import backuparr_zip
from reactiveresume_export import backuparr_zip as reactiveresume_zip
from portainer_backup import make_backup as portainer_backup
from stirlingpdf_dump import make_dump as stirlingpdf_dump
from qnap_backup import make_bin
from synology_backup import make_dss
from technitium_backup import make_backup as technitium_backup
from truenas_backup import make_backup as truenas_backup
from unifi_backup import make_unf, make_unifi

from backups import archive_check, backup, manifest
from core.config_store import instance_type
from destinations import destination_util, rclone_util

pytestmark = pytest.mark.archive_check


def sqlite_bytes(tmp_path, setup=None, name="db"):
    path = tmp_path / f"{name}.sqlite"
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, v TEXT)")
    db.executemany("INSERT INTO t (v) VALUES (?)", [(f"row {i}",) for i in range(500)])
    if setup:
        setup(db)
    db.commit()
    db.close()
    data = path.read_bytes()
    path.unlink()
    return data


def make_zip(path, members):
    with zipfile.ZipFile(path, "w") as z:
        for name, data in members.items():
            z.writestr(name, data)
    return str(path)


def make_tar(path, members):
    with tarfile.open(path, "w:gz") as t:
        for name, data in members.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            t.addfile(info, io.BytesIO(data))
    return str(path)


def litellm_backup(path, tmp_path):
    """A dump beside Backuparr's zip of LiteLLM's version, as every LiteLLM
    backup is (#385)."""
    make_zip(tmp_path / "litellm-own.zip", {"backuparr-litellm.json": '{"litellm_version": "1.116.0"}'})
    return make_zip(path, {"litellm.zip": (tmp_path / "litellm-own.zip").read_bytes(), "postgresql.dump": b"PGDMP",
                           "backuparr-postgresql.json": '{"server_version": "18.7", "client_version": "18.7"}'})


def sound_archives(tmp_path):
    """One minimal sound backup per app type, laid out as the real ones are."""
    db = sqlite_bytes(tmp_path)
    j = lambda value: json.dumps(value).encode()  # noqa: E731
    return {
        "radarr": make_zip(tmp_path / "radarr.zip", {"config.xml": "<Config/>", "radarr.db": db, "INFO": "v6.4\n"}),
        "sonarr-4k": make_zip(tmp_path / "sonarr.zip", {"config.xml": "<Config/>", "sonarr.db": db, "INFO": "v4.0\n"}),
        "lidarr": make_zip(tmp_path / "lidarr.zip", {"config.xml": "<Config/>", "lidarr.db": db, "INFO": "v3.1\n"}),
        "whisparr-v3": make_zip(tmp_path / "w3.zip", {"config.xml": "<Config/>", "whisparr3.db": db,
                                                       "whisparr3.db-journal": b"\0" * 512, "INFO": "v3.6\n"}),
        "prowlarr": make_zip(tmp_path / "prowlarr.zip", {"config.xml": "<Config/>"}),  # PostgreSQL: no database
        # As Bookshelf 0.4.21.182 lays it out (checked against a real one).
        "bookshelf-audio": make_zip(tmp_path / "bookshelf.zip", {"config.xml": "<Config/>", "readarr.db": db,
                                                                 "INFO": "v0.4.21.182\n2026-12-03 15:27:23\n"}),
        "profilarr": make_tar(tmp_path / "p.tar.gz", {"data/profilarr.db": db, "data/INFO.json": j({"appVersion": "2.3.1"})}),
        "bazarr": make_zip(tmp_path / "bazarr.zip", {"bazarr.db": db, "config.yaml": "general: {}"}),
        "tdarr": make_zip(tmp_path / "tdarr.zip", {"LibrarySettingsJSONDB.json": j([{"_id": "a"}]), "FlowsJSONDB.json": j([])}),
        "sabnzbd": make_zip(tmp_path / "sab.zip", {"sabnzbd_config.json": j({"config": {}}), "_READ_ME_FIRST.txt": "x"}),
        "nzbget": make_zip(tmp_path / "nzbget.zip", {"nzbget.conf": "MainDir=/data", "backuparr-nzbget.json": j({"nzbget_version": "26.3"})}),
        "tautulli": make_zip(tmp_path / "tautulli.zip", {"tautulli.db": db, "config.ini": "[General]"}),
        "jellyfin": make_zip(tmp_path / "jellyfin.zip", {"manifest.json": j({"ServerVersion": "12.4.0.0"}), "Database/Users.json": j([])}),
        "emby": make_zip(tmp_path / "emby.zip", {"backuparr-emby.json": j({"emby_version": "4.10.2.0"}), "data/library.db": db,
                                                  "data/users.db": db, "config/system.xml": "<x/>"}),
        "plex": make_zip(tmp_path / "plex.zip", {"backuparr-plex.json": j({"plex_version": "1.43"}),
                                                  "com.plexapp.plugins.library.db": db, "Preferences.xml": "<Preferences/>"}),
        "litellm-2": litellm_backup(tmp_path / "litellm.zip", tmp_path),
        "seerr": make_zip(tmp_path / "seerr.zip", {"backuparr-seerr.json": j({"seerr_version": "3.5.1"}), "db/db.sqlite3": db,
                                                    "settings.json": j({"main": {}})}),
        "lazylibrarian": make_tar(tmp_path / "ll.tgz", {"lazylibrarian.db": db, "config.ini": b"[General]\n"}),
        "pihole-2": make_zip(tmp_path / "pihole.zip", {"etc/pihole/pihole.toml": "[dns]\n", "etc/hosts": "127.0.0.1 localhost\n",
                                                       "etc/pihole/gravity.db": db, "etc/pihole/pihole-FTL.db": db}),
        "opnsense": str(opnsense_config(tmp_path / "config.xml")),
        "pfsense-site2": str(pfsense_config(tmp_path / "pf.xml")),
        "vaultwarden": make_zip(tmp_path / "vw.zip", {"backuparr-vaultwarden.json": j({"vaultwarden_version": "1.37.5"}),
                                                      "db.sqlite3": db, "rsa_key.pem": "-----BEGIN PRIVATE KEY-----",
                                                      "attachments/a1/f1": b"x"}),
        "bitwarden": make_zip(tmp_path / "bw.zip", {"backuparr-bitwarden.json": j({"bitwarden_version": "2026.10.1",
                                                    "install": "standard", "database_backup": "vault_FULL_20261112_000000.BAK"}),
                                                    "mssql/backups/vault_FULL_20261112_000000.BAK": b"TAPE".ljust(512, b"\0") + b"ESET".ljust(512, b"\0"),
                                                    "env/global.override.env": "globalSettings__x=1\n"}),
        "immich-2": str(immich_dump(tmp_path / "immich.sql.gz")),
        "unifi-site2": str(unifi_backup(tmp_path / "10.6.109.unf")),
        "unifi": str(unifi_os_backup(tmp_path / "unifi_os_backup.unifi")),
        "homeassistant": make_ha_backup(tmp_path / "ha.tar", database=db, folders=["ssl", "share"], addons=["core_ssh"]),
        "unraid-2": make_zip(tmp_path / "unraid.zip", {"changes.txt": "# Version 7.4.0 2026-11-09\n",
                                                        "config/super.dat": b"\0" * 64, "bzimage": b"k"}),
        "synology-nas2": synology_backup(tmp_path / "synology-configuration.dss"),
        "qnap-hero": qnap_backup(tmp_path / "qnap-settings.bin"),
        "dispatcharr-2": dispatcharr_backup(tmp_path, db),
        "gitlab": backuparr_zip(tmp_path / "gitlab.zip"),
        "reactiveresume-work": reactiveresume_zip(tmp_path / "reactiveresume.zip"),
        # Mealie's own zip, as it makes it (#287).
        "mealie-family": make_zip(tmp_path / "mealie.zip", {
            "database.json": j({"alembic_version": [{"version_num": "a136609cde0f"}], "recipes": []}),
            "data/.secret": "signing-key", "data/recipes/1/images/original.webp": b"RIFF"}),
        # Stirling-PDF's own database script, as it makes it (#285).
        "stirlingpdf-office": stirlingpdf_dump(tmp_path / "stirling-pdf.sql"),
        # Portainer's own tar.gz, as it makes it (#283).
        "portainer-edge": portainer_backup(tmp_path / "portainer-backup.tar.gz"),
        # TrueNAS's own configuration tar, as config.save makes it (#293).
        "truenas-office": truenas_backup(tmp_path / "truenas-config.tar"),
        # Backuparr's zip of AdGuard Home's files, and its JSON of AdGuard
        # Home's API answers (#294), from real ones.
        "adguardhome": adguardhome_folder_backup(tmp_path / "adguardhome.zip", querylog=True, members={
            "data/stats.db": b"bbolt, not SQLite", "data/querylog.json": '{"T":"2026-12-16T03:00:00Z"}\n'}),
        "adguardhome-pi": adguardhome_api_backup(tmp_path / "adguardhome.json"),
        # Technitium's own zip, as it makes it (#288): the query-log app's
        # database under apps/ isn't checked as SQLite.
        "technitium-secondary": technitium_backup(tmp_path / "technitium-backup.zip", logs=True, cluster=True),
        # Audiobookshelf's own zip, as it makes it (#284).
        "audiobookshelf-family": audiobookshelf_backup(tmp_path / "audiobookshelf.zip"),
        # Backuparr's zip of Navidrome's data folder (#290).
        "navidrome": navidrome_backup(tmp_path / "navidrome.zip"),
        # Backuparr's zip of SilverBullet's data folder (#383).
        "silverbullet": silverbullet_backup(tmp_path / "silverbullet.zip"),
        # Jellystat's own SQLite file, as it makes it (#291).
        "jellystat-family": jellystat_backup(tmp_path / "jellystat.bac"),
        # Backuparr's zip of a whole mounted folder (#338): what's a database
        # goes by its header, not its name.
        "customfolder-paperless": customfolder_backup(tmp_path / "customfolder.zip", {
            "config.yml": b"port: 80\n", "data/": None, "data/state": db, "data/Thumbs.db": b"not SQLite"}),
    }


def dispatcharr_backup(tmp_path, db, name="dispatcharr-backup-2026.12.10.03.00.15.zip"):
    """Backuparr's zip of a Dispatcharr on SQLite with a Data folder (#292)."""
    inner = make_zip(tmp_path / name, {"database.sqlite3": db, "metadata.json": json.dumps(
        {"format": "dispatcharr-backup", "version": 2, "database_type": "sqlite", "database_file": "database.sqlite3"})})
    return make_zip(tmp_path / "dispatcharr.zip", {
        name: open(inner, "rb").read(), "data/logos/a.png": b"png", "data/plugins/_data/x/kv.db": db,
        "backuparr-dispatcharr.json": json.dumps({"dispatcharr_version": "0.34.1", "backup": name,
                                                  "data_folder": True, "files": 2})})


def customfolder_backup(path, members):
    """A Custom folder's zip: each folder and file with its kind and mode."""
    with zipfile.ZipFile(path, "w") as zf:
        for name, data in members.items():
            info = zipfile.ZipInfo(name)
            info.external_attr = (0o040755 if data is None else 0o100644) << 16
            zf.writestr(info, data or b"")
    return str(path)


def synology_backup(path, **kwargs):
    path.write_bytes(make_dss(**kwargs))
    return str(path)


def qnap_backup(path):
    path.write_bytes(make_bin(size=2 * 1024 * 1024, encrypted=1024 * 1024))
    return str(path)


def unifi_os_backup(path):
    path.write_bytes(make_unifi("5.1.42"))
    return path


def unifi_backup(path):
    path.write_bytes(make_unf("10.6.109"))
    return path


def immich_dump(path, body=b"-- PostgreSQL database dump\n\nCREATE TABLE t ();\n\n-- PostgreSQL database dump complete\n"):
    path.write_bytes(gzip.compress(body))
    return path


@pytest.mark.parametrize("content, fragment", [
    (gzip.compress(b"<html>Login</html>"), "isn't an Immich database backup"),
    (gzip.compress(b"-- PostgreSQL database dump\nCOPY public.asset"), "incomplete"),
    (gzip.compress(b"-- PostgreSQL database dump\n-- PostgreSQL database dump complete\n")[:-6], "damaged"),
    (b"not gzip", "damaged"),
])
def test_an_immich_backup_must_be_a_whole_database_dump(tmp_path, content, fragment):
    path = tmp_path / "immich.sql.gz"
    path.write_bytes(content)
    with pytest.raises(archive_check.ArchiveCheckError, match=fragment):
        archive_check.check("immich", str(path))


def pfsense_config(path):
    path.write_text('<?xml version="1.0"?>\n<pfsense><version>23.3</version><system/></pfsense>\n')
    return path


def opnsense_config(path, body="<system><hostname>fw</hostname></system>"):
    path.write_text(f'<?xml version="1.0"?>\n<opnsense>{body}</opnsense>\n')
    return path


@pytest.mark.parametrize("content, fragment", [
    ("<html><body>Login</body></html>", "isn't an OPNsense configuration"),
    ("<opnsense><system>", "isn't valid XML"),
    ("", "isn't valid XML"),
])
def test_an_opnsense_backup_must_be_its_config_xml(tmp_path, content, fragment):
    path = tmp_path / "config.xml"
    path.write_text(content)
    with pytest.raises(archive_check.ArchiveCheckError, match=fragment):
        archive_check.check("opnsense-site2", str(path))


def test_a_sound_backup_of_every_app_passes(tmp_path, monkeypatch):
    monkeypatch.setattr(archive_check.postgres, "check_dump", lambda *args: None)  # needs PostgreSQL's client
    archives = sound_archives(tmp_path)
    assert set(map(archive_check.instance_type, archives)) == set(backup.DRIVERS)
    for app, path in archives.items():
        archive_check.check(app, path)


@pytest.mark.parametrize("app, members, missing", [
    ("radarr", {"radarr.db": b""}, "config.xml is missing"),
    # Bookshelf is refused with PostgreSQL, so a backup without its database is broken.
    ("bookshelf", {"config.xml": b"<Config/>", "INFO": b"v0.4.21.182\n"}, "readarr.db is missing"),
    ("bazarr", {"bazarr.db": b""}, "config.yaml or config.ini is missing"),
    ("tdarr", {"notes.txt": b""}, "LibrarySettingsJSONDB.json or SettingsGlobalJSONDB.json ... is missing"),
    ("plex", {"backuparr-plex.json": b"{}", "Preferences.xml": b""}, "com.plexapp.plugins.library.db is missing"),
    ("seerr", {"backuparr-seerr.json": b"{}", "settings.json": b"{}"}, "db/db.sqlite3 is missing"),
    ("nzbget", {"nzbget.conf": b""}, "backuparr-nzbget.json is missing"),
    ("litellm", {"litellm.zip": b"", "postgresql.dump": b""}, "backuparr-postgresql.json is missing"),
])
def test_a_backup_missing_what_its_restore_needs_fails(tmp_path, app, members, missing):
    with pytest.raises(archive_check.ArchiveCheckError) as raised:
        archive_check.check(app, make_zip(tmp_path / "b.zip", members))
    assert str(raised.value) == f"{app}: the backup failed its check, so it wasn't uploaded - {missing} from it"


def test_older_bazarr_backups_with_config_ini_pass(tmp_path):
    archive_check.check("bazarr", make_zip(tmp_path / "b.zip", {"bazarr.db": sqlite_bytes(tmp_path), "config.ini": "[general]"}))


def test_a_needed_json_file_that_does_not_parse_fails(tmp_path):
    with pytest.raises(archive_check.ArchiveCheckError, match="sabnzbd_config.json in it isn't valid JSON"):
        archive_check.check("sabnzbd", make_zip(tmp_path / "s.zip", {"sabnzbd_config.json": '{"config": '}))


def test_any_apps_damaged_backup_is_said_to_be_damaged(tmp_path):
    """Which error the libraries raise depends on the byte that's wrong: a
    bad checksum, compressed data that makes no sense, an end that's missing.
    The check refuses the backup in its own words for all of them, or the
    byte didn't matter (a file's date, say)."""
    refused = 0
    for app, path in sound_archives(tmp_path).items():
        whole = Path(path).read_bytes()
        for at in range(5, 100, 9):
            start = len(whole) * at // 100
            Path(path).write_bytes(whole[:start] + bytes(b ^ 0xFF for b in whole[start:start + 24]) + whole[start + 24:])
            try:
                archive_check.check(app, path)
            except archive_check.ArchiveCheckError as exc:
                refused += 1
                assert "Error -" not in str(exc).split("(")[0]
        Path(path).write_bytes(whole[:len(whole) * 2 // 3])  # cut short
        with pytest.raises(archive_check.ArchiveCheckError):
            archive_check.check(app, path)
        Path(path).write_bytes(whole)
    assert refused > 300  # of 440


def test_a_full_disk_is_never_called_a_damaged_backup(tmp_path, monkeypatch):
    """The check copies databases out of the backup: without room for that,
    the backup itself can be fine."""
    def full_disk(_source, _target, *_args):
        with open("/dev/full", "wb") as disk:
            disk.write(b"x")

    archives = sound_archives(tmp_path)
    monkeypatch.setattr(archive_check.shutil, "copyfileobj", full_disk)
    said = {}
    for app, path in archives.items():
        try:
            archive_check.check(app, path)
        except (OSError, archive_check.ArchiveCheckError) as exc:
            said[instance_type(app)] = backup.describe_failure(exc)
    assert set(said) >= {"radarr", "truenas", "synology", "homeassistant", "dispatcharr", "navidrome"}
    assert set(said.values()) == {"no space left on the device"}


def test_a_file_whose_contents_are_damaged_fails(tmp_path):
    path = make_zip(tmp_path / "r.zip", {"config.xml": "<Config/>" * 200})
    data = bytearray(open(path, "rb").read())
    offset = data.index(b"<Config/>")  # stored uncompressed by writestr's default
    data[offset] ^= 0xFF
    open(path, "wb").write(data)
    with pytest.raises(archive_check.ArchiveCheckError, match="config.xml in it is damaged"):
        archive_check.check("radarr", path)


def test_a_cut_short_tar_fails(tmp_path):
    path = make_tar(tmp_path / "ll.tgz", {"lazylibrarian.db": os.urandom(200_000), "config.ini": b"[General]\n"})
    data = open(path, "rb").read()
    open(path, "wb").write(data[: len(data) // 2])
    with pytest.raises(archive_check.ArchiveCheckError, match="it's damaged"):
        archive_check.check("lazylibrarian", path)


def test_something_that_is_not_an_archive_fails(tmp_path):
    path = tmp_path / "radarr.zip"
    path.write_bytes(b"<html>502 Bad Gateway</html>")
    with pytest.raises(archive_check.ArchiveCheckError, match="isn't a zip or tar archive"):
        archive_check.check("radarr", str(path))


def test_a_damaged_database_fails_the_quick_check(tmp_path):
    db = bytearray(sqlite_bytes(tmp_path))
    for offset in range(4096, 4096 + 800):  # wreck the table's first page
        db[offset] = 0xAB
    path = make_zip(tmp_path / "t.zip", {"tautulli.db": bytes(db), "config.ini": "[General]"})
    with pytest.raises(archive_check.ArchiveCheckError, match="tautulli.db in it failed SQLite's quick check"):
        archive_check.check("tautulli", path)


def test_a_database_with_type_notes_passes(tmp_path):
    """A long-running Sonarr keeps whole numbers in SceneMappings' TEXT
    columns; quick_check notes them, but the database is sound."""
    def numbers_in_text_columns(db):
        db.execute("CREATE TABLE SceneMappings (Id INTEGER PRIMARY KEY, SearchTerm, ParseTerm)")
        db.execute("INSERT INTO SceneMappings (SearchTerm, ParseTerm) VALUES (1883, 1883)")
        db.commit()
        db.execute("PRAGMA writable_schema=ON")
        db.execute("UPDATE sqlite_master SET sql = 'CREATE TABLE SceneMappings (Id INTEGER PRIMARY KEY, "
                   "SearchTerm TEXT, ParseTerm TEXT)' WHERE name = 'SceneMappings'")
    db = sqlite_bytes(tmp_path, numbers_in_text_columns)
    archive_check.check("sonarr", make_zip(tmp_path / "s.zip", {"config.xml": "<Config/>", "sonarr.db": db}))


def test_a_file_that_is_not_a_database_fails(tmp_path):
    path = make_zip(tmp_path / "t.zip", {"tautulli.db": b"not a database" * 100, "config.ini": "[General]"})
    with pytest.raises(archive_check.ArchiveCheckError, match="tautulli.db in it failed SQLite's quick check"):
        archive_check.check("tautulli", path)


def plex_like(db):
    """Plex's library database: an index on a collation Plex registers
    itself, and virtual tables on modules stock SQLite doesn't have."""
    db.create_collation("icu_root", lambda a, b: (a > b) - (a < b))
    db.execute("CREATE TABLE tags (id INTEGER PRIMARY KEY, tag TEXT COLLATE icu_root)")
    db.execute("CREATE INDEX tags_tag ON tags (tag)")
    db.executemany("INSERT INTO tags (tag) VALUES (?)", [(f"tag {i}",) for i in range(200)])
    db.execute("PRAGMA writable_schema=ON")
    db.execute("INSERT INTO sqlite_master VALUES ('table', 'fts4_tag_titles_icu', 'fts4_tag_titles_icu', 0, "
               "'CREATE VIRTUAL TABLE fts4_tag_titles_icu USING fts4(tag, tokenize=collating)')")
    db.execute("INSERT INTO sqlite_master VALUES ('table', 'spellfix_tag_titles', 'spellfix_tag_titles', 0, "
               "'CREATE VIRTUAL TABLE spellfix_tag_titles USING spellfix1')")


def test_a_plex_database_with_its_own_collation_and_virtual_tables_passes(tmp_path):
    db = sqlite_bytes(tmp_path, plex_like)
    path = make_zip(tmp_path / "plex.zip", {"backuparr-plex.json": "{}", "com.plexapp.plugins.library.db": db,
                                            "Preferences.xml": "<Preferences/>"})
    archive_check.check("plex", path)
    with zipfile.ZipFile(path) as z:  # the check worked on its own copy
        assert z.read("com.plexapp.plugins.library.db") == db


def test_an_instance_is_checked_as_its_app_type(tmp_path):
    with pytest.raises(archive_check.ArchiveCheckError, match="^radarr-4k: .*config.xml is missing"):
        archive_check.check("radarr-4k", make_zip(tmp_path / "r.zip", {"radarr.db": b""}))


# ---------------------------------------------------------- backup run ----

class BrokenRadarr:
    def backup(self, dest_dir):
        path = os.path.join(dest_dir, "radarr_backup.zip")
        make_zip(path, {"radarr.db": b"not a database"})
        return path

    def app_version(self):
        return "6.4"


def test_a_backup_that_fails_the_check_is_not_uploaded_or_recorded(monkeypatch, caplog):
    uploads = []
    monkeypatch.setattr(backup, "enabled_apps", lambda cfg: ["radarr"])
    monkeypatch.setattr(backup, "enabled_destinations", lambda cfg: ["local"])
    monkeypatch.setattr(destination_util, "sync", lambda cfg: None)
    monkeypatch.setattr(destination_util, "remote_root", lambda dest_id, cfg: "dest:")
    monkeypatch.setattr(backup, "build_app", lambda name, app_cfg: BrokenRadarr())
    monkeypatch.setattr(backup, "apply_retention", lambda *args, **kwargs: None)
    monkeypatch.setattr(rclone_util, "copyto", lambda src, dst: uploads.append(dst))
    ok, failed = backup.run_backup({"apps": {"radarr": {"url": "http://radarr:7878"}}, "destinations": {"local": {}}})
    assert ok == [] and uploads == [] and manifest.backups() == {}
    assert failed == ["radarr: the backup failed its check, so it wasn't uploaded - config.xml is missing from it"]
    assert "Traceback" not in caplog.text  # one clean line, not a stack


# A backup of an app on PostgreSQL (#301): the app's own zip, the dump and
# backuparr-postgresql.json. Reading the dump needs PostgreSQL's client, so
# check_dump is stood in for here; tests/test_postgres_server.py runs it.
def own_zip(tmp_path, members=None):
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as z:
        for name, value in (members or {"config.xml": "<Config/>", "INFO": "6.4.4.10685\n"}).items():
            z.writestr(name, value)
    return data.getvalue()


def postgres_backup(tmp_path, members=None, info=None, name="radarr_backup_v6.4.4.10685_2026.12.04_05.34.53.zip",
                    extra=None):
    contents = {name: own_zip(tmp_path, members), "postgresql.dump": b"PGDMP fake",
                "backuparr-postgresql.json": json.dumps(info or {"server_version": "17.12", "client_version": "17.12"})}
    contents.update(extra or {})
    return make_zip(tmp_path / "radarr_20261204_053453.zip", {k: v for k, v in contents.items() if v is not None})


@pytest.fixture
def dumps(monkeypatch):
    """check_dump's calls, and what it raises."""
    calls = []
    state = {"raise": None}

    def check_dump(label, settings, major, path):
        with open(path, "rb") as f:
            calls.append((label, settings, major, f.read()))
        if state["raise"]:
            raise state["raise"]

    monkeypatch.setattr(archive_check.postgres, "check_dump", check_dump)
    return calls, state


def test_a_sound_postgresql_backup_passes(tmp_path, dumps):
    archive_check.check("radarr-4k", postgres_backup(tmp_path))
    assert dumps[0] == [("radarr", None, 17, b"PGDMP fake")]


def test_bookshelf_on_postgresql_needs_only_its_settings_beside_the_dump(tmp_path, dumps):
    archive_check.check("bookshelf", postgres_backup(tmp_path, info={"server_version": "18.7", "client_version": "18.7"}))
    assert dumps[0][0][2] == 18


@pytest.mark.parametrize("make, problem", [
    (lambda p: postgres_backup(p, extra={"postgresql.dump": None}), "postgresql.dump is missing from it"),
    (lambda p: postgres_backup(p, extra={"other.txt": "x"}), "and nothing else"),
    (lambda p: postgres_backup(p, extra={"backuparr-postgresql.json": "{"}), "isn't valid JSON"),
    (lambda p: postgres_backup(p, info={"server_version": "15.10"}), "PostgreSQL 15, which this Backuparr has no client for"),
    (lambda p: postgres_backup(p, info={"server_version": "16.16"}), "PostgreSQL 16, which this Backuparr has no client for"),
    (lambda p: postgres_backup(p, members={"INFO": "6.4\n"}), "the app's own backup in it: config.xml is missing from it"),
])
def test_a_postgresql_backup_that_isnt_whole_is_refused(tmp_path, dumps, make, problem):
    with pytest.raises(archive_check.ArchiveCheckError) as exc:
        archive_check.check("radarr", make(tmp_path))
    assert problem in str(exc.value)
    assert str(exc.value).startswith("radarr: the backup failed its check, so it wasn't uploaded - ")


def test_a_damaged_dump_is_refused_with_postgresqls_reason(tmp_path, dumps):
    dumps[1]["raise"] = archive_check.postgres.PostgresError("radarr: PostgreSQL said: could not read from input file: end of file.")
    with pytest.raises(archive_check.ArchiveCheckError) as exc:
        archive_check.check("radarr", postgres_backup(tmp_path))
    assert str(exc.value).endswith("postgresql.dump in it failed PostgreSQL's check "
                                   "(PostgreSQL said: could not read from input file: end of file)")


def test_an_apps_own_file_never_passes_as_one_backuparr_made(tmp_path, dumps):
    """Only Backuparr makes a backup with a PostgreSQL dump: one the app (or
    whatever answers at its URL) hands over is refused (#326's review)."""
    with pytest.raises(archive_check.ArchiveCheckError, match="holds backuparr-postgresql.json, which only Backuparr's own"):
        archive_check.check("radarr", postgres_backup(tmp_path), own_file=True)
    assert dumps[0] == []


def test_only_apps_that_can_use_postgresql_may_carry_a_dump(tmp_path, dumps):
    with pytest.raises(archive_check.ArchiveCheckError, match="holds a PostgreSQL database"):
        archive_check.check("tautulli", postgres_backup(tmp_path))
    assert dumps[0] == []


def test_the_backfill_reads_the_version_from_the_apps_own_zip(tmp_path):
    from backups import manifest_backfill
    path = postgres_backup(tmp_path, members={"config.xml": "<Config/>", "INFO": "6.4.4.10685\n"})
    assert manifest_backfill.read_version("radarr", path) == "6.4.4.10685"
    # Not two zips beside the dump: nothing to read.
    other = postgres_backup(tmp_path, extra={"second.zip": own_zip(tmp_path)})
    assert manifest_backfill.read_version("radarr", other) is None
    # Nor an app's own backup over 1 MiB, which on PostgreSQL is a few kB.
    big = postgres_backup(tmp_path, members={"config.xml": "<Config/>", "INFO": "6.4.4.10685\n",
                                             "padding.bin": os.urandom(1024 * 1024 + 1)})
    assert manifest_backfill.read_version("radarr", big) is None


def _vaultwarden_backup(tmp_path, members):
    """A Vaultwarden backup with a PostgreSQL dump: its own zip holds members
    in that order, (name, bytes, compression)."""
    inner = tmp_path / "vaultwarden.zip"
    with zipfile.ZipFile(inner, "w") as zf:
        for name, data, compression in members:
            zf.writestr(name, data, compress_type=compression)
    path = tmp_path / "vaultwarden_20261209_030000.zip"
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.write(inner, "vaultwarden.zip")
        zf.writestr("postgresql.dump", b"PGDMP fake")
        zf.writestr("backuparr-postgresql.json", json.dumps({"server_version": "17.12", "client_version": "17.12"}))
    return str(path)


def test_vaultwardens_version_is_read_from_its_zips_first_entry_at_any_size(tmp_path):
    """#301's review: its zip holds the attachments, so only its first entry,
    the manifest Backuparr writes first, is read: bounded work, a deflate
    bomb after it too."""
    from backups import manifest_backfill
    manifest = json.dumps({"vaultwarden_version": "1.37.5"}).encode()
    attachment = ("attachments/c1/f1", os.urandom(2 * 1024 * 1024), zipfile.ZIP_STORED)
    for compression in (zipfile.ZIP_DEFLATED, zipfile.ZIP_STORED):
        path = _vaultwarden_backup(tmp_path, [("backuparr-vaultwarden.json", manifest, compression), attachment])
        assert manifest_backfill.read_version("vaultwarden", path) == "1.37.5"
    # Anything else first: not read.
    path = _vaultwarden_backup(tmp_path, [attachment, ("backuparr-vaultwarden.json", manifest, zipfile.ZIP_DEFLATED)])
    assert manifest_backfill.read_version("vaultwarden", path) is None
    # A manifest whose bytes don't match its checksum: not read.
    inner = tmp_path / "vaultwarden.zip"
    with zipfile.ZipFile(inner, "w") as zf:
        zf.writestr("backuparr-vaultwarden.json", manifest, compress_type=zipfile.ZIP_STORED)
    damaged = inner.read_bytes().replace(b'"1.37.5"', b'"1.37.6"', 1)
    path = tmp_path / "damaged.zip"
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("vaultwarden.zip", damaged)
        zf.writestr("postgresql.dump", b"PGDMP fake")
        zf.writestr("backuparr-postgresql.json", "{}")
    assert manifest_backfill.read_version("vaultwarden", str(path)) is None
