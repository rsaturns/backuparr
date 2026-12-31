"""Backup driver for a self-hosted GitLab, Linux package or Docker (#269).

GitLab has no backup API: it makes its own backups on its server
(gitlab-backup create, from cron) into its backups folder,
/var/opt/gitlab/backups, which is mounted into this container read-only as
data_dir. Its archive leaves out /etc/gitlab - gitlab-secrets.json, the key
to the database's encrypted columns (2FA, CI/CD variables), and gitlab.rb -
so the docs' cron line also runs gitlab-ctl backup-etc into the backups
folder's config/ subfolder.

GitLab's archive (lib/backup/manager.rb at v19.6.3-ee, 5e8e02f03af2) is
<backup ID>_gitlab_backup.tar: the ID is <epoch>_<Y_m_d>_<version>, or the
name given with BACKUP=. Its backup_information.yml, packed first, records
the version ("-ee" on Enterprise Edition), which is the version a restore
needs installed, and the parts SKIP= left out. GitLab writes the tar
straight to its final name, so one it's still writing looks whole by its
name: an archive changed in the last 5 minutes, or that doesn't end in
tar's end-of-archive blocks, is skipped for the one before it. backup-etc
(omnibus-gitlab's gitlab_ctl/backup.rb) writes
gitlab_config_<epoch>_<Y_m_d>.tar of /etc/gitlab, absolute names, the same
way. Both look the same on 15.2 and 19.6.3.

Each run copies the newest whole archive and the newest configuration
backup, unchanged, into Backuparr's zip with backuparr-gitlab.json, which
records backup_information.yml's version (Tim, #269: never the file name's,
which BACKUP= drops). GitLab's API is asked only its own version, GET
/api/v4/metadata (15.2 and newer), with a personal access token of a user
that isn't an admin: fine-grained with only Metadata: Read (19.2 and
newer), else a legacy token with read_user (lib/api/metadata.rb). The run
log warns when GitLab's version isn't its newest backup's, when that backup
is more than 2 days old or left parts out, and when there's no
configuration backup. Backuparr never makes or deletes GitLab's backups:
GitLab's own backup_keep_time prunes them.

Backups are always encrypted: the configuration backup holds
gitlab-secrets.json and, in Docker, the SSH host keys. Restores are by hand
(manual_restore), with GitLab's own restore on its server, onto exactly the
version and edition the backup came from.
"""
import gzip
import io
import json
import logging
import os
import re
import stat
import tarfile
import time
import zipfile
from typing import NamedTuple
import zlib
from compression import zstd

import requests

from apps import cert_pin, mounted
from apps.base import AppError
from apps.servarr import SameHostSession

logger = logging.getLogger(f"backuparr.{__name__}")

