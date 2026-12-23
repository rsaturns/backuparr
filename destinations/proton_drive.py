"""Proton Drive as a destination (#299), through Proton's own CLI
(proton_cli). Backups go in My files > Backuparr, a folder for each app.

What the CLI says is checked, never taken as it is:
- An upload counts once the folder lists the file with the size and SHA-1 of
  the local one. The CLI has said yes to files that weren't there.
- Proton only deletes from its trash, and the CLI finds a file there by its
  name alone, taking the first. So a backup is moved to the trash by its ID,
  and only deleted when it's the one file there with that name. The user's own
  trash is never emptied.
- Trash and delete can fail for a file and still end well, so each file's own
  result is read."""
import hashlib
import json
import logging
import os
import shutil
import tempfile
import threading
import time

from core import atomic_file
from destinations import proton_cli
from destinations.proton_cli import PAGE_WAIT, RUN_WAIT, ProtonBusyError, ProtonDriveError

log = logging.getLogger("backuparr.proton")

PREFIX = "proton-drive:"
BACKUP_FOLDER = "Backuparr"
ROOT = f"{PREFIX}{BACKUP_FOLDER}"
_TOP = "/my-files"

# As an S3 upload (rclone_util._upload_s3): 3 tries, waiting in between.
_TRIES = 3
_TRY_WAIT = 30
# Files in one trash or delete command.
_AT_ONCE = 25


def is_path(path):
    return path.startswith(PREFIX)


def _parts(path):
    """("radarr", "radarr_20261222_030000.zip") from a path under ROOT."""
    root, _, rest = path.rstrip("/").partition("/")
    parts = rest.split("/")
    if root != ROOT or len(parts) > 2 or not parts[0]:
        raise ValueError(f"not a path of Backuparr's on Proton Drive: {path!r}")
    return parts[0], parts[1] if len(parts) == 2 else ""


def backup_target():
    return f"the {BACKUP_FOLDER} folder in your Proton Drive"


# ------------------------------------------------------------ listing ----
def _name(node):
    name = node.get("name")
    return name.get("value") if isinstance(name, dict) and name.get("ok") else None


def _list(shell, path, *options):
    nodes = shell.run("filesystem", "list", path, *options)
    if not isinstance(nodes, list) or not all(isinstance(n, dict) and isinstance(n.get("uid"), str) for n in nodes):
        raise ProtonDriveError("Proton's CLI gave a list Backuparr can't read")
    return nodes


def _at(uid):
    return f"{_TOP}/{uid}"


def _all_readable(nodes, where):
    """Raises when Proton's CLI couldn't decrypt one's name: taken for one
    that isn't there, its backups' records would be dropped."""
    if not all(map(_name, nodes)):
        raise ProtonDriveError(f"the name of something in {where} can't be read - look there on Proton Drive")


def _folders(shell, path, only=None):
    """{name: path by ID} of the folders in one, or of the one named only."""
    found = {}
    nodes = _list(shell, path, "--type", "folder")
    if only is None or only not in map(_name, nodes):
        _all_readable(nodes, "My files" if path == _TOP else f"the {BACKUP_FOLDER} folder")
    for node in nodes:
        name = _name(node)
        if only not in (None, name):
            continue
        if name in found:
            raise ProtonDriveError(f"there are two folders named {name}", permanent=True)
        found[name] = _at(node["uid"])
    return found


def _backup_folder(shell):
    return _folders(shell, _TOP, BACKUP_FOLDER).get(BACKUP_FOLDER)


def _files(shell, path):
    return [node for node in _list(shell, path) if node.get("type") == "file"]


def _app_folders(shell):
    backups = _backup_folder(shell)
    return _folders(shell, backups) if backups else {}


def _recorded(node):
    """(size, SHA-1) as the uploader recorded them, each None if it didn't."""
    revision = node.get("activeRevision") or {}
    return revision.get("claimedSize"), (revision.get("claimedDigests") or {}).get("sha1")


def _entry(app, node):
    """A listing's entry, as rclone lsjson gives it."""
    size = _recorded(node)[0]
    revision = node.get("activeRevision") or {}
    return {"Path": f"{app}/{_name(node)}", "Name": _name(node), "IsDir": False,
            "Size": node.get("totalStorageSize", 0) if size is None else size,
            "ModTime": revision.get("claimedModificationTime") or node.get("creationTime") or ""}


