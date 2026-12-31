"""Settings: the config API, its validation, and the app and notification tests."""
import logging
import re
from urllib.parse import urlsplit

import requests
from flask import Blueprint, jsonify, request

from destinations import destination_util, proton_cli, s3_storage
from apps import cert_pin, postgres
from apps.http_headers import headers_for_app, refusal_hint, RequestHeadersError, validate_request_headers
from backups.backup import branded, build_app, humanize_error, notify
from core.config_store import acknowledge_encryption_notice, app_label, app_meta, APP_NAMES, CONFIG_LOCK, DEFAULT_APP, DEFAULT_INSTANCE, DEST_EDITABLE_FIELDS, DEST_NAMES, field_shown, folder_in_use, instance_ids, instance_type, key_required, load_config, MAX_EXTRA_INSTANCES, MULTI_INSTANCE_APPS, needs_url, next_run, save_config, valid_schedule
from webui import runs
from webui.body import json_object


bp = Blueprint("settings", __name__)
log = logging.getLogger("backuparr.webui")


# Fields an override in the restore request is allowed to replace for a given
# app - url/api_key plus whatever that app's own extra_fields declare (e.g.
# bazarr's basic-auth username/password), but not its web login or backup
# options. Never lets an override touch anything outside this set.
def _restore_override_fields(app_name):
    """What Restore to a different target can give for one restore. Never
    the app's web login or a backup option. The database's login (#301) is
    given for another database, as the saved one only goes to the saved
    database (backups._restore_target)."""
    meta = app_meta(app_name) or {}
    return ({"url", "api_key"} if needs_url(app_name) else set()) | {f["name"] for f in meta.get("extra_fields", [])
                                 if not f.get("login_only") and not f.get("option")}


_APP_SLUG = re.compile(r"[a-z0-9_]{1,64}")
MAX_LISTED_APPS = 100
# A hidden field without choices: set by a Test connection (Synology's 2FA device token).
MAX_HIDDEN_TEXT = 512
# A text or password setting: room for any URL, path, key or password.
MAX_TEXT = 4096


def text_error(value, label):
    """Why value can't be a text setting, or None (#226)."""
    if not isinstance(value, str):
        return f"{label} must be text"
    if len(value) > MAX_TEXT:
        return f"{label} must be at most {MAX_TEXT} characters"
    return None


def _valid_app_list(value):
    """An app_list field: [{"slug", "name"}] as a Test connection listed them."""
    return isinstance(value, list) and len(value) <= MAX_LISTED_APPS and all(
        isinstance(item, dict) and set(item) == {"slug", "name"} and isinstance(item["slug"], str)
        and _APP_SLUG.fullmatch(item["slug"]) and isinstance(item["name"], str) and len(item["name"]) <= 100
        for item in value)


def _extra_field_error(name, meta, app_data):
    """Why a typed extra field's value (#155) can't be saved, or None."""
    for field in meta.get("extra_fields", []):
        if field["name"] not in app_data or field.get("locked"):
            continue
        value, kind = app_data[field["name"]], field.get("type")
        if kind in ("text", "password") and text_error(value, field["name"]):
            return f"{name}: {text_error(value, field['name'])}"
        if kind == "switch" and not isinstance(value, bool):
            return f"{name}: {field['name']} must be true or false"
        if kind == "select" and value not in [choice["value"] for choice in field["choices"]]:
            return f"{name}: {field['name']} must be one of {', '.join(c['value'] for c in field['choices'])}"
        if kind == "hidden" and "choices" in field and value not in ("", *field["choices"]):
            return f"{name}: {field['name']} isn't a value Backuparr knows"
        if kind == "hidden" and "choices" not in field and not (isinstance(value, str) and len(value) <= MAX_HIDDEN_TEXT):
            return f"{name}: {field['name']} must be text of at most {MAX_HIDDEN_TEXT} characters"
        if kind == "app_list" and not _valid_app_list(value):
            return f"{name}: {field['name']} must be a list of apps (slug and name)"
    return None


