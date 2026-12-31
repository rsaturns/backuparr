"""Restores only go onto the app version a backup came from (#108), and
only from a backup Backuparr recorded when it made it (#386). The backup's
version comes from that record (the manifest); the installed one from the
app, asked as a backup asks it. They must match exactly, so a restore never
leaves an app half-migrated, and a mismatch names the version to install.

The rule is the same for every app Backuparr restores, so a new one follows
it without being added here. The one exception is Custom folder (#338), which
has no app to ask: its record and checksum are checked the same way, and the
Restore tab says to use the version the backup came from. A record counts only with the mark of a backup
Backuparr made itself, the app's version and a checksum the download matches
(recorded, verify_checksum): one the startup backfill made for a file it
found on a destination was read from that file, so it proves nothing.

A backup with a PostgreSQL dump (#301) is restored with the app stopped,
so its check runs on the Restore tab while the app still runs, and also
says which database the app uses: a PostgreSQL backup is refused onto an
app now on SQLite. As a restore can run code from the dump, the record must
also say the backup holds one (require_recorded_dump).

An app whose driver has check_restore_target() (Seerr, Vaultwarden, Navidrome, LiteLLM,
SilverBullet) also has the folder and database a restore will replace checked
here, while it still runs: a restore then refuses while that app answers. A driver with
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
from core.config_store import DOCS_URL, app_meta, has_version, instance_type, recorded_metadata

# Restored while stopped: they can't be asked their version at restore time,
# so the check runs on the Restore tab first, while they're still running.
STOPPED_FOR_RESTORE = {"emby", "plex", "seerr", "lazylibrarian", "vaultwarden", "navidrome", "litellm", "silverbullet"}
# The same for only some of an app's backups: app type -> a compiled pattern
# of those backups' names. AdGuard Home's folder backups (zips); its API
# backups are restored while it runs (#294).
STOPPED_FOR_RESTORE_FILES = {"adguardhome": re.compile(adguardhome.FOLDER_FILES)}
# Getting the records back, and restoring by hand: every refusal here for want
# of a record links to it.
DOCS = f"{DOCS_URL}restoring/#backups-without-a-record"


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


def _not_recorded(app):
    return BackupRefused(f"{app}: Backuparr has no record of making this backup, so it isn't restored. To get its "
                         f"records back or restore by hand, see {DOCS}")


def recorded(app, file):
    """The backup's record, made when Backuparr made the backup and with the
    app's version, if it has one to say. Raises BackupRefused without one."""
    entry = manifest.get(app, file)
    if not (entry and entry.get("backuparr_version")):
        raise _not_recorded(app)
    if not entry.get("app_version") and has_version(app):
        raise BackupRefused(f"{app}: this backup's record doesn't say which {app_label(app)} version made it, so it "
                            f"isn't restored. To restore by hand, see {DOCS}")
    return entry


def check(app, file, app_cfg):
    """Compares a backup with the installed app. Returns
    {"status": "match", "backup_version", "installed_version", "message",
    "metadata", "postgresql", "database"} ("recorded" without versions, for one
    that can't say its version); raises RestoreVersionError for a
    backup without its record, on a mismatch or when the app can't be asked.
    "metadata" is whether a Jellyfin, Emby or Plex backup holds the app's
    metadata (#196), None for any other app. "postgresql": the backup
    holds a PostgreSQL dump (#301); "stays_stopped": the app is started only
    once the restore is done, not while it waits; "database": what the app
    uses now (None for an app that can't use PostgreSQL). "notices": what the driver says
    about this backup before its restore, from what was recorded when it was
    made (Portainer's encrypted database, #283). "asks": the "asked"
    restore_fields the Restore tab shows for it (Technitium's cluster tick,
    #288)."""
    label, app_type = app_label(app), instance_type(app)
    entry = recorded(app, file)  # refused before the app is asked anything
    if not has_version(app):
        _check_target(app, app_cfg, file, entry)
        return {"status": "recorded", "backup_version": None, "installed_version": None,
                "message": f"Backuparr can't ask {app_cfg.get('name') or 'the app'} for its version: use the version this "
                           "backup came from.", "metadata": None, "postgresql": False, "stays_stopped": True,
                "database": None, "notices": [], "asks": []}
    backup_version, postgresql = entry["app_version"], bool(entry.get("postgresql"))
    installed = installed_version(app, app_cfg)
    if not _same(app_type, backup_version, installed):
        raise RestoreVersionError(
            f"{app}: this backup is from {label} {backup_version} and {label} {installed} is installed. "
            + _install_hint(app_type, label, backup_version))
    # Asked only once the versions allow the restore.
    database = _database(app, app_cfg)
    if postgresql and database == "sqlite":
        raise RestoreVersionError(f"{app}: this backup holds a PostgreSQL database and {label} now uses SQLite.")
    _check_target(app, app_cfg, file, entry)
    return {"status": "match", "backup_version": backup_version, "installed_version": installed,
            "message": f"This backup is from {label} {backup_version}, the installed version.",
            "metadata": recorded_metadata(app, entry), "postgresql": postgresql,
            "stays_stopped": app_type in STOPPED_FOR_RESTORE, "database": database,
            "notices": _notices(app, app_cfg, entry), "asks": _asks(app, app_cfg, entry)}


def verify_checksum(app, file, local_path):
    """Raises RestoreVersionError unless the downloaded archive is the one
    Backuparr recorded when it made the backup."""
    expected = recorded(app, file).get("sha256")
    if not expected:
        raise _not_recorded(app)
    if manifest.file_sha256(local_path) != expected:
        raise RestoreVersionError(
            f"{app}: the downloaded backup doesn't match the checksum recorded when it was made - it was changed "
            "or damaged since, so nothing was restored.")


def require_recorded_dump(app, file):
    """For a download that holds a PostgreSQL dump: refuses one whose record
    doesn't say so (#301), as restoring a dump can run code of its maker's
    choosing. An app's own file is never marked, whatever it holds (#326's
    review)."""
    if not (manifest.get(app, file) or {}).get("postgresql"):
        raise RestoreVersionError(f"{app}: this backup holds a PostgreSQL database its record doesn't mention, so it "
                                  "isn't restored, as a restore can run code from it.")
