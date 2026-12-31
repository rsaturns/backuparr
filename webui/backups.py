"""A destination's backups: History (list, delete, download) and Restore."""
import logging
import os
import re
import shutil
import tempfile
import threading
import time
import zipfile

from datetime import datetime, timezone

from flask import after_this_request, Blueprint, jsonify, send_file

from backups import archive_check, archive_crypto, manifest, runlog
from destinations import destination_util, storage
from backups import restore_actions as ra
from backups import restore_version as rv
from backups import storage_estimate
from apps import cert_pin
from apps.http_headers import app_connection_config, same_origin
from backups.backup import branded, humanize_error, log_failure
from core.config_store import (DEST_NAMES, SECRET_EXTRA_FIELDS, app_meta, field_shown, instance_ids, instance_type, has_version, key_required, load_config, needs_url,
                               recorded_metadata, restore_supported)
from webui import cookies
from webui.body import json_object
from webui.jobs import OwnedJobs
from webui.runs import _start_tracked_run, RESTORE_RUN_STATE, RUN_LOCK, RUN_STATE
from webui.settings import _missing_required_field, _restore_override_fields, shared_folder_error, text_error


bp = Blueprint("backups", __name__)
log = logging.getLogger("backuparr.webui")


def _destination_root_or_error(cfg, dest_id):
    """Returns (remote_root, None) or (None, (json_response, status))."""
    if dest_id not in DEST_NAMES:
        return None, (jsonify({"error": "unknown destination"}), 404)
    dest_cfg = cfg["destinations"].get(dest_id, {})
    if not dest_cfg.get("enabled"):
        return None, (jsonify({"error": f"{dest_id} is not enabled"}), 400)
    try:
        destination_util.sync_saved()
        return destination_util.remote_root(dest_id, dest_cfg), None
    except destination_util.DestinationError as exc:
        return None, (jsonify({"error": str(exc)}), 400)


def _when(timestamp):
    """A listing's or a run's time, for sorting: rclone gives nanoseconds
    and a local offset, Backuparr's own times are UTC to the second."""
    text = re.sub(r"(\.\d{6})\d+", r"\1", (timestamp or "").replace("Z", "+00:00"))
    try:
        when = datetime.fromisoformat(text)
    except ValueError:
        return datetime.min.replace(tzinfo=timezone.utc)
    return when if when.tzinfo else when.replace(tzinfo=timezone.utc)


def _add_runs(history, dest_id):
    """Links each backup to the run log that made it, and lists the runs
    that left no file on this destination - the backup failed, or its
    upload here did - with the reason. A run whose upload here worked but
    whose file is gone (this destination's retention, or a delete) isn't
    a failure, so it isn't listed."""
    for app_name, app_runs in runlog.all_runs().items():
        if not destination_util.is_backup_folder(app_name):  # an app, an instance or Backuparr's own
            continue
        entries = history.setdefault(app_name, [])
        listed = {e["name"]: e for e in entries}
        for run in app_runs:
            if run.get("file") in listed:
                listed[run["file"]]["run_id"] = run["id"]
                continue
            if dest_id not in run.get("destinations", {}):
                continue  # this destination wasn't on in that run
            result = run["destinations"][dest_id] or {}
            if result.get("ok"):
                continue
            entries.append({
                "name": run.get("file") or "", "size": None, "mod_time": run.get("finished") or run.get("started"),
                "app_version": run.get("app_version"), "recorded": True, "run_id": run["id"], "missing": True,
                "encrypted": archive_crypto.is_encrypted_name(run.get("file") or ""),
                "reason": result.get("error") or run.get("error") or "not uploaded",
            })


@bp.get("/api/history/<dest_id>")
def api_history(dest_id):
    cfg = load_config()
    root, error = _destination_root_or_error(cfg, dest_id)
    if error:
        return error
    # One recursive listing of Backuparr's folders instead of one rclone call
    # per app - much faster against remote destinations (Drive/OneDrive).
    # Keyed by instance id; a removed instance's backups are listed while any remain.
    # The app version, and whether a Jellyfin, Emby or Plex backup holds the
    # app's metadata (#196), come from the manifest; "recorded" is False for
    # a backup the startup backfill hasn't reached yet.
    history = {name: [] for name in instance_ids(cfg)}
    try:
        entries = destination_util.list_backups(root, wait=storage.PAGE_WAIT, fresh=False)
    except storage.StorageError as exc:
        return jsonify({"error": humanize_error(exc)}), 502
    recorded = manifest.known()
    for entry in entries:
        # Only Backuparr's archives directly in an app's folder: never another
        # file kept there, or one in a subfolder, which Download and Delete
        # would look for in the app's folder (#223).
        app_name, sep, name = entry["Path"].partition("/")
        if (not entry.get("IsDir") and sep and destination_util.is_backup_folder(app_name)
                and destination_util.is_backup_name(app_name, name)):
            details = recorded.get(manifest.key(app_name, entry["Name"]))
            history.setdefault(app_name, []).append({
                "name": entry["Name"], "size": entry["Size"], "mod_time": entry["ModTime"],
                "app_version": details.get("app_version") if details else None, "recorded": details is not None,
                "run_id": None, "encrypted": archive_crypto.is_encrypted_name(entry["Name"]),
                "metadata": recorded_metadata(app_name, details),
            })
    _add_runs(history, dest_id)
    for entries in history.values():
        entries.sort(key=lambda e: _when(e["mod_time"]), reverse=True)
    return jsonify(history)


@bp.get("/api/storage")
def api_storage():
    """The Overview's Storage tiles: storage_estimate.overview() for the
    saved settings."""
    return jsonify(storage_estimate.overview(load_config()))


