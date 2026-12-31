"""Adds backups made before the manifest existed - or found on a destination
without an entry - to the manifest: each archive's SHA-256, and the app
version read from inside it. Runs in the background at startup; whatever it
already recorded is skipped next time, so an interrupted pass picks up where
it stopped.

Where each app's archive keeps its version (checked against real backups):
the *arrs' INFO file (in the app's own zip, for a backup with a PostgreSQL
dump, #301, as are Seerr's, Vaultwarden's and LiteLLM's backuparr-<app>.json); Profilarr's data/INFO.json; Jellyfin's manifest.json;
Tautulli's version_info table; LazyLibrarian's config.ini (a commit);
Pi-hole's pihole.toml header (FTL's version, as apps/pihole.py records it); and
for Plex, Emby, Seerr, NZBGet, Vaultwarden, Navidrome, SilverBullet, Dispatcharr, GitLab and
a standard Bitwarden the backuparr-<app>.json Backuparr writes (GitLab's from its
backup_information.yml); lite Bitwarden's manifest.txt (its image
tag, when lite knew it); Portainer's database export (export-<n>.json),
unless the backup was made with Portainer's backup password; AdGuard Home's
backuparr-adguardhome.json, or the record at the start of its API backup;
Audiobookshelf's details entry.
Bazarr, SABnzbd and Tdarr archives hold none, so theirs is recorded as
unknown. For Jellyfin, Emby and Plex it also records whether the backup holds
the app's metadata (#196): Jellyfin's manifest.json lists its options, and
Backuparr's own manifest says it for the other two. An encrypted archive (#147) is decrypted with this install's key to
read it; one made with another key is recorded with its version unknown."""
import configparser
import io
import json
import logging
import os
import re
import shutil
import sqlite3
import struct
import tarfile
import tempfile
import threading
import time
import zipfile
import zlib

from backups import archive_crypto, manifest
from destinations import destination_util, storage
from apps import adguardhome, audiobookshelf, bitwarden, homeassistant, portainer, postgres, synology, unifi, unraid
from apps.base import AppError, UNREADABLE_ARCHIVE
from core.config_store import enabled_destinations, has_metadata_option, instance_type, load_config

log = logging.getLogger("backuparr.manifest")

_SERVARR = {"radarr", "sonarr", "lidarr", "whisparr", "prowlarr", "bookshelf"}
_OWN_MANIFEST = {"plex", "emby", "seerr", "nzbget", "vaultwarden", "dispatcharr", "gitlab", "reactiveresume",
                 "navidrome", "litellm", "silverbullet"}
_MAX_MEMBER = 1024 * 1024  # A version file larger than this isn't one.

_running = threading.Lock()
_PAUSE_POLL_SECONDS = 5


def _wait_while(should_pause):
    """Holds off while should_pause() is true - a backup or restore is
    running - so the backfill doesn't share the connection with it. The
    download already in progress, at most one archive, still finishes."""
    if not should_pause or not should_pause():
        return
    log.info("manifest: paused while a backup or restore runs")
    while should_pause():
        time.sleep(_PAUSE_POLL_SECONDS)
    log.info("manifest: carrying on with existing backups")


def _zip_text(archive, name):
    with zipfile.ZipFile(archive) as z:
        try:
            info = z.getinfo(name)
        except KeyError:
            return None
        if info.file_size > _MAX_MEMBER:
            return None
        return z.read(info).decode("utf-8", "replace")


# Backuparr's zip of Vaultwarden's files (#301) holds its attachments, so
# its manifest, which Backuparr writes first, is read from its first entry.
_FIRST_ENTRY = {"backuparr-vaultwarden.json"}
_LOCAL_HEADER = struct.Struct("<IHHHHHIIIHH")


def _first_entry_text(f, name):
    """The text of a zip's first entry, read from its local header as the
    zip streams in from f, when it's name: bounded work whatever the zip's
    size (#301's review: a deflate bomb). None for anything else."""
    header = f.read(_LOCAL_HEADER.size)
    if len(header) != _LOCAL_HEADER.size:
        return None
    signature, _version, flags, method, _time, _date, crc, packed, size, name_length, extra_length = \
        _LOCAL_HEADER.unpack(header)
    # Encrypted, or sizes only after the data: not what Backuparr writes.
    if signature != 0x04034B50 or flags & 0x09 or packed > _MAX_MEMBER or size > _MAX_MEMBER:
        return None
    if f.read(name_length).decode("utf-8", "replace") != name:
        return None
    f.read(extra_length)
    data = f.read(packed)
    if method == zipfile.ZIP_DEFLATED:
        data = zlib.decompressobj(-zlib.MAX_WBITS).decompress(data, _MAX_MEMBER + 1)
    elif method != zipfile.ZIP_STORED:
        return None
    if len(data) != size or zlib.crc32(data) != crc:
        return None
    return data.decode("utf-8", "replace")