def _entries(app, nodes, strict=False):
    if strict:
        _all_readable(nodes, f"the {app} folder")
    return [_entry(app, node) for node in nodes if _name(node)]


# The last full listing, for the pages: every look at the Overview or History
# asks for one, and Proton asks apps not to go through the same folders again
# and again. Backuparr's own uploads and deletes are put in it as they happen.
LISTING_KEPT = 600
_kept = None  # (time.monotonic(), {app: [entry]})
_kept_lock = threading.Lock()


def forget_listing():
    global _kept
    with _kept_lock:
        _kept = None


def _keep(listing):
    global _kept
    with _kept_lock:
        _kept = (time.monotonic(), listing)


def _keep_folder(app, nodes):
    with _kept_lock:
        if _kept is not None:
            _kept[1][app] = _entries(app, nodes)


def _kept_listing(max_age):
    with _kept_lock:
        if _kept is None or (max_age is not None and time.monotonic() - _kept[0] >= max_age):
            return None
        return {app: list(entries) for app, entries in _kept[1].items()}


def list_backups(is_folder, wait=RUN_WAIT, fresh=True):
    """Every file in the folders is_folder(name) says are Backuparr's, as
    rclone lsjson entries. fresh=False, for a page, takes a listing up to
    LISTING_KEPT old, and any there is while another transfer runs."""
    listing = None if fresh else _kept_listing(LISTING_KEPT)
    if listing is None:
        try:
            with proton_cli.session(wait) as shell:
                # Another page may have listed them while this one waited.
                listing = None if fresh else _kept_listing(LISTING_KEPT)
                if listing is None:
                    listing = {app: _entries(app, _files(shell, path), strict=fresh)
                               for app, path in _app_folders(shell).items() if is_folder(app)}
                    _keep({app: list(entries) for app, entries in listing.items()})
        except ProtonBusyError:
            listing = None if fresh else _kept_listing(None)
            if listing is None:
                raise
    return [entry for entries in listing.values() for entry in entries]


def names(remote_dir, wait=RUN_WAIT):
    """The names of the files in one app's folder."""
    app, _ = _parts(remote_dir)
    listing = _kept_listing(LISTING_KEPT)
    if listing is not None:
        return [entry["Name"] for entry in listing.get(app, [])]
    try:
        with proton_cli.session(wait) as shell:
            path = _app_folders(shell).get(app)
            return [_name(node) for node in _files(shell, path) if _name(node)] if path else []
    except ProtonBusyError:
        listing = _kept_listing(None)
        if listing is None:
            raise
        return [entry["Name"] for entry in listing.get(app, [])]


def check():
    """Raises ProtonDriveError if the account can't be reached."""
    with proton_cli.session(PAGE_WAIT) as shell:
        _backup_folder(shell)


# ---------------------------------------------------------- transfers ----
def _sha1(path):
    digest = hashlib.sha1(usedforsecurity=False)
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _make_folder(shell, parent, name):
    node = shell.run("filesystem", "create-folder", parent, name)
    if not isinstance(node, dict) or not isinstance(node.get("uid"), str):
        raise ProtonDriveError(f"Proton's CLI didn't make the {name} folder")
    return _at(node["uid"])


def _check_transfer(result):
    """Raises for a transfer whose one file failed."""
    if not isinstance(result, dict):
        raise ProtonDriveError("Proton's CLI gave a result Backuparr can't read")
    failures = result.get("failures")
    if result.get("failedItems") or failures:
        first = failures[0] if isinstance(failures, list) and failures and isinstance(failures[0], dict) else {}
        raise proton_cli.explain(str(first.get("error") or ""))


def upload(source, target, wait=RUN_WAIT):
    app, name = _parts(target)
    if os.path.basename(source) != name:
        raise ValueError("a file keeps its name on Proton Drive")
    if not proton_cli.can_send(name):  # an app's own file type: only this destination fails
        raise ProtonDriveError(f"{name} has a character that can't be sent to Proton's CLI", permanent=True)
    with proton_cli.disk_errors():
        expected = (os.path.getsize(source), _sha1(source))
    for tries_left in reversed(range(_TRIES)):
        try:
            return _upload(source, app, name, expected, wait)
        except ProtonDriveError as exc:
            if exc.permanent or not tries_left or isinstance(exc, ProtonBusyError):  # it has waited long enough
                raise
            log.warning("proton: uploading %s failed, trying again in %ds: %s", name, _TRY_WAIT, exc.detail)
            time.sleep(_TRY_WAIT)