# The apps a run backs up: a few dozen.
_MAX_APPS = 1000


def _positive_days(value):
    return isinstance(value, int) and not isinstance(value, bool) and value >= 1


@bp.post("/api/storage/estimate")
def api_storage_estimate():
    """The hints under Settings' retention fields, for what's on the form
    before it's saved: {"cron_schedule", "retention_days" (the default),
    "destinations": {dest_id: {"enabled", "retention_days" (its own, or
    null)}}, "apps": [app or instance id, ...]} - the apps a run backs up,
    Backuparr included."""
    data = json_object()
    schedule = data.get("cron_schedule")
    if not isinstance(schedule, str):
        return jsonify({"error": "cron_schedule must be text"}), 400
    default_days = data.get("retention_days")
    if not _positive_days(default_days):
        return jsonify({"error": "retention_days must be a positive number"}), 400
    destinations = data.get("destinations")
    if (not isinstance(destinations, dict)
            or not all(dest_id in DEST_NAMES and isinstance(d, dict) and isinstance(d.get("enabled"), bool)
                       and (d.get("retention_days") is None or _positive_days(d.get("retention_days")))
                       for dest_id, d in destinations.items())):
        return jsonify({"error": "destinations must map each destination to enabled and retention_days"}), 400
    apps = data.get("apps")
    if (not isinstance(apps, list) or len(apps) > _MAX_APPS
            or not all(isinstance(a, str) and destination_util.is_backup_folder(a) for a in apps)):
        return jsonify({"error": "apps must be a list of app ids"}), 400
    return jsonify(storage_estimate.estimate(
        schedule, default_days, {dest_id: (d["enabled"], d.get("retention_days")) for dest_id, d in destinations.items()},
        list(dict.fromkeys(apps))))


# A destination's space is asked at most once a minute: every Overview view
# asks, and a view while rclone is still answering waits for that answer
# instead of starting rclone again. A failure is kept as long, so a cloud
# that doesn't answer costs one try a minute.
_SPACE_TTL = 60
_space = {}  # dest_id -> (root, time.monotonic(), answer)
_space_locks = {}
_space_locks_lock = threading.Lock()


def _destination_space(dest_id, root):
    """{"total", "free"}, or {"error"} when rclone failed - at most a minute old."""
    with _space_locks_lock:
        lock = _space_locks.setdefault(dest_id, threading.Lock())
    with lock:
        cached = _space.get(dest_id)
        if cached is None or cached[0] != root or time.monotonic() - cached[1] >= _SPACE_TTL:
            try:
                answer = storage.about(root)
            except storage.StorageError as exc:
                answer = {"error": humanize_error(exc)}
            cached = _space[dest_id] = (root, time.monotonic(), answer)
        return cached[2]


@bp.get("/api/storage/<dest_id>/space")
def api_storage_space(dest_id):
    """A destination's total and free space, for the Overview's Storage
    tile: {"total", "free"}, each None when it doesn't say."""
    cfg = load_config()
    root, error = _destination_root_or_error(cfg, dest_id)
    if error:
        return error
    if dest_id in ("s3", "proton"):
        return jsonify({"total": None, "free": None})
    space = _destination_space(dest_id, root)
    return jsonify(space), 502 if "error" in space else 200


def _not_a_backup(app_name, filename):
    """The error response for anything History mustn't touch, or None for
    one of Backuparr's backups: Delete and Download act only on what History
    lists (#223)."""
    if not destination_util.is_backup_folder(app_name):
        return jsonify({"error": "unknown app"}), 404
    if not ra.SAFE_FILENAME.match(filename) or not destination_util.is_backup_name(app_name, filename):
        return jsonify({"error": "invalid filename"}), 400
    return None


@bp.delete("/api/history/<dest_id>/<app_name>/<filename>")
def api_history_delete(dest_id, app_name, filename):
    error = _not_a_backup(app_name, filename)
    if error:
        return error

    cfg = load_config()
    root, error = _destination_root_or_error(cfg, dest_id)
    if error:
        return error

    try:
        storage.delete_file(f"{root}/{app_name}/{filename}", wait=storage.PAGE_WAIT)
    except storage.StorageError as exc:
        return jsonify({"error": humanize_error(exc)}), 500
    manifest.remove(app_name, filename, dest_id)
    if not manifest.held(app_name, filename):
        runlog.forget_file(app_name, filename)  # gone from every destination
    return jsonify({"ok": True})


@bp.get("/api/history/<dest_id>/<app_name>/<filename>/download")
def api_history_download(dest_id, app_name, filename):
    error = _not_a_backup(app_name, filename)
    if error:
        return error

    cfg = load_config()
    root, error = _destination_root_or_error(cfg, dest_id)
    if error:
        return error
    return send_backup(dest_id, root, app_name, filename)


def _decrypts_on_download(app_name, filename):
    """An app's encrypted backup is decrypted for the signed-in user who asks
    for it (#147). Backuparr's own stays encrypted: the setup screen restores
    it as it is."""
    return archive_crypto.is_encrypted_name(filename) and app_name != destination_util.SELF_BACKUP_FOLDER


class _NotThere(Exception):
    """A backup a download asked for that can't be had, and why, as
    (response body, status)."""


