"""Restores only go onto the app version a backup came from (#108). The
backup's version comes from the manifest; the installed one from the app,
asked as a backup asks it. They must match exactly, so a restore never
leaves an app half-migrated, and a mismatch names the version to install.

A backup with no recorded version (Bazarr, SABnzbd and Tdarr backups made
before the manifest, or one the startup backfill hasn't reached yet)
restores with a warning instead.

A backup with a PostgreSQL dump (#301) is restored with the app stopped,
so its check runs on the Restore tab while the app still runs, and also
says which database the app uses: a PostgreSQL backup is refused onto an
app now on SQLite. As a restore can run code from the dump, only such
backups recorded when they were made, with the app's version and a
matching checksum, are restored (require_recorded).

An app in RECORDED_ONLY (Dispatcharr, #292; Mealie, #287; Stirling-PDF, #285;
Portainer, #283; TrueNAS, #293; AdGuard Home, #294; Technitium, #288;
Audiobookshelf, #284; Navidrome, #290; Jellystat, #291) has every backup
checked the same way, whatever it holds: only one recorded when it was made, with the app's version and a
matching checksum, is restored.

An app whose driver has check_restore_target() (Seerr, Vaultwarden, Navidrome) also
has the folder and database a restore will replace checked here, while it
still runs: a restore then refuses while that app answers. A driver with
check_restore_backup(file, details) is asked whether it can restore this
backup there, from its name and what was recorded when it was made
(AdGuard Home's two kinds of backup, #294).

An app with two kinds of backup can be restored stopped for only one of
them, told by the backup's name (STOPPED_FOR_RESTORE_FILES: AdGuard Home's
folder backups, #294)."""
import re

import requests

from backups import manifest
from apps import adguardhome, cert_pin
from apps.base import AppError, reached_app
from apps.servarr import UNCLEAR_STATUSES
from backups.backup import build_app, humanize_error
from core.config_store import app_meta, instance_type, manual_restore_for, recorded_metadata

# Restored while stopped: they can't be asked their version at restore time,
# so the check runs on the Restore tab first, while they're still running.
STOPPED_FOR_RESTORE = {"emby", "plex", "seerr", "lazylibrarian", "vaultwarden", "navidrome"}
# The same for only some of an app's backups: app type -> a compiled pattern
# of those backups' names. AdGuard Home's folder backups (zips); its API
# backups are restored while it runs (#294).
STOPPED_FOR_RESTORE_FILES = {"adguardhome": re.compile(adguardhome.FOLDER_FILES)}
# Restored only from a backup recorded when it was made, with the app's
# version (Tim's call for each): an older install isn't updated to match a
# backup from a newer one, and without the record that can't be checked.
# A backup made before an app joins goes back by hand, in the app.
RECORDED_ONLY = {"dispatcharr", "mealie", "stirlingpdf", "portainer", "truenas", "adguardhome", "technitium",
                 "audiobookshelf", "navidrome", "jellystat"}


def recorded_only(app):
    """Whether app's backups are restored only as require_recorded() allows,
    whatever they hold."""
    return instance_type(app) in RECORDED_ONLY


def stopped_for_restore(app, file):
    """Whether this backup is restored with the app stopped: the app's own
    kind of restore, or a backup with a PostgreSQL dump (#301)."""
    entry = manifest.get(app, file)
    by_name = STOPPED_FOR_RESTORE_FILES.get(instance_type(app))
    return (instance_type(app) in STOPPED_FOR_RESTORE or bool(entry and entry.get("postgresql"))
            or bool(by_name and by_name.search(file or "")))


class RestoreVersionError(AppError):
    pass


class NoAnswer(RestoreVersionError):
    """Nothing answered at the app's URL, as when it's stopped."""


class BackupRefused(RestoreVersionError):
    """A refusal from the backup's own record, whatever the app says: the
    restore gives it as it is, even with the app stopped."""


def app_label(app):
    meta = app_meta(instance_type(app))
    return meta["label"] if meta else app


def _same(app_type, backup_version, installed):
    if app_type == "lazylibrarian":
        # A commit, which may be shortened to different lengths.
        return backup_version.startswith(installed) or installed.startswith(backup_version)
    return backup_version == installed


def _install_hint(app_type, label, version):
    if app_type == "lazylibrarian":
        # LazyLibrarian has no release numbers; its image tags start with the commit.
        return f"Install the {label} Docker image whose tag starts with {version}, then restore."
    if app_type == "technitium" and version.count(".") == 1:
        # Technitium leaves off a final ".0": 15.0 is Docker tag 15.0.0.
        return f"Install {label} {version} (Docker tag {version}.0), then restore."
    return f"Install {label} {version}, then restore."


