"""The copy an app keeps of each backup Backuparr asks it to make (#304).

Radarr, Sonarr, Lidarr, Whisparr, Prowlarr, Profilarr, Bazarr, Immich,
Jellyfin, LazyLibrarian and Home Assistant leave the backup they make in
their own backups. Backuparr deletes that copy only once its own backup is
confirmed good: it passed the full check (and the encryption check, when
it's encrypted) and is on at least one destination. A run cancelled after
an upload worked counts too.

After a failed run the copy stays, and is remembered in app_copies.json
beside config.json: at most one per app, the best one. A newer copy takes
the kept one's place only if it passed the full check; the other is
deleted. The kept copy is deleted after the next backup that's confirmed
good, and only once it's checked to be the right one: the card still
points to the same place (its URL, and mounted folder), and the app still
lists the copy with the same details. If not, it's left in the app, its
name is logged and it's no longer tracked. A delete that fails is a
warning, and is tried again after the next good backup.

A driver that leaves a copy calls apps.base.note_copy() as soon as it
knows the copy's name, and has:
- copy_place(): the URL (and mounted folder) the copy is in
- copy_present(copy): whether the app still lists that copy with the same
  details; raises when it can't tell
- delete_copy(copy): deletes it; raises when it can't

Unraid before 7.4 is the exception: its copy can be 1.2 GB in the server's
RAM, so its driver deletes it straight after the download, as before. None
of this ever fails a run: the backup itself is already decided."""
import hashlib
import json
import logging
import os
import threading

from core import atomic_file, config_store

log = logging.getLogger("backuparr.app_copies")

SCHEMA = 1
_lock = threading.Lock()

_DELETED, _UNTRACKED, _FAILED = "deleted", "untracked", "failed"


def path():
    return os.path.join(os.path.dirname(config_store.CONFIG_PATH), "app_copies.json")


def _load():
    try:
        with open(path(), encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        log.warning("app copies: %s couldn't be read (%s), so earlier runs' copies are no longer tracked",
                    path(), getattr(exc, "strerror", None) or type(exc).__name__)
        return {}
    apps = data.get("apps") if isinstance(data, dict) else None
    return apps if isinstance(apps, dict) else {}


def kept(app):
    """The copy kept for an app or instance id: {"place", "checked",
    "copy"}, or None."""
    with _lock:
        entry = _load().get(app)
    return entry if isinstance(entry, dict) and isinstance(entry.get("copy"), dict) else None


def _set(app, entry):
    with _lock:
        apps = _load()
        if entry is None:
            if app not in apps:
                return
            apps.pop(app)
        else:
            apps[app] = entry
        try:
            atomic_file.write_private(path(), json.dumps({"schema": SCHEMA, "apps": apps}, indent=1, sort_keys=True))
        except OSError as exc:
            log.warning("%s: couldn't save which copy stays in the app (%s)", app,
                        exc.strerror or type(exc).__name__)


def clear():
    """Reset: what Backuparr tracks goes with the rest of its config. The
    copies stay in the apps."""
    with _lock:
        try:
            os.remove(path())
        except FileNotFoundError:
            pass


def place(driver):
    """A fingerprint of where the driver's copies are: its URL, and mounted
    folder. Only a hash is saved, as a URL can hold a login."""
    return hashlib.sha256(json.dumps(driver.copy_place()).encode("utf-8")).hexdigest()


def _moved(app, label, entry):
    log.warning("%s: %s stays where an earlier run left it: %s's address or folder has changed since, so "
                "Backuparr won't delete it - delete it there if you don't need it", app, entry["copy"].get("name"),
                label)


def _delete(driver, app, label, copy, after, why):
    """Deletes a copy this run made. True once it's gone."""
    try:
        driver.delete_copy(copy)
    except Exception as exc:  # noqa: BLE001 - never fails the run
        log.warning("%s: couldn't delete %s from %s (%s) - %s", app, copy["name"], label, why(exc), after)
        return False
    return True


def _remove_kept(driver, app, label, entry, where, why):
    """Deletes the copy kept from an earlier run, once it's checked to be
    the right one."""
    name = entry["copy"].get("name")
    if entry.get("place") != where:
        _moved(app, label, entry)
        return _UNTRACKED
    try:
        present = driver.copy_present(entry["copy"])
    except Exception as exc:  # noqa: BLE001
        log.warning("%s: couldn't check %s in %s (%s) - Backuparr tries again after the next backup that works",
                    app, name, label, why(exc))
        return _FAILED
    if not present:
        log.warning("%s: %s isn't in %s as an earlier run left it (deleted or changed since), so Backuparr "
                    "no longer tracks it", app, name, label)
        return _UNTRACKED
    if not _delete(driver, app, label, entry["copy"], "Backuparr tries again after the next backup that works", why):
        return _FAILED
    log.info("%s: deleted %s from %s, the copy an earlier run left there", app, name, label)
    return _DELETED


def confirmed(driver, app, label, copy, why):
    """This run's backup is confirmed good: delete this run's copy, and the
    one kept from an earlier run. A copy that couldn't be deleted is kept
    for the next good backup to try again; if both couldn't, it's this
    run's, and the other's name is logged. why(exc) is an error's text for
    the log, without a URL or key (backup.humanize_error)."""
    try:
        entry = kept(app)
        if entry is None and copy is None:
            return
        where = place(driver)
        owed = None
        if entry is not None:
            if _remove_kept(driver, app, label, entry, where, why) == _FAILED:
                owed = entry
        if copy is not None:
            if _delete(driver, app, label, copy, "Backuparr tries again after the next backup that works", why):
                log.info("%s: deleted %s from %s", app, copy["name"], label)
            else:
                if owed is not None:
                    log.warning("%s: %s stays in %s, and Backuparr no longer tracks it - delete it there",
                                app, owed["copy"].get("name"), label)
                owed = {"place": where, "checked": True, "copy": copy}
        _set(app, owed)
    except Exception:  # noqa: BLE001 - never fails the run
        log.exception("%s: couldn't tidy up the copy in %s", app, label)


def failed(driver, app, label, copy, checked, why):
    """The run failed, or was cancelled before an upload worked: one copy
    stays in the app. This run's takes the kept one's place only if it
    passed the full check (checked); the other is deleted. A copy kept
    where the card no longer points doesn't count. why(exc): as for
    confirmed()."""
    if copy is None:
        return  # nothing new in the app: a kept copy stays as it is
    try:
        where = place(driver)
        entry = kept(app)
        if entry is not None and entry.get("place") != where:
            _moved(app, label, entry)
            entry = None
        stays = "%s: %s stays in %s until a backup works, then Backuparr deletes it"
        if entry is None:
            _set(app, {"place": where, "checked": bool(checked), "copy": copy})
            log.info(stays, app, copy["name"], label)
        elif checked:
            if _remove_kept(driver, app, label, entry, where, why) == _FAILED:
                log.warning("%s: %s stays in %s, and Backuparr no longer tracks it - delete it there",
                            app, entry["copy"].get("name"), label)
            _set(app, {"place": where, "checked": True, "copy": copy})
            log.info(stays, app, copy["name"], label)
        elif _delete(driver, app, label, copy, "delete it there", why):
            log.info("%s: deleted %s from %s: the copy an earlier run left there (%s) stays instead",
                     app, copy["name"], label, entry["copy"].get("name"))
    except Exception:  # noqa: BLE001 - never fails the run
        log.exception("%s: couldn't decide which copy stays in %s", app, label)