def _own_text(archive, name):
    """A file's text: in the archive, or for a backup with a PostgreSQL dump
    (#301) in the app's own zip inside it (the *arrs' INFO, Seerr's
    backuparr-seerr.json), up to _MAX_MEMBER; Vaultwarden's manifest from
    the first entry of its zip, which holds its attachments, at any size."""
    with zipfile.ZipFile(archive) as z:
        names = z.namelist()
        if postgres.INFO_NAME not in names:
            return _zip_text(archive, name)
        inner = [n for n in names if n.endswith(".zip") and "/" not in n]
        if len(inner) != 1:
            return None
        if name in _FIRST_ENTRY:
            with z.open(inner[0]) as f:
                return _first_entry_text(f, name)
        # The app's own backup on PostgreSQL holds only its settings and version.
        if z.getinfo(inner[0]).file_size > _MAX_MEMBER:
            return None
        with z.open(inner[0]) as f:
            return _zip_text(io.BytesIO(f.read()), name)


def _tar_text(archive, name):
    with tarfile.open(archive) as t:
        try:
            member = t.getmember(name)
        except KeyError:
            return None
        if not member.isfile() or member.size > _MAX_MEMBER:
            return None
        return t.extractfile(member).read().decode("utf-8", "replace")


def _tautulli_version(archive):
    with zipfile.ZipFile(archive) as z:
        try:
            info = z.getinfo("tautulli.db")
        except KeyError:
            return None
        with tempfile.TemporaryDirectory(prefix="backuparr-tautulli-") as tmp:
            db_path = os.path.join(tmp, "tautulli.db")
            with z.open(info) as src, open(db_path, "wb") as dst:
                shutil.copyfileobj(src, dst)
            db = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
            try:
                row = db.execute("SELECT value FROM version_info WHERE key = 'version'").fetchone()
            finally:
                db.close()
    return row[0] if row else None


def _lazylibrarian_version(archive):
    text = _tar_text(archive, "config.ini")
    if text is None:
        return None
    parser = configparser.ConfigParser(interpolation=None, strict=False)
    parser.read_string(text)
    for section in parser.sections():
        if parser.has_option(section, "current_version"):
            return parser.get(section, "current_version")
    return None


# pihole.toml's first line: "# Pi-hole configuration file (v6.8)".
_PIHOLE_TOML_VERSION = re.compile(r"#\s*Pi-hole configuration file \((v[0-9][^)\s]*)\)")


def _pihole_version(archive):
    text = _zip_text(archive, "etc/pihole/pihole.toml")
    match = _PIHOLE_TOML_VERSION.match(text or "")
    return f"FTL {match.group(1)}" if match else None


def read_version(app_type, archive):
    """The app version recorded inside a backup archive, as written there,
    or None when it has none (or it can't be read)."""
    try:
        if app_type in _SERVARR:
            text = _own_text(archive, "INFO")
            return text.splitlines()[0] if text and text.strip() else None
        if app_type == "profilarr":
            text = _tar_text(archive, "data/INFO.json")
            return json.loads(text).get("appVersion") if text else None
        if app_type == "jellyfin":
            text = _zip_text(archive, "manifest.json")
            return json.loads(text).get("ServerVersion") if text else None
        if app_type == "tautulli":
            return _tautulli_version(archive)
        if app_type == "lazylibrarian":
            return _lazylibrarian_version(archive)
        if app_type == "pihole":
            return _pihole_version(archive)
        if app_type == "homeassistant":
            return homeassistant.backup_version(homeassistant.read_backup_json(archive))
        if app_type == "unifi":
            return unifi.read_backup(archive)
        if app_type == "unraid":
            return unraid.backup_version(archive)
        if app_type == "synology":
            return synology.backup_version(archive)
        if app_type == "portainer":
            # Its database export's SchemaVersion; none for one made with
            # Portainer's backup password, which the backfill doesn't have.
            return portainer.read_version(archive)
        if app_type == "adguardhome":
            # backuparr-adguardhome.json in a folder backup; an API backup's own record.
            return adguardhome.read_version(archive)
        if app_type == "audiobookshelf":
            return audiobookshelf.read_details(archive)["version"]
        if app_type == "bitwarden":
            if zipfile.is_zipfile(archive):
                text = _zip_text(archive, bitwarden.MANIFEST)
                return json.loads(text).get("bitwarden_version") if text else None
            return bitwarden.lite_image_tag(bitwarden.read_lite_manifest(archive))
        if app_type in _OWN_MANIFEST:
            text = _own_text(archive, f"backuparr-{app_type}.json")
            return json.loads(text).get(f"{app_type}_version") if text else None
    except (OSError, ValueError, AttributeError, *UNREADABLE_ARCHIVE, sqlite3.Error, configparser.Error,
            AppError) as exc:
        log.warning("manifest: couldn't read the version inside %s (%s)", os.path.basename(archive), type(exc).__name__)
    return None


def read_metadata(app_type, archive):
    """Whether a Jellyfin, Emby or Plex backup holds the app's metadata,
    from the manifest inside it; None for any other app, or when it can't
    be read. A backup made before the switch has none."""
    if not has_metadata_option(app_type):
        return None
    try:
        if app_type == "jellyfin":
            text = _zip_text(archive, "manifest.json")
            return (json.loads(text).get("Options") or {}).get("Metadata") is True if text else None
        text = _zip_text(archive, f"backuparr-{app_type}.json")
        return json.loads(text).get("metadata") is True if text else None
    except (OSError, ValueError, AttributeError, *UNREADABLE_ARCHIVE) as exc:
        log.warning("manifest: couldn't read what %s holds (%s)", os.path.basename(archive), type(exc).__name__)
    return None