MIN_VERSION = (15, 2, 0)
MANIFEST = "backuparr-gitlab.json"
SUFFIX = "_gitlab_backup.tar"
# The archive names Backuparr takes: GitLab's own (<epoch>_<Y_m_d>_<version>)
# and BACKUP= names of plain characters. Others are skipped: a name goes into
# the zip, the log and messages, where a newline or a backslash (a folder to
# some Windows unzip tools) has no place.
_ARCHIVE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,200}" + re.escape(SUFFIX), re.ASCII)
INFO = "backup_information.yml"
# The backups folder's subfolder the docs' cron line has backup-etc write to.
CONFIG = "config"
_CONFIG_TAR = re.compile(r"gitlab_config_\d+_\d{4}_\d{2}_\d{2}\.tar", re.ASCII)
_SECRETS = "etc/gitlab/gitlab-secrets.json"
# A backup changed more recently than this may still be being written.
SETTLE_SECONDS = 5 * 60
# A newest backup older than this is worth a warning.
STALE_SECONDS = 2 * 24 * 3600
_BLOCK = 512
_MAX_INFO = 64 * 1024
_MIB = 1024 * 1024
# GitLab compresses each part with gzip, unless its COMPRESS_CMD says
# otherwise (zstd, or tee for none); the names stay .gz either way.
_GZIP_MAGIC = b"\x1f\x8b"
_ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"
# pzstd starts with a skippable frame (0x184D2A50 to 0x184D2A5F, little-endian).
_ZSTD_SKIPPABLE = b"\x2a\x4d\x18"
# zstd's window is held in memory as a part is read: up to 2 GiB for one
# made with --long=31, however small the part. The check keeps zstd's
# default limit, 128 MiB (--long=27), and refuses a part that needs more.
_ZSTD_TOO_LARGE = "too much memory"
# What SKIP= can name that isn't a part of GitLab's data: "tar" (no archive
# is made at all) and "remote" (no upload to object storage).
_NOT_DATA = {"tar", "remote"}
_VERSION = re.compile(r"\d+\.\d+\.\d+[0-9A-Za-z.+-]{0,40}", re.ASCII)
# backup_information.yml is YAML written by Ruby, with symbol keys
# (":gitlab_version: 19.6.3"). There's no YAML parser here: its lines are
# read one by one, which is all the values Backuparr reads need.
_INFO_LINE = re.compile(r"^:(\w+):[ \t]*(.*?)[ \t]*$", re.M | re.ASCII)
_TOKEN = "a fine-grained personal access token with only Metadata: Read (read_user before GitLab 19.2)"
_READ_ACCESS = ("set backup_archive_permissions to 0640 and give the backups folder Backuparr's group, as the GitLab "
                "page in Backuparr's docs shows")


class GitLabError(AppError):
    pass


class Found(NamedTuple):
    """GitLab's archive a run copies: its name, mtime and size,
    backup_information.yml's values, and the newer archives passed over
    for their names (escaped)."""
    name: str
    mtime: float
    size: int
    values: dict
    passed_over: list


def _first(items):
    """The first of items, and how many more, for one note."""
    return items[0] + (f" (and {len(items) - 1} more)" if len(items) > 1 else "")


def _version_tuple(text):
    match = re.match(r"(\d+)\.(\d+)\.(\d+)", text or "", re.ASCII)
    return tuple(int(part) for part in match.groups()) if match else None


def _days(seconds):
    days = seconds / 86400
    return f"{days:.0f} days" if days >= 1.5 else "a day"


def parse_info(text):
    """backup_information.yml's values, as {key: text}: GitLab's version
    under "gitlab_version", the parts left out under "skipped"
    (comma-separated, empty for none)."""
    values = {}
    for key, value in _INFO_LINE.findall(text or ""):
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        values[key] = value
    return values


def info_version(values):
    """The version backup_information.yml records, or None."""
    version = values.get("gitlab_version", "")
    return version if _VERSION.fullmatch(version) else None


def info_skipped(values):
    """The parts of GitLab's data the backup left out (SKIP=)."""
    parts = [part.strip() for part in values.get("skipped", "").split(",")]
    return [_shown(part) for part in parts if part and part not in _NOT_DATA]


def info_repositories(values):
    """How the backup limits its repositories, as short labels for the log
    and the manifest: REPOSITORIES_SERVER_SIDE (none in the tar: Gitaly
    keeps them in its own backup storage), REPOSITORIES_PATHS,
    SKIP_REPOSITORIES_PATHS and REPOSITORIES_STORAGES."""
    limits = []
    if values.get("repositories_server_side", "").lower() == "true":
        limits.append("all repositories (REPOSITORIES_SERVER_SIDE keeps them in Gitaly's own backup storage)")
    for key, label in (("repositories_paths", "repositories outside {} (REPOSITORIES_PATHS)"),
                       ("skip_repositories_paths", "the repositories of {} (SKIP_REPOSITORIES_PATHS)"),
                       ("repositories_storages", "repositories outside the {} storage (REPOSITORIES_STORAGES)")):
        value = values.get(key, "").strip()
        if value:
            limits.append(label.format(_shown(value)))
    return limits


