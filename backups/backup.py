"""One backup run: for each enabled app or instance, its own backup is
made, checked to be whole (archive_check), encrypted with the install's key
when it's on for that app (archive_crypto) and checked to decrypt back,
then uploaded to every enabled destination (destinations/storage.py): Local
storage and the clouds through rclone, Proton Drive through Proton's CLI. Each
upload is recorded in the backup record (manifest) and each app's run in
its run log (runlog); retention then deletes each destination's old
backups, and a full run ends with Backuparr's own backup (self_backup).

Most apps are backed up over their HTTP API (Home Assistant over its
WebSocket API). A few need their folder mounted into this container:
Jellyfin's and LazyLibrarian's APIs can't download the backup they create,
so it's picked up from the mounted folder; Emby, Seerr, Vaultwarden,
Navidrome, SilverBullet and Bitwarden have no backup API, so their files are read from their mounted
folders, as is Custom folder's, for an app Backuparr doesn't know, as are the backups GitLab makes itself; and Plex's settings and server identity come from its mounted data
folder. LiteLLM has only its PostgreSQL database, which is dumped. Settings come from config_store, not environment variables.
"""
import json
import logging
import logging.handlers
import os
import re
import shutil
import socket
import tempfile
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import requests

from backups import app_copies, archive_check, archive_crypto, manifest, manifest_backfill, runlog, self_backup
from destinations import destination_util, storage
from apps.adguardhome import AdGuardHomeApp
from apps.audiobookshelf import AudiobookshelfApp
from apps.base import AppError, DAMAGED_ARCHIVE, DISK_ERRORS, url_host, where
from apps.bazarr import BazarrApp
from apps.bookshelf import BookshelfApp
from apps.customfolder import CustomFolderApp
from apps.emby import EmbyApp
from apps.gitlab import GitLabApp
from apps.homeassistant import HomeAssistantApp
from apps.http_headers import RequestHeadersError, app_connection_config, configure_app_headers, note_refusals, refusal_hint
from apps.dispatcharr import DispatcharrApp
from apps.mealie import MealieApp
from apps.navidrome import NavidromeApp
from apps.immich import ImmichApp
from apps.jellyfin import JellyfinApp
from apps.jellystat import JellystatApp
from apps.lazylibrarian import LazyLibrarianApp
from apps.lidarr import LidarrApp
from apps.litellm import LiteLLMApp
from apps.nzbget import NzbgetApp
from apps.opnsense import OpnsenseApp
from apps.pfsense import PfsenseApp
from apps.pihole import PiholeApp
from apps.plex import PlexApp
from apps.profilarr import ProfilarrApp
from apps.prowlarr import ProwlarrApp
from apps.radarr import RadarrApp
from apps.reactiveresume import ReactiveResumeApp
from apps.portainer import PortainerApp
from apps.technitium import TechnitiumApp
from apps.stirlingpdf import StirlingPdfApp
from apps.sabnzbd import SabnzbdApp
from apps.seerr import SeerrApp
from apps.servarr import UnsafeRedirectError, UnsendableError
from apps.silverbullet import SilverbulletApp
from apps.sonarr import SonarrApp
from apps.tautulli import TautulliApp
from apps.tdarr import TdarrApp
from apps.vaultwarden import VaultwardenApp
from apps.bitwarden import BitwardenApp
from apps.whisparr import WhisparrApp
from apps.unifi import UnifiApp
from apps.synology import SynologyApp
from apps.truenas import TrueNASApp
from apps.qnap import QnapApp
from apps.unraid import UnraidApp
from core.secrets_crypto import SecretsKeyError
from core.config_store import (ConfigError, app_label, app_meta, enabled_apps, enabled_destinations, encrypts, has_version, instance_type,
                               needs_url, restore_supported, retention_days, self_backup_on)
from webui.version import VERSION

LOG_DIR = os.environ.get("BACKUPARR_LOG_DIR", "/var/log/backuparr")
LOG_FILE = os.path.join(LOG_DIR, "backup.log")


def _log_level(value):
    """LOG_LEVEL as a logging level name: empty or unknown values mean INFO,
    so a blank field in a container template doesn't stop startup."""
    name = (value or "").strip().upper()
    return name if name in logging.getLevelNamesMapping() else "INFO"


log = logging.getLogger("backuparr")
_LOG_FORMAT = "%(asctime)s %(levelname)s %(message)s"


