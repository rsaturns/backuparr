"""Backuparr's record of the backups it made: manifest.json beside
config.json. For each archive it keeps the destinations holding it, the
version of the app that made it, Backuparr's version, its size, its
SHA-256 (of the file as stored, so of the encrypted file when it's
encrypted), whether it's encrypted (#147), for Jellyfin, Emby and Plex,
whether it holds the app's metadata (#196, "metadata"; absent for other
apps), and for a backup with a PostgreSQL dump, "postgresql": true (#301).

Only a backup recorded when it was made is restored (#386,
restore_version): one the backfill found on a destination has no
"backuparr_version".

The destinations stay the truth for which backups exist: History and
retention list them, and read only those details from here. An entry
follows a destination's files each time retention lists it. One for a
backup Backuparr made is kept when no destination holds it any more, as a
disk that wasn't mounted for a run comes back: prune() drops it once it's
older than any destination, on or off, keeps a backup."""
import copy
import hashlib
import json
import logging
import os
import re
import threading
from datetime import timedelta

from core import atomic_file, config_store, file_cache

log = logging.getLogger("backuparr.manifest")

SCHEMA = 1
_lock = threading.RLock()
# Bumped by clear(): the startup backfill stops when it changes under it.
_generation = 0


def path():
    return os.path.join(os.path.dirname(config_store.CONFIG_PATH), "manifest.json")


def key(app, file):
    return f"{app}/{file}"


def normalise_version(app_type, version):
    """The form versions are stored and compared in: no "v" prefix
    (Tautulli's v2.18.2, the *arrs' INFO file), Jellyfin's 12.4.0.0 in an
    archive the same as 12.4.0 from its API, LazyLibrarian's commit in
    lower case. None when there's no version."""
    if version is None:
        return None
    text = str(version).strip()
    if not text or text == "?":
        return None
    if re.match(r"[vV]\d", text):
        text = text[1:]
    if app_type == "jellyfin":
        parts = text.split(".")
        if len(parts) == 4 and parts[3] == "0":
            text = ".".join(parts[:3])
    elif app_type == "lazylibrarian":
        text = text.lower()
    return text