def _plain_copy(dest_id, root, app_name, filename, tmp_dir, wait=None):
    """(path, name) of one backup ready to hand to the browser: the file
    where it is on Local storage, else a copy in tmp_dir; for an app's
    encrypted backup its decrypted copy in tmp_dir under the plain name.
    Raises _NotThere."""
    if dest_id == "local":
        # Never a link out of the folder.
        folder = os.path.realpath(os.path.join(root, app_name))
        path = os.path.realpath(os.path.join(folder, filename))
        if os.path.dirname(path) != folder or not os.path.isfile(path):
            raise _NotThere({"error": f"{filename} isn't on Local Storage any more"}, 404)
    else:
        path = os.path.join(tmp_dir, filename)
        try:
            storage.copyto(f"{root}/{app_name}/{filename}", path, wait=storage.PAGE_WAIT if wait is None else wait)
        except storage.StorageError as exc:
            raise _NotThere({"error": humanize_error(exc)}, 500) from None
    if not _decrypts_on_download(app_name, filename):
        return path, filename
    plain = archive_crypto.plain_name(filename)
    plain_path = os.path.join(tmp_dir, f"plain-{app_name}-{plain}")
    try:
        archive_crypto.decrypt_file(path, plain_path)
    except archive_crypto.WrongKeyError:
        raise _NotThere({"error": f"{filename} was encrypted with a different encryption key. Decrypt it with that "
                                  "key using Backuparr's decrypt command."}, 409) from None
    except archive_crypto.ArchiveCryptoError as exc:
        raise _NotThere({"error": f"{filename}: {exc}"}, 409) from None
    finally:
        if dest_id != "local" and os.path.exists(path):
            os.remove(path)  # only the decrypted copy needs the space now
    return plain_path, plain


def send_backup(dest_id, root, app_name, filename):
    """The download response for one backup: the file itself, or for an
    app's encrypted backup its decrypted copy under the plain name. History
    and the Overview download through it, and so should anything else that
    hands a backup to the browser. app_name and filename must already be
    checked."""
    if dest_id == "local" and not _decrypts_on_download(app_name, filename):
        # Sent from where it is: a copy first would double a large backup's
        # disk use and hold up the download.
        try:
            path, name = _plain_copy(dest_id, root, app_name, filename, None)
        except _NotThere as exc:
            return jsonify(exc.args[0]), exc.args[1]
        return send_file(path, as_attachment=True, download_name=name)

    tmp_dir = tempfile.mkdtemp(prefix="backuparr-dl-")

    @after_this_request
    def _cleanup(response):
        shutil.rmtree(tmp_dir, ignore_errors=True)
        return response

    try:
        path, name = _plain_copy(dest_id, root, app_name, filename, tmp_dir)
    except _NotThere as exc:
        return jsonify(exc.args[0]), exc.args[1]
    return send_file(path, as_attachment=True, download_name=name)


# Several backups picked on History at once (#148).
MAX_BULK = 200
_RUN_ID = re.compile(r"[A-Za-z0-9._-]{1,120}")


def _bulk_backups(items):
    """[(app, file)] from a list of {"app", "file"} (or "app/file" strings),
    or None if any isn't one of Backuparr's backups."""
    if not isinstance(items, list) or len(items) > MAX_BULK:
        return None
    out = []
    for item in items:
        if isinstance(item, str):
            app_name, _, filename = item.partition("/")
        elif isinstance(item, dict):
            app_name, filename = item.get("app"), item.get("file")
        else:
            return None
        if not (isinstance(app_name, str) and isinstance(filename, str) and destination_util.is_backup_folder(app_name)
                and ra.SAFE_FILENAME.match(filename) and destination_util.is_backup_name(app_name, filename)):
            return None
        out.append((app_name, filename))
    return list(dict.fromkeys(out))


@bp.post("/api/history/<dest_id>/delete")
def api_history_bulk_delete(dest_id):
    """Deletes the backups and failed runs picked on History: {"backups":
    [{"app", "file"}], "runs": [{"app", "run_id"}]}. Returns what was
    deleted and what couldn't be, with why."""
    data = json_object()
    backups = _bulk_backups(data.get("backups", []))
    runs = data.get("runs", [])
    if backups is None or not isinstance(runs, list) or len(runs) > MAX_BULK or not all(
            isinstance(r, dict) and isinstance(r.get("app"), str) and destination_util.is_backup_folder(r["app"])
            and isinstance(r.get("run_id"), str) and _RUN_ID.fullmatch(r["run_id"]) for r in runs):
        return jsonify({"error": "pick backups and runs from the list"}), 400
    if not backups and not runs:
        return jsonify({"error": "nothing picked"}), 400
    cfg = load_config()
    root, error = _destination_root_or_error(cfg, dest_id)
    if error:
        return error
    deleted, failed = [], []
    paths = {f"{root}/{app_name}/{filename}": (app_name, filename) for app_name, filename in backups}
    # Already gone (retention, or another browser) is what was wanted.
    for path, error in storage.delete_files(list(paths), missing_ok=True, wait=storage.PAGE_WAIT):
        app_name, filename = paths[path]
        if error:
            failed.append({"app": app_name, "file": filename, "error": humanize_error(error)})
            continue
        manifest.remove(app_name, filename, dest_id)
        if not manifest.held(app_name, filename):
            runlog.forget_file(app_name, filename)  # gone from every destination
        deleted.append({"app": app_name, "file": filename})
    for run in runs:
        if runlog.forget_run(run["app"], run["run_id"], dest_id):
            deleted.append({"app": run["app"], "run_id": run["run_id"]})
        else:
            failed.append({"app": run["app"], "run_id": run["run_id"], "error": "that run's log is already gone"})
    log.info("history: deleted %d item(s) on %s%s", len(deleted), dest_id,
             f", {len(failed)} couldn't be" if failed else "")
    return jsonify({"deleted": deleted, "failed": failed})