def configure_logging():
    """Logs to stdout at LOG_LEVEL, and Backuparr's own lines to LOG_FILE as
    well, so the web UI's status view can show past runs. Called once, at
    startup.

    Only Backuparr's own lines go below INFO: at DEBUG, urllib3 logs the
    address of each request, which can hold an app's API key."""
    level = logging.getLevelNamesMapping()[_log_level(os.environ.get("LOG_LEVEL"))]
    logging.basicConfig(level=max(level, logging.INFO), format=_LOG_FORMAT)
    log.setLevel(level)
    try:
        os.makedirs(os.path.dirname(LOG_FILE), exist_ok=True)
        handler = logging.handlers.RotatingFileHandler(LOG_FILE, maxBytes=1_000_000, backupCount=3)
    except OSError:
        log.warning("could not open %s for writing, file logging disabled", LOG_FILE)
        return
    handler.setFormatter(logging.Formatter(_LOG_FORMAT))
    log.addHandler(handler)


# Errors whose message was written for humans (and carries no URL or key).
_CLEAN_MESSAGE_ERRORS = (
    AppError,
    ConfigError,
    SecretsKeyError,
    destination_util.DestinationError,
    RequestHeadersError,
    UnsafeRedirectError,
    UnsendableError,
)

def _in_chain(exc, kind):
    """The first exception of class `kind` in exc's cause/context chain."""
    seen = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        if isinstance(exc, kind):
            return exc
        exc = exc.__cause__ or exc.__context__
    return None


def is_dns_failure(exc):
    """True when exc, or anything it was raised from, is a failed hostname
    lookup (requests wraps socket.gaierror in several layers)."""
    return _in_chain(exc, socket.gaierror) is not None


def dns_failure_message(url):
    """For a lookup that failed; names the host only (see apps.base.where)."""
    host = url_host(url)
    target = f"hostname '{host}'" if host else "the hostname in the URL"
    return f"couldn't resolve {target} - check the URL and that this container can look it up (same Docker network, or working DNS)"


def _http_status_message(status, where):
    if status in (401, 403):
        return f"{where} refused the API key (HTTP {status}) - check the API key"
    if status == 404:
        return f"{where} answered HTTP 404 - check the URL, including any base path (e.g. /sonarr)"
    if status == 429:
        return f"{where} is rate limiting requests (HTTP 429) - try again later"
    if status >= 500:
        return f"{where} had an internal error (HTTP {status}) - check that app's own logs"
    return f"{where} answered HTTP {status}"


def describe_failure(exc, url=None):
    """One readable, secret-free line for an operational failure the user
    can act on (unreachable app, wrong key, full disk, ...), or None for
    anything else - an unexpected error that deserves its full traceback.
    `url` is the app/destination the work was for; only its host is used."""
    at = where(url)
    if isinstance(exc, (requests.exceptions.MissingSchema, requests.exceptions.InvalidSchema, requests.exceptions.InvalidURL)):
        return "that doesn't look like a valid URL - it should start with http:// or https://"
    if isinstance(exc, storage.StorageError):
        return exc.detail
    if isinstance(exc, _CLEAN_MESSAGE_ERRORS):
        return str(exc)
    if isinstance(exc, (requests.exceptions.JSONDecodeError, json.JSONDecodeError)):
        return f"{at} didn't answer with API data - the URL probably points at something other than the app's API (check the URL and any base path)"
    if isinstance(exc, requests.exceptions.RequestException):
        if is_dns_failure(exc):
            return dns_failure_message(url)
        if isinstance(exc, requests.exceptions.SSLError):
            return f"TLS/SSL error talking to {at} - check http:// vs https:// and the app's certificate"
        if isinstance(exc, requests.exceptions.Timeout):
            return f"couldn't connect - timed out waiting for {at}; is the app overloaded, or a firewall dropping the traffic?"
        if isinstance(exc, requests.exceptions.ConnectionError):
            if _in_chain(exc, ConnectionRefusedError):
                return f"couldn't connect - connection refused by {at}; is the app running, and is the port right?"
            return "couldn't connect - check the URL and that it's reachable from this container"
        if isinstance(exc, requests.exceptions.HTTPError) and exc.response is not None:
            return _http_status_message(exc.response.status_code, at)
        return f"request to {at} failed ({type(exc).__name__})"
    if isinstance(exc, zipfile.BadZipFile):
        return "the backup file isn't a valid zip - it may be corrupt or incomplete"
    if isinstance(exc, DAMAGED_ARCHIVE):
        return "the backup file can't be read - it may be corrupt or incomplete"
    if isinstance(exc, OSError) and exc.errno in DISK_ERRORS:
        path = f" ({exc.filename})" if exc.filename else ""
        return f"{DISK_ERRORS[exc.errno]}{path}"
    if isinstance(exc, FileNotFoundError):
        return str(exc)
    return None