def _shown(text, limit=80):
    """Text from a file or tar member GitLab's server wrote, as messages
    show it: escaped (no line breaks) and short."""
    text = ascii(str(text))[1:-1]
    return text if len(text) <= limit else text[:limit] + "..."


def _member_name(name):
    return name.removeprefix("./")


def ends_whole(f, size):
    """Whether the open tar file f (size bytes) ends as tar ends a whole
    archive: whole 512-byte blocks, the last two all zeros. GNU tar pads
    its last record with zeros too; one still being written ends in data."""
    if size < 3 * _BLOCK or size % _BLOCK:
        return False
    f.seek(size - 2 * _BLOCK)
    return f.read(2 * _BLOCK) == bytes(2 * _BLOCK)


def read_tar(stream, what, on_member=None):
    """Reads the tar in stream whole, in one pass: each member's data
    (on_member(tar, member) for one it reads itself), then its end, which
    must be zeros: at least two blocks of them, and at most one record
    (tar pads its end to a whole record; GitLab's tar command and backup-etc
    use tar's default, 10 KiB). A tar cut short at a member's edge reads
    like a whole one to Python's tarfile, as does one whose end was filled
    with zeros (a file written in place and never finished): this tells
    them apart. Raises GitLabError naming what for a damaged one."""
    try:
        with tarfile.open(fileobj=stream, mode="r|") as tar:
            for member in tar:
                if on_member:
                    on_member(tar, member)
            # tarfile has read the first end-of-archive block; the rest is
            # the second and the record's padding.
            rest = 0
            while chunk := tar.fileobj.read(_MIB):
                if chunk.count(0) != len(chunk):
                    raise GitLabError(f"gitlab: {what} has data after its end")
                rest += len(chunk)
    except (tarfile.TarError, OSError, EOFError, zlib.error) as exc:
        raise GitLabError(f"gitlab: {what} is damaged ({exc or type(exc).__name__})") from None
    if rest < _BLOCK:
        raise GitLabError(f"gitlab: {what} is cut short")
    if rest > tarfile.RECORDSIZE:
        raise GitLabError(f"gitlab: {what} isn't whole - zeros fill its end, as in a file that was never finished")


def _drain(f):
    while f.read(_MIB):
        pass


def check_archive(stream, what="GitLab's archive"):
    """Reads GitLab's tar whole from stream: backup_information.yml must
    name a version, the database dump must be there unless SKIP= left it
    out, and each part GitLab compressed must decompress whole: gzip's
    checksum, or zstd's (COMPRESS_CMD), told by its first bytes. A part
    stored as it is (COMPRESS_CMD=tee) is read through, the zip's checksum
    covering it. GitLab compresses every part with the same command, so a
    backup whose parts differ has a damaged one (a gzip part with a damaged
    first byte reads as stored). Returns backup_information.yml's values."""
    found = set()
    info_values = []
    kinds = {}

    def member(tar, info):
        name = _member_name(info.name)
        found.add(name)
        if not info.isfile():
            return
        if name == INFO:
            if info.size > _MAX_INFO:
                raise GitLabError(f"gitlab: {INFO} in {what} is too large to be GitLab's")
            info_values.append(parse_info(tar.extractfile(info).read().decode("utf-8", "replace")))
        elif name.endswith(".gz"):
            kinds.setdefault(_check_compressed(tar.extractfile(info), name, what), name)

    read_tar(stream, what, member)
    if len(kinds) > 1:
        stored = kinds.get("stored")
        odd = stored if stored else sorted(kinds.values())[-1]
        raise GitLabError(f"gitlab: {what} is damaged ({_shown(odd)} isn't compressed like its other parts)")
    values = info_values[0] if info_values else None
    if values is None:
        raise GitLabError(f"gitlab: {what} has no {INFO}, so it isn't a GitLab backup")
    if not info_version(values):
        raise GitLabError(f"gitlab: {INFO} in {what} names no GitLab version")
    if "db/database.sql.gz" not in found and "db" not in info_skipped(values):
        raise GitLabError(f"gitlab: {what} has no database dump (db/database.sql.gz)")
    return values


