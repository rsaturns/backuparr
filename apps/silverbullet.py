"""Backup/restore driver for SilverBullet's data folder (#383).

Researched against SilverBullet's source at its 3.0.0 (2026-11-24) and
3.0.1 (2026-11-26) releases (silverbulletmd/silverbullet). SilverBullet has
no backup API: its data folder (/data in the official image, SB_FOLDER)
holds the server's configuration and, by default, its notes
(docs/Configuration.md). So that folder is mounted into Backuparr as
data_dir, and a backup is Backuparr's zip of the whole folder with an
exclusion list only (no include list). Backups are always encrypted:
users.json holds password hashes and other files hold API tokens, SSO
secrets and git keys.

The data folder holds spaces.json, users.json, server.json, spaces/ (the
spaces made in the Dashboard), search/, .chrome-data/, update-check.json
and transient *.tmp siblings of the files it writes atomically
(server/src/multi/data_root.rs, docs/Configuration.md). spaces.json is a
flat JSON object mapping a space's id to its SpaceConfig, camelCase
(server/src/multi/config.rs): name, folder, binding, access, members,
readOnly, revisions, optional clientIdentityPath, and unknown fields kept
verbatim. A binding is {"prefix": "/b"}, {"host": "h"} or
{"host": "h", "prefix": "/x"}; an empty prefix is the server root. A
space's folder resolves as server/src/multi/instance.rs resolve_folder
does: empty -> <data root>/spaces/<id>, "." -> the data root, relative ->
under the data root, absolute kept as is. SilverBullet itself never writes
an absolute folder entry: in-root folders are stored relative, so one is a
hand-edit or an external mount. Absolute entries are refused outright, as
are a relative path that escapes the data root, a link that leaves it, and
a missing or empty folder, always naming the space (its name, else its id).

A backup copies that folder whole, leaving out only four top-level entries
(decided on the first path component, no include list): search/ (rebuilt
search indexes), .chrome-data/ (the Runtime API's browser profiles),
update-check.json (update-check state) and top-level *.tmp files (the
transient siblings of files SilverBullet writes atomically). A search/
inside a space's notes and a nested *.tmp are kept. Everything else is
backed up, including spaces.json, users.json, server.json,
authentication.json, .silverbullet.browser-sessions.json, git-keys/,
git-drafts/, git-connections/, lua-cache/, nodejs-runtime/ and every
space's .git directory wholesale (a restore replaces .git with it). Each
backup checks the data folder, the version and every space in the on-disk
spaces.json it is about to copy, naming an offending space; the .ping
right-folder check asks the running server and stays with Test connection.

The version comes from the unauthenticated GET /.instance
(server/src/multi/dispatch.rs build_main_router): registered before host
and prefix resolution, so only at the server root (a space's own
/.instance path serves the SPA's HTML, not JSON), it always answers 200
JSON {"instance": <per-boot uuid>, "version": <version>}, even before
setup; the official image's Dockerfile HEALTHCHECK uses it. The version
string is stamped by build/version.ts updateVersionFile() from
`git describe --tags --long` and the UTC time of the build: a release
built at its tag reports X.Y.Z-0-g<sha>-<YYYY>-<MM>-<DD>T<HH>-<MM>-<SS>Z,
e.g. 3.0.1-0-g1a4e3ad6-2026-11-26T10-51-36Z (there is no bare X.Y.Z on the
wire). Off-tag dev and edge builds report N >= 1 instead of 0; a build
without git cuts the -g form to X.Y.Z-<sha or unknown>-<ts>; a build
without version.json reports 0.0.0. Only a release is accepted, its
leading X.Y.Z (e.g. 3.0.1) is recorded, and the minimum is 3.0.0.

The right folder is checked with the unauthenticated GET {prefix}/.ping
(server/src/handlers/control.rs handle_ping at 3.0.x): 200 "OK" with
Cache-Control: no-cache, X-Server-Version and X-Space-Path, which is the
space's clientIdentityPath when spaces.json declares one, else its
resolved folder (instance.rs). A root-bound space (prefix "") answers at
/.ping; {prefix} alone 307-redirects, so the full {prefix}/.ping is
requested; /.ping 404s when no space is bound at the root. Unreleased main
(after 3.0.1) dropped X-Space-Path from /.ping, so a missing header is
refused naming released 3.0.x rather than taken as no answer. The header
is compared on the folder's part relative to the data root, because
Backuparr and SilverBullet commonly mount the same volume at different
container paths, where raw absolute equality would false-refuse every such
setup: a normalized header matches the space's clientIdentityPath when
declared, or ends with "/" + the folder relative to the data root, or
equals the locally resolved absolute path. Host-bound spaces can't be
pinged through Backuparr's URL (the server matches the Host header), so
they are covered by the on-disk checks alone.

A restore writes the backup's files back only while SilverBullet is
stopped, and only from a version-recorded backup, replacing each space's
.git wholesale (git objects are read-only 0444)."""
import json
import logging
import os
import re
import shutil
import stat
import tempfile
import zipfile