def _without_app_prefix(message, app):
    """Driver errors start with "<app>: ", which the caller's own
    "<app>: ..." label would repeat. An instance's driver says its app type
    ("radarr: ...") under a "radarr-4k: " label."""
    if app:
        for name in (app, instance_type(app)):
            if name and message.startswith(f"{name}: "):
                return message[len(name) + 2:]
    return message


def branded(message, app_cfg=None):
    """A message that opens with an app or instance id, log-style
    ("opnsense: ...", "pfsense 2.7.2 reachable", "radarr-4k restore
    uploaded"), opening with the name its card shows instead, for the web UI:
    "OPNsense: ...", "pfSense 2.7.2 reachable", "Radarr (4K) restore
    uploaded" (#191). app_cfg gives an instance its own name."""
    first, space, rest = message.partition(" ")
    name = first.removesuffix(":")
    if not space or not instance_type(name):
        return message
    return f"{app_label(name, app_cfg)}{first[len(name):]} {rest}"


def humanize_error(exc, url=None, app=None):
    """The describe_failure() line, or str(exc) for anything it doesn't know.
    Pass `app` when the result goes after an "<app>: " label. An app's id
    left at the start becomes its name, as the web UI shows it (#191)."""
    return branded(_without_app_prefix(describe_failure(exc, url) or str(exc), app))


def run_problem(exc):
    """The describe_failure() line for what stops a run, not one app's backup.
    An error it doesn't know is only named: its own text could hold anything,
    and this goes to the notification and Home Assistant. The log has it."""
    return describe_failure(exc) or f"unexpected error ({getattr(exc, 'strerror', None) or type(exc).__name__}) - see Backuparr's log"


def log_failure(logger, summary, exc, url=None, app=None, hint=""):
    """Logs a failure as one readable ERROR line when describe_failure()
    recognises it, otherwise with the full traceback - unexpected errors
    are bugs, and a bug report needs the stack."""
    message = describe_failure(exc, url)
    if message is None:
        logger.error("%s", summary, exc_info=exc)
    else:
        logger.error("%s - %s%s", summary, _without_app_prefix(message, app), hint)


def build_app(name, app_cfg):
    """`name` is an app or an instance id - radarr-4k builds a Radarr."""
    if not needs_url(name):  # nothing to send headers to
        return _build_app(instance_type(name), app_cfg)
    return note_refusals(configure_app_headers(_build_app(instance_type(name), app_cfg),
                                               app_cfg.get("request_headers", [])))


# Every app type's driver. Each takes (url, api_key, **extra fields) - the
# extra fields being its APP_META extra_fields - or, for an app with
# no_api_key, (url, **extra fields). One with no_url (Custom folder, #338) takes
# its extra fields, and whether its backups are encrypted, for the room they need.
DRIVERS = {
    "radarr": RadarrApp,
    "sonarr": SonarrApp,
    "lidarr": LidarrApp,
    "whisparr": WhisparrApp,
    "prowlarr": ProwlarrApp,
    "profilarr": ProfilarrApp,
    "bazarr": BazarrApp,
    "tdarr": TdarrApp,
    "sabnzbd": SabnzbdApp,
    "nzbget": NzbgetApp,
    "tautulli": TautulliApp,
    "jellyfin": JellyfinApp,
    "emby": EmbyApp,
    "plex": PlexApp,
    "seerr": SeerrApp,
    "lazylibrarian": LazyLibrarianApp,
    "pihole": PiholeApp,
    "bitwarden": BitwardenApp,
    "vaultwarden": VaultwardenApp,
    "opnsense": OpnsenseApp,
    "pfsense": PfsenseApp,
    "immich": ImmichApp,
    "homeassistant": HomeAssistantApp,
    "unifi": UnifiApp,
    "unraid": UnraidApp,
    "synology": SynologyApp,
    "qnap": QnapApp,
    "bookshelf": BookshelfApp,
    "dispatcharr": DispatcharrApp,
    "gitlab": GitLabApp,
    "reactiveresume": ReactiveResumeApp,
    "mealie": MealieApp,
    "stirlingpdf": StirlingPdfApp,
    "portainer": PortainerApp,
    "truenas": TrueNASApp,
    "adguardhome": AdGuardHomeApp,
    "technitium": TechnitiumApp,
    "audiobookshelf": AudiobookshelfApp,
    "navidrome": NavidromeApp,
    "jellystat": JellystatApp,
    "litellm": LiteLLMApp,
    "silverbullet": SilverbulletApp,
    "customfolder": CustomFolderApp,
}