class _Joined(io.RawIOBase):
    """The bytes already read from a file, then the rest of it."""

    def __init__(self, head, rest):
        self._head, self._rest = head, rest

    def readable(self):
        return True

    def readinto(self, buffer):
        if self._head:
            size = min(len(buffer), len(self._head))
            buffer[:size], self._head = self._head[:size], self._head[size:]
            return size
        data = self._rest.read(len(buffer))
        buffer[:len(data)] = data
        return len(data)


def _check_compressed(f, name, what):
    """Decompresses a part of GitLab's archive whole when it's gzip or zstd
    (by its first bytes); a part stored as it is is read through. Returns
    "gzip", "zstd" or "stored"."""
    head = f.read(4)
    stream = io.BufferedReader(_Joined(head, f), _MIB)
    if head.startswith(_GZIP_MAGIC):
        with gzip.GzipFile(fileobj=stream) as data:
            _drain(data)
        return "gzip"
    if head == _ZSTD_MAGIC or (len(head) == 4 and head[1:] == _ZSTD_SKIPPABLE and 0x50 <= head[0] <= 0x5F):
        try:
            with zstd.ZstdFile(stream) as data:
                _drain(data)
        except zstd.ZstdError as exc:
            if _ZSTD_TOO_LARGE in str(exc):
                raise GitLabError(f"gitlab: {_shown(name)} in {what} needs a zstd window over 128 MiB (zstd --long=28 "
                                  "or more) - use --long=27 or less in GitLab's COMPRESS_CMD") from None
            raise OSError(str(exc)) from None
        return "zstd"
    _drain(stream)
    return "stored"


def config_name_ok(name):
    """Whether a configuration backup's member is one of /etc/gitlab's,
    as gitlab-ctl backup-etc writes them (absolute names)."""
    parts = name.strip("/").split("/")
    return parts[:2] == ["etc", "gitlab"] and not any(part in ("", ".", "..") for part in parts)


def check_config(stream, what="the configuration backup"):
    """Reads a configuration backup whole: a tar of /etc/gitlab and nothing
    else. Returns its members' names, without the leading /."""
    names = []

    def member(_tar, info):
        if not config_name_ok(info.name):
            raise GitLabError(f"gitlab: {what} holds {_shown(info.name)}, which isn't in /etc/gitlab")
        names.append(info.name.strip("/"))

    read_tar(stream, what, member)
    return names


def _read_manifest(archive):
    try:
        manifest = json.loads(archive.read(MANIFEST))
    except KeyError:
        raise GitLabError(f"gitlab: {MANIFEST} is missing from it") from None
    except ValueError:
        raise GitLabError(f"gitlab: {MANIFEST} in it isn't valid JSON") from None
    if not isinstance(manifest, dict):
        raise GitLabError(f"gitlab: {MANIFEST} in it isn't what Backuparr writes")
    backup, config = manifest.get("backup"), manifest.get("config")
    if not (isinstance(backup, str) and _ARCHIVE.fullmatch(backup)):
        raise GitLabError(f"gitlab: {MANIFEST} in it doesn't name GitLab's archive")
    if config is not None and not (isinstance(config, str) and _CONFIG_TAR.fullmatch(config)):
        raise GitLabError(f"gitlab: {MANIFEST} in it names no configuration backup Backuparr makes")
    return manifest