def file_sha256(file_path):
    digest = hashlib.sha256()
    with open(file_path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _load():
    try:
        with open(path(), encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return {}
    except ValueError as exc:
        # Damaged: kept for a look, and started again. An error in reading it
        # is raised instead, as only these records let the backups made until
        # now be restored (#386).
        bad = path() + ".bad"
        try:
            os.replace(path(), bad)
        except OSError:
            pass
        log.error("manifest: %s is damaged (%s), moved to %s and started again: the backups in it can't be restored from "
                  "the web UI until its records are back, see %srestoring/#backups-without-a-record",
                  path(), type(exc).__name__, bad, config_store.DOCS_URL)
        return {}
    backups = data.get("backups") if isinstance(data, dict) else None
    return backups if isinstance(backups, dict) else {}


# Parsed once and read again only when the file changes (#231). What
# _read() returns is that copy: change it only to _write() it.
_cache = file_cache.ParsedFile()


def _read():
    return _cache.get(path(), _load)


def _write(backups):
    try:
        atomic_file.write_private(path(), json.dumps({"schema": SCHEMA, "backups": backups}, indent=1, sort_keys=True))
    except BaseException:
        _cache.forget()  # the copy in memory may hold changes the file doesn't
        raise
    _cache.put(path(), backups)


def backups():
    """Every entry, keyed "<app>/<file>". It's the copy kept in memory:
    read it, don't change it."""
    with _lock:
        return _read()


def known():
    """backups() for what only shows them: {} when the file can't be read, so
    the backups themselves are still listed. None is restored until it can."""
    try:
        return backups()
    except OSError as exc:
        log.warning("manifest: the backup records couldn't be read (%s)", exc.strerror or type(exc).__name__)
        return {}


def get(app, file):
    with _lock:
        return copy.deepcopy(_read().get(key(app, file)))


def generation():
    return _generation


def record(app, file, destinations, *, app_version, sha256, size, backuparr_version, encrypted=False, metadata=None,
           postgresql=False, details=None):
    """A backup this run made, on the destinations it reached. postgresql:
    it holds a PostgreSQL dump (#301). details: what the driver found in the
    backup for the Restore tab to say before a restore (Portainer's
    encrypted database, #283)."""
    with _lock:
        entries = _read()
        old = entries.get(key(app, file)) or {}
        entries[key(app, file)] = {
            "app": app,
            "type": config_store.instance_type(app),
            "file": file,
            "destinations": sorted(set(old.get("destinations", [])) | set(destinations)),
            "app_version": app_version,
            "backuparr_version": backuparr_version,
            "sha256": sha256,
            "size": size,
            "encrypted": bool(encrypted),
        }
        if metadata is not None:
            entries[key(app, file)]["metadata"] = metadata
        if postgresql:
            entries[key(app, file)]["postgresql"] = True
        if details:
            entries[key(app, file)]["details"] = details
        _write(entries)


def add_found(app, file, dest_id, *, app_version, sha256, size, expected_generation, encrypted=False, metadata=None):
    """A backup the backfill found on dest_id. One already recorded only
    gains the destination. Returns False, recording nothing, once clear()
    has run since the backfill started."""
    with _lock:
        if _generation != expected_generation:
            return False
        entries = _read()
        entry = entries.get(key(app, file))
        if entry is None:
            entry = entries[key(app, file)] = {
                "app": app,
                "type": config_store.instance_type(app),
                "file": file,
                "destinations": [],
                "app_version": app_version,
                "backuparr_version": None,  # Not known for a backup made before the manifest.
                "sha256": sha256,
                "size": size,
                "encrypted": bool(encrypted),
            }
            if metadata is not None:
                entry["metadata"] = metadata
        entry["destinations"] = sorted(set(entry.get("destinations", [])) | {dest_id})
        _write(entries)
        return True


def remove(app, file, dest_id):
    """The file was deleted from dest_id in History. It's gone whether or not
    that can be noted here: the next run's listing sees it too."""
    try:
        with _lock:
            entries = _read()
            if _leave(entries, key(app, file), dest_id):
                _write(entries)
    except OSError as exc:
        log.warning("manifest: couldn't note that %s was deleted: %s", file, exc.strerror or type(exc).__name__)


def held(app, file):
    """Whether any destination holds this backup, as far as is known."""
    return bool(known().get(key(app, file), {}).get("destinations"))


def _leave(entries, entry_key, dest_id):
    """Takes dest_id out of an entry's destinations; whether it was there. An
    entry the backfill made goes with its last one, as it only says what that
    file held. One for a backup Backuparr made waits for prune()."""
    entry = entries.get(entry_key) or {}
    if dest_id not in entry.get("destinations", []):
        return False
    entry["destinations"] = [d for d in entry["destinations"] if d != dest_id]
    if not entry["destinations"] and not entry.get("backuparr_version"):
        del entries[entry_key]
    return True


def reconcile(dest_id, present):
    """present: every "<app>/<file>" key dest_id holds, from a full listing.
    Every other entry loses it, and one for a file that's back gets it
    again."""
    with _lock:
        entries = _read()
        changed = False
        for entry_key in list(entries):
            entry = entries[entry_key]
            if entry_key not in present:
                changed = _leave(entries, entry_key, dest_id) or changed
            elif dest_id not in entry.get("destinations", []):
                entry["destinations"] = sorted([*entry.get("destinations", []), dest_id])
                changed = True
        if changed:
            _write(entries)


def prune(days, now):
    """Drops each entry no destination holds once its backup is older than
    days, the longest any destination keeps one. An app's newest stays, as
    retention keeps the backup itself."""
    cutoff = (now - timedelta(days=int(days))).strftime("%Y%m%d_%H%M%S")
    with _lock:
        entries = _read()
        newest = {}
        for app, _, file in (k.partition("/") for k in entries):
            newest[app] = max(file, newest.get(app, ""))
        gone = [k for k, entry in entries.items() for app, _, file in [k.partition("/")]
                if not entry.get("destinations") and file != newest[app] and file[len(app) + 1:] < cutoff]
        for entry_key in gone:
            del entries[entry_key]
        if gone:
            _write(entries)


def restore(data):
    """data: manifest.json from Backuparr's own backup, or None. Its records
    take the place of this install's, but for those of the backups this one
    made: without its record, one made since would never be restored (#386).
    A startup backfill still running stops."""
    global _generation
    with _lock:
        _generation += 1
        made_here = {name: entry for name, entry in known().items() if entry.get("backuparr_version")}
        entries = json.loads(data).get("backups") if data else None
        _write({**(entries if isinstance(entries, dict) else {}), **made_here})


def clear():
    """Reset: the manifest goes with the rest of Backuparr's config."""
    global _generation
    with _lock:
        _generation += 1
        _cache.forget()
        try:
            os.remove(path())
        except FileNotFoundError:
            pass