def _upload(source, app, name, expected, wait):
    # Started in the file's own folder, so the CLI is only given its name: a
    # path could hold what it takes for a pattern.
    with proton_cli.session(wait, cwd=os.path.dirname(os.path.abspath(source))) as shell:
        backups = _backup_folder(shell) or _make_folder(shell, _TOP, BACKUP_FOLDER)
        folder = _folders(shell, backups, app).get(app) or _make_folder(shell, backups, app)
        # One of the same content that's there already is left as it is.
        _check_transfer(shell.run("filesystem", "upload", name, folder, "--skip-thumbnails", timeout=None))
        nodes = _files(shell, folder)
        mine = [node for node in nodes if _name(node) == name]
        if len(mine) == 1 and _recorded(mine[0]) == expected:
            _keep_folder(app, nodes)
            return
        if mine:
            # Or it would pass for this app's newest backup.
            left = _delete_nodes(shell, [(name, node["uid"]) for node in mine])
            raise ProtonDriveError("the uploaded file isn't the same as the local one, " + (
                f"and it couldn't be removed: delete {name} on Proton Drive yourself" if left else "so it was removed"))
        raise ProtonDriveError("Proton's CLI said the file was uploaded, but it isn't there")


def download(source, target, wait=RUN_WAIT):
    with proton_cli.disk_errors():
        _download(*_parts(source), target, wait)


def _download(app, name, target, wait):
    folder = tempfile.mkdtemp(prefix=".proton-", dir=os.path.dirname(os.path.abspath(target)))
    copy = os.path.join(folder, name)
    try:
        with proton_cli.session(wait, cwd=folder) as shell:
            path = _app_folders(shell).get(app)
            found = [node for node in _files(shell, path) if _name(node) == name] if path else []
            if len(found) != 1:
                forget_listing()
                raise ProtonDriveError(f"there are {len(found)} files named {name}" if found
                                       else f"{name} isn't on Proton Drive any more", permanent=True)
            _check_transfer(shell.run("filesystem", "download", _at(found[0]["uid"]), ".", timeout=proton_cli.STALLED,
                                      progress=lambda: os.path.getsize(copy) if os.path.exists(copy) else 0))
        size, sha1 = _recorded(found[0])
        # The CLI itself only logs a wrong SHA-1.
        if (not os.path.isfile(copy) or (size is not None and os.path.getsize(copy) != size)
                or (sha1 and _sha1(copy) != sha1)):
            raise ProtonDriveError("the download isn't the same as the file that was uploaded - try again")
        os.replace(copy, target)
    finally:
        shutil.rmtree(folder, ignore_errors=True)


# ------------------------------------------------------------- delete ----
def _batches(items):
    return (items[i:i + _AT_ONCE] for i in range(0, len(items), _AT_ONCE))


def _results(shell, command, paths):
    """{ID: None or its error} of a trash or delete command."""
    results = shell.run("filesystem", command, *paths)
    if not isinstance(results, list) or not all(isinstance(r, dict) for r in results):
        raise ProtonDriveError("Proton's CLI gave a result Backuparr can't read")
    found = {}
    for result in results:
        error = result.get("error")
        found[result.get("uid")] = None if result.get("ok") is True else proton_cli.explain(
            str(error.get("message") or "") if isinstance(error, dict) else str(error or ""))
    return found


def _trash_file():
    return os.path.join(proton_cli.folder(), "trash.json")


def _left_in_trash():
    """{ID: name} of the backups an earlier delete left in the trash."""
    try:
        with open(_trash_file(), encoding="utf-8") as f:
            left = json.load(f)
    except (OSError, ValueError):
        return {}
    return left if isinstance(left, dict) else {}