def check_backup(path):
    """archive_check's check: Backuparr's zip holds backuparr-gitlab.json,
    GitLab's archive it names, read whole (check_archive(): the zip's
    checksum covers every byte as it's read) with the version the manifest
    records, and the configuration backup it names, if any - and nothing
    else. Returns the manifest."""
    try:
        archive = zipfile.ZipFile(path)
    except (OSError, zipfile.BadZipFile) as exc:
        raise GitLabError(f"gitlab: it can't be opened ({type(exc).__name__})") from None
    with archive:
        manifest = _read_manifest(archive)
        wanted = [manifest["backup"]] + ([manifest["config"]] if manifest.get("config") else [])
        names = [info.filename for info in archive.infolist() if not info.is_dir()]
        stray = next((name for name in names if name not in (MANIFEST, *wanted)), None)
        if stray is not None:
            raise GitLabError(f"gitlab: {stray} in it isn't a file Backuparr backs up")
        missing = next((name for name in wanted if name not in names), None)
        if missing is not None:
            raise GitLabError(f"gitlab: {missing} is missing from it")
        try:
            with archive.open(manifest["backup"]) as raw:
                values = check_archive(raw)
                _drain(raw)
            if manifest.get("config"):
                with archive.open(manifest["config"]) as raw:
                    check_config(raw)
                    _drain(raw)
        except zipfile.BadZipFile as exc:
            raise GitLabError(f"gitlab: it's damaged ({exc})") from None
        if info_version(values) != manifest.get("gitlab_version"):
            raise GitLabError(f"gitlab: {MANIFEST} in it doesn't record the version GitLab's archive is from")
    return manifest


