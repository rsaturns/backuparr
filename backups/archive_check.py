"""Checks a backup archive before it's uploaded: it opens and every file in it
reads back intact, each SQLite database passes a quick check, and the files
the app's restore needs are there (and its JSON files parse). A backup that
fails is not uploaded, so a damaged archive is found the night it's made,
not when it's needed.

What each app needs comes from its restore. The *arrs can keep their data
in PostgreSQL, which their own backups don't hold, so only their config file
is required; a database is checked whenever one is there. Bookshelf's and
Bazarr's backups without a dump always hold their SQLite database: Bazarr
writes its zip without one when its own SQLite backup fails (#301).

A backup of an app on PostgreSQL (#301) is a zip of the app's own backup
(Seerr's: Backuparr's zip of its settings; Vaultwarden's: of its files;
LiteLLM's: of its version, salt key and config.yaml),
the database's dump and
backuparr-postgresql.json, and nothing else. The
app's backup is checked as above, but without its database, and the dump
is read whole with PostgreSQL's own pg_restore, without connecting: a
contents list alone passes a dump with half its data missing."""
import json
import os
import re
import shutil
import sqlite3
import tarfile
import tempfile
import zipfile

from apps import (adguardhome, bitwarden, customfolder, dispatcharr, gitlab, homeassistant, immich, jellystat, mealie, navidrome, opnsense, pfsense, portainer, postgres,
                  qnap, reactiveresume, silverbullet, stirlingpdf, synology, technitium, truenas, unifi, unraid)
from apps.base import AppError, DISK_ERRORS, UNREADABLE_ARCHIVE
from apps.sqlite_snapshot import quick_check
from apps.tdarr import COLLECTIONS as TDARR_COLLECTIONS
from core.config_store import instance_type

_SERVARR = {"radarr", "sonarr", "lidarr", "whisparr", "prowlarr"}

# Per app type: groups of names, each group satisfied by any one of its
# names. JSON names are parsed too.
_REQUIRED = {
    **{app: [["config.xml"]] for app in _SERVARR},
    "profilarr": [["data/profilarr.db"]],
    "bazarr": [["config.yaml", "config.ini"], ["bazarr.db"]],
    "tdarr": [[f"{name}.json" for name in TDARR_COLLECTIONS]],
    "sabnzbd": [["sabnzbd_config.json"]],
    "nzbget": [["nzbget.conf"], ["backuparr-nzbget.json"]],
    "tautulli": [["tautulli.db"], ["config.ini"]],
    "jellyfin": [["manifest.json"]],
    "emby": [["backuparr-emby.json"], ["data/library.db"]],
    "plex": [["backuparr-plex.json"], ["com.plexapp.plugins.library.db"], ["Preferences.xml"]],
    "seerr": [["backuparr-seerr.json"], ["db/db.sqlite3"], ["settings.json"]],
    "lazylibrarian": [["lazylibrarian.db"], ["config.ini"]],
    "pihole": [["etc/pihole/pihole.toml"], ["etc/pihole/gravity.db"]],
    "vaultwarden": [["backuparr-vaultwarden.json"], ["db.sqlite3"]],
    # Bookshelf's own backup holds its SQLite database. On PostgreSQL its
    # backup carries a dump instead, checked through _POSTGRES_REQUIRED.
    "bookshelf": [["config.xml"], ["readarr.db"]],
    # Audiobookshelf's own backup zip, unchanged (#284).
    "audiobookshelf": [["absdatabase.sqlite"], ["details"]],
    # Always with a dump, so always checked through _POSTGRES_REQUIRED (#385).
    "litellm": [[postgres.INFO_NAME]],
}
# Apps whose backup can carry a PostgreSQL dump (#301), and what their own
# backup needs beside it: its settings, as the database is in the dump.
_POSTGRES_REQUIRED = {**{app: [["config.xml"]] for app in (*_SERVARR, "bookshelf")},
                      "bazarr": [["config.yaml", "config.ini"]],
                      # Seerr has no backup of its own: Backuparr's zip of its settings.
                      "seerr": [["backuparr-seerr.json"], ["settings.json"]],
                      # Nor Vaultwarden: Backuparr's zip of its files, its RSA key optional.
                      "vaultwarden": [["backuparr-vaultwarden.json"]],
                      # Nor LiteLLM, always on PostgreSQL: Backuparr's zip of its version, salt key and config.yaml.
                      "litellm": [["backuparr-litellm.json"]]}
_SQLITE_SUFFIXES = (".db", ".sqlite", ".sqlite3")
_CHUNK = 1024 * 1024


_UNREADABLE = (OSError, *UNREADABLE_ARCHIVE)


class ArchiveCheckError(AppError):
    pass