# Several backups as one zip (#164). The zip is built in the background, as
# a job the page polls for "Preparing 3 of 5...", then fetched once; one
# nobody fetches is removed after DOWNLOAD_TTL.
DOWNLOAD_TTL = 600
MAX_DOWNLOADS_PREPARING = 2


def _forget_download(job):
    shutil.rmtree(job["tmp_dir"], ignore_errors=True)


DOWNLOAD_JOBS = OwnedJobs(
    "backuparr_download", lambda job: job.get("finished", float("inf")) < time.monotonic() - DOWNLOAD_TTL,
    forget=_forget_download)


def _expire_downloads():
    with DOWNLOAD_JOBS.lock:
        DOWNLOAD_JOBS.purge_locked()


def _build_download(job_id, dest_id, root, backups):
    with DOWNLOAD_JOBS.lock:
        job = DOWNLOAD_JOBS.current_locked(job_id)
        tmp_dir = job["tmp_dir"]

    def update(**fields):
        with DOWNLOAD_JOBS.lock:
            current = DOWNLOAD_JOBS.current_locked(job_id)
            if current is not None:
                current.update(fields)

    outcome = {}
    try:
        bundle = os.path.join(tmp_dir, "bundle.zip")
        # Stored, not deflated: the archives are compressed already.
        with zipfile.ZipFile(bundle, "w", compression=zipfile.ZIP_STORED, allowZip64=True) as z:
            for done, (app_name, filename) in enumerate(backups, 1):
                path, name = _plain_copy(dest_id, root, app_name, filename, tmp_dir, wait=storage.RUN_WAIT)
                z.write(path, f"{app_name}/{name}")
                if path.startswith(tmp_dir):
                    os.remove(path)
                update(done=done)
        outcome = {"state": "ready", "path": bundle}
    except _NotThere as exc:
        outcome = {"state": "failed", "message": exc.args[0]["error"]}
    except Exception as exc:  # a full disk, mostly
        log_failure(log, "history: preparing a download", exc)
        outcome = {"state": "failed", "message": humanize_error(exc)}
    finally:
        update(**outcome, finished=time.monotonic())
        timer = threading.Timer(DOWNLOAD_TTL + 1, _expire_downloads)
        timer.daemon = True
        timer.start()


@bp.post("/api/history/<dest_id>/download")
def api_history_bulk_download(dest_id):
    """Starts preparing several backups as one zip ({"backups": [{"app",
    "file"}]}), each under <app>/ as a single download would give it: an
    app's encrypted backup decrypted, Backuparr's own as it is."""
    data = json_object()
    backups = _bulk_backups(data.get("backups", []))
    if not backups:
        return jsonify({"error": "pick the backups to download"}), 400
    cfg = load_config()
    root, error = _destination_root_or_error(cfg, dest_id)
    if error:
        return error
    owner, new_owner = DOWNLOAD_JOBS.owner()
    with DOWNLOAD_JOBS.lock:
        DOWNLOAD_JOBS.purge_locked()
        if sum(job["state"] == "preparing" for _, job in DOWNLOAD_JOBS.jobs.values()) >= MAX_DOWNLOADS_PREPARING:
            return jsonify({"error": "other downloads are still being prepared - try again when they're done"}), 429
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    job_id = DOWNLOAD_JOBS.add(owner, {"state": "preparing", "done": 0, "total": len(backups), "dest": dest_id,
                                       "tmp_dir": tempfile.mkdtemp(prefix="backuparr-dl-"),
                                       "name": f"backuparr-{dest_id}-{stamp}.zip"})
    threading.Thread(target=_build_download, args=(job_id, dest_id, root, backups), daemon=True).start()
    response = jsonify({"job_id": job_id, "total": len(backups)})
    DOWNLOAD_JOBS.set_cookie(response, new_owner, cookies.secure())
    return response, 202


def _my_download(dest_id, job_id):
    job = DOWNLOAD_JOBS.mine_locked(job_id)
    return job if job is not None and job["dest"] == dest_id else None


@bp.get("/api/history/<dest_id>/download/<job_id>")
def api_history_download_status(dest_id, job_id):
    with DOWNLOAD_JOBS.lock:
        job = _my_download(dest_id, job_id)
        if job is None:
            return jsonify({"error": "that download expired - pick the backups again"}), 404
        return jsonify({key: job[key] for key in ("state", "done", "total", "message") if key in job})


@bp.get("/api/history/<dest_id>/download/<job_id>/file")
def api_history_download_file(dest_id, job_id):
    """The prepared zip, once: it's removed from the server as it's sent."""
    with DOWNLOAD_JOBS.lock:
        job = _my_download(dest_id, job_id)
        if job is None:
            return jsonify({"error": "that download expired - pick the backups again"}), 404
        if job["state"] != "ready":
            return jsonify({"error": "the download isn't ready"}), 409
        del DOWNLOAD_JOBS.jobs[job_id]  # its files go after the response below
    response = send_file(job["path"], as_attachment=True, download_name=job["name"])
    shutil.rmtree(job["tmp_dir"], ignore_errors=True)  # open already, so it still sends
    return response


# ------------------------------------------------------------- restore ----
# Shares _start_tracked_run()/_run_tracked() with the backup run state above:
# a lock guarding one-at-a-time, a background thread, and live log output the
# UI polls for instead of blocking on one long request.


# Version checks passed on the Restore tab, for the apps restored while
# stopped: {(app, file, url): (time.monotonic(), result)}.
_VERSION_CHECKS = {}
_VERSION_CHECKS_LOCK = threading.Lock()
VERSION_CHECK_TTL = 6 * 3600