def _field_value(value):
    return value if isinstance(value, bool) else value or None


def _build_app(name, app_cfg):
    meta = app_meta(name)
    if name not in DRIVERS or meta is None:
        raise ValueError(f"Unknown app: {name}")
    # An unset field is None; a switch that's off stays False (#155).
    extras = {field["name"]: _field_value(app_cfg.get(field["name"]))
              for field in meta["extra_fields"] if not field.get("locked")}
    if meta.get("pins_certificate"):
        extras["trusted_cert"] = app_cfg.get("trusted_cert") or None
    if meta.get("postgres"):
        extras["db_trusted_cert"] = app_cfg.get("db_trusted_cert") or None
    if meta.get("no_url"):
        return DRIVERS[name](**extras, encrypted=app_cfg.get("encrypt", True) is not False)
    if meta.get("no_api_key"):
        return DRIVERS[name](app_cfg["url"], **extras)
    return DRIVERS[name](app_cfg["url"], app_cfg.get("api_key", ""), **extras)


# Portainer's backup made with its backup password ends .tar.gz.encrypted (#283).
_DOUBLE_SUFFIX = re.compile(r"\.(?:tar|sql)\.(?:gz|bz2|xz|zst)(?:\.encrypted)?$")


def archive_suffix(path):
    """.zip for a real zip; an app's own non-zip archive (e.g. Profilarr's
    .tar.gz, Immich's .sql.gz) keeps its extension rather than being renamed
    to .zip."""
    if zipfile.is_zipfile(path):
        return ".zip"
    name = Path(path).name
    match = _DOUBLE_SUFFIX.search(name)
    return match.group(0) if match else Path(name).suffix or ".bin"


def zip_dir(src_dir, zip_path):
    # zlib's default level: 9 is far slower on multi-GB databases for a few
    # percent less size.
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for root, _dirs, files in os.walk(src_dir):
            for name in files:
                full = os.path.join(root, name)
                zf.write(full, os.path.relpath(full, src_dir))


# Discord/Slack/Telegram/Gotify each need their own JSON envelope, not
# the plain-text body the fallback sends (ntfy.sh's native shape).
# Matched by URL shape so notify_url alone still configures everything.
_DISCORD_WEBHOOK_RE = re.compile(r"discord(?:app)?\.com/api/webhooks/")
_SLACK_WEBHOOK_RE = re.compile(r"hooks\.slack\.com/services/")
_TELEGRAM_RE = re.compile(r"api\.telegram\.org/bot")


def _is_gotify_url(url):
    # Gotify is self-hosted, so match by shape: /message path + ?token=.
    try:
        parsed = urlparse(url)
    except ValueError:  # not a URL: sending to it says so
        return False
    return parsed.path.rstrip("/").endswith("/message") and "token" in parse_qs(parsed.query)


def _characters(text):
    """How long Discord and Telegram find a text: an emoji can count twice."""
    return len(text.encode("utf-16-le")) // 2


def _bytes(text):
    return len(text.encode("utf-8"))


