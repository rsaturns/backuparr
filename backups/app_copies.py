"""The copy an app keeps of each backup Backuparr asks it to make (#304).

Radarr, Sonarr, Lidarr, Whisparr, Prowlarr, Bookshelf, Profilarr, Bazarr,
Immich, Jellyfin, LazyLibrarian, Home Assistant, Stirling-PDF,
Audiobookshelf and Jellystat leave the backup they make in their own backups. Backuparr
deletes that copy only once its own backup is confirmed good: it passed the
full check (and the encryption check, when it's encrypted) and is on at
least one destination. A run cancelled after an upload worked counts too.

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
of this ever fails a run: the backup itself is already decided.

The record is only advisory. Anything in it Backuparr doesn't write (a hand
edit, a damaged file) is dropped and named in the log at the start of a run
(tidy()); Backuparr's own backup packs only good entries (packed()), and its
restore leaves out what it can't use (cleaned()). It never stops a run, a
backup or a restore."""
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


def _parse(data):
    """(the entries Backuparr writes, the ids of any others) from
    app_copies.json's bytes. A file that isn't JSON of the right shape has
    no good entries, and "*" stands for all of it."""
    try:
        parsed = json.loads(data)
    except (TypeError, ValueError):
        return {}, ["*"]
    apps = parsed.get("apps") if isinstance(parsed, dict) else None
    if not isinstance(apps, dict):
        return {}, ["*"]
    good = {app: entry for app, entry in apps.items() if isinstance(app, str) and _valid(entry)}
    return good, sorted(str(app) for app in apps if app not in good)


def _read():
    """_parse() of the file; nothing kept when there's none, or it can't be
    read."""
    try:
        with open(path(), "rb") as f:
            data = f.read()
    except FileNotFoundError:
        return {}, []
    except OSError as exc:
        log.warning("app copies: %s couldn't be read (%s), so earlier runs' copies aren't tracked this run", path(),
                    exc.strerror or type(exc).__name__)
        return {}, []
    return _parse(data)


def _dump(apps):
    return json.dumps({"schema": SCHEMA, "apps": apps}, indent=1, sort_keys=True).encode("utf-8")


def _write(apps):
    """The file as apps: removed when nothing is kept. Raises OSError."""
    if apps:
        atomic_file.write_private(path(), _dump(apps))
    else:
        try:
            os.remove(path())
        except FileNotFoundError:
            pass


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


def _late(entry):
    """A late entry's {"name"} or {"before"} (an early build saved a list)."""
    late = entry["late"]
    return {"before": late} if isinstance(late, list) else late


def kept(app):
    """What's kept for an app or instance id: {"place", "checked", "copy"}
    for a copy, or {"place", "checked", "late"} for one an earlier run
    stopped waiting for. None when nothing is."""
    with _lock:
        return _read()[0].get(app)


def tracked():
    """Every app or instance id something is kept for."""
    with _lock:
        return sorted(_read()[0])


def tidy():
    """Drops what the file holds that Backuparr doesn't write (a hand edit, a
    damaged file), naming it in the log: the record is only advisory, so it
    never stops a run, a backup or a restore. Runs at the start of each run."""
    with _lock:
        apps, others = _read()
        if not others:
            return
        try:
            _write(apps)
        except OSError as exc:
            log.warning("app copies: couldn't tidy %s (%s)", path(), exc.strerror or type(exc).__name__)
            return
    if others == ["*"]:
        log.warning("app copies: %s isn't what Backuparr writes, so it's left out: earlier runs' copies are no "
                    "longer tracked", os.path.basename(path()))
    else:
        log.warning("app copies: left out what %s held for %s, as it isn't what Backuparr writes", os.path.basename(path()),
                    ", ".join(others))


def _set(app, entry):
    """Saves what's kept for app (None: nothing), keeping only entries
    Backuparr writes. The file goes once nothing is kept. Returns None, or
    why it couldn't be saved."""
    with _lock:
        apps, others = _read()
        old = dict(apps)
        if entry is None:
            apps.pop(app, None)
        else:
            apps[app] = entry
        if apps == old and not others and (apps or not os.path.exists(path())):
            return None  # nothing to change
        try:
            _write(apps)
        except OSError as exc:
            return exc.strerror or type(exc).__name__
    return None


def packed():
    """app_copies.json for Backuparr's own backup: only entries Backuparr
    writes, or None when nothing's kept."""
    with _lock:
        apps = _read()[0]
    return _dump(apps) if apps else None


def cleaned(data):
    """For a restore of Backuparr's own backup: (the file to write from the
    backup's app_copies.json, or None for none; whether anything in it was
    left out, as Backuparr doesn't write it). Never a reason to refuse."""
    if data is None:
        return None, False
    apps, others = _parse(data)
    return (_dump(apps) if apps else None), bool(others)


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


def _what(entry):
    """How the log names what's kept: a copy's name, Home Assistant's late
    backup by its name, or None for a late backup known only by what the app
    listed before - nothing identifies that one."""
    if "copy" in entry:
        return entry["copy"]["name"]
    name = _late(entry).get("name")
    return f"{name} ({_LATE})" if name else None