class _Zip:
    def __init__(self, path):
        self.archive = zipfile.ZipFile(path)

    def names(self):
        return [info.filename for info in self.archive.infolist() if not info.is_dir()]

    def verify(self):
        """The first file whose contents don't match their CRC, or None."""
        return self.archive.testzip()

    def open(self, name):
        return self.archive.open(name)

    def close(self):
        self.archive.close()


class _Tar:
    def __init__(self, path):
        self.archive = tarfile.open(path)

    def names(self):
        return [member.name for member in self.archive.getmembers() if member.isfile()]

    def verify(self):
        # Reading every file to the end makes gzip check its CRC; a damaged
        # or cut-short stream raises.
        for member in self.archive.getmembers():
            if member.isfile():
                with self.archive.extractfile(member) as f:
                    while f.read(_CHUNK):
                        pass
        return None

    def open(self, name):
        return self.archive.extractfile(name)

    def close(self):
        self.archive.close()


def _open(path):
    if zipfile.is_zipfile(path):
        return _Zip(path)
    if tarfile.is_tarfile(path):
        return _Tar(path)
    raise ArchiveCheckError("it isn't a zip or tar archive")


_MISSING_COLLATION = re.compile(r"no such collation sequence: (\S+)")
# "SQL logic error": all SQLite says of an FTS5 table whose tokenizer is the app's own (#338).
_MISSING_MODULE = re.compile(r"unknown tokenizer|no such module|no such tokenizer|SQL logic error")


def _binary(a, b):
    return (a > b) - (a < b)


def _drop_virtual_tables(db_path):
    """Plex's full-text and spellfix tables need modules stock SQLite
    doesn't have, and SQLite won't check a database whose schema it can't
    load. Their data lives in ordinary tables, which stay and are checked;
    only the definitions go, and only from this check's own copy."""
    db = sqlite3.connect(db_path)
    try:
        db.execute("PRAGMA writable_schema=ON")
        db.execute("DELETE FROM sqlite_master WHERE type = 'table' AND sql LIKE 'CREATE VIRTUAL TABLE%'")
        db.commit()
    finally:
        db.close()


def _run_quick_check(db_path):
    """quick_check's problems, or None (type notes aren't problems: see
    apps.sqlite_snapshot). A collation the app registers itself (Plex's
    icu_root) is stood in for: quick_check checks the database's structure,
    not the order a collation would give."""
    collations, dropped = set(), False
    for _ in range(20):
        db = sqlite3.connect(f"file:{db_path}?mode=ro&immutable=1", uri=True)
        try:
            for collation in collations:
                db.create_collation(collation, _binary)
            problems = quick_check(db)
        except sqlite3.OperationalError as exc:
            missing = _MISSING_COLLATION.search(str(exc))
            if missing and missing.group(1) not in collations:
                collations.add(missing.group(1))
                continue
            if _MISSING_MODULE.search(str(exc)) and not dropped:
                db.close()
                _drop_virtual_tables(db_path)
                dropped = True
                continue
            return str(exc)
        except sqlite3.DatabaseError as exc:
            return str(exc)
        finally:
            db.close()
        return "; ".join(problems[:3]) or None
    return "its schema couldn't be loaded"


def _quick_check(archive, name, work_dir):
    """SQLite's quick_check on one database, copied out of the archive alone:
    a journal beside it isn't applied, so this reads exactly what a restore
    would get."""
    db_path = os.path.join(work_dir, "check.db")
    with archive.open(name) as src, open(db_path, "wb") as dst:
        shutil.copyfileobj(src, dst, _CHUNK)
    try:
        return _run_quick_check(db_path)
    finally:
        os.remove(db_path)


def _quick_check_file(fileobj, work_dir):
    """quick_check on a database read from fileobj (copied to work_dir)."""
    db_path = os.path.join(work_dir, "check.db")
    with open(db_path, "wb") as dst:
        shutil.copyfileobj(fileobj, dst, _CHUNK)
    try:
        return _run_quick_check(db_path)
    finally:
        os.remove(db_path)


def _check_homeassistant(path):
    """Home Assistant's own backup (a tar of tars): see apps/homeassistant.py.
    Its databases get SQLite's quick check like any other app's."""
    work_dir = tempfile.mkdtemp(prefix="backuparr-check-", dir=os.path.dirname(path) or None)
    try:
        homeassistant.check_backup(path, lambda fileobj, _name: _quick_check_file(fileobj, work_dir))
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


def _check_truenas(path):
    """TrueNAS's configuration (a tar): see apps/truenas.py. Its database
    gets SQLite's quick check like any other app's."""
    work_dir = tempfile.mkdtemp(prefix="backuparr-check-", dir=os.path.dirname(path) or None)
    try:
        truenas.check_backup(path, lambda fileobj: _quick_check_file(fileobj, work_dir))
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