def _nothing_answered(exc):
    """Whether exc comes from a request that never connected, or that a proxy
    in front of the app answered for it with an error, as Traefik's 404 once
    the app is stopped: what a restore takes for stopped (servarr.stopped()).
    An app that refuses the key runs, and one that's slow to answer may."""
    while exc is not None:
        if isinstance(exc, (requests.exceptions.SSLError, requests.exceptions.ProxyError)):
            return False
        if isinstance(exc, requests.ConnectionError) and not reached_app(exc):
            return True
        status = getattr(exc, "status", getattr(getattr(exc, "response", None), "status_code", None))
        if status is not None:
            return status >= 400 and status not in UNCLEAR_STATUSES
        exc = exc.__cause__ or exc.__context__
    return False


def installed_version(app, app_cfg):
    """The running app's version, normalised. Raises RestoreVersionError,
    saying why, when the app can't be asked."""
    label = app_label(app)
    try:
        version = build_app(app, app_cfg).app_version()
    except Exception as exc:
        detail = humanize_error(exc, app_cfg.get("url"), app=app)
        if getattr(exc, "refusal", False):
            # It answered, and it's an app or version a restore can't use.
            raise RestoreVersionError(f"{app}: {detail}") from None
        if isinstance(exc, cert_pin.CertificateUntrusted):
            raise _untrusted(app, exc, f"{app}: {detail}") from None
        end = "" if detail.endswith((".", "?", "!")) else "."
        raise (NoAnswer if _nothing_answered(exc) else RestoreVersionError)(
            f"{app}: couldn't ask {label} for its version, so the backup can't be checked against it - "
            f"{detail}{end} {label} must be running for the check."
        ) from None
    normalised = manifest.normalise_version(instance_type(app), version)
    if not normalised:
        raise RestoreVersionError(f"{app}: {label} didn't report its version, so the backup can't be checked against it.")
    return normalised


def _database(app, app_cfg):
    """"postgresql" or "sqlite" for an app that can keep its data in
    PostgreSQL (#301), asked as its version is; None for any other app."""
    if not (app_meta(instance_type(app)) or {}).get("postgres"):
        return None
    try:
        driver = build_app(app, app_cfg)
        return driver.database_type() if hasattr(driver, "database_type") else None
    except Exception as exc:
        detail = humanize_error(exc, app_cfg.get("url"), app=app)
        raise RestoreVersionError(f"{app}: couldn't ask {app_label(app)} which database it uses - {detail}") from None


def _untrusted(app, exc, message):
    """The RestoreVersionError for a check that stopped at the app's
    certificate: it carries the certificate, so the Restore tab can show it
    for an app whose restore trusts one for that restore only (#283)."""
    error = RestoreVersionError(message)
    error.certificate, error.trusted = exc.certificate, exc.trusted
    return error


def _check_target(app, app_cfg, file=None, entry=None):
    """The driver's check_restore_backup() and check_restore_target(), if it
    has them: it can restore this backup here (AdGuard Home's two kinds of
    backup, #294), and the folder and database a restore will replace
    belong to the app at this URL (#301), or Portainer is a new install
    (#283)."""
    driver = build_app(app, app_cfg)
    checks = [getattr(driver, "check_restore_target", None)]
    check_backup = getattr(driver, "check_restore_backup", None)
    if check_backup is not None:
        checks.insert(0, lambda: check_backup(file, (entry or {}).get("details") or {}))
    try:
        for check_one in filter(None, checks):
            check_one()
    except cert_pin.CertificateUntrusted as exc:
        raise _untrusted(app, exc, f"{app}: {humanize_error(exc, app_cfg.get('url'), app=app)}") from None
    except Exception as exc:
        raise RestoreVersionError(f"{app}: {humanize_error(exc, app_cfg.get('url'), app=app)}") from None


def _asks(app, app_cfg, entry):
    """The restore_fields the driver's restore_asks() names for this backup
    and target (Technitium's cluster tick, #288): the Restore tab shows only
    those of its "asked" fields."""
    asks = getattr(build_app(app, app_cfg), "restore_asks", None)
    if asks is None:
        return []
    try:
        return list(asks((entry or {}).get("details") or {}))
    except cert_pin.CertificateUntrusted as exc:
        raise _untrusted(app, exc, f"{app}: {humanize_error(exc, app_cfg.get('url'), app=app)}") from None
    except Exception as exc:
        raise RestoreVersionError(f"{app}: {humanize_error(exc, app_cfg.get('url'), app=app)}") from None


def _notices(app, app_cfg, entry):
    """The driver's restore_notices() for this backup's recorded details."""
    notices = getattr(build_app(app, app_cfg), "restore_notices", None)
    return notices((entry or {}).get("details") or {}) if notices else []


def _no_version(app, label, postgresql=True):
    holds = " holds a PostgreSQL database and its record" if postgresql else "'s record"
    return f"{app}: this backup{holds} doesn't say which {label} version made it, so it isn't restored."