def _checked_target(app_cfg):
    """What a remembered check is about: the URL, and the folder and
    database a restore replaces (#301: Seerr's check proves they're the
    app's at that URL), so a check of one target never stands in for
    another. AdGuard Home's (#294): its two folders and how it's backed up."""
    return (app_cfg.get("url"), app_cfg.get("data_dir"), bool(app_cfg.get("db_postgresql")), app_cfg.get("db_host"),
            str(app_cfg.get("db_port") or ""), app_cfg.get("db_name"), app_cfg.get("config_dir"),
            app_cfg.get("work_dir"), app_cfg.get("method"))


def _remember_check(app_name, file, app_cfg, result):
    with _VERSION_CHECKS_LOCK:
        now = time.monotonic()
        for key in [k for k, (at, _r) in _VERSION_CHECKS.items() if now - at > VERSION_CHECK_TTL]:
            del _VERSION_CHECKS[key]
        _VERSION_CHECKS[(app_name, file, _checked_target(app_cfg))] = (now, result)


def _remembered_check(app_name, file, app_cfg):
    with _VERSION_CHECKS_LOCK:
        found = _VERSION_CHECKS.get((app_name, file, _checked_target(app_cfg)))
    if found and time.monotonic() - found[0] <= VERSION_CHECK_TTL:
        return found[1]
    return None


def _version_gate(app_name, file, app_cfg):
    """The restore's first step: the backup must come from the installed
    version. An app restored while stopped can't be asked, so it needs the
    check the Restore tab ran while it was still running."""
    log.info("restore: checking %s's %s...", app_name, "version" if has_version(app_name) else "folder")
    try:
        result = rv.check(app_name, file, app_cfg)
    except rv.BackupRefused:
        raise  # the backup's own record refuses it, whatever the app says
    except rv.RestoreVersionError:
        if not rv.stopped_for_restore(app_name, file):
            raise
        try:
            rv.installed_version(app_name, app_cfg)
        except rv.RestoreVersionError:
            # Stopped, as it should be: use the check made before it was.
            result = _remembered_check(app_name, file, app_cfg)
            if result is None:
                label = rv.app_label(app_name)
                raise rv.RestoreVersionError(
                    f"{app_name}: {label}'s version hasn't been checked against this backup. Start {label}, pick the "
                    f"backup on the Restore tab so its version is checked, then stop {label} and restore.") from None
        else:
            raise  # It answered, so the mismatch is real.
    log.info("restore: %s", result["message"])
    return result


def _restore_work(app_name, root, app_cfg, data, bazarr_backup_dir, card_key=None, elsewhere=False):
    tmp_dir = None
    try:
        filename = data.get("file") or ra.latest_backup(root, app_name)
        RESTORE_RUN_STATE["file"] = filename
        check = _version_gate(app_name, filename, app_cfg)
        log.info("restore: fetching %s backup...", app_name)
        tmp_dir, local_zip, filename = ra.fetch_backup(root, app_name, filename)
        rv.verify_checksum(app_name, filename, local_zip)
        log.info("restore: the download matches the backup's checksum")
        if archive_crypto.is_encrypted(local_zip):
            log.info("restore: decrypting the backup...")
        local_zip = ra.decrypted(tmp_dir, local_zip, _key(data))
        postgresql = archive_check.holds_postgresql(local_zip)
        if postgresql:
            rv.require_recorded_dump(app_name, filename)

        passwords = data.get("passwords", {})

        def password_prompt(name, _server):
            return passwords.get(name) or None

        log.info("restore: %s...", ra.restore_step(app_name, postgresql=postgresql))
        # Checked by api_restore before the run started.
        result = ra.restore_app(app_name, app_cfg, tmp_dir, local_zip, bazarr_backup_dir=bazarr_backup_dir,
                                sabnzbd_password_prompt=password_prompt, card_key=card_key, check=check,
                                elsewhere=elsewhere, restore_fields=data.get("restore_fields") or {})
        RESTORE_RUN_STATE["summary"] = result.get("summary")
        RESTORE_RUN_STATE["message"] = branded(ra.restore_message(app_name, result), app_cfg)
        RESTORE_RUN_STATE["warning"] = bool(result.get("attention"))
        if RESTORE_RUN_STATE["warning"]:
            log.warning("restore: %s", RESTORE_RUN_STATE["message"])
        RESTORE_RUN_STATE["ok"] = True
    except Exception as exc:
        log_failure(log, f"restore failed for {app_name}", exc, app_cfg.get("url"), app=app_name)
        RESTORE_RUN_STATE["error"] = humanize_error(exc, app_cfg.get("url"))
        # The Restore tab then asks for the key the backup was made with.
        RESTORE_RUN_STATE["key_needed"] = isinstance(exc, archive_crypto.WrongKeyError)
    finally:
        if tmp_dir:
            shutil.rmtree(tmp_dir, ignore_errors=True)


def _key(data):
    """The key a restore request gives for a backup made with another key
    (#147), or None for this install's. Never logged."""
    key = data.get("key")
    return key.strip() if isinstance(key, str) and key.strip() else None


def _start_restore_run(app_name, root, app_cfg, data, bazarr_backup_dir, card_key=None, elsewhere=False):
    """Starts a restore run unless one's already in progress. Returns
    whether it started."""
    return _start_tracked_run(
        RESTORE_RUN_STATE,
        RUN_LOCK,  # one lock: a backup and a restore never run at once
        {
            "app": app_name,
            "file": None,
            "ok": False,
            "message": None,
            "summary": None,
            "warning": False,
            "error": None,
            "key_needed": False,
            "log": [],
        },
        _restore_work,
        app_name,
        root,
        app_cfg,
        data,
        bazarr_backup_dir,
        card_key,
        elsewhere,
        blocked_by=RUN_STATE,
    )


