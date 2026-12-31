"""Restore logic for the web UI, one RESTORES entry per app type. See
apps/*.py for the actual API mechanics; this module just wires config +
rclone + zip handling around them. Each app is built by backup.build_app, exactly as a
backup builds it, so headers and credentials can't drift between the two.
"""
import json
import os
import re
import shutil
import tempfile
import zipfile
from dataclasses import dataclass
from typing import Callable

from backups import archive_check, archive_crypto
from destinations import storage
from apps import postgres
from apps.base import AppError
from apps.bazarr import BACK_UP_S as BAZARR_BACK_UP_S
from apps.bookshelf import BACK_UP_S as BOOKSHELF_BACK_UP_S
from apps.portainer import BACK_UP_S as PORTAINER_BACK_UP_S
from apps.sabnzbd import MASKED
from apps.servarr import START_WAIT_S, ServarrError
from apps.technitium import BACK_UP_S as TECHNITIUM_BACK_UP_S
from apps.truenas import BACK_UP_S as TRUENAS_BACK_UP_S
from backups.backup import build_app, humanize_error
from core.config_store import instance_type
from destinations.destination_util import is_backup_name

# Restored by uploading the archive to the app, which then restarts: by
# itself, or when its own restart would loop, as its container is restarted
# (#325, apps/servarr.py).
UPLOAD_RESTORE_APPS = {"radarr", "sonarr", "lidarr", "whisparr", "prowlarr"}

# Backup filenames are always <app>_<timestamp>.<ext> (.zip, or an app's own
# archive: Profilarr's .tar.gz, LazyLibrarian's .tgz). filename can come
# straight from a request body, so reject
# anything else to block path traversal into a local path.join() or remote
# rclone path.
SAFE_FILENAME = re.compile(r"^(?!\.)[A-Za-z0-9._-]+\Z")  # no leading dot: "." and ".." are directories


def list_backups(rclone_remote, app_name, wait=storage.RUN_WAIT):
    """Backuparr's archives in app_name's folder, oldest first: never a
    subfolder or another file kept there. wait as in storage, here and below:
    a page gives PAGE_WAIT."""
    remote_dir = f"{rclone_remote.rstrip('/')}/{app_name}/"
    return sorted(name for name in storage.lsf(remote_dir, wait) if is_backup_name(app_name, name))


def latest_backup(rclone_remote, app_name, wait=storage.RUN_WAIT):
    files = list_backups(rclone_remote, app_name, wait)
    if not files:
        raise FileNotFoundError(f"no backups of {app_name} on this destination")
    return files[-1]


def fetch_backup(rclone_remote, app_name, filename=None, wait=storage.RUN_WAIT):
    remote_dir = f"{rclone_remote.rstrip('/')}/{app_name}/"
    if not filename:
        filename = latest_backup(rclone_remote, app_name, wait)
    elif not SAFE_FILENAME.match(filename):
        raise ValueError(f"invalid backup filename: {filename!r}")

    tmp_dir = tempfile.mkdtemp(prefix=f"arrrestore-{app_name}-")
    local_zip = os.path.join(tmp_dir, filename)
    try:
        storage.copyto(f"{remote_dir}{filename}", local_zip, wait)
    except BaseException:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise
    return tmp_dir, local_zip, filename


def decrypted(tmp_dir, local_path, key=None):
    """The plain archive to restore from: local_path itself, or for an
    encrypted backup (#147) its decrypted copy in tmp_dir, the encrypted one
    removed. key is the key's text for a backup made with another key; None
    uses this install's. Raises archive_crypto.WrongKeyError for a key that
    doesn't open it."""
    if not archive_crypto.is_encrypted(local_path):
        return local_path
    plain_path = os.path.join(tmp_dir, archive_crypto.plain_name(os.path.basename(local_path)))
    if plain_path == local_path:
        plain_path += ".plain"
    archive_crypto.decrypt_file(local_path, plain_path, key)
    os.remove(local_path)
    return plain_path


def extract_zip(local_zip, dest_dir):
    """zipfile has no built-in Zip-Slip protection, so member paths are
    checked by hand before anything is extracted."""
    os.makedirs(dest_dir, exist_ok=True)
    dest_root = os.path.realpath(dest_dir)
    with zipfile.ZipFile(local_zip) as zf:
        for member in zf.namelist():
            target = os.path.realpath(os.path.join(dest_dir, member))
            if target != dest_root and not target.startswith(dest_root + os.sep):
                raise ValueError(f"unsafe path in zip: {member!r}")
        zf.extractall(dest_dir)
    return dest_dir


def load_sabnzbd_config(tmp_dir, local_zip):
    extract_dir = extract_zip(local_zip, os.path.join(tmp_dir, "extracted"))
    with open(os.path.join(extract_dir, "sabnzbd_config.json")) as f:
        return json.load(f)


def sabnzbd_server_summary(config):
    """Servers needing a password, for the UI to prompt for."""
    servers = config.get("config", {}).get("servers", [])
    return [
        {"name": s.get("name"), "host": s.get("host"), "needs_password": s.get("password") == MASKED}
        for s in servers
    ]