def _missing_required_field(app_name, app_data):
    """Label of the first required extra field (e.g. Jellyfin's backups
    folder) left empty, or None. One the card hides (show_if: AdGuard Home's
    folders for its API method, #294) isn't required."""
    fields = (app_meta(app_name) or {}).get("extra_fields", [])
    return next((f["label"] for f in fields if f.get("required") and not app_data.get(f["name"])
                 and field_shown(fields, f, app_data)), None)

# -------------------------------------------------------------- config ----
@bp.get("/api/config")
def api_get_config():
    cfg = load_config()
    # The UI only needs to know a destination's OAuth token is there. Only the
    # connect and disconnect routes write it, so it never has to come back.
    for dest, remote in destination_util.OAUTH_REMOTES.items():
        cfg["destinations"][dest][remote.TOKEN_FIELD] = bool(cfg["destinations"][dest][remote.TOKEN_FIELD])
    cfg["destinations"]["proton"]["connected"] = proton_cli.connected()
    s3_cfg = cfg["destinations"]["s3"]
    s3_cfg["has_secret_access_key"] = bool(s3_cfg.pop("secret_access_key"))
    # For the Overview's warning; Save never sends it back.
    cfg["schedule_valid"] = valid_schedule(cfg.get("cron_schedule"))
    cfg["next_run"] = next_run(cfg.get("cron_schedule"))
    # Home Assistant's token is shown once, when it's made; not even its hash comes back.
    cfg.pop("ha_token_hash", None)
    return jsonify(cfg)


def _instances_after(data, cfg, unsaved=()):
    """The instance ids config.json will hold once `data`'s apps are applied:
    an extra instance is added by sending it, removed by sending null.
    `unsaved` adds well-formed ids the Settings form holds but hasn't saved
    yet, for a Test or discovery run before Save."""
    ids = instance_ids(cfg)
    for name, app_data in data.get("apps", {}).items():
        if app_data is None:
            ids = [i for i in ids if i != name]
        elif name not in ids:
            ids.append(name)
    return ids + [i for i in dict.fromkeys(unsaved) if instance_type(i) and i not in ids]


def _name_error(name, app_data, cfg):
    """Why a card's name, as it'd be saved, can't be used, or None."""
    display = app_data.get("name", cfg["apps"].get(name, {}).get("name", ""))
    if not isinstance(display, str) or not display.strip() or len(display) > 64:
        return f"{name}: a name of 1-64 characters is required"
    return None


def _validate_instances(data, cfg):
    for name, app_data in data.get("apps", {}).items():
        # instance_type() only accepts extra ids for MULTI_INSTANCE_APPS, so
        # "prowlarr-2" is an unknown app here.
        if not instance_type(name):
            return f"unknown app: {name}"
        if name in APP_NAMES:
            if app_data is None:
                return f"{name} can't be removed - disable it instead"
            if not isinstance(app_data, dict):
                return "apps must be an object of objects"
            if app_meta(name).get("named") and app_data.get("enabled"):
                error = _name_error(name, app_data, cfg)
                if error:
                    return error
            continue
        if app_data is None:
            if name not in cfg["apps"]:
                return f"unknown instance: {name}"
            continue
        if not isinstance(app_data, dict):
            return "apps must be an object of objects"
        if name not in cfg["apps"] and name in cfg["removed_instances"]:
            return f"{name} belonged to a removed instance whose backups are kept - add this one under another name"
        error = _name_error(name, app_data, cfg)
        if error:
            return error
    ids = _instances_after(data, cfg)
    for kind in MULTI_INSTANCE_APPS:
        if sum(1 for i in ids if instance_type(i) == kind and i != kind) > MAX_EXTRA_INSTANCES:
            return f"{app_meta(kind)['label']} can have at most {MAX_EXTRA_INSTANCES} extra instances"
    return None


# Plain text fields: of Settings itself, and of every app's card.
_TEXT_SETTINGS = ("notify_url", "bazarr_backup_dir")
_TEXT_APP_FIELDS = ("name", "url", "api_key", "username", "password")