@bp.get("/api/restore/status")
def api_restore_status():
    return jsonify(RESTORE_RUN_STATE)


@bp.get("/api/restore/<dest_id>/<app_name>/backups")
def api_restore_backups(dest_id, app_name):
    if not instance_type(app_name):
        return jsonify({"error": "unknown app"}), 404
    cfg = load_config()
    root, error = _destination_root_or_error(cfg, dest_id)
    if error:
        return error
    try:
        files = ra.list_backups(root, app_name, wait=storage.PAGE_WAIT)
    except Exception as exc:
        return jsonify({"error": humanize_error(exc)}), 500
    # Each backup's recorded app version: a manual restore's panel names it,
    # as the app's own restore needs that version installed.
    recorded = manifest.known()
    versions = {name: details["app_version"] for name in files
                if (details := recorded.get(manifest.key(app_name, name))) and details.get("app_version")}
    return jsonify({"files": list(reversed(files)), "versions": versions})


@bp.post("/api/restore/<dest_id>/sabnzbd/preview")
def api_restore_sabnzbd_preview(dest_id):
    data = json_object()
    cfg = load_config()
    root, error = _destination_root_or_error(cfg, dest_id)
    if error:
        return error
    tmp_dir = None
    try:
        tmp_dir, local_zip, filename = ra.fetch_backup(root, "sabnzbd", data.get("file"), wait=storage.PAGE_WAIT)
        config = ra.load_sabnzbd_config(tmp_dir, ra.decrypted(tmp_dir, local_zip, _key(data)))
        servers = ra.sabnzbd_server_summary(config)
        return jsonify({"file": filename, "servers": servers})
    except archive_crypto.WrongKeyError as exc:
        return jsonify({"error": humanize_error(exc), "key_needed": True}), 409
    except Exception as exc:
        return jsonify({"error": humanize_error(exc)}), 500
    finally:
        if tmp_dir:
            shutil.rmtree(tmp_dir, ignore_errors=True)


@bp.post("/api/restore/<dest_id>/<app_name>")
def api_restore(dest_id, app_name):
    if not instance_type(app_name):
        return jsonify({"error": "unknown app"}), 404

    data = json_object()
    if not data.get("confirm"):
        return jsonify({"error": "confirm must be true"}), 400

    cfg, root, app_cfg, error = _restore_target(dest_id, app_name, data)
    if error:
        return error
    fields, error = _restore_fields(app_name, data)
    if error:
        return error
    data = {**data, "restore_fields": fields}

    saved = cfg["apps"][app_name]
    bazarr_backup_dir = None
    if app_name == "bazarr":
        # Bazarr reads its restore from this folder: the saved one only goes
        # to the app's own URL, as the other folders (#301's review).
        if app_cfg.get("url") != saved.get("url"):
            bazarr_backup_dir = data.get("bazarr_backup_dir")
            if not bazarr_backup_dir:
                return jsonify({"error": "bazarr: enter the Bazarr backup folder for that URL - the saved one only "
                                         "goes to the app's own URL"}), 400
        else:
            bazarr_backup_dir = data.get("bazarr_backup_dir") or cfg.get("bazarr_backup_dir")
        if not bazarr_backup_dir:
            return jsonify({"error": "bazarr_backup_dir is not configured"}), 400

    # Half a database login typed under Restore to a different target: say so
    # here, as the restore would point to Settings for the missing half.
    override = data.get("override")
    if (app_meta(app_name) or {}).get("postgres") and isinstance(override, dict):
        given = [bool(override.get(field)) for field in _DATABASE_LOGIN]
        if any(given) and not all(given):
            return jsonify({"error": f"{app_name}: enter both the database's username and password under Restore "
                                     "to a different target"}), 400

    # Another URL, or another database at the app's own (#326's review).
    elsewhere = app_cfg.get("url") != saved.get("url") or _other_database(saved, app_cfg)
    # The account the card's key belongs to, checked with it after the
    # restore at the card's own URL (#293: TrueNAS signs in with both).
    app_cfg["card_username"] = (saved.get("username") or None) if app_cfg.get("url") == saved.get("url") else None
    if not _start_restore_run(app_name, root, app_cfg, data, bazarr_backup_dir, _card_key(cfg, app_name, app_cfg),
                              elsewhere):
        if RUN_STATE["running"]:
            return jsonify({"error": "a backup is running - restore when it finishes"}), 409
        return jsonify({"error": "a restore is already running"}), 409
    return jsonify({"started": True})