from apps import mounted, sqlite_snapshot
from apps.base import AppError
from apps.servarr import SameHostSession

logger = logging.getLogger(f"backuparr.{__name__}")

MIN_VERSION = (3, 0, 0)
MANIFEST = "backuparr-silverbullet.json"
SPACES = "spaces.json"
_EXCLUDED_DIRS = ("search", ".chrome-data")
# A release built at its tag (build/version.ts): git describe --tags --long
# gives X.Y.Z-0-g<sha>, then the build's UTC time with "-" for ":"; an
# off-tag build has N >= 1, one without git no -g, and 0.0.0 means no
# version.json.
_RELEASE = re.compile(r"(\d+)\.(\d+)\.(\d+)-0-g[0-9a-f]+-\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2}Z")


class SilverbulletError(AppError):
    pass


def _refusal(message):
    """An error for an install a backup or restore can't use: it answered."""
    error = SilverbulletError(message)
    error.refusal = True
    return error


def _inside(path, root):
    """Whether path is root or under it, as plain path strings."""
    return path == root or path.startswith(root.rstrip(os.sep) + os.sep)


# What a backup holds --------------------------------------------------------

def _member(relative):
    """A file's name in the zip: folder_files() from the data folder root
    prefixes top-level entries with "./"."""
    return relative[2:] if relative.startswith("./") else relative


def _excluded(relative):
    """Whether relative is one of the four top-level exclusions: search/,
    .chrome-data/, update-check.json, or a top-level *.tmp file."""
    parts = _member(relative).split("/")
    if len(parts) > 1 and parts[0] in _EXCLUDED_DIRS:
        return True
    return len(parts) == 1 and (parts[0] == "update-check.json" or parts[0].endswith(".tmp"))


def _left_out_folder(relative):
    """Whether a folder of the data folder isn't opened: top-level search/
    or .chrome-data/ only."""
    return _member(relative) in _EXCLUDED_DIRS


def _left_out(relative):
    """Whether a file of the data folder isn't backed up: the four top-level
    exclusions, or a name a backup can't hold (mounted.cant_keep)."""
    name = _member(relative)
    return _excluded(name) or mounted.cant_keep(name, "silverbullet")


def _as_is(_relative):
    """Every file is copied as it is: SilverBullet has no database of its
    own to snapshot, and only the four exclusions are left out."""
    return True


def _is_member(name):
    """Whether name is a file Backuparr backs up: a plain path that isn't
    one of the four exclusions."""
    if name == MANIFEST:
        return True
    return mounted.safe_parts(name.split("/")) and not _excluded(name)


def check_backup(path):
    """The archive check (archive_check's _SINGLE_FILE), for a backup and
    again before a restore: Backuparr's zip reads back intact, holds
    backuparr-silverbullet.json with SilverBullet's version and spaces.json,
    and every member is a file Backuparr backs up. Returns the manifest."""
    try:
        archive = zipfile.ZipFile(path)
    except (OSError, zipfile.BadZipFile) as exc:
        raise SilverbulletError(f"silverbullet: it can't be opened ({type(exc).__name__})") from None
    try:
        with archive:
            bad = archive.testzip()
            if bad:
                raise SilverbulletError(f"silverbullet: {bad} in it is damaged")
            names = [info.filename for info in archive.infolist() if not info.is_dir()]
            for needed in (MANIFEST, SPACES):
                if needed not in names:
                    raise SilverbulletError(f"silverbullet: {needed} is missing from it")
            try:
                manifest = json.loads(archive.read(MANIFEST))
            except ValueError:
                raise SilverbulletError(f"silverbullet: {MANIFEST} in it isn't valid JSON") from None
            if not isinstance(manifest, dict) or not isinstance(manifest.get("silverbullet_version"), str):
                raise SilverbulletError(f"silverbullet: {MANIFEST} in it doesn't say SilverBullet's version")
            stray = next((name for name in names if name != MANIFEST and not _is_member(name)), None)
            if stray is None and len(names) != len(set(names)):
                stray = next(name for name in names if names.count(name) > 1)
            if stray is not None:
                raise SilverbulletError(f"silverbullet: {stray} in it isn't a file Backuparr backs up")
            return manifest
    except zipfile.BadZipFile as exc:
        raise SilverbulletError(f"silverbullet: it's damaged ({exc})") from None