def _sqlite_onto_postgres(app, local_zip, options):
    """For a backup without a PostgreSQL dump, onto a Servarr app that now
    keeps its data in PostgreSQL (#301): refuses one holding a SQLite
    database; True for one holding only the app's settings (as 3.0.x made
    of an app on PostgreSQL), restored with a warning. The Restore tab's
    check already asked the app, else it's asked here."""
    if not hasattr(app, "database_type"):
        return False
    known = (options.get("check") or {}).get("database")
    if (known or app.database_type()) != "postgresql":
        return False
    with zipfile.ZipFile(local_zip) as zf:
        if any("/" not in name and name.lower().endswith(".db") for name in zf.namelist()):
            raise ServarrError(f"{app.name}: this backup holds a SQLite database and {app.label} now uses PostgreSQL.")
    return True


def _with_database(app, tmp_dir, local_zip, options, **extra):
    """A backup with a PostgreSQL dump (#301), database first (the driver's
    restore_with_database, given extra too), with the app's own database
    login: the saved one, or for another database the one Restore to a
    different target gave (webui.backups._restore_target)."""
    check = options.get("check") or {}
    if check.get("database") == "sqlite":
        raise ServarrError(f"{app.name}: this backup holds a PostgreSQL database and {app.label} now uses SQLite.")
    app_cfg = options.get("app_cfg") or {}
    elsewhere = bool(options.get("elsewhere"))
    if not all(app_cfg.get(field) for field in ("db_host", "db_name", "db_username", "db_password")):
        if elsewhere:
            raise ServarrError(f"{app.name}: enter the database's host, port, name and login under Restore to a "
                               "different target.")
        raise ServarrError(f"{app.name}: add {app.label}'s database settings and login in Settings.")
    database = postgres.make_settings(app.name, app_cfg.get("db_host"), app_cfg.get("db_port"), app_cfg.get("db_name"),
                                      app_cfg.get("db_username"), app_cfg.get("db_password"), app_cfg.get("db_tls"),
                                      app_cfg.get("db_trusted_cert"))
    work = os.path.join(tmp_dir, "postgresql")
    os.makedirs(work, exist_ok=True)
    try:
        result = app.restore_with_database(local_zip, work, database, elsewhere=elsewhere,
                                           card_key=options.get("card_key"), **extra)
    except postgres.DatabaseCertificateUntrusted:
        if not elsewhere:
            raise
        # Only the saved database's certificate can be trusted (#326's review).
        raise ServarrError(f"{app.name}: a restore to a different target can't trust that database's self-signed "
                           "certificate: turn off Require TLS for this restore.") from None
    if "upload_error" in result:
        reason = humanize_error(result.pop("upload_error"), app_cfg.get("url"), app=app.name)
        result["upload_error"] = reason.rstrip(".")
    return {**result, "attention": result["settings"] != "restored" or result["restart_unanswered"]
            or result["key_changed"] or bool(result.get("moved"))}


def _then_key(result, word="then"):
    """What a message that asks for something else adds when the backup
    brings back another API key than the card's (#325's review)."""
    return (f", {word} enter the API key the backup was made with in Settings, as its settings bring that one back"
            if result.get("key_changed") else "")


def _database_done(result):
    """The finished message of any app's restore with a PostgreSQL dump
    (#301, postgres.restore_with_database's outcomes)."""
    settings = result.get("settings")
    if settings == "not_started":
        return (f"{{name}} database restored, but the app didn't start within {START_WAIT_S // 60} minutes, so its "
                "settings were left as they were")
    if settings == "not_postgresql":
        return "{name} database restored, but the app came back without PostgreSQL, so its settings were left as they were"
    # "start": the app was restored while stopped (Seerr, Vaultwarden), and
    # the user starts it. "what": what's restored beside the database
    # (Vaultwarden's files), its settings unless said.
    start = f": start {result['start']} again" if result.get("start") else ""
    what = result.get("what") or "settings"
    if settings == "names_database":
        if start:
            return (f"{{name}} database and {what} restored, except its config.json, as the backup's names another "
                    f"database or storage than {result['start']}'s own{start} to load them")
        return ("{name} database restored; its settings were left as they were, as the backup's would point it at the "
                "original database")
    if settings == "upload_failed":
        return (f"{{name}} database restored, but its {what} couldn't be restored ({result.get('upload_error')}), so "
                f"they were left as they were{start}")
    if settings == "app_running":
        return (f"{{name}} database restored, but {result.get('start')} may have started again before its {what} "
                f"were written, so they were left as they were: stop {result.get('start')} and restore again")
    if settings == "damaged":
        return (f"{{name}} database restored, but its {what} couldn't be written ({result.get('upload_error')}) "
                f"and may be damaged: restore again before starting {result.get('start')}")
    if start:
        return f"{{name}} restore complete, its database and {what} restored{start} to load them"
    if settings == "not_back":
        return (f"{{name}} database restored and its settings handed to the app, but it didn't answer within "
                f"{result.get('waited')} minutes: check it's running{_then_key(result)}")
    if settings == "restart_failed":
        return ("{name} database and settings restored, but its restart request failed: restart it to finish the "
                f"restore{_then_key(result)}")
    if settings == "restart_container":
        return f"{{name}} database and settings restored: restart its container to finish the restore{_then_key(result)}"
    if result.get("restart_unanswered"):
        return ("{name} database restored and settings uploaded, but the app didn't answer its restart request in "
                f"time: if it doesn't restart by itself, restart it to finish the restore{_then_key(result)}")
    if result.get("moved"):
        return ("{name} restore complete, its database restored, but the backup gave the app another URL base: use its "
                f"new URL from now on{_then_key(result, 'and')}")
    if result.get("key_changed"):
        return ("{name} restore complete, but the API key in Settings no longer works, as the backup brought back the "
                "API key it was made with: enter that one in Settings")
    # "back": the app was waited for until it answered again (Bazarr).
    restarted = "restarted" if result.get("back") else "restarting"
    return f"{{name}} restore complete, its database restored and the app {restarted} with the backup's settings"