class GitLabApp:
    def __init__(self, url, api_key, data_dir=None, trusted_cert=None, timeout=30):
        self.url = url.rstrip("/").removesuffix("/api/v4")
        self.api_key = api_key
        self.data_dir = data_dir or None
        self.timeout = timeout
        self.session = SameHostSession(self.url)
        self.session.headers.update({"Accept": "application/json"})
        cert_pin.pin(self.session, "gitlab", trusted_cert)
        self._backup_version = None

    # ----------------------------------------------------------------- API --
    def _get(self, path):
        return self.session.get(f"{self.url}{path}", headers={"PRIVATE-TOKEN": self.api_key}, timeout=self.timeout)

    @staticmethod
    def _refused(res):
        """The GitLabError for a refused token, or None. GitLab's own text is
        never shown: only what it means."""
        if res.status_code == 401:
            return GitLabError(f"gitlab: the access token was refused - check it, and that it hasn't expired ({_TOKEN})")
        if res.status_code == 429:
            return GitLabError("gitlab: GitLab is limiting Backuparr's requests - try again in a minute")
        if res.status_code != 403:
            return None
        try:
            body = res.json()
        except ValueError:
            body = None
        body = body if isinstance(body, dict) else {}
        error, message = str(body.get("error") or ""), str(body.get("message") or "")
        if error == "insufficient_granular_scope":
            return GitLabError("gitlab: the access token can't read GitLab's version - give it Metadata: Read")
        if error == "insufficient_scope":
            return GitLabError("gitlab: the access token can't read GitLab's version - make one with read_user, or "
                               "on GitLab 19.2 and newer a fine-grained one with Metadata: Read")
        if "password expired" in message.lower():
            return GitLabError("gitlab: GitLab refuses the token until its user sets a new password - sign in to "
                               "GitLab as that user once")
        return GitLabError("gitlab: GitLab refused the access token - check that its user can sign in")

    @staticmethod
    def _version_in(res):
        try:
            version = res.json().get("version") if res.ok else None
        except (ValueError, AttributeError):
            version = None
        return version if isinstance(version, str) and _VERSION.fullmatch(version) else None

    def installed_version(self):
        """GitLab's version, e.g. "19.6.3" ("19.6.3-ee" on Enterprise
        Edition), from GET /api/v4/metadata with the card's token."""
        res = self._get("/api/v4/metadata")
        if res.status_code == 404:
            # Before 15.2 there's only /version (8.13 and newer): it says how old.
            old = self._version_in(self._get("/api/v4/version"))
            if old and _version_tuple(old) and _version_tuple(old) < MIN_VERSION:
                raise GitLabError(f"gitlab: GitLab {old} is too old - update it to 15.2 or newer")
            raise GitLabError("gitlab: no GitLab at this URL - check it (e.g. http://gitlab)")
        refused = self._refused(res)
        if refused:
            raise refused
        res.raise_for_status()
        version = self._version_in(res)
        if not version:
            raise GitLabError("gitlab: no GitLab at this URL - check it (e.g. http://gitlab)")
        return version

    def app_version(self):
        """The version the backup just made is from (backup_information.yml),
        which a restore needs installed; before a backup, GitLab's own."""
        return self._backup_version or self.installed_version()

    # ------------------------------------------------------------ folder --
    def _require_folder(self):
        mounted.require_dir(self.data_dir, GitLabError, "gitlab", "backups folder", "GitLab's backups folder",
                            "mount GitLab's backups folder there (/var/opt/gitlab/backups, in Docker "
                            "$GITLAB_HOME/data/backups)")
        if not os.access(self.data_dir, os.R_OK | os.X_OK):
            raise GitLabError(f"gitlab: Backuparr can't read {self.data_dir} - {_READ_ACCESS}")

    def _listing(self, folder):
        """(mtime, name, size) of each regular file in folder (never a link),
        newest first."""
        found = []
        try:
            with os.scandir(folder) as entries:
                for entry in entries:
                    try:
                        if entry.is_file(follow_symlinks=False):
                            info = entry.stat(follow_symlinks=False)
                            found.append((info.st_mtime, entry.name, info.st_size))
                    except FileNotFoundError:
                        continue  # GitLab removed it meanwhile
        except PermissionError:
            raise GitLabError(f"gitlab: Backuparr can't read {folder} - {_READ_ACCESS}") from None
        return sorted(found, reverse=True)

    def _open(self, relative):
        """The file in the backups folder, open without following a link, or
        None when it's gone or isn't a regular file."""
        try:
            return mounted.open_in_place(self.data_dir, relative)
        except PermissionError:
            raise GitLabError(f"gitlab: Backuparr can't read {relative} in {self.data_dir} - {_READ_ACCESS}") from None

    @staticmethod
    def _read_info(f, name):
        """backup_information.yml's values in the open archive f."""
        try:
            f.seek(0)
            with tarfile.open(fileobj=f, mode="r:") as tar:
                for member in tar:
                    if _member_name(member.name) == INFO and member.isfile() and member.size <= _MAX_INFO:
                        return parse_info(tar.extractfile(member).read().decode("utf-8", "replace"))
        except (tarfile.TarError, OSError, EOFError) as exc:
            raise GitLabError(f"gitlab: {name} can't be read as a tar ({exc or type(exc).__name__})") from None
        return None

    def newest_backup(self):
        """GitLab's newest whole archive, as a Found. One changed in the last
        5 minutes, or that doesn't end like a whole tar, is skipped for the
        one before. One whose name isn't _ARCHIVE's (a BACKUP= name with a
        colon, say) is never taken: when it's newer than the one taken, the
        notes name it; when it's the only kind there, the error does."""
        archives, others = [], []
        for mtime, name, size in self._listing(self.data_dir):
            if _ARCHIVE.fullmatch(name):
                archives.append((mtime, name, size))
            elif name.endswith(SUFFIX):
                others.append((mtime, _shown(name)))
        if not archives:
            if others:
                raise GitLabError(f"gitlab: {_first([name for _mtime, name in others])} isn't a name Backuparr takes - "
                                  f"name GitLab's backups with letters, digits and ._+- only (BACKUP=)")
            if os.path.isdir(os.path.join(self.data_dir, "backups")):
                raise GitLabError(f"gitlab: {self.data_dir} looks like GitLab's data folder - mount its backups "
                                  "folder instead")
            raise GitLabError(f"gitlab: no GitLab backup in {self.data_dir} yet - run gitlab-backup create in GitLab, "
                              "or wait for its cron line (see the docs)")
        now = time.time()
        for mtime, name, _size in archives:
            if now - mtime < SETTLE_SECONDS:
                logger.info("gitlab: skipping %s - it changed in the last 5 minutes, so GitLab may still be writing it",
                            name)
                continue
            f = self._open(name)
            if f is None:
                continue
            with f:
                size = os.fstat(f.fileno()).st_size
                if not ends_whole(f, size):
                    logger.warning("gitlab: skipping %s - it isn't a whole tar (still being written, or cut short)",
                                   name)
                    continue
                values = self._read_info(f, name)
            if values is None or not info_version(values):
                raise GitLabError(f"gitlab: {name} has no {INFO} naming a version, so it isn't a GitLab backup")
            return Found(name, mtime, size, values, [other for when, other in others if when > mtime])
        raise GitLabError(f"gitlab: no whole GitLab backup in {self.data_dir} - if GitLab is making one, try again "
                          "in a few minutes")

    def newest_config(self):
        """(the newest configuration backup in config/ that Backuparr can
        read and that passes check_config(): (name, mtime, its members'
        names), or None; why each newer one was skipped). None of this fails
        the run: GitLab's own backup is still worth making without it, and
        the notes say what's wrong."""
        folder = os.path.join(self.data_dir, CONFIG)
        if os.path.islink(folder) or not os.path.isdir(folder):
            return None, []
        try:
            listing = self._listing(folder)
        except GitLabError:
            return None, [f"Backuparr can't read {CONFIG}/ - give it Backuparr's group, as the docs' Permissions "
                          "steps show"]
        skipped = []
        now = time.time()
        for mtime, name, _size in listing:
            if not _CONFIG_TAR.fullmatch(name) or now - mtime < SETTLE_SECONDS:
                continue
            relative = f"{CONFIG}/{name}"
            try:
                f = self._open(relative)
            except GitLabError:
                skipped.append(f"Backuparr can't read {relative} - the cron line's chmod 0640 makes it readable "
                               "(see the docs)")
                continue
            if f is None:
                continue
            with f:
                if not ends_whole(f, os.fstat(f.fileno()).st_size):
                    skipped.append(f"{relative} isn't a whole tar (still being written, or cut short)")
                    continue
                f.seek(0)
                try:
                    names = check_config(f, relative)
                except GitLabError as exc:
                    skipped.append(str(exc).removeprefix("gitlab: "))
                    continue
            return (name, mtime, names), skipped
        return None, skipped

    # ------------------------------------------------------------- test --
    def _notes(self, installed, found, config, config_skipped):
        """What's worth knowing about the backup Backuparr would copy."""
        notes = []
        name, mtime, values = found.name, found.mtime, found.values
        version = info_version(values)
        if version != installed:
            notes.append(f"GitLab is {installed} now, and a restore of {name} needs GitLab {version}: make a new "
                         "backup in GitLab")
        if found.passed_over:
            notes.append(f"{_first(found.passed_over)} is newer, but isn't a name Backuparr takes, so it copies "
                         f"{name}: name GitLab's backups with letters, digits and ._+- only (BACKUP=)")
        age = time.time() - mtime
        if age > STALE_SECONDS:
            notes.append(f"the newest backup is {_days(age)} old: check GitLab's cron line still runs")
        skipped = info_skipped(values)
        if skipped:
            notes.append(f"GitLab's backup left out {', '.join(skipped)} (SKIP=)")
        for limit in info_repositories(values):
            notes.append(f"GitLab's backup left out {limit}")
        if config is None and config_skipped:
            notes.append(f"there's no configuration backup Backuparr can use ({_first(config_skipped)}), and without "
                         "gitlab-secrets.json a restore loses 2FA and CI/CD variables")
        elif config is None:
            notes.append(f"there's no configuration backup in {CONFIG}/, and without gitlab-secrets.json a restore "
                         "loses 2FA and CI/CD variables: add gitlab-ctl backup-etc to the cron line (see the docs)")
        else:
            if config_skipped:
                notes.append(f"a newer configuration backup was skipped: {_first(config_skipped)}")
            if _SECRETS not in config[2]:
                notes.append(f"{CONFIG}/{config[0]} holds no gitlab-secrets.json, and a restore without it loses 2FA "
                             "and CI/CD variables")
            if time.time() - config[1] > STALE_SECONDS:
                notes.append(f"the newest configuration backup is {_days(time.time() - config[1])} old: check "
                             "GitLab's cron line still runs gitlab-ctl backup-etc")
        return notes

    def _more_than_needed(self):
        """Whether the card's token can do more than read GitLab's version:
        a legacy token with scopes beyond read_user, or an administrator's.
        A fine-grained token with only Metadata: Read can read neither
        answer (403), which is the point. Only Test connection asks."""
        try:
            token = self._get("/api/v4/personal_access_tokens/self")
            scopes = token.json().get("scopes") if token.ok else None
            user = self._get("/api/v4/user")
            admin = user.json().get("is_admin") if user.ok else None
        except (requests.RequestException, ValueError, AttributeError):
            return False
        return (token.ok and scopes != ["read_user"]) or admin is True

    def test_connection(self):
        installed = self.installed_version()
        self._require_folder()
        found = self.newest_backup()
        config, config_skipped = self.newest_config()
        message = f"gitlab {installed} reachable, newest backup {found.name.removesuffix(SUFFIX)}"
        if config:
            message += " and its configuration"
        notes = self._notes(installed, found, config, config_skipped)
        if self._more_than_needed():
            notes.append("the token works, but has more permission than Backuparr needs: see the docs for the token "
                         "to make")
        return message + ("; " + "; ".join(notes) if notes else "")

    # ----------------------------------------------------------- backup --
    def _add(self, zf, relative, arcname, compression):
        """Copies a file of the backups folder into the zip, read in place.
        Returns its size, or None when it's gone (nothing is written)."""
        f = self._open(relative)
        if f is None:
            return None
        with f:
            info = os.fstat(f.fileno())
            entry = zipfile.ZipInfo(arcname, mounted.zip_time(info.st_mtime))
            entry.external_attr = (stat.S_IFREG | 0o640) << 16
            entry.compress_type = compression
            # Its size up front: zip64 for a file over 2 GiB.
            entry.file_size = info.st_size
            with zf.open(entry, "w") as dst:
                while chunk := f.read(_MIB):
                    dst.write(chunk)
        return info.st_size

    def backup(self, dest_dir):
        self._backup_version = None
        installed = self.installed_version()
        self._require_folder()
        found = self.newest_backup()
        name, size, values = found.name, found.size, found.values
        version = info_version(values)
        config, config_skipped = self.newest_config()
        for note in self._notes(installed, found, config, config_skipped):
            logger.warning("gitlab: %s", note)
        os.makedirs(dest_dir, exist_ok=True)
        path = os.path.join(dest_dir, "gitlab.zip")
        logger.info("gitlab: copying GitLab's backup %s (%.1f MB) from GitLab %s%s...", name, size / 1e6, version,
                    f" and its configuration backup {config[0]}" if config else "")
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED, strict_timestamps=False) as zf:
            if self._add(zf, name, name, zipfile.ZIP_STORED) is None:
                raise GitLabError(f"gitlab: {name} went away while it was being backed up - GitLab may have deleted "
                                  "it (backup_keep_time): back up again")
            if config and self._add(zf, f"{CONFIG}/{config[0]}", config[0], zipfile.ZIP_DEFLATED) is None:
                logger.warning("gitlab: %s/%s went away while it was being backed up, so this backup has no "
                               "configuration backup", CONFIG, config[0])
                config = None
            zf.writestr(MANIFEST, json.dumps({"gitlab_version": version, "backup": name,
                                              "config": config[0] if config else None,
                                              "skipped": info_skipped(values),
                                              "repositories_left_out": info_repositories(values)}, indent=2))
        self._backup_version = version
        logger.info("gitlab: backed up %s from GitLab %s", name, version)
        return path
