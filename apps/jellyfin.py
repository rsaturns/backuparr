"""Backup/restore driver for Jellyfin's built-in backup (Jellyfin 10.11+).

Jellyfin's REST API (/api-docs/openapi.json) can create, list and restore
backups, all with an administrator API key (Dashboard > API Keys):

- POST /Backup/Create writes a zip to Jellyfin's own backups folder
  (<data dir>/backups: /config/data/backups in the official image,
  /config/data/data/backups in linuxserver's) and
  answers with its manifest once the file is complete. The database is
  requested: users, watch state, playlists, libraries and server settings
  come along with it (the archive always carries the config XML files too).
  With Include metadata on (#196), Jellyfin's Metadata option too: its
  metadata folder (images, custom artwork too, and saved metadata) - and
  the default one when a custom metadata path is set. Jellyfin's archive
  records the options in its manifest.json. Trickplay and subtitles - large,
  and rebuilt by Jellyfin - are left out.
  Before 10.11.7 Jellyfin restored metadata into its data folder rather
  than its metadata folder (jellyfin/jellyfin#16425, checked in the 10.11.6
  source), so there it isn't asked for.
- GET /Backup lists the archives in that folder.
- POST /Backup/Restore takes the *filename* of an archive in that folder,
  restarts Jellyfin in-process and applies the archive on startup.

There is no endpoint to download an archive or upload one. So Jellyfin's
backups folder is mounted into Backuparr (backup_dir): backup() copies the
new archive out of it, and the backup run removes Jellyfin's copy once
Backuparr's own backup is confirmed good (#304, backups.app_copies).
restore_from_file() writes the archive into it - under any name, Jellyfin
doesn't care - before calling the restore endpoint. A read-only mount still
allows backups; the copy then stays in Jellyfin's folder.

Auth: only `Authorization: MediaBrowser Token="<key>"` is accepted by
current versions. The legacy X-Emby-Token header and api_key query
parameter are refused (401), so the key never goes in the URL.
"""
import logging
import os
import re
import shutil
import stat

import requests

from apps import mounted
from apps.base import AppError, note_copy, note_late, poll_until, reached_app

logger = logging.getLogger(f"backuparr.{__name__}")

# See the module docstring; Metadata follows the card's switch.
BACKUP_OPTIONS = {"Database": True, "Metadata": False, "Trickplay": False, "Subtitles": False}
METADATA_RESTORE_FIXED = (10, 11, 7)

_SAFE_NAME = re.compile(r"^(?!\.)[A-Za-z0-9._-]+\Z")
# A reverse proxy's answers when it stops waiting for the app.
_GATEWAY_GAVE_UP = (502, 503, 504)


class JellyfinError(AppError):
    pass


def _server_filename(path):
    """The archive's filename from the server-side path in a manifest
    (Linux or Windows separators). It's joined onto a local folder, so
    anything that isn't a plain filename is refused."""
    name = re.split(r"[\\/]", path or "")[-1]
    if not _SAFE_NAME.match(name):
        raise JellyfinError(f"jellyfin: unexpected backup path in Jellyfin's answer: {path!r}")
    return name


def _server_folder(path):
    head = re.split(r"[\\/]", path or "")[:-1]
    return "/".join(head) or "its backups folder"


def _version(text):
    return tuple(int(p) for p in re.findall(r"\d+", text or "")[:3])


def metadata_restores(version):
    """Whether this Jellyfin version puts metadata back where it reads it
    on a restore. An unreadable version is taken as a current one."""
    parsed = _version(version)
    return not parsed or parsed >= METADATA_RESTORE_FIXED


def is_jellyfin_backup(path):
    return mounted.is_backup_zip(path, {"manifest.json"})