def _url_error(value):
    """Why no request can be sent to value, or None."""
    if not value.startswith(("http://", "https://")):
        return "must start with http:// or https://"
    try:
        prepared = requests.Request("GET", value).prepare()
        urlsplit(prepared.url).hostname.encode("idna")  # as urllib3 does to connect: no empty or too long part
    except (requests.RequestException, ValueError):
        return "isn't valid: check its host and port"
    return None


def _retention_error(value, label):
    """Why value isn't a usable number of days, or None."""
    try:
        if isinstance(value, bool) or int(value) < 1:
            return f"{label} must be a positive number"
    except (TypeError, ValueError, OverflowError):
        return f"{label} must be a number"
    return None


def destination_field_error(name, dest_data):
    """Why a destination's editable text field (its folder, Google Drive's
    OAuth client) can't be saved, or None (#226)."""
    for field in sorted(DEST_EDITABLE_FIELDS[name] - {"enabled", "retention_days"}):
        if field in dest_data and text_error(dest_data[field], field):
            return f"{name}: {text_error(dest_data[field], field)}"
    return None


def _validate_config(data, cfg):
    if not isinstance(data, dict):
        return "expected a JSON object"
    for key in ("apps", "destinations"):
        if not isinstance(data.get(key, {}), dict):
            return f"{key} must be an object of objects"
    if not all(isinstance(entry, dict) for entry in data.get("destinations", {}).values()):
        return "destinations must be an object of objects"
    error = _validate_instances(data, cfg)
    if error:
        return error
    # Checked against the instances there will be, so a header can't be left
    # scoped to a removed one.
    headers = data.get("request_headers", cfg.get("request_headers", []))
    removed = {name for name, app_data in data.get("apps", {}).items() if app_data is None}
    for index, row in enumerate(headers if isinstance(headers, list) else [], 1):
        scope = row.get("apps") if isinstance(row, dict) else None
        gone = sorted(removed & set(scope)) if isinstance(scope, list) and all(isinstance(i, str) for i in scope) else []
        if gone:
            return f"Request header {index} is limited to {gone[0]}, which is being removed - change the apps it goes to first"
    try:
        validate_request_headers(headers, _instances_after(data, cfg))
    except RequestHeadersError as exc:
        return str(exc)
    if "retention_days" in data:
        error = _retention_error(data["retention_days"], "retention_days")
        if error:
            return error
    if "self_backup" in data and not isinstance(data["self_backup"], bool):
        return "self_backup must be true or false"
    for key in _TEXT_SETTINGS:
        if key in data and text_error(data[key], key):
            return text_error(data[key], key)
    # Checked when it changes, so one saved before this check doesn't stop
    # every other change being saved.
    notify_url = data.get("notify_url")
    if notify_url and notify_url != cfg.get("notify_url") and _url_error(notify_url):
        return f"The Notify URL {_url_error(notify_url)}"
    if "cron_schedule" in data:
        schedule = str(data["cron_schedule"])
        if len(schedule.split()) != 5:
            return "cron_schedule must be 5 space-separated fields (minute hour day month weekday)"
        if not valid_schedule(schedule):
            return "cron_schedule is not a valid cron expression"
    for name, app_data in data.get("apps", {}).items():
        if app_data is None:
            continue
        meta = app_meta(name)
        if "encrypt" in app_data and not isinstance(app_data["encrypt"], bool):
            return f"{name}: encrypt must be true or false"
        for field in _TEXT_APP_FIELDS:
            if field in app_data and text_error(app_data[field], field):
                return f"{name}: {text_error(app_data[field], field)}"
        # Every card comes with a save; only an enabled app's URL has to work,
        # and is checked when it changes, as the Notify URL.
        saved = cfg["apps"].get(name) or {}
        changed = app_data.get("url") != saved.get("url") or not saved.get("enabled")
        if needs_url(name) and app_data.get("enabled") and app_data.get("url") and changed and _url_error(app_data["url"]):
            return f"{name}: the URL {_url_error(app_data['url'])}"
        # TrueNAS revokes a key sent over plain HTTP (#293); its driver refuses one too.
        if (meta.get("https_only") and app_data.get("enabled") and app_data.get("url")
                and not app_data["url"].lower().startswith("https://")):
            return f"{name}: the URL must start with https:// - {meta['label']} revokes an API key sent over plain HTTP"
        error = _extra_field_error(name, meta, app_data)
        if error:
            return error
        if "trusted_cert" in app_data and not (meta.get("pins_certificate") and cert_pin.valid_trusted_cert(app_data["trusted_cert"])):
            return f"{name}: trusted_cert isn't a certificate Backuparr can trust here"
        if "db_trusted_cert" in app_data and not (meta.get("postgres") and cert_pin.valid_trusted_cert(app_data["db_trusted_cert"])):
            return f"{name}: db_trusted_cert isn't a certificate Backuparr can trust here"
        if needs_url(name) and app_data.get("enabled") and not app_data.get("url"):
            return f"{name}: a URL is required to enable it"
        if app_data.get("enabled") and key_required(name) and not app_data.get("api_key"):
            return f"{name}: {meta.get('key_label', 'an API key')} is required to enable it"
        missing = app_data.get("enabled") and _missing_required_field(name, app_data)
        if missing:
            return f"{name}: {missing} is required to enable it"
    for name, dest_data in data.get("destinations", {}).items():
        if name not in DEST_NAMES:
            return f"unknown destination: {name}"
        error = destination_field_error(name, dest_data)
        if error:
            return error
        if dest_data.get("retention_days") is not None:
            error = _retention_error(dest_data["retention_days"], f"{name}: retention_days")
            if error:
                return error
        if name == "gdrive" and dest_data.get("enabled") and not dest_data.get("client_id"):
            return "Google Drive: a Client ID is required to enable it (paste it in first, then Connect)"
        if name == "onedrive" and dest_data.get("enabled") and not cfg["destinations"]["onedrive"].get("token"):
            return "OneDrive: connect it first (paste a token from `rclone authorize onedrive`) before enabling"
        if name == "dropbox" and dest_data.get("enabled") and not cfg["destinations"]["dropbox"].get("token"):
            return "Dropbox: connect it first (paste a token from `rclone authorize dropbox`) before enabling"
        # Only when it's switched on: Proton can end the session at any time,
        # and that mustn't stop other settings from being saved.
        if (name == "proton" and dest_data.get("enabled") and not cfg["destinations"]["proton"]["enabled"]
                and not proton_cli.connected()):
            return "Proton Drive: connect it first (click Connect Proton Drive) before enabling"
        if name == "s3":
            if "enabled" in dest_data and not isinstance(dest_data["enabled"], bool):
                return "Cloud Storage: enabled must be true or false"
            merged = s3_storage.merge_settings(cfg["destinations"][name], dest_data)
            error = s3_storage.validation_error(merged, required=merged["enabled"])
            if error:
                return error
    return None