def _upload(app, tmp_dir, local_zip, options):
    if archive_check.holds_postgresql(local_zip):
        return _with_database(app, tmp_dir, local_zip, options)
    settings_only = _sqlite_onto_postgres(app, local_zip, options)
    # card_key: the card's own API key, None when the restore went to another
    # URL (webui.backups._card_key).
    result = app.restore_upload(local_zip, card_key=options.get("card_key"))
    flags = {"settings_only": True} if settings_only else {}
    if result["container"]:
        # Its container was restarted for it, or not in time (#325).
        return {**result, **flags, "label": app.label,
                "attention": not result["back"] or result["moved"] or result["key_changed"] or settings_only}
    # No answer to the restart request: restarting, or hung with the restore
    # staged. unfinished: it wasn't restarted twice (#381).
    news = {key: result[key] for key in ("restart_unanswered", "unfinished", "key_changed") if result[key]}
    news.update(flags)
    return {**news, "attention": True} if news else None


def _not_restarted(result, label):
    """The finished message of a restore whose wait for its container restart
    ran out (#325)."""
    if result.get("staged"):
        return f"{{name}} restore uploaded: restart {label}'s container to finish the restore{_then_key(result)}"
    return (f"{{name}} restore uploaded, but {label} didn't answer within {START_WAIT_S // 60} minutes: check its "
            f"container is running, and whether the backup moved it to another port or URL base{_then_key(result)}")


_KEY_BACK = ("but the API key in Settings no longer works, as the backup brought back the API key it was made with: "
             "enter that one in Settings")
_SETTINGS_ONLY = "this backup holds only its settings, not its database"


def _upload_done(result):
    if result.get("database"):
        return _database_done(result)
    only = f" ({_SETTINGS_ONLY})" if result.get("settings_only") else ""
    if result.get("container"):
        label = result.get("label") or "the app"
        if not result.get("back"):
            return _not_restarted(result, label)
        if result.get("moved"):
            return (f"{{name}} restore complete, but the backup gave {label} another URL base: use its new URL from now "
                    f"on{_then_key(result, 'and')}")
        if result.get("key_changed"):
            return f"{{name}} restore complete, {_KEY_BACK}{only}"
        if only:
            return f"{{name}} settings restored and {label} restarted: {_SETTINGS_ONLY}"
        return f"{{name}} restore complete, {label} restarted with the restored backup"
    # Stopped and started, not restarted: its own restart can keep the old
    # database (apps/servarr.py, _restart_again()).
    if result.get("unfinished") == "not_back":
        return (f"{{name}} restore uploaded, but the app didn't answer within {START_WAIT_S // 60} minutes: check it's "
                "running, and whether the backup moved it to another port or URL base. Stop it and start it again to "
                f"finish the restore{_then_key(result)}")
    if result.get("unfinished"):
        return f"{{name}} restore uploaded: stop the app and start it again to finish the restore{_then_key(result)}"
    if result.get("restart_unanswered"):
        return ("{name} restore uploaded, but the app didn't answer its restart request in time: if it doesn't "
                f"restart by itself, restart it to finish the restore{_then_key(result)}")
    if result.get("key_changed"):
        return ("{name} restore uploaded and the app is restarting, but the backup brings back the API key it was made "
                f"with: enter that one in Settings{only}")
    if only:
        return f"{{name}} restore uploaded, app is restarting: {_SETTINGS_ONLY}"
    return "{name} restore uploaded, app is restarting"


def _from_file(app, tmp_dir, local_zip, options):
    app.restore_from_file(local_zip)


def _extracted(app, tmp_dir, local_zip, options):
    return app.restore(extract_zip(local_zip, os.path.join(tmp_dir, "extracted")))


def _bazarr(app, tmp_dir, local_zip, options):
    backup_dir = options.get("bazarr_backup_dir")
    if not backup_dir:
        raise ValueError("bazarr restore requires bazarr_backup_dir")
    if archive_check.holds_postgresql(local_zip):
        return _with_database(app, tmp_dir, local_zip, options, backup_dir=backup_dir)
    result = app.restore_from_file(local_zip, backup_dir, card_key=options.get("card_key"),
                                   elsewhere=bool(options.get("elsewhere")))
    key_lost = result["key_ok"] is False and not result["elsewhere"]
    return {**result, "attention": not result["back"] or key_lost or result["settings_only"]}


def _bazarr_done(result):
    """Bazarr's finished message: it restores its own backup at its next
    start and restarts itself, also in Docker (apps/bazarr.py)."""
    if result.get("database"):
        return _database_done(result)
    if not result.get("back"):
        return (f"{{name}} restore triggered, but Bazarr didn't answer within {BAZARR_BACK_UP_S // 60} minutes: check "
                "it's running")
    only = ": this backup holds only its settings, not its database" if result.get("settings_only") else ""
    if result.get("key_ok") is False:
        if result.get("elsewhere"):
            return "{name} restore complete, Bazarr restarted with the API key from the backup" + only
        return ("{name} restore complete, but the API key in Settings no longer works, as the backup brought back the "
                "API key it was made with: enter that one in Settings" + (f" ({only[2:]})" if only else ""))
    if only:
        return "{name} settings restored and Bazarr restarted" + only
    return "{name} restore complete, Bazarr restarted with the restored backup"