@bp.post("/api/restore/<dest_id>/<app_name>/check")
def api_restore_check(dest_id, app_name):
    """The version check, run on the Restore tab when a backup is picked -
    for Emby, Plex, Seerr, LazyLibrarian, Vaultwarden, Navidrome, LiteLLM and
    SilverBullet while they're still running."""
    if not instance_type(app_name):
        return jsonify({"error": "unknown app"}), 404
    data = json_object()
    file = data.get("file")
    if not isinstance(file, str) or not ra.SAFE_FILENAME.match(file):
        return jsonify({"error": "invalid filename"}), 400
    _cfg, _root, app_cfg, error = _restore_target(dest_id, app_name, data)
    if error:
        return error
    # A refusal is the check's answer, not a failed request.
    try:
        result = rv.check(app_name, file, app_cfg)
    except rv.RestoreVersionError as exc:
        if hasattr(exc, "certificate") and (app_meta(app_name) or {}).get("restore_trusts_certificate"):
            # A new install's own certificate (#283): the Restore tab shows it,
            # and Trust for this restore sends it back as restore_cert.
            label = rv.app_label(app_name)
            return jsonify({"status": "certificate", "certificate": exc.certificate,
                            "trusted_certificate": exc.trusted,
                            "message": f"{label}'s certificate at this URL isn't the one its card trusts. If this is "
                                       f"the new {label} you're restoring to, check the certificate and trust it for "
                                       "this restore."})
        # On a tab opened again, an app that's stopped by now keeps the check
        # made while it ran, as the restore itself takes it.
        if isinstance(exc, rv.NoAnswer) and rv.stopped_for_restore(app_name, file):
            earlier = _remembered_check(app_name, file, app_cfg)
            if earlier:
                return jsonify(earlier)
        return jsonify({"status": "refused", "message": humanize_error(exc, app=app_name)})
    _remember_check(app_name, file, app_cfg, result)
    return jsonify(result)


def _restore_certificate(app_name, data, saved, app_cfg):
    """For an app whose backup brings back its own certificate (#283): the
    new install's certificate the Restore tab trusted, for this restore only
    (never saved), and the card's own, which the restored app presents
    afterwards. The card's key never goes over the first: this restore gives
    its own. Returns an error response, or None."""
    cert = data.get("restore_cert")
    if not (app_meta(app_name) or {}).get("restore_trusts_certificate"):
        return (jsonify({"error": f"{app_name}: a certificate is trusted on its card, not for one restore"}), 400) \
            if cert else None
    if cert and not (isinstance(cert, dict) and cert_pin.valid_trusted_cert(cert)):
        return jsonify({"error": "restore_cert isn't a certificate Backuparr can trust"}), 400
    another = cert and cert["sha256"] != (saved.get("trusted_cert") or {}).get("sha256")
    if another and not (data.get("override") or {}).get("api_key") and not app_meta(app_name).get("restore_without_key"):
        return jsonify({"error": branded(f"{app_name}: enter that install's API key under Restore to a different target - the "
                                         "one in Settings is never sent over a certificate trusted for one restore only", saved)}), 400
    if another:  # nor the Service Authentication headers
        app_cfg["request_headers"] = []
    app_cfg["card_trusted_cert"] = saved.get("trusted_cert") or None
    if cert:
        app_cfg["trusted_cert"] = cert
    return None


def _restore_fields(app_name, data):
    """What the Restore tab asked for, for this restore only (restore_fields,
    #283: Portainer's setup token; #288: Technitium's cluster tick): {name:
    text, or True for a ticked switch}, or an error response."""
    given = data.get("restore_fields") or {}
    fields = {field["name"]: field for field in (app_meta(app_name) or {}).get("restore_fields", [])}
    if not isinstance(given, dict) or not set(given) <= set(fields):
        return None, (jsonify({"error": f"{app_name}: restore_fields holds something this restore doesn't ask for"}),
                      400)
    needed = next((field for field in fields.values() if field.get("required") and not given.get(field["name"])), None)
    if needed:
        return None, (jsonify({"error": branded(f"{app_name}: tick \"{needed['label']}\" first", load_config()["apps"].get(app_name))}), 400)
    for name, value in given.items():
        if fields[name].get("type") == "switch":
            problem = None if isinstance(value, bool) else f"{name} must be true or false"
        else:
            problem = text_error(value, name)
        if problem:
            return None, (jsonify({"error": f"{app_name}: {problem}"}), 400)
    # A password can start or end with a space.
    return {name: value if isinstance(value, bool) or fields[name].get("type") == "password" else value.strip()
            for name, value in given.items() if value is True or (isinstance(value, str) and value.strip())}, None


def _saved_secrets(app_name):
    """The fields of an app's saved connection that only its own URL gets:
    the key, the web login (login_only) and any password or other secret."""
    meta = app_meta(app_name) or {}
    return ({"api_key"} | set(SECRET_EXTRA_FIELDS.get(instance_type(app_name), ()))
            | {f["name"] for f in meta.get("extra_fields", []) if f.get("login_only") or f.get("type") == "password"})


def _card_key(cfg, app_name, app_cfg):
    """The card's own API key when the restore's target (app_cfg, any
    override applied) is the card's own URL, else None: a saved key never
    goes to a different URL, so steps that use it after a restore are
    skipped there. The same comparison as _restore_target's."""
    saved = cfg["apps"][app_name]
    return (saved.get("api_key") or None) if app_cfg.get("url") == saved.get("url") else None


def _folder_fields(app_name):
    """The app's mounted folders (Data folder, Jellyfin's Backups folder):
    a restore writes into them, so the saved ones only go to the app's own
    URL."""
    return [f for f in (app_meta(app_name) or {}).get("extra_fields", []) if f["name"].endswith("_dir")]


# The saved database settings that never go with a restore to another URL.
_DATABASE_FIELDS = ("db_host", "db_port", "db_name", "db_username", "db_tls", "db_trusted_cert")
# The database's login (#301): a restore uses the saved one for the saved
# database, and one Restore to a different target gives for any other.
_DATABASE_LOGIN = ("db_username", "db_password")


def _other_database(saved, app_cfg):
    """Whether a restore's database (host, port, name) isn't the saved one."""
    def where(cfg):
        return (cfg.get("db_host") or "", str(cfg.get("db_port") or 5432), cfg.get("db_name") or "")
    return where(saved) != where(app_cfg)