@bp.post("/api/config")
def api_set_config():
    data = request.get_json(force=True, silent=True)
    with CONFIG_LOCK:  # checked and changed against config.json as it is now
        cfg = load_config()
        error = _validate_config(data, cfg)
        if error:
            return jsonify({"error": error}), 400
        _apply_config(data, cfg)
        error = _shared_folder(data, cfg)
        if error:
            return jsonify({"error": error}), 400
        save_config(cfg)
    destination_util.sync(cfg)
    return jsonify({"ok": True})


def shared_folder_error(cfg, app_id, values):
    """Why an instance's mounted folder in values (its saved or tested
    settings) can't be used: another instance of the app uses it, or one
    holding it or inside it, and a restore writes there (#292). None when
    none does."""
    fields = (app_meta(app_id) or {}).get("extra_fields", [])
    folders = [f for f in fields if f["name"].endswith("_dir")]
    for field in folders:
        if not field_shown(fields, field, values):
            continue
        # Against each of the other instances' folders: AdGuard Home has two (#294).
        for theirs in folders:
            other = folder_in_use(cfg, app_id, theirs["name"], values.get(field["name"]), fields)
            if other:
                return (f"{app_id}: {values[field['name']]} is {app_label(other, cfg['apps'][other])}'s "
                        f"{theirs['label']} too - give each instance its own")
    return None