def _seerr(app, tmp_dir, local_zip, options):
    """Seerr's restore, while it's stopped: its database and settings.json,
    or on PostgreSQL its database first, then settings.json (#301)."""
    if archive_check.holds_postgresql(local_zip):
        return _with_database(app, tmp_dir, local_zip, options)
    app.restore_from_file(local_zip)
    return None


def _seerr_done(result):
    if result.get("database"):
        return _database_done(result)
    return "{name} restore complete, start Seerr again to load it"


def _vaultwarden(app, tmp_dir, local_zip, options):
    """Vaultwarden's restore, while it's stopped: its database and files, or
    on PostgreSQL its database first, then its files (#301)."""
    if archive_check.holds_postgresql(local_zip):
        return _with_database(app, tmp_dir, local_zip, options)
    result = app.restore_from_file(local_zip)
    # config.json left as it was: it named another database (#301's review).
    return {**result, "attention": True} if result else None


def _vaultwarden_done(result):
    if result.get("database"):
        return _database_done(result)
    if result.get("kept_config"):
        return ("{name} restore complete, except its config.json, as the backup's names another database or storage "
                "than Vaultwarden's own: start Vaultwarden again to load it")
    return "{name} restore complete, start Vaultwarden again to load it"


def _navidrome(app, tmp_dir, local_zip, options):
    result = app.restore_from_file(local_zip)
    return {**result, "attention": bool(result["files_elsewhere"])}


def _navidrome_done(result):
    if result.get("files_elsewhere"):
        return ("{name} restore complete. Before starting Navidrome, check its music is there, and put back the plugin "
                f"files of {', '.join(result['files_elsewhere'])}, which aren't in the backup: Navidrome deletes the "
                "settings of a plugin whose file is missing.")
    return "{name} restore complete, check its music is there, then start Navidrome again to load it"


def _silverbullet(app, tmp_dir, local_zip, options):
    result = app.restore_from_file(local_zip)
    return {**result, "attention": False}


def _silverbullet_done(result):
    return "{name} restore complete, start SilverBullet again to load it"


def _customfolder(app, tmp_dir, local_zip, options):
    result = app.restore_from_file(local_zip)
    return {**result, "attention": bool(result["kept"] or result["new_owner"] is not None)}


def _customfolder_done(result):
    notes = []
    if result.get("new_owner") is not None:
        notes.append(f"the new files belong to user {result['new_owner']}, so if the app runs as another user, change their "
                     "owner before starting it")
    if result.get("kept"):
        notes.append(f"{result['kept']} file(s) kept their own permissions or time, as Backuparr's user doesn't own them")
    return "{name} restore complete" + (f", but {'; '.join(notes)}" if notes else ", start the app again")


def _nzbget(app, tmp_dir, local_zip, options):
    return {"reloaded": app.restore_from_file(local_zip)}


def _pihole(app, tmp_dir, local_zip, options):
    result = app.restore_from_file(local_zip)
    # Restored, but the card or Pi-hole needs a change before the next backup.
    return {**result, "attention": not all(result.get(k) for k in ("back", "password_ok", "sudo_ok"))}


def _pihole_done(result):
    if not result.get("back"):
        return "pihole restore imported, but Pi-hole didn't come back from its restart within 2 minutes - check it's running"
    if result.get("password_ok") is False:
        return ("pihole restore complete, but the app password in Settings no longer works: the backup brought back "
                "the app password it was made with. Enter that one in Settings, or configure a new one in Pi-hole")
    if result.get("sudo_ok") is False:
        return ("pihole restore complete, but the backup turned webserver.api.app_sudo off, so backups will fail - "
                "turn it on again under Settings > All settings > Webserver and API (Expert mode)")
    return "pihole restore complete, Pi-hole restarted to apply it"


def _immich(app, tmp_dir, local_zip, options):
    result = app.restore_from_file(local_zip)
    return {**result, "attention": not result.get("key_ok")}


def _immich_done(result):
    if not result.get("key_ok"):
        return ("immich restore complete, but the API key in Settings no longer works: the restored database has the "
                "API keys it was backed up with. Enter that one in Settings, or create a new one in Immich")
    return "immich restore complete, Immich restarted with the restored database"


def _dispatcharr(app, tmp_dir, local_zip, options):
    result = app.restore_from_file(local_zip)
    attention = (not result["key_ok"] or result["files_left"] or result["files_failed"] or result["files_unmoded"]
                 or result.get("plugins_loaded") is False or result.get("cleaned") is False)
    return {**result, "attention": bool(attention)}


def _dispatcharr_done(result):
    """Dispatcharr's finished message; the log has each file's name."""
    message = "{name} restore complete"
    if result.get("files"):
        message += f", with {result['files']} files written back into its Data folder"
    notes = []
    if result.get("files_left"):
        notes.append("its Data folder files weren't written back, as no Data folder was given")
    if result.get("files_failed"):
        notes.append(f"{len(result['files_failed'])} files couldn't be written (the log names them)")
    if result.get("files_unmoded"):
        notes.append(f"{len(result['files_unmoded'])} files kept their old mode, as Backuparr doesn't own them (the "
                     "log names them)")
    if result.get("plugins_loaded") is False:
        notes.append("restart Dispatcharr if it lists the plugins written back as missing")
    if result.get("key_ok") and result.get("cleaned") is False:
        notes.append(f"Backuparr couldn't delete {result.get('uploaded')} from Dispatcharr: delete it on its Backup & "
                     "Restore page")
    if not result.get("key_ok"):
        notes.append(f"the API key it used no longer works, as the restored database has the keys it was backed up "
                     f"with: add one from the restored Dispatcharr, and delete {result.get('uploaded')} on its Backup & "
                     "Restore page")
    return message + (": " + "; ".join(notes) if notes else "")