def _not_recorded(app, label, file):
    if (manual_restore_for(app, file) or {}).get("alongside_restore"):
        return (f"{app}: this backup wasn't recorded when Backuparr made it, so Backuparr doesn't restore it: use "
                "Manual restore below.")
    return (f"{app}: this backup wasn't recorded when Backuparr made it, so it isn't restored: restore it by hand in "
            f"{label} (see its page in the docs).")


def check(app, file, app_cfg):
    """Compares a backup with the installed app. Returns
    {"status": "match" | "unknown", "backup_version", "installed_version",
    "message", "metadata", "postgresql", "database"}; raises
    RestoreVersionError on a mismatch or when the app can't be asked.
    "metadata" is whether a Jellyfin, Emby or Plex backup holds the app's
    metadata (#196), None when that isn't recorded. "postgresql": the backup
    holds a PostgreSQL dump (#301); "stays_stopped": the app is started only
    once the restore is done, not while it waits; "database": what the app
    uses now (None for an app that can't use PostgreSQL). "notices": what the driver says
    about this backup before its restore, from what was recorded when it was
    made (Portainer's encrypted database, #283). "asks": the "asked"
    restore_fields the Restore tab shows for it (Technitium's cluster tick,
    #288)."""
    label, app_type = app_label(app), instance_type(app)
    entry = manifest.get(app, file)
    backup_version = entry.get("app_version") if entry else None
    metadata = recorded_metadata(app, entry)
    postgresql = bool(entry and entry.get("postgresql"))
    if postgresql and not backup_version:
        # Its version is the only check that the dump suits this app's schema.
        raise BackupRefused(_no_version(app, label))
    if recorded_only(app):
        if not (entry and entry.get("backuparr_version")):
            raise BackupRefused(_not_recorded(app, label, file))
        if not backup_version:
            raise BackupRefused(_no_version(app, label, postgresql=False))
    installed = installed_version(app, app_cfg)

    def database():
        """Asked only once the versions allow the restore."""
        kind = _database(app, app_cfg)
        if postgresql and kind == "sqlite":
            raise RestoreVersionError(f"{app}: this backup holds a PostgreSQL database and {label} now uses SQLite.")
        _check_target(app, app_cfg, file, entry)
        return {"postgresql": postgresql, "stays_stopped": app_type in STOPPED_FOR_RESTORE, "database": kind,
                "notices": _notices(app, app_cfg, entry), "asks": _asks(app, app_cfg, entry)}
    if not backup_version:
        reason = ("This backup doesn't record " + label + "'s version" if entry
                  else "This backup's version hasn't been read yet")
        return {"status": "unknown", "backup_version": None, "installed_version": installed,
                "message": f"{reason}, so it can't be checked against the installed {label} {installed}.",
                "metadata": metadata, **database()}
    if not _same(app_type, backup_version, installed):
        raise RestoreVersionError(
            f"{app}: this backup is from {label} {backup_version} and {label} {installed} is installed. "
            + _install_hint(app_type, label, backup_version))
    return {"status": "match", "backup_version": backup_version, "installed_version": installed,
            "message": f"This backup is from {label} {backup_version}, the installed version.", "metadata": metadata,
            **database()}


def verify_checksum(app, file, local_path):
    """Raises RestoreVersionError if the downloaded archive isn't the one
    the manifest recorded. Returns whether there was a checksum to compare."""
    entry = manifest.get(app, file)
    expected = entry.get("sha256") if entry else None
    if not expected:
        return False
    if manifest.file_sha256(local_path) != expected:
        raise RestoreVersionError(
            f"{app}: the downloaded backup doesn't match the checksum recorded when it was made - it was changed "
            "or damaged since, so nothing was restored.")
    return True


def require_recorded(app, file, checksum_matched, postgresql=True):
    """Refuses a backup with a PostgreSQL dump that wasn't recorded when it
    was made, with the mark of one Backuparr made itself, or whose download
    didn't match that record's checksum (#301): restoring a dump can run
    code of its maker's choosing. Its record must also hold the app's
    version, as that's the only check the dump suits the app's schema (a
    run records none when it can't read it after the backup). One found on a destination at startup is
    recorded without Backuparr's version, and its checksum taken from the
    file itself; an app's own file is never marked (#326's review).
    postgresql=False: a backup of a RECORDED_ONLY app without such a dump,
    held to the same record, version and checksum."""
    entry = manifest.get(app, file)
    label = app_label(app)
    if not postgresql:
        if not (entry and entry.get("backuparr_version") and checksum_matched):
            raise RestoreVersionError(_not_recorded(app, label, file))
        if not entry.get("app_version"):
            raise BackupRefused(_no_version(app, label, postgresql=False))
        return
    if not (entry and entry.get("backuparr_version") and entry.get("postgresql") and checksum_matched):
        raise RestoreVersionError(f"{app}: this backup holds a PostgreSQL database and wasn't recorded when it was "
                                  "made, so it isn't restored, as a restore can run code from it.")
    if not entry.get("app_version"):
        raise BackupRefused(_no_version(app, label))
