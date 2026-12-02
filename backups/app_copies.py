"""The copy an app keeps of each backup Backuparr asks it to make (#304).

Radarr, Sonarr, Lidarr, Whisparr, Prowlarr, Profilarr, Bazarr, Immich,
Jellyfin, LazyLibrarian and Home Assistant leave the backup they make in
their own backups. Backuparr deletes that copy only once its own backup is
confirmed good: it passed the full check (and the encryption check, when
it's encrypted) and is on at least one destination. A run cancelled after
an upload worked counts too.

After a failed run the copy stays, and is remembered in app_copies.json
beside config.json (and in Backuparr's own backup): at most one per app,
the best one. A newer copy takes the kept one's place only if it passed
the full check, or the kept one is no longer in the app; the other is
deleted. The kept copy is deleted after the next backup that's confirmed
good, and only once it's checked to be the right one: the card still
points to the same place (its URL, and mounted folder), and the app still
lists the copy with the same details. If not, it's left in the app, its
name is logged and it's no longer tracked. A delete that fails is a
warning, and is tried again after the next good backup.

A run that stops waiting while the app may still be making its backup
leaves a late copy. Only Home Assistant's can be told apart from one the
user made, by the exact name Backuparr gave it: the next run finds it by
that name and handles it as a kept copy. For the other apps the driver
saves the names the app listed before, and the next run only names any new
backups in the log, for the user to delete Backuparr's: it never deletes
one, as it could be the user's own, or the app's (Immich's nightly dumps
are named like Backuparr's). A copy kept for an app that's then turned off
or removed is logged at the next run, and no longer tracked.

A driver that leaves a copy calls apps.base.note_copy() as soon as it
knows the copy's name (or note_late() when it stops waiting), and has:
- copy_place(): the URL (and mounted folder) the copy is in
- copy_present(copy): whether the app still lists that copy with the same
  details; raises when it can't tell
- copies_now(): the copies Backuparr could have made, as the app lists
  them now, in note_copy()'s form; raises when it can't tell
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
_TRIES_AGAIN = "Backuparr tries again after the next backup that works"
_LATE = "the backup an earlier run stopped waiting for"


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


def _names(value):
    return isinstance(value, list) and all(isinstance(name, str) for name in value)


def _valid(entry):
    """Whether entry is one Backuparr writes: a place, and a copy with a name
    or a late copy (a name, or the names listed before)."""
    if not isinstance(entry, dict) or not isinstance(entry.get("place"), str):
        return False
    copy, late = entry.get("copy"), entry.get("late")
    if isinstance(copy, dict):
        return isinstance(copy.get("name"), str) and bool(copy["name"])
    if isinstance(late, dict):
        return isinstance(late.get("name"), str) if "name" in late else _names(late.get("before"))
    return _names(late)


def valid_file(data):
    """Whether data (app_copies.json's bytes) is one Backuparr writes: the
    restore of its own backup refuses one that isn't."""
    try:
        parsed = json.loads(data)
    except (TypeError, ValueError):
        return False
    apps = parsed.get("apps") if isinstance(parsed, dict) else None
    return isinstance(apps, dict) and all(isinstance(app, str) and _valid(entry) for app, entry in apps.items())


def _late(entry):
    """A late entry's {"name"} or {"before"} (an early build saved a list)."""
    late = entry["late"]
    return {"before": late} if isinstance(late, list) else late


def kept(app):
    """What's kept for an app or instance id: {"place", "checked", "copy"}
    for a copy, or {"place", "checked", "late"} for one an earlier run
    stopped waiting for. None when nothing is."""
    with _lock:
        entry = _load().get(app)
    if entry is not None and not _valid(entry):
        log.warning("%s: what's saved about its copy in %s isn't what Backuparr writes, so it's ignored", app,
                    os.path.basename(path()))
        return None
    return entry


def tracked():
    """Every app or instance id something is kept for."""
    with _lock:
        return sorted(app for app, entry in _load().items() if _valid(entry))


def _set(app, entry):
    """Saves what's kept for app (None: nothing). The file goes once nothing
    is kept. Returns None, or why it couldn't be saved."""
    with _lock:
        apps = _load()
        if entry is None:
            if app not in apps and apps:
                return None  # nothing to change
            apps.pop(app, None)
        else:
            apps[app] = entry
        try:
            if apps:
                atomic_file.write_private(path(), json.dumps({"schema": SCHEMA, "apps": apps}, indent=1,
                                                             sort_keys=True))
            else:
                os.remove(path())
        except FileNotFoundError:
            return None
        except OSError as exc:
            return exc.strerror or type(exc).__name__
    return None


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


def _name(entry):
    if "copy" in entry:
        return entry["copy"].get("name")
    name = _late(entry).get("name")
    return f"{_LATE} ({name})" if name else _LATE


def _same(a, b):
    """Whether two copies are the same file: the same name, and the same id
    and path where both have one."""
    return a.get("name") == b.get("name") and all(a[k] == b[k] for k in ("id", "path") if k in a and k in b)


def _save(app, label, entry):
    """_set(), and a warning naming the copy when it can't be saved. True
    once saved."""
    problem = _set(app, entry)
    if problem is None:
        return True
    if entry is None:
        log.warning("%s: couldn't save that Backuparr no longer tracks a copy in %s (%s)", app, label, problem)
    else:
        log.warning("%s: couldn't save which copy stays in %s (%s), so Backuparr won't delete %s later - delete it "
                    "there once a backup works", app, label, problem, _name(entry))
    return False


def _moved(app, label, entry):
    log.warning("%s: %s stays where an earlier run left it: %s's address or folder has changed since, so "
                "Backuparr won't delete it - delete it there if you don't need it", app, _name(entry), label)


def _let_go(app, label, entry):
    log.warning("%s: %s stays in %s, and Backuparr no longer tracks it - delete it there", app, _name(entry), label)


def _delete(driver, app, label, copy, after, why):
    """Deletes a copy. True once it's gone."""
    try:
        driver.delete_copy(copy)
    except Exception as exc:  # noqa: BLE001 - never fails the run
        log.warning("%s: couldn't delete %s from %s (%s) - %s", app, copy["name"], label, why(exc), after)
        return False
    return True


def _present(driver, app, label, entry, why, after):
    """Whether the app still lists the kept copy as it was left: True, False
    (logged) or None when it can't tell (logged with after)."""
    try:
        present = driver.copy_present(entry["copy"])
    except Exception as exc:  # noqa: BLE001
        log.warning("%s: couldn't check %s in %s (%s) - %s", app, _name(entry), label, why(exc), after)
        return None
    if not present:
        log.warning("%s: %s isn't in %s as an earlier run left it (deleted or changed since), so Backuparr "
                    "no longer tracks it", app, _name(entry), label)
    return bool(present)


def _current(driver, app, label, entry, copy, where, why):
    """The kept entry, made concrete: None when nothing usable is kept (a
    copy left where the card no longer points, or a late copy that isn't
    there or can't be told apart). Home Assistant's late copy, found by its
    name, becomes a kept copy; one the app can't be asked about stays late.
    For other apps, new backups since a late run are only named in the log."""
    if entry is None:
        return None
    if entry.get("place") != where:
        _moved(app, label, entry)
        return None
    if "late" not in entry:
        return entry
    late = _late(entry)
    try:
        now = [c for c in driver.copies_now() if isinstance(c, dict)]
    except Exception as exc:  # noqa: BLE001
        log.warning("%s: couldn't look in %s for %s (%s) - Backuparr looks again next run", app, label, _name(entry),
                    why(exc))
        return entry
    # Backups new since then, other than this run's copy. This run's copy may
    # itself be the late one: an app can hand a new request the backup it's
    # still making (Servarr apps return the running command).
    new = [] if "name" in late else sorted(
        str(c.get("name")) for c in now
        if c.get("name") not in late["before"] and not (copy is not None and _same(c, copy)))
    if copy is not None and copy.get("name") == late.get("name"):
        log.info("%s: %s is this run's own copy (%s)", app, _LATE, copy["name"])
        return None
    if copy is not None and "before" in late and copy.get("name") not in late["before"] and not new:
        log.info("%s: no other new backup in %s since an earlier run stopped waiting: it didn't finish it, or it's "
                 "this run's own copy (%s)", app, label, copy["name"])
        return None
    if "name" in late:
        found = [c for c in now if c.get("name") == late["name"]]
        if not found:
            log.info("%s: %s isn't in %s: it didn't finish it, or it's been deleted", app, _name(entry), label)
            return None
        log.info("%s: found %s in %s, the backup an earlier run stopped waiting for", app, late["name"], label)
        return {"place": entry["place"], "checked": False, "copy": found[0]}
    if new:
        log.warning("%s: %s has %s since an earlier run stopped waiting (%s). Backuparr can't tell whether one is "
                    "its own, so it leaves %s - delete Backuparr's there, if one is", app, label,
                    "a new backup" if len(new) == 1 else "new backups", ", ".join(new),
                    "it" if len(new) == 1 else "them")
    else:
        log.info("%s: %s has no new backup since an earlier run stopped waiting: it didn't finish it, or it's been "
                 "deleted", app, label)
    return None


def _remove_kept(driver, app, label, entry, why, keeps_tracking):
    """Deletes the kept copy, once it's checked to be the right one.
    keeps_tracking: whether it stays tracked if that fails, which is what
    the log says."""
    after = _TRIES_AGAIN if keeps_tracking else "it stays there, and Backuparr no longer tracks it: delete it there"
    present = _present(driver, app, label, entry, why, after)
    if present is None:
        return _FAILED
    if not present:
        return _UNTRACKED
    if not _delete(driver, app, label, entry["copy"], after, why):
        return _FAILED
    log.info("%s: deleted %s from %s, the copy an earlier run left there", app, _name(entry), label)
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
        entry = _current(driver, app, label, entry, copy, where, why)
        if entry is not None and "copy" in entry and copy is not None and _same(entry["copy"], copy):
            entry = None  # the app gave this run the kept copy again: one file, deleted once
        owed = None
        if copy is not None:
            if _delete(driver, app, label, copy, _TRIES_AGAIN, why):
                log.info("%s: deleted %s from %s", app, copy["name"], label)
            else:
                owed = {"place": where, "checked": True, "copy": copy}
        if entry is not None:
            if "late" in entry:  # couldn't be looked for
                if owed is None:
                    owed = entry
                else:
                    _let_go(app, label, entry)
            elif _remove_kept(driver, app, label, entry, why, keeps_tracking=owed is None) == _FAILED and owed is None:
                owed = entry
        _save(app, label, owed)
    except Exception:  # noqa: BLE001 - never fails the run
        log.exception("%s: couldn't tidy up the copy in %s", app, label)


def failed(driver, app, label, copy, checked, why):
    """The run failed, or was cancelled before an upload worked: one copy
    stays in the app. This run's takes the kept one's place if it passed the
    full check (checked), or the kept one isn't in the app any more; the
    other is deleted. A copy kept where the card no longer points doesn't
    count. A run that stopped waiting (driver.late_copy) leaves a late copy
    when nothing else is kept. why(exc): as for confirmed()."""
    late = getattr(driver, "late_copy", None)
    if copy is None and late is None:
        return  # nothing new in the app: a kept copy stays as it is
    try:
        where = place(driver)
        entry = kept(app)
        stays = "%s: %s stays in %s until a backup works, then Backuparr deletes it"
        if copy is None:
            entry = _current(driver, app, label, entry, None, where, why)
            if entry is None:
                if _save(app, label, {"place": where, "checked": False, "late": late}):
                    if "name" in late:
                        log.info("%s: if %s finishes %s, the next run deletes it once a backup works", app, label,
                                 late["name"])
                    else:
                        log.info("%s: if %s finishes this backup, the next run names it in the log, for you to "
                                 "delete: Backuparr can't tell it from one made in %s", app, label, label)
            else:
                if entry != kept(app):
                    _save(app, label, entry)  # an earlier late copy, found: now the kept one
                log.warning("%s: if %s finishes %s, it stays there, as Backuparr already keeps %s - delete it there",
                            app, label, late.get("name") or "this backup", _name(entry))
            return
        entry = _current(driver, app, label, entry, copy, where, why)
        new = {"place": where, "checked": bool(checked), "copy": copy}
        if entry is not None and "copy" in entry and _same(entry["copy"], copy):
            new["checked"] = bool(checked or entry.get("checked"))
            entry = None  # the app gave this run the kept copy again: still the one copy
        if entry is not None and "late" in entry:
            _let_go(app, label, entry)
            entry = None
        if entry is None:
            if _save(app, label, new):
                log.info(stays, app, copy["name"], label)
        elif checked:
            _remove_kept(driver, app, label, entry, why, keeps_tracking=False)
            if _save(app, label, new):
                log.info(stays, app, copy["name"], label)
        else:
            present = _present(driver, app, label, entry, why, "Backuparr keeps tracking it")
            if present is False:
                if _save(app, label, new):
                    log.info(stays, app, copy["name"], label)
            elif present is None:
                log.warning("%s: %s stays in %s, and Backuparr doesn't track it, as it couldn't check the copy it "
                            "already keeps - delete it there", app, copy["name"], label)
            elif _delete(driver, app, label, copy, "delete it there", why):
                log.info("%s: deleted %s from %s: the copy an earlier run left there (%s) stays instead",
                         app, copy["name"], label, _name(entry))
    except Exception:  # noqa: BLE001 - never fails the run
        log.exception("%s: couldn't decide which copy stays in %s", app, label)


def let_go_of(apps, label_of):
    """Stops tracking what's kept for app or instance ids that are off or
    gone (not in apps, the ones enabled), naming each copy in the log: no
    run will delete it now. label_of(id) is the name its card shows."""
    try:
        for app in tracked():
            if app in apps:
                continue
            entry = kept(app)
            label = label_of(app)
            log.warning("%s: %s stays in %s: it's turned off or removed in Backuparr, so Backuparr no longer tracks "
                        "it - delete it there", app, _name(entry), label)
            _save(app, label, None)
    except Exception:  # noqa: BLE001 - never fails the run
        log.exception("couldn't check the copies kept for apps that are off")


def dropped_by(restored, label_of):
    """Messages naming each copy tracked now that a restore of Backuparr's
    own backup, holding restored (app_copies.json's bytes, or None), won't
    track: no run will delete it after the restore."""
    try:
        data = json.loads(restored) if restored else {}
        incoming = data.get("apps") if isinstance(data, dict) else None
        incoming = incoming if isinstance(incoming, dict) else {}
    except ValueError:
        incoming = {}
    messages = []
    for app in tracked():
        entry = kept(app)
        if entry is not None and incoming.get(app) != entry:
            label = label_of(app)
            messages.append(f"Backuparr no longer tracks {_name(entry)} in {label}: delete it there if you don't "
                            "need it.")
    return messages