def _fit(message, limit, size):
    """message cut to what a service takes: whole lines, then how many are
    missing. A line that would take over half of it is cut itself."""
    if size(message) <= limit:
        return message
    lines = [line if size(line) <= limit // 2 else _cut(line, limit // 2, size) for line in message.split("\n")]
    for shown in range(len(lines), 0, -1):
        more = [f"...and {len(lines) - shown} more - see Run & Status"] if shown < len(lines) else []
        text = "\n".join([*lines[:shown], *more])
        if size(text) <= limit:
            break
    return text


def _cut(line, limit, size):
    while size(line) > limit - 3:
        line = line[:-max(1, (size(line) - limit) // 4)]
    return line + "..."


def notify(notify_url, message, raise_on_error=False):
    if not notify_url:
        return
    # A file name that isn't UTF-8 can be in an error's text.
    message = message.encode("utf-8", "replace").decode("utf-8")
    try:
        if _DISCORD_WEBHOOK_RE.search(notify_url):
            res = requests.post(notify_url, json={"content": _fit(message, 2000, _characters)}, timeout=10)
        elif _TELEGRAM_RE.search(notify_url):
            # Its chat_id stays in notify_url's own query string.
            res = requests.post(notify_url, json={"text": _fit(message, 4096, _characters)}, timeout=10)
        elif _SLACK_WEBHOOK_RE.search(notify_url):
            res = requests.post(notify_url, json={"text": message}, timeout=10)
        elif _is_gotify_url(notify_url):
            res = requests.post(notify_url, json={"title": "Backuparr", "message": message}, timeout=10)
        else:  # ntfy makes a file of a longer one, and any URL can be an ntfy
            res = requests.post(notify_url, data=_fit(message, 4096, _bytes).encode("utf-8"), timeout=10)
        res.raise_for_status()
    except (requests.RequestException, ValueError):  # a ValueError: a host name with an empty or too long part
        if raise_on_error:
            raise
        log.warning("notify: failed to reach NOTIFY_URL")


def format_run_message(ok, failed):
    """One line per app (✅/❌), with a header reflecting overall status. What
    failed comes first: a service that takes no more cuts the end."""
    header = "🎉 Backuparr completed successfully" if not failed else "⚠️ Backuparr completed with errors"
    lines = [header, ""]
    lines += [f"❌ {item}" for item in failed]
    lines += [f"✅ {name}" for name in ok]
    return "\n".join(lines)


def retention_now(timestamp):
    """The time a run's retention measures backups' age from: the end of the
    minute the run started, from its timestamp. A scheduled run starts some
    seconds into its minute - the scheduler looks every 20 s - so measured
    from when retention runs, a quick run could leave the backup from the
    same slot days ago, started a few seconds later in its minute, for one
    more run. From the minute, a daily run with 7 days keeps 7, always."""
    return datetime.strptime(timestamp, "%Y%m%d_%H%M%S").replace(second=0) + timedelta(minutes=1)


def apply_retention(root, retention_days, now=None, only=None, dest_id=None):
    """Deletes each app's backups older than retention_days from one
    destination, always keeping its newest - so an app that keeps failing,
    or was switched off (or an instance that was removed), still has its
    last good backup. Only Backuparr's own <app>/<app>_<timestamp> archives
    are touched, <app> being an app or instance id; age comes from the
    timestamp in the name, written in this container's local time. only,
    if given, limits it to that one app or instance's backups.

    dest_id, if given, is the destination's id: the manifest follows what the
    destination holds, once retention has deleted from it."""
    cutoff = (now or datetime.now()) - timedelta(days=int(retention_days))
    try:
        destination_util.wait_for_storage(dest_id, root)
        entries = destination_util.list_backups(root)
    except (storage.StorageError, destination_util.DestinationError) as exc:
        log.warning("retention: couldn't list %s, nothing removed: %s", root, exc.detail)
        return
    per_app = {}
    present = set()
    for entry in entries:
        app, sep, name = entry.get("Path", "").partition("/")
        if entry.get("IsDir") or not sep or not destination_util.is_backup_folder(app) or not destination_util.is_backup_name(app, name):
            continue
        present.add(manifest.key(app, name))
        if only is not None and app != only:
            continue
        per_app.setdefault(app, []).append(name)
    expired = {}  # its path: (app, name)
    for app, names in per_app.items():
        names.sort()  # The timestamp makes name order oldest-first.
        for name in names[:-1]:
            try:
                stamp = datetime.strptime(name[len(app) + 1:len(app) + 16], "%Y%m%d_%H%M%S")
            except ValueError:
                continue  # Not a real date, so not a name Backuparr wrote.
            if stamp >= cutoff:
                break
            expired[f"{root}/{app}/{name}"] = (app, name)
    for path, error in storage.delete_files(list(expired)):
        if error:
            log.warning("retention: couldn't remove %s/%s: %s", *expired[path], error.detail)
        else:
            log.info("retention: removed %s/%s", *expired[path])
            present.discard(manifest.key(*expired[path]))
    if dest_id is not None:
        # One write for everything it deleted or didn't find (#231); a run
        # stopped before it leaves entries the next listing puts right.
        manifest.reconcile(dest_id, present)


CANCELLED = "run cancelled"  # in a run's failed list


class RunCancelled(Exception):
    pass


def _utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _app_version(app, name, url):
    """The app's version for the manifest, or None - logged - when the app
    can't say. A backup that worked isn't failed over it."""
    try:
        return manifest.normalise_version(instance_type(name), app.app_version())
    except Exception as exc:
        log.warning("%s: couldn't read its version for the backup record: %s", name, humanize_error(exc, url, app=name))
        return None


def _made_copy(app):
    """The copy of this backup the app keeps, as its driver noted it
    (apps.base.note_copy), or None."""
    copy = getattr(app, "made_copy", None)
    return copy if isinstance(copy, dict) and copy.get("name") else None


def _made_details(app):
    """What the driver found in this backup for the Restore tab to say
    before a restore (its made_details), or None."""
    details = getattr(app, "made_details", None)
    return details if isinstance(details, dict) and details else None


def encrypt_archive(name, archive_path):
    """Encrypts a checked archive with the install's key (#147), checks the
    encrypted file decrypts back to it, and removes the plain one. Returns
    the encrypted file's path and its SHA-256."""
    log.info("%s: encrypting the backup...", name)
    encrypted_path = archive_crypto.encrypted_name(archive_path)
    plain_sha256 = archive_crypto.encrypt_file(archive_path, encrypted_path)
    try:
        sha256 = archive_crypto.check_file(encrypted_path, plain_sha256)
    except BaseException:
        os.remove(encrypted_path)
        raise
    os.remove(archive_path)
    return encrypted_path, sha256


def run_backup(cfg, on_progress=None, should_cancel=None, only=None):
    """Run one backup pass for every enabled app instance, uploading to
    every enabled destination. Returns (ok, failed) - failed entries are
    "<instance id>: <message>" strings.

    only, if given, is one enabled app or instance id: back up just that
    one, and apply retention to its backups alone. "backuparr" backs up
    Backuparr's own configuration alone (#165); a full run backs it up
    last, after the apps, while self_backup is on.

    on_progress(index, total, name), if given, is called right before each
    app starts - lets a caller (e.g. the web UI) show "app N of M".

    should_cancel(), if given, is polled between apps and between
    destination uploads - a blocking API call or upload already in flight
    still runs to completion, so cancelling stops the run at the next
    safe point rather than instantly. Cancelled after an upload worked, the
    backup is still recorded for the destinations it reached, and the app's
    copy deleted (#304); the run still counts as cancelled.

    The copy an app keeps of the backup it made is deleted only once
    Backuparr's own backup is confirmed good: checked, and on at least one
    destination. Otherwise one copy stays in the app (app_copies)."""

    def check_cancel():
        if should_cancel and should_cancel():
            raise RunCancelled()

    backs_up_self = self_backup_on(cfg) and only in (None, self_backup.FOLDER)
    apps = enabled_apps(cfg)
    if only == self_backup.FOLDER:
        if not backs_up_self:
            log.error("Backuparr's own backup is turned off - nothing to do")
            return [], ["backuparr: its own backup is turned off in Settings"]
        apps = []
    elif only is not None:
        if only not in apps:
            log.error("%s is not enabled - nothing to do", only)
            return [], [f"{only}: not enabled in config"]
        apps = [only]
    if not apps and not backs_up_self:
        log.error("No apps enabled - nothing to do")
        return [], ["no apps enabled in config"]
    total = len(apps) + backs_up_self

    destinations = enabled_destinations(cfg)
    if not destinations:
        log.error("No destinations enabled - nothing to do")
        return [], ["no destinations enabled in config"]

    destination_util.sync(cfg)
    # A copy kept for an app that's off or gone is never deleted now (#304).
    app_copies.let_go_of(set(enabled_apps(cfg)), lambda app_id: app_label(app_id, cfg.get("apps", {}).get(app_id)))

    dest_roots = {}
    failed = []
    for dest_id in destinations:
        try:
            dest_roots[dest_id] = destination_util.remote_root(dest_id, cfg["destinations"][dest_id]).rstrip("/")
        except (destination_util.DestinationError, OSError) as exc:
            message = humanize_error(exc)
            log.error("destination %s: %s", dest_id, message)
            failed.append(f"destination {dest_id}: {message}")

    if not dest_roots:
        return [], failed

    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")

    ok = []
    run_tmp = None
    cancelled = False

    try:
        run_tmp = tempfile.mkdtemp(prefix="backuparr-run-")
        for i, name in enumerate(apps, start=1):
            check_cancel()
            if on_progress:
                on_progress(i, total, name)
            log.info("=== %s ===", name)
            app_cfg = app_connection_config(cfg, name)

            work_dir = os.path.join(run_tmp, name)
            archive_path = None
            # This app's run log: None for a destination its upload never reached.
            run = {"id": f"{name}_{timestamp}", "app": name, "started": _utc_now(), "finished": None, "file": None,
                   "ok": False, "error": None, "app_version": None, "destinations": {d: None for d in dest_roots}}
            capture = runlog.Capture().start()

            app = None
            # The app's copy (#304): deleted once this backup is confirmed
            # good, else one copy stays in the app (app_copies).
            checked = confirmed = False
            try:
                os.makedirs(work_dir, exist_ok=True)
                app = build_app(name, app_cfg)
                result = app.backup(work_dir)
                result_path = Path(result)
                # A folder is zipped here; a file is the app's own archive.
                own_file = not result_path.is_dir()

                if not own_file:
                    archive_name = f"{name}_{timestamp}.zip"
                    archive_path = os.path.join(run_tmp, archive_name)
                    zip_dir(result_path, archive_path)
                else:
                    # The app's own archive - move it, keeping its format.
                    archive_name = f"{name}_{timestamp}{archive_suffix(result_path)}"
                    archive_path = os.path.join(run_tmp, archive_name)
                    shutil.move(result_path, archive_path)
                run["file"] = archive_name

                # A backup that fails is never uploaded; retention keeps the
                # app's newest, so its last good backup stays.
                log.info("%s: checking the backup...", name)
                archive_check.check(name, archive_path, own_file=own_file)
                metadata = manifest_backfill.read_metadata(instance_type(name), archive_path)
                postgresql = not own_file and archive_check.holds_postgresql(archive_path)
                # A backup is only restored with its app's version (#386):
                # the archive's, when the app can't say.
                app_version = run["app_version"] = None if not has_version(name) else (
                    _app_version(app, name, app_cfg.get("url")) or manifest.normalise_version(
                        instance_type(name), manifest_backfill.read_version(instance_type(name), archive_path)))
                if not app_version and postgresql:
                    raise AppError(f"{name}: couldn't read {app_label(name, app_cfg)}'s version, and a PostgreSQL "
                                   "backup is only restored with it, so this one isn't uploaded: the next run "
                                   "tries again.")
                if not app_version and has_version(name) and restore_supported(name):
                    log.warning("%s: couldn't read %s's version, so this backup can't be restored from the web UI",
                                name, app_label(name, app_cfg))
                encrypted = encrypts(cfg, name)
                if encrypted:
                    # The check reads the whole encrypted file, so it gives its SHA-256 too.
                    archive_path, sha256 = encrypt_archive(name, archive_path)
                    archive_name = run["file"] = os.path.basename(archive_path)
                else:
                    sha256 = manifest.file_sha256(archive_path)
                size = os.path.getsize(archive_path)
                checked = True
                uploaded = []
                dest_failures = []
                recorded = False
                unrecorded = None  # why this backup can't be restored, though it's uploaded
                stopped = False
                for dest_id, root in dest_roots.items():
                    try:
                        check_cancel()
                    except RunCancelled:
                        # Recorded first, with any copy in the app deleted,
                        # if an upload already worked (#304).
                        stopped = True
                        break
                    remote_dest = f"{root}/{name}/{archive_name}"
                    log.info("%s: uploading to %s...", name, dest_id)
                    try:
                        destination_util.wait_for_storage(dest_id, root)
                        storage.copyto(archive_path, remote_dest)
                        log.info("%s: uploaded -> %s (%d bytes)", name, remote_dest, size)
                        uploaded.append(dest_id)
                        run["destinations"][dest_id] = {"ok": True, "error": None}
                    except (storage.StorageError, destination_util.DestinationError) as exc:
                        detail = exc.detail
                        log.error("%s: upload to %s failed: %s", name, dest_id, detail)
                        dest_failures.append(f"{dest_id}: {detail}")
                        run["destinations"][dest_id] = {"ok": False, "error": detail}
                        continue
                    try:
                        # At once: without its record it's never restored (#386),
                        # and Backuparr could be stopped during the next upload.
                        manifest.record(name, archive_name, uploaded, app_version=app_version, sha256=sha256,
                                        size=size, backuparr_version=VERSION, encrypted=encrypted,
                                        metadata=metadata, postgresql=postgresql, details=_made_details(app))
                        recorded = True
                    except OSError as exc:
                        # The backup itself is uploaded; only its record is missing.
                        log.warning("%s: couldn't write the backup record: %s", name, exc.strerror or type(exc).__name__)
                        if restore_supported(name):
                            unrecorded = f"uploaded, but the record its restore needs couldn't be saved: {humanize_error(exc)}"

                if uploaded:
                    if recorded:  # for one destination is enough
                        unrecorded = None
                    if not unrecorded:
                        confirmed = True
                        app_copies.confirmed(app, name, app_label(name, app_cfg), _made_copy(app),
                                             lambda exc: humanize_error(exc, app_cfg.get("url"), app=name))
                if dest_failures or unrecorded:
                    run["error"] = "; ".join(filter(None, [dest_failures and f"failed on {'; '.join(dest_failures)}", unrecorded]))
                    failed.append(f"{name}: {run['error']}")
                if stopped:
                    raise RunCancelled()
                if not run["error"]:
                    run["ok"] = True
                    ok.append(name)
            except RunCancelled:
                run["error"] = "; ".join(filter(None, ["the run was cancelled", run["error"]]))
                raise
            except Exception as exc:
                hint = refusal_hint(app, exc, cfg.get("request_headers"))
                log_failure(log, f"{name}: backup failed", exc, app_cfg.get("url"), app=name, hint=hint)
                run["error"] = humanize_error(exc, app_cfg.get("url"), app=name) + hint
                failed.append(f"{name}: {run['error']}")
            finally:
                if app is not None and not confirmed:
                    app_copies.failed(app, name, app_label(name, app_cfg), _made_copy(app), checked,
                                      lambda exc: humanize_error(exc, app_cfg.get("url"), app=name))
                capture.stop()
                run["finished"] = _utc_now()
                run["lines"] = capture.result()
                runlog.save(run)
                shutil.rmtree(work_dir, ignore_errors=True)
                if archive_path and os.path.exists(archive_path):
                    os.remove(archive_path)
    except RunCancelled:
        cancelled = True
        log.warning("backup run cancelled")
    except Exception as exc:  # not one app's failure: the run can't go on
        exc.run_results = (ok, failed)  # what was done before it still counts
        raise
    finally:
        if run_tmp:
            shutil.rmtree(run_tmp, ignore_errors=True)

    if cancelled:
        failed.append(CANCELLED)
        return ok, failed

    try:
        keep = {dest_id: retention_days(cfg, dest_id) for dest_id in dest_roots}
        log.info("Applying retention: %s", ", ".join(f"{dest_id} {days}d" for dest_id, days in keep.items()))
        since = retention_now(timestamp)
        for dest_id, root in dest_roots.items():
            apply_retention(root, keep[dest_id], now=since, only=only, dest_id=dest_id)
        # A run's log stays while any destination still keeps its backup.
        runlog.prune(max(keep.values()), now=since)
        # The record of a backup that isn't on any stays as long as the
        # longest of all of them would keep it, on or off, in case that one's
        # disk comes back (#386).
        manifest.prune(max(retention_days(cfg, dest_id) for dest_id in {*cfg["destinations"], *keep}), now=since)
    except Exception as exc:  # the backups are made: Backuparr's own comes next all the same
        log_failure(log, "old backups couldn't be removed", exc)
        failed.append(f"old backups couldn't be removed: {run_problem(exc)}")

    # Last, so its manifest and run logs include this run. A single app's run
    # leaves Backuparr's backup as it was.
    if backs_up_self:
        _self_backup_step(dest_roots, timestamp, ok, failed, on_progress, total)

    return ok, failed


def _self_backup_step(dest_roots, timestamp, ok, failed, on_progress=None, total=None):
    """Backuparr's own backup, the last step of a run (#110), reported like
    an app's (#165)."""
    if on_progress:
        on_progress(total, total, self_backup.FOLDER)
    problem = self_backup.run(dest_roots, timestamp)
    if problem:
        failed.append(f"{self_backup.FOLDER}: {problem}")
    else:
        ok.append(self_backup.FOLDER)