def _same(a, b):
    """Whether two copies are the same file: the same name, and the same id
    and path where both have one."""
    return a.get("name") == b.get("name") and all(a[k] == b[k] for k in ("id", "path") if k in a and k in b)


def _save(app, label, entry):
    """_set(), and a warning about what's kept when it can't be saved. True
    once saved."""
    problem = _set(app, entry)
    if problem is None:
        return True
    if entry is None:
        log.warning("%s: couldn't save that Backuparr no longer tracks a copy in %s (%s)", app, label, problem)
    elif _what(entry):
        log.warning("%s: couldn't save which copy stays in %s (%s), so Backuparr won't delete %s later - delete it "
                    "there once a backup works", app, label, problem, _what(entry))
    else:
        log.warning("%s: couldn't save that an earlier run stopped waiting for %s (%s) - check its backups there "
                    "later", app, label, problem)
    return False


def _moved(app, label, entry):
    if _what(entry):
        log.warning("%s: %s stays where an earlier run left it: %s's address or folder has changed since, so "
                    "Backuparr won't delete it - delete it there if you don't need it", app, _what(entry), label)
    else:
        log.warning("%s: %s's address or folder has changed since an earlier run stopped waiting, so Backuparr no "
                    "longer looks for a backup it may have made there - check its backups there", app, label)


def _let_go(app, label, entry):
    if _what(entry):
        log.warning("%s: %s stays in %s, and Backuparr no longer tracks it - delete it there", app, _what(entry), label)
    else:
        log.warning("%s: Backuparr no longer looks for a backup %s may have made after an earlier run stopped "
                    "waiting - check its backups there", app, label)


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
        log.warning("%s: couldn't check %s in %s (%s) - %s", app, _what(entry), label, why(exc), after)
        return None
    if not present:
        log.warning("%s: %s isn't in %s as an earlier run left it (deleted or changed since), so Backuparr "
                    "no longer tracks it", app, _what(entry), label)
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
        log.warning("%s: couldn't look in %s for %s (%s) - Backuparr looks again next run", app, label,
                    _what(entry) or "backups made since an earlier run stopped waiting", why(exc))
        return entry
    # Backups new since then, other than this run's copy. This run's copy may
    # itself be the late one: an app can hand a new request the backup it's
    # still making. (The Servarr apps return the running command, but it
    # carries the earlier run's marker, so they don't note it as this run's
    # copy (#302): it's named below instead.)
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
            log.info("%s: %s isn't in %s: it didn't finish it, or it's been deleted", app, _what(entry), label)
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
    log.info("%s: deleted %s from %s, the copy an earlier run left there", app, _what(entry), label)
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
            elif _what(entry) is None:
                # An earlier late backup is already looked for: its list,
                # older, covers this one too.
                log.info("%s: if %s finishes this backup, the next run names it with any others since an earlier "
                         "run stopped waiting", app, label)
            else:
                if entry != kept(app):
                    _save(app, label, entry)  # an earlier late copy, found: now the kept one
                if "name" in late:
                    log.warning("%s: if %s finishes %s, it stays there, as Backuparr already keeps %s - delete it "
                                "there", app, label, late["name"], _what(entry))
                else:
                    log.warning("%s: if %s finishes this backup, Backuparr won't look for it, as it already keeps %s "
                                "- check its backups there later", app, label, _what(entry))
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
                         app, copy["name"], label, _what(entry))
    except Exception:  # noqa: BLE001 - never fails the run
        log.exception("%s: couldn't decide which copy stays in %s", app, label)


def let_go_of(apps, label_of):
    """Stops tracking what's kept for app or instance ids that are off or
    gone (not in apps, the ones enabled), naming each copy in the log: no
    run will delete it now. label_of(id) is the name its card shows. Drops
    anything Backuparr doesn't write first (tidy())."""
    try:
        tidy()
        for app in tracked():
            if app in apps:
                continue
            entry = kept(app)
            label = label_of(app)
            if _what(entry):
                log.warning("%s: %s stays in %s: it's turned off or removed in Backuparr, so Backuparr no longer "
                            "tracks it - delete it there", app, _what(entry), label)
            else:
                log.warning("%s: %s is turned off or removed in Backuparr, so Backuparr no longer looks for a backup "
                            "it may have made after an earlier run stopped waiting - check its backups there", app,
                            label)
            _save(app, label, None)
    except Exception:  # noqa: BLE001 - never fails the run
        log.exception("couldn't check the copies kept for apps that are off")


def dropped_by(restored, label_of):
    """Messages about each copy tracked now that a restore of Backuparr's own
    backup won't track, restored being the file it writes (cleaned()'s, or
    None): no run will delete it after the restore."""
    incoming = _parse(restored)[0] if restored else {}
    messages = []
    for app in tracked():
        entry = kept(app)
        if entry is None or incoming.get(app) == entry:
            continue
        label = label_of(app)
        if _what(entry):
            messages.append(f"Backuparr no longer tracks {_what(entry)} in {label}: delete it there if you don't "
                            "need it.")
        else:
            messages.append(f"Backuparr no longer looks for a backup {label} may have made after an earlier run "
                            "stopped waiting: check its backups there.")
    return messages