class SilverbulletApp:
    name = "silverbullet"

    def __init__(self, url, data_dir=None, timeout=30):
        self.url = url.rstrip("/")
        self.data_dir = data_dir or None
        self.timeout = timeout
        # The version of the backup just made: what its record needs, even if
        # SilverBullet is updated or stopped meanwhile.
        self._made_version = None
        self.session = SameHostSession(self.url)

    # SilverBullet itself ----------------------------------------------------

    def app_version(self):
        """SilverBullet's release number, e.g. "3.0.1"; right after a backup,
        that backup's."""
        return self._made_version or self._version()

    def _version(self):
        """SilverBullet's release number, e.g. "3.0.1", from /.instance.
        Refuses a build that isn't a release, one older than MIN_VERSION, and
        one that doesn't give its version."""
        res = self.session.get(f"{self.url}/.instance", timeout=10)
        if res.status_code != 404:
            res.raise_for_status()
        try:
            info = res.json() if res.status_code == 200 else None
        except ValueError:
            info = None
        if not isinstance(info, dict):
            # Never the URL itself: it can hold a login.
            error = SilverbulletError("silverbullet: the URL doesn't look like SilverBullet's - check it")
            error.status = res.status_code
            raise error
        text = info.get("version")
        if not isinstance(text, str) or not text.strip():
            raise _refusal("silverbullet: this SilverBullet doesn't give its version - update it to 3.0.0 or newer")
        shown = " ".join(text.split())[:60]
        if shown == "0.0.0":
            raise _refusal("silverbullet: this SilverBullet doesn't give its version - update it to 3.0.0 or newer")
        match = _RELEASE.fullmatch(text.strip())
        if not match:
            raise _refusal(f"silverbullet: SilverBullet {shown} isn't a release, so its backups couldn't be matched "
                           "to a version - install a release")
        version = tuple(int(part) for part in match.groups())
        if version < MIN_VERSION:
            raise _refusal(f"silverbullet: SilverBullet {'.'.join(match.groups())} is too old - update it to 3.0.0 or "
                           "newer")
        return ".".join(match.groups())

    # Its data folder --------------------------------------------------------

    def _path(self, *parts):
        return os.path.join(self.data_dir, *parts)

    def _require_folder(self):
        mounted.require_dir(self.data_dir, SilverbulletError, "silverbullet", "data folder",
                            "SilverBullet's /data folder", "mount the folder SilverBullet has at /data there")

    def _read_spaces(self):
        """The spaces.json object: {id: SpaceConfig}, read without following
        a link. Refuses a folder that isn't set up yet."""
        path = self._path(SPACES)
        if os.path.islink(path):
            raise _refusal(f"silverbullet: {SPACES} in {self.data_dir} is a link, which Backuparr doesn't follow - "
                           "mount the folder SilverBullet has at /data")
        try:
            opened = mounted.open_in_place(self.data_dir, SPACES)
        except OSError as exc:
            raise SilverbulletError(f"silverbullet: Backuparr can't read {SPACES} in {self.data_dir} "
                                    f"({exc.strerror or type(exc).__name__}) - run SilverBullet and Backuparr as the "
                                    "same user") from None
        if opened is None:
            if os.path.lexists(path):
                raise _refusal(f"silverbullet: {SPACES} in {self.data_dir} isn't a regular file - mount the folder "
                               "SilverBullet has at /data")
            raise _refusal(f"silverbullet: {self.data_dir} has no {SPACES} yet - start SilverBullet once to set it up, "
                           "or mount the folder SilverBullet has at /data")
        with opened as src:
            try:
                spaces = json.load(src)
            except ValueError:
                raise SilverbulletError(f"silverbullet: {SPACES} in {self.data_dir} isn't valid JSON") from None
        if not isinstance(spaces, dict):
            raise SilverbulletError(f"silverbullet: {SPACES} in {self.data_dir} isn't a JSON object")
        return spaces

    @staticmethod
    def _label(space_id, config):
        """A space's name for an error message: its name, else its id."""
        name = config.get("name")
        if isinstance(name, str) and name.strip():
            return f'"{name.strip()}"'
        return f'"{space_id}"'

    @staticmethod
    def _prefix(label, binding):
        """A space's URL prefix: "" for the server root, None for a
        host-bound space (no URL-reachable ping from Backuparr's URL)."""
        if "host" in binding:
            host = binding.get("host")
            if not isinstance(host, str) or not host.strip():
                raise _refusal(f"silverbullet: space {label} in {SPACES} has an empty host binding")
            return None
        if "prefix" not in binding:
            raise _refusal(f"silverbullet: space {label} in {SPACES} has no address binding")
        raw = binding.get("prefix")
        if not isinstance(raw, str) or any(ch in raw for ch in "?#\\") or raw != raw.strip() \
                or any(part.strip() != part for part in raw.split("/")) \
                or any(part in (".", "..") for part in raw.split("/")):
            raise _refusal(f"silverbullet: space {label}'s address in {SPACES} isn't a plain URL prefix")
        if not raw:
            return ""
        prefix = raw if raw.startswith("/") else f"/{raw}"
        return prefix.rstrip("/")

    def _missing(self, label, where):
        return _refusal(f"silverbullet: space {label}'s folder {where} is missing from {self.data_dir} - start "
                        f"SilverBullet with this folder, or fix the space's folder in {SPACES}")

    def _not_a_folder(self, label, where):
        return _refusal(f"silverbullet: space {label}'s folder {where} isn't a folder - fix the space's folder in "
                        f"{SPACES}")

    def _cant_read(self, label, where, exc):
        return SilverbulletError(f"silverbullet: Backuparr can't read space {label}'s folder {where} in "
                                 f"{self.data_dir} ({exc.strerror or type(exc).__name__}) - run SilverBullet and "
                                 "Backuparr as the same user")

    def _space_folder(self, label, rel, parts, real_root):
        """The real path of a space's folder, refusing a link that leaves the
        data folder and a folder that is missing, isn't one, or is empty."""
        where = rel or "."
        current = real_root
        for part in parts:
            candidate = os.path.join(current, part)
            try:
                mode = os.lstat(candidate).st_mode
            except FileNotFoundError:
                raise self._missing(label, where) from None
            except OSError as exc:
                raise self._cant_read(label, where, exc) from None
            if stat.S_ISLNK(mode):
                target = os.path.realpath(candidate)
                if not _inside(target, real_root):
                    raise _refusal(f"silverbullet: space {label}'s folder {where} is a link that leads outside the "
                                   f"data folder {self.data_dir} - keep the space's files inside it")
                try:
                    target_mode = os.lstat(target).st_mode
                except FileNotFoundError:
                    raise self._missing(label, where) from None
                except OSError as exc:
                    raise self._cant_read(label, where, exc) from None
                if not stat.S_ISDIR(target_mode):
                    raise self._not_a_folder(label, where)
                current = target
                continue
            if not stat.S_ISDIR(mode):
                raise self._not_a_folder(label, where)
            current = candidate
        if not _inside(current, real_root):
            raise _refusal(f"silverbullet: space {label}'s folder {where} is outside the data folder {self.data_dir} - "
                           "move the space's folder inside it")
        try:
            names = os.listdir(current)
        except OSError as exc:
            raise self._cant_read(label, where, exc) from None
        if not names:
            raise _refusal(f"silverbullet: space {label}'s folder {where} is empty - write a page in SilverBullet, or "
                           f"fix the space's folder in {SPACES}")
        return current

    def _spaces(self):
        """Every space in spaces.json checked against the data folder, as
        dicts with its id, label, folder relative to the data root, locally
        resolved paths, clientIdentityPath and URL prefix (None when
        host-bound)."""
        spaces = []
        real_root = os.path.realpath(self.data_dir)
        for space_id, config in self._read_spaces().items():
            if not isinstance(config, dict):
                raise _refusal(f'silverbullet: space "{space_id}" in {SPACES} isn\'t a JSON object')
            label = self._label(space_id, config)
            binding = config.get("binding")
            if not isinstance(binding, dict):
                raise _refusal(f"silverbullet: space {label} in {SPACES} has no address binding")
            prefix = self._prefix(label, binding)
            folder = config.get("folder", "")
            if not isinstance(folder, str):
                raise _refusal(f"silverbullet: space {label}'s folder in {SPACES} isn't text")
            if os.path.isabs(folder):
                raise _refusal(f"silverbullet: space {label}'s folder {folder} is outside the data folder "
                               f"{self.data_dir} - move the space's folder inside it")
            if folder == ".":
                parts = []
            elif folder:
                parts = folder.split("/")
                if not mounted.safe_parts(parts):
                    raise _refusal(f"silverbullet: space {label}'s folder {folder} isn't a safe path inside "
                                   f"{self.data_dir} - move the space's folder inside it")
            else:
                # A space's id becomes folders under spaces/: split it first,
                # so no component of it (a "/" or ".." in it) can escape.
                parts = ["spaces", *space_id.split("/")]
                if not mounted.safe_parts(parts):
                    raise _refusal(f"silverbullet: space {label}'s id can't be a folder name - fix its entry in "
                                   f"{SPACES}")
            rel = "/".join(parts)
            resolved = self._space_folder(label, rel, parts, real_root)
            lexical_root = os.path.normpath(os.path.abspath(self.data_dir))
            lexical = os.path.normpath(os.path.join(lexical_root, *parts))
            if not _inside(resolved, real_root) or not _inside(lexical, lexical_root):
                raise _refusal(f"silverbullet: space {label}'s folder {rel or '.'} is outside the data folder "
                               f"{self.data_dir} - move the space's folder inside it")
            identity = config.get("clientIdentityPath")
            if identity is not None and (not isinstance(identity, str) or not identity.strip()):
                raise _refusal(f"silverbullet: space {label}'s clientIdentityPath in {SPACES} isn't a path")
            spaces.append({
                "id": space_id,
                "label": label,
                "rel": rel,
                "real": resolved,
                "folder": lexical,
                "identity": identity,
                "prefix": prefix,
            })
        return spaces

    def _ping_matches(self, space, reported):
        """Whether X-Space-Path names this space's folder. A folder inside the
        data root matches on its part relative to the root, as Backuparr and
        SilverBullet often mount the volume at different paths."""
        seen = os.path.normpath(reported.strip())
        identity = space["identity"]
        if identity is not None and seen == os.path.normpath(identity.strip()):
            return True
        rel = space["rel"]
        if rel and (seen == f"/{rel}" or seen.endswith(f"/{rel}")):
            return True
        return seen == os.path.normpath(space["real"]) or seen == os.path.normpath(space["folder"])

    def _check_ping(self, space):
        """Refuses unless SilverBullet answers the space's prefix with a ping
        whose X-Space-Path names that space's folder."""
        prefix, label, rel = space["prefix"], space["label"], space["rel"]
        path = f"{prefix}/.ping"
        res = self.session.get(f"{self.url}{path}", timeout=10)
        if res.status_code == 404:
            raise _refusal(f"silverbullet: SilverBullet has no space at {path} (HTTP 404) for space {label} - check "
                           f"the space's address in {SPACES} is the one SilverBullet serves")
        if res.status_code != 200:
            raise _refusal(f"silverbullet: SilverBullet answered HTTP {res.status_code} for space {label} at {path} - "
                           f"check that space and its address in {SPACES}")
        reported = res.headers.get("X-Space-Path")
        if not reported or not reported.strip():
            raise _refusal(f"silverbullet: SilverBullet didn't say which folder it serves for space {label} at {path} "
                           "(no X-Space-Path header) - released 3.0.x reports it; install a release, not an unreleased "
                           "build")
        if not self._ping_matches(space, reported):
            raise _refusal(f"silverbullet: SilverBullet reports {reported.strip()[:200]} for space {label} at {path}, "
                           f"which isn't where {SPACES} puts it ({rel or '.'}) - check Backuparr and SilverBullet see "
                           "the same data folder")

    # What the card checks ---------------------------------------------------

    def test_connection(self):
        version = self._version()
        self._require_folder()
        for space in self._spaces():
            if space["prefix"] is not None:
                self._check_ping(space)
        return f"silverbullet {version} reachable, data folder OK"

    # Backup -----------------------------------------------------------------

    def backup(self, dest_dir):
        """Backuparr's zip of the whole data folder, less the four top-level
        exclusions, after checking the folder, the version and every space in
        spaces.json. Returns the zip's path."""
        self._made_version = None
        version = self._version()
        self._require_folder()
        self._spaces()
        os.makedirs(dest_dir, exist_ok=True)
        work = tempfile.mkdtemp(prefix="silverbullet-", dir=dest_dir)
        try:
            path = os.path.join(dest_dir, "silverbullet.zip")
            count = size = 0
            with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED, strict_timestamps=False) as zf:
                for relative, src, mode in sqlite_snapshot.folder_files(
                        self.data_dir, "", work, "silverbullet", "SilverBullet", SilverbulletError,
                        leave_out=_left_out, leave_out_folder=_left_out_folder, as_is=_as_is):
                    name = _member(relative)
                    size += mounted.zip_open_file(zf, name, src, mode)
                    count += 1
                zf.writestr(MANIFEST, json.dumps({"silverbullet_version": version}, indent=2))
            self._made_version = version
            logger.info("silverbullet: backed up %d files (%.1f MB) from SilverBullet %s", count, size / 1e6, version)
            return path
        finally:
            shutil.rmtree(work, ignore_errors=True)