def _mealie(app, tmp_dir, local_zip, options):
    try:
        result = app.restore_from_file(local_zip, card_key=options.get("card_key"))
    except postgres.DatabaseCertificateUntrusted:
        if not options.get("elsewhere"):
            raise
        # Only the saved database's certificate can be trusted (#326's review).
        raise AppError(f"{app.name}: a restore to a different target can't trust that database's self-signed "
                       "certificate: turn off Require TLS for this restore. Nothing was changed.") from None
    return {**result, "attention": not result["cleaned"]}


def _mealie_done(result):
    """Mealie's finished message; the log names each file."""
    files = " and ".join(name for name in (result.get("uploaded"), result.get("safety")) if name)
    notes = []
    if result.get("key_ok") is False:
        notes.append(f"the API token in Settings doesn't work yet: restart Mealie, then run Test connection, and make a new "
                     f"token if it fails; delete {files} on Mealie's Backups page")
    elif result.get("key_ok") is None:
        notes.append(f"restart Mealie so it uses the restored signing key, then delete {files} on its Backups page")
    elif not result.get("cleaned"):
        notes.append("some files couldn't be deleted from Mealie's Backups page (the log names them)")
    if result.get("old_database"):
        notes.append(f"Mealie kept its old database as {result['old_database']} in its data folder: delete it once "
                     "you've checked the restore")
    return "{name} restore complete" + (": " + "; ".join(notes) if notes else "")


def _stirlingpdf(app, tmp_dir, local_file, options):
    result = app.restore_from_file(local_file, card_key=options.get("card_key"))
    return {**result, "attention": not result["cleaned"]}


def _stirlingpdf_done(result):
    """Stirling-PDF's finished message; the log names each file."""
    notes = []
    left = result.get("left")
    if result.get("key_ok") is False:
        notes.append("the API key in Settings doesn't work, as the restored database has the keys it was backed up "
                     "with: make one for an admin of the restored Stirling-PDF")
    if left:
        notes.append(f"delete {left} on Stirling-PDF's Database page once you've checked the restore")
    notes.append("restart Stirling-PDF so it loads the restored database")
    return "{name} restore complete: " + "; ".join(notes)


def _portainer(app, tmp_dir, local_file, options):
    # restore_fields: what the Restore tab asked for, for this restore only;
    # card_trusted_cert: the card's certificate, which the restored data
    # brings back (webui.backups._restore_certificate).
    result = app.restore_from_file(local_file, setup_token=((options.get("restore_fields") or {}).get("setup_token") or "").strip() or None,
                                   card_key=options.get("card_key"),
                                   card_cert=(options.get("app_cfg") or {}).get("card_trusted_cert"))
    return {**result, "attention": not result["back"] or result["certificate"] in ("untrusted", "kept")
            or result["key_ok"] is False}


def _portainer_done(result):
    if not result.get("back"):
        secret = (": its database is encrypted, so start it with the same secret it was backed up with"
                  if result.get("encrypted_database") else "")
        return (f"{{name}} restore sent, but Portainer didn't come back within {PORTAINER_BACK_UP_S // 60} minutes - "
                f"start it again{secret}")
    if result.get("certificate") == "untrusted":
        return ("{name} restore complete, but Portainer came back with a certificate Backuparr doesn't trust - trust "
                "it in Settings, then run Test connection")
    if result.get("certificate") == "kept":
        return ("{name} restore complete, but Portainer kept the certificate it was started with, which the card "
                "doesn't trust - trust it in Settings, then run Test connection")
    if result.get("key_ok") is False:
        return ("{name} restore complete, but the access token doesn't work with the restored data - make one for an "
                "admin of the restored Portainer and enter it in Settings")
    return f"{{name}} restore complete, Portainer {result.get('version')} restarted with the restored data"


def _adguardhome(app, tmp_dir, local_file, options):
    """AdGuard Home's restore (#294): a folder backup's files, written while
    it's stopped, or an API backup's settings, applied while it runs."""
    result = app.restore_from_file(local_file)
    return {**result, "attention": bool(result.get("modes_kept") or result.get("lists_failed")
                                        or result.get("dhcp_skipped"))}


def _adguardhome_done(result):
    if result.get("method") == "folders":
        kept = result.get("modes_kept") or []
        note = (f" ({len(kept)} file(s) kept their old mode, as Backuparr's user doesn't own them)" if kept else "")
        return (f"{{name}} restore complete{note}. Start AdGuard Home, then Test connection: the login must be a user "
                "in the restored settings.")
    notes = []
    if result.get("lists_failed"):
        notes.append("these filter lists couldn't be restored, as AdGuard Home couldn't download or read them: "
                     + ", ".join(result["lists_failed"]))
    if result.get("dhcp_skipped") == "none":
        notes.append("it has no DHCP server on its system, so the backup's DHCP settings and static leases were left "
                     "out")
    elif result.get("dhcp_skipped"):
        notes.append("its DHCP server is on, so the backup's DHCP settings and static leases were left out")
    return "{name} restore complete" + (": " + "; ".join(notes) if notes else ", AdGuard Home has the backup's settings")