def _check_customfolder(path):
    """Backuparr's zip of a Custom folder: see apps/customfolder.py. Each
    database in it, found by its header, gets SQLite's quick check."""
    work_dir = tempfile.mkdtemp(prefix="backuparr-check-", dir=os.path.dirname(path) or None)
    try:
        customfolder.check_backup(path, lambda fileobj: _quick_check_file(fileobj, work_dir))
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


def _check_synology(path):
    """DSM's configuration backup (an xz tar): see apps/synology.py. Its
    settings database gets SQLite's quick check like any other app's."""
    work_dir = tempfile.mkdtemp(prefix="backuparr-check-", dir=os.path.dirname(path) or None)
    try:
        synology.check_backup(path, lambda fileobj: _quick_check_file(fileobj, work_dir))
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


# Apps whose backup is the app's own file rather than an archive Backuparr
# reads member by member, and its check.
_SINGLE_FILE = {"opnsense": opnsense.check_config, "pfsense": pfsense.check_config, "immich": immich.check_dump,
                "homeassistant": _check_homeassistant, "unifi": unifi.check_backup,
                "unraid": unraid.check_backup, "bitwarden": bitwarden.check_backup,
                "synology": _check_synology, "qnap": qnap.check_backup,
                # Backuparr's zip of Dispatcharr's own backup and its Data folder's files (#292).
                "dispatcharr": dispatcharr.check_backup,
                # Backuparr's zip of GitLab's own archive and its configuration backup (#269).
                "gitlab": gitlab.check_backup,
                # Backuparr's zip of one Reactive Resume account's export (#270).
                "reactiveresume": reactiveresume.check_backup,
                # Mealie's own backup zip, unchanged (#287).
                "mealie": mealie.check_backup,
                # Stirling-PDF's own database script, unchanged (#285).
                "stirlingpdf": stirlingpdf.check_backup,
                # Portainer's own backup, unchanged; the driver checks inside
                # one made with Portainer's backup password, as it makes it (#283).
                "portainer": portainer.check_backup,
                # TrueNAS's own configuration tar, unchanged (#293).
                "truenas": _check_truenas,
                # Backuparr's zip of AdGuard Home's files, or its JSON of the
                # settings AdGuard Home's API returns (#294). Its .db files
                # are bbolt's, not SQLite's.
                "adguardhome": adguardhome.check_backup,
                # Technitium's own backup zip, unchanged (#288). Databases under
                # apps/ (the Query Logs (Sqlite) app's) are copied while in use,
                # so they aren't checked as SQLite.
                "technitium": technitium.check_backup,
                # Backuparr's zip of Navidrome's data folder (#290). Databases
                # in a plugin's storage/ are copied as they are, maybe while
                # in use, so they aren't checked as SQLite.
                "navidrome": navidrome.check_backup,
                # Backuparr's zip of SilverBullet's data folder (#383).
                "silverbullet": silverbullet.check_backup,
                # Jellystat's own backup, a SQLite file, unchanged (#291).
                "jellystat": jellystat.check_backup,
                # Backuparr's zip of a whole mounted folder (#338).
                "customfolder": _check_customfolder}


def holds_postgresql(path):
    """Whether the (plain) archive at path is a backup with a PostgreSQL
    dump (#301)."""
    try:
        with zipfile.ZipFile(path) as archive:
            return postgres.INFO_NAME in archive.namelist()
    except _UNREADABLE:  # not a zip, or a damaged one, which the check refuses
        return False