class JellyfinApp:
    def __init__(self, url, api_key, backup_dir=None, metadata=None, timeout=30, backup_timeout=None):
        self.url = url.rstrip("/")
        self.backup_dir = backup_dir or None
        self.metadata = bool(metadata)
        self.timeout = timeout
        # Creating a backup exports the whole database - and zips the
        # metadata folder, with it on - before Jellyfin answers.
        self.backup_timeout = backup_timeout or (3600 if self.metadata else 1800)
        self.session = requests.Session()
        self.session.headers.update({"Authorization": f'MediaBrowser Token="{api_key}"', "Accept": "application/json"})

    def _check(self, res):
        if res.status_code == 401:
            raise JellyfinError("jellyfin: unauthorized - check the API key (Dashboard > API Keys)")
        if res.status_code == 403:
            raise JellyfinError("jellyfin: this key can't manage backups - use an API key from Dashboard > API Keys, not a user's token")
        res.raise_for_status()
        return res

    def server_version(self):
        return self._check(self.session.get(f"{self.url}/System/Info", timeout=10)).json().get("Version", "?")

    def app_version(self):
        return self.server_version()

    def list_backups(self):
        res = self.session.get(f"{self.url}/Backup", timeout=self.timeout)
        if res.status_code == 404:
            raise JellyfinError("jellyfin: this server has no backup API - Jellyfin 10.11 or newer is needed")
        return self._check(res).json()

    def _require_folder(self, writable=False):
        mounted.require_dir(self.backup_dir, JellyfinError, "jellyfin", "backups folder", "Jellyfin's backups folder",
                            "mount Jellyfin's backups folder there (/config/data/backups in the official image, "
                            "/config/data/data/backups in linuxserver's)")
        if writable and not os.access(self.backup_dir, os.W_OK):
            raise JellyfinError(
                f"jellyfin: backups folder {self.backup_dir} isn't writable - a restore copies the archive "
                "into it, so mount it read-write and make it writable by Backuparr's PUID:PGID"
            )

    def test_connection(self):
        version = self.server_version()
        backups = self.list_backups()
        self._require_folder()
        paths = [b["Path"] for b in backups if b.get("Path")]
        if paths and not any(os.path.isfile(os.path.join(self.backup_dir, _server_filename(p))) for p in paths):
            raise JellyfinError(
                f"jellyfin: {self.backup_dir} doesn't hold the backups Jellyfin lists in "
                f"{_server_folder(paths[0])} - check the volume mount"
            )
        if not os.access(self.backup_dir, os.W_OK):
            message = f"jellyfin {version} reachable; backups folder is read-only, so backups work but restores won't"
        else:
            message = f"jellyfin {version} reachable, backups folder OK"
        if self.metadata and not metadata_restores(version):
            message += "; metadata needs Jellyfin 10.11.7 or newer, so backups leave it out"
        return message

    def _wait_for_file(self, path, wait_s=10):
        # A network share can show a new file a moment after Jellyfin wrote it.
        return bool(poll_until(lambda: os.path.isfile(path) or None, wait_s, 1))

    def backup(self, dest_dir):
        self._require_folder()
        metadata = self.metadata
        if metadata:
            version = self.server_version()
            if not metadata_restores(version):
                logger.warning("jellyfin: Jellyfin %s can't restore metadata to its metadata folder (fixed in 10.11.7), "
                               "so this backup leaves it out - update Jellyfin to back it up", version)
                metadata = False
        if metadata:
            logger.info("jellyfin: creating a backup (database, config and metadata; Jellyfin zips the metadata first, "
                        "which can take a while)...")
        else:
            logger.info("jellyfin: creating a backup (database and config, no metadata images)...")
        options = {**BACKUP_OPTIONS, "Metadata": metadata}
        writable = os.access(self.backup_dir, os.W_OK)
        before = None
        if writable:
            try:
                before = [copy["name"] for copy in self.copies_now()]
            except OSError:
                pass  # no late copy to name, then; the backup itself goes ahead
        try:
            res = self.session.post(f"{self.url}/Backup/Create", json=options, timeout=self.backup_timeout)
        except requests.RequestException as exc:
            if before is not None and reached_app(exc):  # Jellyfin got it: it may still make the backup
                note_late(self, "jellyfin", before=before)
            raise
        if res.status_code in _GATEWAY_GAVE_UP and before is not None:
            note_late(self, "jellyfin", before=before)  # a proxy stopped waiting; Jellyfin may not have
        if res.status_code == 404:
            raise JellyfinError("jellyfin: this server has no backup API - Jellyfin 10.11 or newer is needed")
        manifest = self._check(res).json()
        server_path = manifest.get("Path")
        filename = _server_filename(server_path)
        source = os.path.join(self.backup_dir, filename)
        if not self._wait_for_file(source):
            raise JellyfinError(
                f"jellyfin: Jellyfin wrote {filename} to {_server_folder(server_path)}, but it isn't in "
                f"{self.backup_dir} - mount that folder of Jellyfin's container there"
            )

        if writable:
            try:
                details = self._file_details(filename)
            except OSError:
                details = {}
            note_copy(self, "jellyfin", filename, **details)
        else:
            logger.warning("jellyfin: %s stays in Jellyfin's backups folder, as it's mounted read-only here",
                           filename)
        os.makedirs(dest_dir, exist_ok=True)
        dest = os.path.join(dest_dir, filename)
        shutil.copyfile(source, dest)
        if not is_jellyfin_backup(dest):
            raise JellyfinError(f"jellyfin: {filename} isn't a valid Jellyfin backup archive")
        logger.info("jellyfin: backup %s created (Jellyfin %s)", filename, manifest.get("ServerVersion", "?"))
        return dest

    def _copy_path(self, name):
        if not _SAFE_NAME.fullmatch(str(name)):
            raise JellyfinError("jellyfin: unexpected backup file name")
        return os.path.join(self.backup_dir, name)

    def _file_details(self, name):
        """The archive's size and time in the mounted folder, or {} when it
        isn't a regular file there (a link is never followed)."""
        info = os.lstat(self._copy_path(name))
        if not stat.S_ISREG(info.st_mode):
            return {}
        return {"size": info.st_size, "time": int(info.st_mtime)}

    def copy_place(self):
        return [self.url, os.path.normpath(self.backup_dir or "")]

    def copies_now(self):
        """Jellyfin's own archives in the folder (jellyfin-backup-<time>.zip),
        not the ones a restore copied in."""
        copies = []
        for name in sorted(os.listdir(self.backup_dir)):
            if name.startswith("jellyfin-backup-") and name.endswith(".zip") and _SAFE_NAME.fullmatch(name):
                try:
                    details = self._file_details(name)
                except FileNotFoundError:
                    continue  # deleted while it was listed
                if details:
                    copies.append({"name": name, **details})
        return copies

    def copy_present(self, copy):
        try:
            details = self._file_details(copy["name"])
        except FileNotFoundError:
            return False
        return bool(details) and all(details.get(k) == v for k, v in copy.items() if k != "name")

    def delete_copy(self, copy):
        os.remove(self._copy_path(copy["name"]))

    def restore_from_file(self, local_zip_path):
        """Writes the archive into Jellyfin's backups folder and starts the
        restore. Jellyfin answers, then restarts and applies it - the copy
        stays in the folder, listed in Jellyfin like its own backups."""
        if not is_jellyfin_backup(local_zip_path):
            raise JellyfinError("jellyfin: this file isn't a Jellyfin backup archive")
        self._require_folder(writable=True)
        self.list_backups()  # Fails on a bad key or old version before anything is written.

        filename = os.path.basename(local_zip_path)
        target = os.path.join(self.backup_dir, filename)
        # Never through a link Jellyfin left at that name; readable to
        # Jellyfin, which Backuparr's private umask would stop.
        mounted.copy_in_place(local_zip_path, self.backup_dir, filename, JellyfinError, "jellyfin", mode=0o644)

        listed = {_server_filename(b["Path"]) for b in self.list_backups() if b.get("Path")}
        if filename not in listed:
            os.remove(target)
            raise JellyfinError(
                f"jellyfin: Jellyfin doesn't list {filename} after it was copied to {self.backup_dir} - "
                "check that this is Jellyfin's own backups folder, and that the backup comes from a "
                "Jellyfin version this server can restore"
            )

        logger.info("jellyfin: restoring %s, Jellyfin will restart to apply it...", filename)
        res = self.session.post(f"{self.url}/Backup/Restore", json={"ArchiveFileName": filename}, timeout=self.timeout)
        self._check(res)