def _technitium(app, tmp_dir, local_file, options):
    # The driver's token is the administrator's one-off token Restore to a
    # different target gave (restore_needs_own_key); card_key: the card's
    # own, None when the restore goes to another URL
    # (webui.backups._card_key); restore_fields: the cluster tick.
    fields = options.get("restore_fields") or {}
    result = app.restore_from_file(local_file, card_key=options.get("card_key"),
                                   card_cert=(options.get("app_cfg") or {}).get("card_trusted_cert"),
                                   confirm_cluster=fields.get("confirm_cluster") is True)
    return {**result, "attention": not result["back"] or result["key_ok"] is False or not result["logged_out"]
            or result["certificate"] is not None}


def _technitium_done(result):
    """Technitium's finished message; the log has the rest."""
    if not result.get("back"):
        if result.get("certificate") == "untrusted":
            return ("{name} restore complete, but Technitium came back with a certificate Backuparr doesn't trust - "
                    "trust it in Settings, and delete the one-off token in Technitium")
        return (f"{{name}} restore complete, but Technitium didn't answer at the same address within "
                f"{TECHNITIUM_BACK_UP_S // 60} minutes: its address, port or certificate may have changed - update "
                "Settings, and delete the one-off token in Technitium")
    notes = []
    if result.get("key_ok") is False:
        notes.append("the API token in Settings doesn't work with the restored data: make a new one and run Test "
                     "connection")
    if result.get("certificate"):
        notes.append("trust Technitium's certificate in Settings, then run Test connection")
    if not result.get("logged_out"):
        where = "on the cluster's primary node" if result.get("token_left") == "primary" else "in Technitium"
        notes.append(f"delete the one-off token {where} (Administration > Sessions)")
    notes.append("check Technitium's log for any files it couldn't restore")
    return "{name} restore complete: " + "; ".join(notes)


def _audiobookshelf(app, tmp_dir, local_zip, options):
    # card_key: the card's own API key, None when the restore went to another
    # URL (webui.backups._card_key).
    result = app.restore_from_file(local_zip, card_key=options.get("card_key"))
    return {**result, "attention": result["key_ok"] is not True}


def _audiobookshelf_done(result):
    if result.get("key_ok"):
        return "{name} restore complete, Audiobookshelf has the backup's data"
    if result.get("key_ok") is None:
        return "{name} restore complete. Restart the restored Audiobookshelf so it loads the restored keys."
    if result.get("key_lost"):
        return ("{name} restore complete, but the saved API key isn't a working one in this backup. Restart Audiobookshelf, "
                "make a new key there, then enter it in Settings and Test connection.")
    return ("{name} restore complete. Restart Audiobookshelf so it loads the restored keys, then Test connection.")


def _jellystat(app, tmp_dir, local_file, options):
    # card_key: the card's own API key, None when the restore went to another
    # URL (webui.backups._card_key).
    result = app.restore_from_file(local_file, card_key=options.get("card_key"))
    return {**result, "attention": result["key_ok"] is False or bool(result["keys_needed"])}


def _jellystat_done(result):
    notes = []
    if result.get("keys_needed"):
        notes.append("enter the API key of these media servers in Jellystat again (Settings > Servers & Users): "
                     f"{result['keys_needed']}")
    if result.get("key_ok") is False:
        notes.append("the saved API key didn't work afterwards: run Test connection")
    return "{name} restore complete" + (f": {'; '.join(notes)}" if notes else ", Jellystat has the backup's data")


def _litellm(app, tmp_dir, local_zip, options):
    """LiteLLM's restore, while it's stopped: its database (#385). Its salt
    key and config.yaml stay in the backup, for the user to put back."""
    if not archive_check.holds_postgresql(local_zip):
        raise AppError(f"{app.name}: this file isn't a LiteLLM backup made by Backuparr")
    result = _with_database(app, tmp_dir, local_zip, options)
    return {**result, "attention": result["attention"] or result["salt_changed"]}


def _litellm_done(result):
    notes = ["start LiteLLM again to load it"]
    if result.get("salt_changed"):
        notes.append("the salt key in Settings doesn't open the restored credentials, so LiteLLM needs the one it had "
                     "when this backup was made")
    if result.get("key_changed"):
        notes.append("the virtual key in Settings isn't in the backup, so make a new one and enter it there")
    return "{name} restore complete: " + "; ".join(notes)


def _truenas(app, tmp_dir, local_file, options):
    # card_key: the card's own key, None when the restore goes to another URL
    # (webui.backups._card_key); card_username: the account it belongs to;
    # card_trusted_cert: the card's certificate, which the restored
    # configuration brings back; check: the Restore tab's version check.
    app_cfg = options.get("app_cfg") or {}
    elsewhere = options.get("card_key") is None
    result = app.restore_from_file(local_file, expected_version=(options.get("check") or {}).get("backup_version"),
                                   card_key=options.get("card_key"), card_username=app_cfg.get("card_username"),
                                   card_cert=app_cfg.get("card_trusted_cert"))
    unchecked = result["back"] and not elsewhere and result["key_ok"] is None and result["certificate"] is None
    return {**result, "elsewhere": elsewhere,
            "attention": not result["back"] or result["certificate"] is not None or result["key_ok"] is False
            or unchecked}