def _keep_left(left):
    try:
        atomic_file.write_private(_trash_file(), json.dumps(left))
    except OSError as exc:
        log.warning("proton: couldn't note what's still in Proton Drive's trash: %s", exc.strerror or type(exc).__name__)


def _delete_nodes(shell, files):
    """Moves (name, ID) files to the trash, then deletes them from it.
    Returns {ID: error} for those that are still in their folder. One that
    can't be deleted from the trash stays there for now: the log says so, and
    the next delete tries again."""
    failed, trashed = {}, {}
    earlier = _left_in_trash()
    stopped = None
    for batch in _batches(files):
        try:
            if stopped is None:
                results = _results(shell, "trash", [_at(uid) for _file, uid in batch])
        except ProtonDriveError as exc:
            stopped = exc  # the rest aren't tried, but those before it still leave the trash
            earlier.update((uid, name) for name, uid in batch)  # some of these may be there too
        if stopped is not None:
            failed.update((uid, stopped) for _file, uid in batch)
            continue
        for name, uid in batch:
            error = results.get(uid, ProtonDriveError("Proton's CLI didn't say what came of it"))
            if error:
                failed[uid] = error
            else:
                trashed[uid] = name
    if trashed or earlier:
        _keep_left({**earlier, **trashed})  # first, in case this ends here
        try:
            _keep_left(_delete_trashed(shell, trashed, earlier))
        except ProtonDriveError as exc:
            log.warning("proton: couldn't delete %d backup(s) from Proton Drive's trash, where they still use space. "
                        "The next delete tries again: %s", len(trashed) + len(earlier), exc.detail)
    return failed


def _delete_trashed(shell, trashed, earlier):
    """Deletes from the trash those just put there, and those an earlier
    delete left or that may be there. Returns the {ID: name} still there."""
    in_trash = {}
    for node in _list(shell, "/trash"):
        in_trash.setdefault(_name(node), []).append(node["uid"])
    ours, left = [], {}

    def leave(uid, name, why):
        left[uid] = name
        if uid in trashed:  # said once
            log.warning("proton: left %s in Proton Drive's trash, where it still uses space. The next delete tries "
                        "again: %s", name, why)

    for uid, name in {**earlier, **trashed}.items():
        there = in_trash.get(name, [])
        if there == [uid]:
            ours.append((name, uid))
        elif uid in there:
            leave(uid, name, "another file there has the same name")
        elif uid in trashed:
            leave(uid, name, "it isn't listed there")
    for batch in _batches(ours):
        results = _results(shell, "delete", [f"/trash/{name}" for name, _uid in batch])
        for name, uid in batch:
            error = results.get(uid, ProtonDriveError("Proton's CLI didn't say what came of it"))
            if error:
                leave(uid, name, error.detail)
    return left


def delete(paths, wait=RUN_WAIT, missing_ok=False):
    """Deletes backups; a list of (path, None or the ProtonDriveError)."""
    wanted = [(path, *_parts(path)) for path in paths]
    errors = {}
    try:
        with proton_cli.session(wait) as shell:
            folders = _app_folders(shell)
            nodes = {app: _files(shell, folders[app])
                     for app in dict.fromkeys(app for _path, app, _file in wanted) if app in folders}
            found = {}
            for path, app, name in wanted:
                same = [node["uid"] for node in nodes.get(app, []) if _name(node) == name]
                if len(same) == 1:
                    found[path] = (name, same[0])
                elif same:
                    errors[path] = ProtonDriveError(f"there are {len(same)} files named {name}", permanent=True)
                elif not missing_ok:
                    errors[path] = ProtonDriveError(f"{name} isn't on Proton Drive any more", permanent=True)
            failed = _delete_nodes(shell, list(found.values()))
            errors.update({path: failed[uid] for path, (_file, uid) in found.items() if uid in failed})
            gone = {uid for _file, uid in found.values()} - set(failed)
            for app, listed in nodes.items():
                _keep_folder(app, [node for node in listed if node["uid"] not in gone])
            if failed:
                forget_listing()  # some of a command that broke off may be gone too
    except ProtonDriveError as exc:
        if not isinstance(exc, ProtonBusyError):
            forget_listing()  # some may be gone already: the next listing says which
        return [(path, errors.get(path, exc)) for path in paths]
    return [(path, errors.get(path)) for path in paths]