def _shared_folder(data, cfg):
    """shared_folder_error() for each app or instance a Settings save
    changes, on the settings as they'd be saved."""
    for name, incoming in (data.get("apps") or {}).items():
        if incoming is not None and name in cfg["apps"]:
            error = shared_folder_error(cfg, name, cfg["apps"][name])
            if error:
                return error
    return None


def _apply_config(data, cfg):
    """A validated Settings save's changes, made to cfg."""
    for key in ("retention_days", "cron_schedule", "notify_url", "bazarr_backup_dir", "request_headers", "self_backup"):
        if key in data:
            cfg[key] = data[key]
    for name, incoming in data.get("apps", {}).items():
        if incoming is None:
            cfg["apps"].pop(name, None)
            if name not in cfg["removed_instances"]:
                cfg["removed_instances"].append(name)
            continue
        extra = name not in APP_NAMES
        if extra and name not in cfg["apps"]:
            cfg["apps"][name] = dict(DEFAULT_INSTANCE)
        fields = set(DEFAULT_INSTANCE if extra or app_meta(name).get("named") else DEFAULT_APP) | {
            f["name"] for f in app_meta(name).get("extra_fields", []) if not f.get("locked") and not f.get("not_saved")}
        if app_meta(name).get("pins_certificate"):
            fields.add("trusted_cert")
        if app_meta(name).get("postgres"):
            fields.add("db_trusted_cert")
        cfg["apps"][name].update({k: v for k, v in incoming.items() if k in fields})
    for name in DEST_NAMES:
        if name in data.get("destinations", {}):
            incoming = data["destinations"][name]
            edits = {k: v for k, v in incoming.items() if k in DEST_EDITABLE_FIELDS[name]}
            dest = cfg["destinations"][name]
            if name == "s3":
                dest.update(s3_storage.merge_settings(dest, edits))
            else:
                dest.update(edits)
            days = dest.get("retention_days")
            dest["retention_days"] = None if days is None else int(days)


# The one-time "Backups are now encrypted" notice for an install that
# updated to 3.0 (#147). A new install never sees it. It waits while the
# first start's backup of Backuparr runs, then says if it was made (#162).
@bp.get("/api/encryption-notice")
def api_encryption_notice():
    cfg = load_config()
    return jsonify({"show": cfg.get("encryption_notice_acknowledged") is not True,
                    "self_backup_pending": runs.UPGRADE_SELF_BACKUP["running"],
                    "self_backup_made": cfg.get("upgrade_self_backup_made") is True})


@bp.post("/api/encryption-notice/acknowledge")
def api_encryption_notice_acknowledge():
    acknowledge_encryption_notice()
    return jsonify({"ok": True})


def _header_scope_ids(rows):
    """Every id request-header rows are scoped to, valid or not."""
    rows = rows if isinstance(rows, list) else []
    scopes = [row.get("apps") for row in rows if isinstance(row, dict)]
    return [i for scope in scopes if isinstance(scope, list) for i in scope if isinstance(i, str)]