def _truenas_done(result):
    if result.get("certificate") == "untrusted":
        return ("{name} restore complete, but TrueNAS came back with a certificate Backuparr doesn't trust - trust it "
                "in Settings, then run Test connection")
    if not result.get("back"):
        return (f"{{name}} restore sent and TrueNAS accepted it, but it didn't come back within "
                f"{TRUENAS_BACK_UP_S // 60} minutes - check it")
    if result.get("certificate") == "kept":
        return ("{name} restore complete, but TrueNAS answered with the certificate trusted for this restore only - "
                "trust it in Settings, then run Test connection")
    if result.get("elsewhere"):
        return "{name} restore complete: TrueNAS rebooted with the restored configuration, which has the backup's API keys"
    if result.get("key_ok") is False:
        return ("{name} restore complete, but the API key in Settings isn't in the restored configuration - make one "
                "for an account with the Full Admin role and enter it in Settings")
    if result.get("key_ok") is None:
        return (f"{{name}} restore complete and TrueNAS rebooted, but it didn't let Backuparr sign in within "
                f"{TRUENAS_BACK_UP_S // 60} minutes - check it, then run Test connection")
    return f"{{name}} restore complete, TrueNAS {result.get('version')} rebooted with the restored configuration"


def _homeassistant(app, tmp_dir, local_zip, options):
    result = app.restore_from_file(local_zip)
    return {**result, "attention": not result.get("token_ok")}


def _homeassistant_done(result):
    if not result.get("token_ok"):
        # Its tokens are the backup's now, so the one in Settings is gone.
        return "Restored. Make a new token."
    return "homeassistant restore complete, Home Assistant restarted with the restored settings"


def _bookshelf(app, tmp_dir, local_zip, options):
    if archive_check.holds_postgresql(local_zip):
        return _with_database(app, tmp_dir, local_zip, options)
    # card_key: the card's own API key, None when the restore went to another
    # URL (webui.backups._card_key).
    elsewhere = options.get("card_key") is None
    result = app.restore_upload(local_zip, card_key=options.get("card_key"))
    unchecked = result["key_ok"] is None and not elsewhere
    return {**result, "elsewhere": elsewhere,
            "attention": not result["back"] or result["moved"] or result["key_ok"] is False or unchecked}


def _bookshelf_done(result):
    # {name}: the instance, as restore_message() fills it in.
    if result.get("database"):
        return _database_done(result)
    if result.get("container") and not result.get("back"):
        return _not_restarted(result, "Bookshelf")
    if result.get("staged"):
        # It kept answering as before: it swaps the backup in at its next start.
        return f"{{name}} restore staged, but Bookshelf didn't restart: restart it to finish the restore{_then_key(result)}"
    if not result.get("back"):
        return (f"{{name}} restore uploaded, but Bookshelf didn't come back from its restart within "
                f"{BOOKSHELF_BACK_UP_S // 60} minutes - check it's running, and whether the backup moved it to "
                f"another port or URL base{_then_key(result)}")
    if result.get("moved"):
        # First: Test connection follows the redirect, but a backup's download doesn't.
        return "{name} restore complete, but the backup gave Bookshelf another URL base: use its new URL from now on"
    if result.get("key_ok") is False:
        return f"{{name}} restore complete, {_KEY_BACK}"
    if result.get("elsewhere"):
        if result.get("key_refused"):
            return "{name} restore complete, Bookshelf restarted with the API key from the backup"
        return "{name} restore complete, Bookshelf restarted with the restored backup"
    if result.get("key_ok") is None:
        return ("{name} restore complete, but Bookshelf didn't answer when Backuparr checked the API key in "
                "Settings - test the connection there")
    return "{name} restore complete, Bookshelf restarted with the restored backup"


def _tautulli(app, tmp_dir, local_zip, options):
    # restore_fields: Tautulli's own login, for this restore only.
    fields = options.get("restore_fields") or {}
    result = app.restore(extract_zip(local_zip, os.path.join(tmp_dir, "extracted")), fields.get("username"), fields.get("password"))
    key_lost = options.get("card_key") not in (None, app.api_key)
    return {**result, "key_lost": key_lost, "attention": key_lost or result.get("database") is False}


def _tautulli_done(result):
    if result.get("database") is False:
        done = f"{{name}} config restored, but not the database: {result['by_hand']}. Import tautulli.db by hand in Tautulli"
    else:
        did = [text for key, text in (("config", "restarted with the backup's config"), ("database", "imported the database"))
               if result.get(key)]
        done = f"{{name}} restore complete, Tautulli {' and '.join(did)}"
    if result.get("key_lost"):
        done += ". It has the backup's API key now: enter that in Settings"
    return done


def _sabnzbd(app, tmp_dir, local_zip, options):
    if options.get("sabnzbd_password_prompt") is None:
        raise ValueError("sabnzbd restore requires sabnzbd_password_prompt")
    config = options.get("sabnzbd_config")
    if config is None:
        config = load_sabnzbd_config(tmp_dir, local_zip)
    return {"summary": app.restore(config, options["sabnzbd_password_prompt"])}


@dataclass(frozen=True)
class Restore:
    """How one app restores. run(app, tmp_dir, local_zip, options) returns
    None or extra result fields ("attention": True shows the finished
    message as a warning); done is the finished message, or a function of
    the result. {name} in either is the app or instance id."""
    doing: str
    run: Callable
    done: str | Callable


_UPLOAD = Restore("uploading the backup to {name}", _upload, _upload_done)


def _mounted(label):
    return Restore("writing the backup into {name}'s data folder", _from_file,
                   f"{{name}} restore complete, start {label} again to load it")