def _restore_target(dest_id, app_name, data):
    """(cfg, destination root, app connection, None) for a restore or its
    check, with the request's one-off override applied, or
    (None, None, None, error response)."""
    if not restore_supported(app_name):
        return None, None, None, (jsonify({"error": f"{app_name} does not support automated restore - see its page in the docs"}), 400)
    cfg = load_config()
    if app_name not in cfg["apps"]:
        return None, None, None, (jsonify({"error": f"{app_name} is not configured"}), 400)
    root, error = _destination_root_or_error(cfg, dest_id)
    if error:
        return None, None, None, error
    app_cfg = app_connection_config(cfg, app_name)

    # One-off target override for this restore only - never written back to
    # config.json. Lets you point a restore at a throwaway/test instance
    # without touching the app's configured connection in Settings.
    override = data.get("override")
    if override and not isinstance(override, dict):
        return None, None, None, (jsonify({"error": "override must be an object"}), 400)
    elsewhere = False
    if override:
        allowed = _restore_override_fields(app_name)
        app_cfg = dict(app_cfg)
        if needs_url(app_name) and override.get("url") and override["url"] != app_cfg.get("url"):
            # The saved key, login and passwords belong to the configured app:
            # never take them to another address. The override gives its own.
            elsewhere = True
            for field in _saved_secrets(app_name):
                app_cfg[field] = ""
            # Nor its database (#301): another app's is given with the override.
            for field in _DATABASE_FIELDS if (app_meta(app_name) or {}).get("postgres") else ():
                app_cfg[field] = False if field == "db_tls" else ""
            # Nor its folders: a restore writes there, and the app at the
            # saved URL may be running (#301's review: on PostgreSQL no lock
            # on its database file stops the write). The override gives them.
            for field in _folder_fields(app_name):
                app_cfg[field["name"]] = ""
            # Nor the Service Authentication headers to another scheme, host
            # or port (#225); a different path on the same one keeps them.
            if not same_origin(override["url"], app_cfg.get("url")):
                app_cfg["request_headers"] = []
        # A switch applies as given, off too: Require TLS off for another
        # database (#326's review). The Restore tab starts it at the saved value.
        switches = {f["name"] for f in (app_meta(app_name) or {}).get("extra_fields", []) if f.get("type") == "switch"}
        for field in allowed:
            value = override.get(field)
            if field in switches and isinstance(value, bool):
                app_cfg[field] = value
            elif value:
                app_cfg[field] = value
        if (app_meta(app_name) or {}).get("postgres"):
            other = _other_database(cfg["apps"][app_name], app_cfg)
            # The saved database certificate goes only to the saved host (#301).
            if other:
                app_cfg["db_trusted_cert"] = ""
            # And the saved login only to the saved database: for another, or
            # when this restore gives one, the login comes whole from the
            # override, never half of it from Settings.
            if other or any(override.get(field) for field in _DATABASE_LOGIN):
                for field in _DATABASE_LOGIN:
                    value = override.get(field)
                    app_cfg[field] = value if isinstance(value, str) else ""

    # Technitium's (#288): the card's key never restores, as the restore makes
    # its user an administrator. One given for this restore does, even at the
    # card's URL, where the card's key is still checked afterwards (_card_key).
    if (app_meta(app_name) or {}).get("restore_needs_own_key"):
        given = override.get("api_key") if override else None
        given = given.strip() if isinstance(given, str) else ""
        if not given or given == cfg["apps"][app_name].get("api_key"):
            label = (app_meta(app_name) or {}).get("key_label") or "API key"
            return None, None, None, (jsonify({"error": f"{app_name}: enter a one-off {label} under Restore to a "
                                                        "different target - the one in Settings never restores"}), 400)
    # Portainer's restore goes onto a new install, which has no key yet (#283).
    needs_key = key_required(app_name) and not (app_meta(app_name) or {}).get("restore_without_key")
    if elsewhere and needs_key and not app_cfg.get("api_key"):
        label = (app_meta(app_name) or {}).get("key_label") or "API key"
        return None, None, None, (jsonify({"error": f"{app_name}: enter the {label} for that URL - the saved one "
                                                    "only goes to the app's own URL"}), 400)
    # A required folder or password the card shows, which only goes to the
    # card's own URL: another needs its own (AdGuard Home's login and
    # folders, #294; not its folders for the API method). An optional folder
    # (Dispatcharr's Data folder) may be left out: the restore then says it
    # didn't write the files back.
    fields = (app_meta(app_name) or {}).get("extra_fields", [])
    missing = next((f for f in fields if elsewhere and f.get("required") and not app_cfg.get(f["name"])
                    and (f["name"].endswith("_dir") or f.get("type") == "password")
                    and field_shown(fields, f, app_cfg)), None)
    if missing:
        return None, None, None, (jsonify({"error": f"{app_name}: enter the {missing['label']} for that URL - "
                                                    "the saved one only goes to the app's own URL"}), 400)
    if (needs_url(app_name) and not app_cfg.get("url")) or (needs_key and not app_cfg.get("api_key")):
        return None, None, None, (jsonify({"error": f"{app_name} is not configured"}), 400)
    error = _restore_certificate(app_name, data, cfg["apps"][app_name], app_cfg)
    if error:
        return None, None, None, error
    missing = _missing_required_field(app_name, app_cfg)
    if missing:
        return None, None, None, (jsonify({"error": f"{app_name}: {missing} is not configured"}), 400)
    # Never another instance's folder (#292): the restore writes there.
    shared = shared_folder_error(cfg, app_name, app_cfg)
    if shared:
        return None, None, None, (jsonify({"error": shared}), 400)
    return cfg, root, app_cfg, None