def _check_postgres(app_type, path):
    """A backup with a PostgreSQL dump: exactly the app's own zip, the dump
    and backuparr-postgresql.json, each read back whole."""
    if app_type not in _POSTGRES_REQUIRED:
        raise ArchiveCheckError("it holds a PostgreSQL database, which this app's backups never do")
    with zipfile.ZipFile(path) as archive:
        bad = archive.testzip()
        if bad:
            raise ArchiveCheckError(f"{bad} in it is damaged")
        names = [info.filename for info in archive.infolist() if not info.is_dir()]
        inner = [name for name in names if name not in (postgres.INFO_NAME, postgres.DUMP_NAME)]
        if postgres.DUMP_NAME not in names:
            raise ArchiveCheckError(f"{postgres.DUMP_NAME} is missing from it")
        if len(inner) != 1 or "/" in inner[0] or not inner[0].endswith(".zip"):
            raise ArchiveCheckError("it should hold the app's own backup, the database's dump and "
                                    f"{postgres.INFO_NAME}, and nothing else")
        try:
            info = json.loads(archive.read(postgres.INFO_NAME))
        except ValueError:
            raise ArchiveCheckError(f"{postgres.INFO_NAME} in it isn't valid JSON") from None
        major = postgres.info_major(info)
        if major not in postgres.SUPPORTED_MAJORS:
            raise ArchiveCheckError(f"its database is from PostgreSQL {major or '?'}, which this Backuparr has no "
                                    "client for")
        work_dir = tempfile.mkdtemp(prefix="backuparr-check-", dir=os.path.dirname(path) or None)
        try:
            own = os.path.join(work_dir, "app.zip")
            dump = os.path.join(work_dir, postgres.DUMP_NAME)
            for name, target in ((inner[0], own), (postgres.DUMP_NAME, dump)):
                with archive.open(name) as src, open(target, "wb") as dst:
                    shutil.copyfileobj(src, dst, _CHUNK)
            try:
                _check(app_type, own, required=_POSTGRES_REQUIRED[app_type])
            except ArchiveCheckError as exc:
                raise ArchiveCheckError(f"the app's own backup in it: {exc}") from None
            try:
                postgres.check_dump(app_type, None, major, dump)
            except postgres.PostgresError as exc:
                reason = str(exc).partition(": ")[2] or str(exc)
                raise ArchiveCheckError(f"{postgres.DUMP_NAME} in it failed PostgreSQL's check "
                                        f"({reason.rstrip('.')})") from None
        finally:
            shutil.rmtree(work_dir, ignore_errors=True)


def _disk_error(exc):
    """The disk's own error under a failed check, or None: a full one leaves
    no room for the copies the check makes, and the backup can be fine. Some
    drivers have called it damaged by then."""
    while exc is not None:
        if isinstance(exc, OSError) and exc.errno in DISK_ERRORS:
            return exc
        exc = exc.__context__
    return None


def _check(app_type, path, required=None):
    """required: what the archive must hold, if not the app's own list."""
    if required is None and holds_postgresql(path):
        _check_postgres(app_type, path)
        return
    if required is None and app_type in _SINGLE_FILE:
        try:
            _SINGLE_FILE[app_type](path)
        except (AppError, *_UNREADABLE) as exc:
            disk = _disk_error(exc)
            if disk is not None:
                raise disk from None
            if isinstance(exc, AppError):
                raise ArchiveCheckError(str(exc).partition(": ")[2] or str(exc)) from None
            raise ArchiveCheckError(f"it's damaged ({exc or type(exc).__name__})") from None
        return
    try:
        archive = _open(path)
    except _UNREADABLE as exc:
        raise ArchiveCheckError(f"it can't be opened ({type(exc).__name__})") from None
    try:
        try:
            bad = archive.verify()
        except _UNREADABLE as exc:
            raise ArchiveCheckError(f"it's damaged ({exc or type(exc).__name__})") from None
        if bad:
            raise ArchiveCheckError(f"{bad} in it is damaged")
        names = set(archive.names())
        for group in _REQUIRED.get(app_type, []) if required is None else required:
            present = [name for name in group if name in names]
            if not present:
                needed = group[0] if len(group) == 1 else " or ".join(group[:2]) + (" ..." if len(group) > 2 else "")
                raise ArchiveCheckError(f"{needed} is missing from it")
            for name in present:
                if name.endswith(".json"):
                    try:
                        with archive.open(name) as f:
                            json.load(f)
                    except ValueError:
                        raise ArchiveCheckError(f"{name} in it isn't valid JSON") from None
        work_dir = tempfile.mkdtemp(prefix="backuparr-check-", dir=os.path.dirname(path) or None)
        try:
            for name in sorted(names):
                if name.endswith(_SQLITE_SUFFIXES):
                    problem = _quick_check(archive, name, work_dir)
                    if problem:
                        raise ArchiveCheckError(f"{name} in it failed SQLite's quick check ({problem})")
        finally:
            shutil.rmtree(work_dir, ignore_errors=True)
    finally:
        archive.close()


def check(app, path, own_file=False):
    """Raises ArchiveCheckError, saying what's wrong, unless the archive at
    path is a sound backup of app (an app or instance id). own_file: the
    archive is the app's own file, unchanged, so it never holds a PostgreSQL
    dump: only Backuparr makes those, and only those it made are restored
    (#326's review: an app, or whatever answers at its URL, could hand one
    over)."""
    try:
        if own_file and holds_postgresql(path):
            raise ArchiveCheckError(f"it holds {postgres.INFO_NAME}, which only Backuparr's own backups of a "
                                    "PostgreSQL database do")
        _check(instance_type(app), path)
    except ArchiveCheckError as exc:
        raise ArchiveCheckError(f"{app}: the backup failed its check, so it wasn't uploaded - {exc}") from None