# Keyed by app type. An app missing here is restored by hand: its APP_META
# entry has manual_restore (tests/test_restore_actions.py checks both ways).
RESTORES = {
    **{name: _UPLOAD for name in UPLOAD_RESTORE_APPS},
    "bazarr": Restore("triggering bazarr restore", _bazarr, _bazarr_done),
    "tdarr": Restore("restoring tdarr collections", _extracted, "tdarr restore complete"),
    "jellyfin": Restore("copying the backup into jellyfin's backups folder", _from_file,
                        "jellyfin restore started, Jellyfin is restarting to apply it"),
    "emby": _mounted("Emby"),
    "plex": _mounted("Plex"),
    "seerr": Restore("writing the backup into {name}'s data folder", _seerr, _seerr_done),
    "lazylibrarian": _mounted("LazyLibrarian"),
    "vaultwarden": Restore("writing the backup into {name}'s data folder", _vaultwarden, _vaultwarden_done),
    "nzbget": Restore("restoring nzbget settings", _nzbget, lambda result: (
        "nzbget restore complete, NZBGet is reloading to apply it" if result.get("reloaded")
        else "nzbget settings restored, but NZBGet didn't confirm the reload - restart NZBGet to apply them")),
    "tautulli": Restore("restoring tautulli", _tautulli, _tautulli_done),
    "sabnzbd": Restore("restoring sabnzbd config", _sabnzbd, "sabnzbd restore complete"),
    "pihole": Restore("importing the backup into {name} with Teleporter", _pihole, _pihole_done),
    "immich": Restore("restoring {name}'s database, Immich is in maintenance mode", _immich, _immich_done),
    "homeassistant": Restore("restoring {name}, Home Assistant restarts to finish it", _homeassistant,
                             _homeassistant_done),
    "bookshelf": Restore("uploading the backup to {name}", _bookshelf, _bookshelf_done),
    "dispatcharr": Restore("restoring {name}: Dispatcharr makes a backup first, then replaces its database",
                           _dispatcharr, _dispatcharr_done),
    "mealie": Restore("restoring {name}: Mealie makes a backup first, then replaces all of its data", _mealie,
                      _mealie_done),
    "stirlingpdf": Restore("restoring {name}: Stirling-PDF makes a backup first, then replaces its database",
                           _stirlingpdf, _stirlingpdf_done),
    "portainer": Restore("restoring {name} onto a new Portainer, which restarts with the backup's data", _portainer,
                         _portainer_done),
    "truenas": Restore("restoring {name}: TrueNAS replaces its configuration with the backup's and reboots", _truenas,
                       _truenas_done),
    "adguardhome": Restore("restoring {name}", _adguardhome, _adguardhome_done),
    "technitium": Restore("restoring {name} with the one-off token: Technitium replaces its settings with the "
                          "backup's", _technitium, _technitium_done),
    "audiobookshelf": Restore("restoring {name}: Audiobookshelf replaces its database and images with the backup's",
                              _audiobookshelf, _audiobookshelf_done),
    "jellystat": Restore("restoring {name}: Jellystat adds the backup's data to its own", _jellystat, _jellystat_done),
    "litellm": Restore("restoring {name}'s database", _litellm, _litellm_done),
    "navidrome": Restore("writing the backup into {name}'s data folder", _navidrome, _navidrome_done),
    "silverbullet": Restore("writing the backup into {name}'s data folder", _silverbullet, _silverbullet_done),
    "customfolder": Restore("writing the backup into {name}'s folder", _customfolder, _customfolder_done),
}


def _restore_for(app_name):
    restore = RESTORES.get(instance_type(app_name))
    if restore is None:
        raise ValueError(f"no restore action for {app_name!r}")
    return restore


def restore_step(app_name, postgresql=False):
    """What the log says while app_name's restore runs. postgresql: the
    backup holds a PostgreSQL dump, restored first (#301)."""
    if postgresql and instance_type(app_name) != "litellm":  # whose database is all that's restored
        # Vaultwarden's own backup is its files: RSA key, attachments, Sends and settings.
        then = "files" if instance_type(app_name) == "vaultwarden" else "settings"
        return f"restoring {app_name}'s database first, then its {then}"
    return _restore_for(app_name).doing.format(name=app_name)


def restore_message(app_name, result):
    """The finished message for a restore_app() result."""
    done = _restore_for(app_name).done
    # Only the literal {name} in a function's message: it isn't a format string.
    return done(result).replace("{name}", app_name) if callable(done) else done.format(name=app_name)


def restore_app(app_name, app_cfg, tmp_dir, local_zip, **options):
    """Runs an app or instance id's restore. The caller owns the UX around
    it (confirmation, progress reporting). options: bazarr_backup_dir for
    Bazarr; sabnzbd_password_prompt (and optionally a pre-loaded
    sabnzbd_config) for SABnzbd; card_key for the Servarr apps and Bookshelf,
    the card's own API key when the restore goes to the card's URL, to check
    after it, and card_username in app_cfg, its account (TrueNAS);
    restore_fields, what the Restore tab asked for that restore
    only (Portainer's setup token). For a
    backup with a PostgreSQL dump (#301): check (the Restore tab's version
    check, which says what database the app used while it still ran) and
    elsewhere (the restore goes to another URL or database than the card's).
    Its database login is app_cfg's.

    Returns {"kind": "upload" or the app type, **whatever the restore adds}."""
    restore = _restore_for(app_name)
    options = {**options, "app_cfg": app_cfg}
    extra = restore.run(build_app(app_name, app_cfg), tmp_dir, local_zip, options) or {}
    kind = "upload" if restore is _UPLOAD else instance_type(app_name)
    return {"kind": kind, **extra}