@bp.post("/api/test/<app_name>")
def api_test(app_name):
    # Any well-formed id: an instance can be tested before it's saved.
    if not instance_type(app_name):
        return jsonify({"ok": False, "message": "unknown app"}), 404
    data = json_object()
    if needs_url(app_name) and not data.get("url"):
        return jsonify({"ok": False, "message": "URL is required"}), 400
    if key_required(app_name) and not data.get("api_key"):
        return jsonify({"ok": False, "message": f"{app_meta(app_name).get('key_label', 'API key')} is required"}), 400

    app_cfg = dict(DEFAULT_APP)
    app_cfg.update(data)
    try:
        cfg = load_config()
        headers = data["request_headers"] if "request_headers" in data else cfg.get("request_headers", [])
        validate_request_headers(headers, _instances_after({}, cfg, unsaved=_header_scope_ids(headers)))
    except RequestHeadersError as exc:
        return jsonify({"ok": False, "message": str(exc)}), 400
    app_cfg["request_headers"] = headers_for_app(headers, app_name)
    # Each instance's mounted folder is its own: a restore writes there (#292).
    error = shared_folder_error(cfg, app_name, data)
    if error:
        return jsonify({"ok": False, "message": error})
    instance = None
    try:
        instance = build_app(app_name, app_cfg)
        message = instance.test_connection()
        body = {"ok": True, "message": branded(message)}
        # What the test found for the card to show, e.g. Home Assistant's
        # install type and its apps (#155).
        if getattr(instance, "card_info", None):
            body["card"] = instance.card_info
        return jsonify(body)
    except Exception as exc:
        body = {"ok": False, "message": humanize_error(exc) + refusal_hint(instance, exc, headers)}
        if getattr(exc, "needs_login", False):
            body["needs_login"] = True  # the card shows its username and password
        if getattr(exc, "needs_database", False):
            body["needs_database"] = True  # the card shows its database settings (#301)
        if isinstance(exc, cert_pin.CertificateUntrusted):
            # The card shows it (and the one trusted until now) with Trust;
            # certificate_field: the setting Trust saves it to (the database's, #301).
            body.update(certificate=exc.certificate, trusted_certificate=exc.trusted, certificate_changed=exc.changed,
                        certificate_field=getattr(exc, "field", "trusted_cert"))
        return jsonify(body)


# Trust (#153): the certificate the app presents now must be the one Test
# connection showed. The card keeps it, and Save stores it as trusted_cert.
@bp.post("/api/trust-certificate/<app_name>")
def api_trust_certificate(app_name):
    meta = app_meta(app_name) if instance_type(app_name) else None
    data = json_object()
    if data.get("field") == "db_trusted_cert":
        return _trust_database_certificate(meta, data)
    if not meta or not meta.get("pins_certificate"):
        return jsonify({"error": "this app has no certificate to trust"}), 404
    url, sha256 = data.get("url"), data.get("sha256")
    if not isinstance(url, str) or not url.lower().startswith("https://") or not isinstance(sha256, str):
        return jsonify({"error": "an https URL and the certificate's SHA-256 fingerprint are required"}), 400
    try:
        presented = cert_pin.describe(cert_pin.fetch_certificate(url))
    except (OSError, ValueError) as exc:
        return jsonify({"error": f"couldn't read the certificate: {humanize_error(exc)}"}), 502
    if presented["sha256"] != sha256.lower():
        return jsonify({"error": "the certificate changed again since the test - test the connection again"}), 409
    return jsonify({"ok": True, "trusted_cert": {k: presented[k] for k in ("sha256", "subject", "not_after")}})


def _trust_database_certificate(meta, data):
    """Trust for an app's PostgreSQL database (#301): the certificate its
    host and port present now must be the one Test connection showed."""
    if not meta or not meta.get("postgres"):
        return jsonify({"error": "this app has no database certificate to trust"}), 404
    host, port, sha256 = data.get("host"), data.get("port") or postgres.DEFAULT_PORT, data.get("sha256")
    problem = postgres.settings_problem(host, port, "-", "-", "-")
    if problem or not isinstance(sha256, str):
        return jsonify({"error": problem or "the certificate's SHA-256 fingerprint is required"}), 400
    try:
        presented = cert_pin.describe(postgres.fetch_certificate(host, int(port)))
    except (OSError, ValueError, postgres.PostgresError) as exc:
        return jsonify({"error": f"couldn't read the certificate: {humanize_error(exc)}"}), 502
    if presented["sha256"] != sha256.lower():
        return jsonify({"error": "the certificate changed again since the test - test the connection again"}), 409
    return jsonify({"ok": True, "trusted_cert": {k: presented[k] for k in ("sha256", "subject", "not_after")}})


@bp.post("/api/test-notify")
def api_test_notify():
    data = json_object()
    notify_url = data.get("notify_url")
    if not notify_url:
        return jsonify({"ok": False, "message": "Notify URL is required"}), 400
    try:
        notify(notify_url, "Backuparr test notification - if you see this, your Notify URL is working.", raise_on_error=True)
        return jsonify({"ok": True, "message": "sent - check your notification target"})
    except Exception as exc:
        return jsonify({"ok": False, "message": humanize_error(exc)})