def _backups_on(root):
    """[(app, file, size)] for each of Backuparr's archives under root."""
    found = []
    for entry in destination_util.list_backups(root):
        app, sep, name = entry.get("Path", "").partition("/")
        if entry.get("IsDir") or not sep or not instance_type(app) or not destination_util.is_backup_name(app, name):
            continue
        found.append((app, name, entry.get("Size")))
    return found


def _examine(dest_id, root, app, name, tmp_dir):
    """(app_version, metadata, sha256, encrypted) of one archive. A local destination's
    file is read where it is; any other is downloaded to tmp_dir first. The
    SHA-256 is of the file as stored."""
    if dest_id == "local":
        local = os.path.join(root, app, name)
    else:
        local = os.path.join(tmp_dir, name)
        storage.copyto(f"{root}/{app}/{name}", local)
    try:
        sha256 = manifest.file_sha256(local)
        encrypted = archive_crypto.is_encrypted(local)
        return (*_details_in(app, name, local, tmp_dir, encrypted), sha256, encrypted)
    finally:
        if dest_id != "local":
            os.remove(local)


def _details(app, archive):
    app_type = instance_type(app)
    return manifest.normalise_version(app_type, read_version(app_type, archive)), read_metadata(app_type, archive)


def _details_in(app, name, local, tmp_dir, encrypted):
    """(app_version, metadata) read inside one archive."""
    if not encrypted:
        return _details(app, local)
    plain = os.path.join(tmp_dir, "plain-" + archive_crypto.plain_name(name))
    try:
        archive_crypto.decrypt_file(local, plain)
    except archive_crypto.ArchiveCryptoError as exc:
        log.warning("manifest: couldn't read the version inside %s (%s)", name, exc)
        return None, None
    try:
        return _details(app, plain)
    finally:
        os.remove(plain)


def backfill_destination(dest_id, root, expected_generation, should_stop=None, should_pause=None):
    """Records every unrecorded backup on one destination. Returns how many
    it added, or None if the manifest was cleared meanwhile."""
    added = 0
    tmp_dir = tempfile.mkdtemp(prefix="backuparr-backfill-")
    try:
        for app, name, size in _backups_on(root):
            _wait_while(should_pause)
            if should_stop and should_stop():
                return added
            entry = manifest.get(app, name)
            if entry and dest_id in entry.get("destinations", []):
                continue
            if entry and entry.get("sha256") and entry.get("size") == size:
                # The same run's archive, already read from another destination.
                version, metadata = entry.get("app_version"), entry.get("metadata")
                sha256, encrypted = entry["sha256"], entry.get("encrypted", False)
            else:
                try:
                    version, metadata, sha256, encrypted = _examine(dest_id, root, app, name, tmp_dir)
                except (OSError, storage.StorageError) as exc:
                    # Gone since the listing, or unreachable: tried again next start.
                    log.warning("manifest: skipped %s/%s on %s: %s", app, name, dest_id,
                                getattr(exc, "detail", None) or getattr(exc, "strerror", None) or type(exc).__name__)
                    continue
                except Exception:  # one file's trouble: the others are read all the same
                    log.exception("manifest: skipped %s/%s on %s", app, name, dest_id)
                    continue
            if not manifest.add_found(app, name, dest_id, app_version=version, sha256=sha256, size=size,
                                      expected_generation=expected_generation, encrypted=encrypted,
                                      metadata=metadata):
                return None
            added += 1
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
    return added


def backfill(cfg=None, should_stop=None, should_pause=None):
    """One pass over every enabled destination; at most one runs at a time.
    should_pause(), if given, is checked before each destination and each
    archive, and the pass waits while it's true."""
    if not _running.acquire(blocking=False):
        return
    try:
        _wait_while(should_pause)
        expected_generation = manifest.generation()
        cfg = cfg or load_config()
        destinations = enabled_destinations(cfg)
        if not destinations:
            return
        destination_util.sync(cfg)
        for dest_id in destinations:
            _wait_while(should_pause)
            try:
                root = destination_util.remote_root(dest_id, cfg["destinations"][dest_id]).rstrip("/")
                added = backfill_destination(dest_id, root, expected_generation, should_stop, should_pause)
            except (destination_util.DestinationError, storage.StorageError) as exc:
                log.warning("manifest: couldn't check the backups on %s: %s", dest_id, exc.detail)
                continue
            if added is None:
                return
            if added:
                log.info("manifest: recorded %d existing backup(s) on %s", added, dest_id)
    except Exception as exc:
        from backups import backup  # here: it imports this module
        backup.log_failure(log, "manifest: checking existing backups failed", exc)
    finally:
        _running.release()


def start(should_pause=None):
    """Runs backfill() in a background thread."""
    threading.Thread(target=backfill, kwargs={"should_pause": should_pause}, name="manifest-backfill", daemon=True).start()
