"""Persistent config for Backuparr - a single JSON file on a volume,
shared by backup.py and the web UI."""
import contextlib
import copy
import json
import logging
import os
import re
import threading
from datetime import datetime

from croniter import croniter, CroniterBadDateError

from core import atomic_file, secrets_crypto
from destinations import s3_storage
from apps.http_headers import RequestHeadersError, validate_request_headers

log = logging.getLogger("backuparr.config_store")

CONFIG_PATH = os.environ.get("BACKUPARR_CONFIG", "/config/backuparr/config.json")

# A change to config.json is load, change, save. They run one at a time, so
# two at once - a Settings save while the first start's backup of Backuparr
# records itself, say - can't undo each other: change it with
# editing_config(), which holds this lock, and save_config() takes it too.
CONFIG_LOCK = threading.RLock()


class ConfigError(RuntimeError):
    """config.json exists but can't be used (hand-edited into invalid JSON,
    truncated by a full disk, ...). The message says what to do about it."""


APP_NAMES = ["radarr", "sonarr", "lidarr", "whisparr", "prowlarr", "profilarr", "bazarr", "tdarr", "sabnzbd", "nzbget", "tautulli", "jellyfin", "emby", "plex", "seerr", "lazylibrarian", "pihole", "vaultwarden", "opnsense", "pfsense", "immich", "homeassistant", "unifi", "unraid", "bitwarden", "synology", "qnap", "bookshelf", "dispatcharr", "gitlab", "reactiveresume", "mealie", "stirlingpdf", "portainer", "truenas", "adguardhome", "technitium", "audiobookshelf", "navidrome", "jellystat", "litellm", "silverbullet", "customfolder"]

# encrypt: whether its backups are encrypted (#147) - on unless turned off,
# and ignored for an app whose APP_META sets always_encrypted.
DEFAULT_APP = {"enabled": False, "url": "", "api_key": "", "username": "", "password": "", "encrypt": True}

# Apps that can run more than once - e.g. a 4K Radarr beside the HD one. The
# first instance keeps the bare app id, so its config, remote folder and
# archive names never change; each extra one is "<app>-<suffix>" (radarr-4k),
# an id fixed when it's added because it names the instance's backup folder.
# Only its display name can change later.
MULTI_INSTANCE_APPS = ("radarr", "sonarr", "lidarr", "whisparr", "bookshelf", "pihole", "opnsense", "pfsense", "immich", "homeassistant", "unifi", "unraid", "synology", "qnap", "dispatcharr", "reactiveresume", "mealie", "stirlingpdf", "portainer", "truenas", "adguardhome", "technitium", "audiobookshelf", "jellystat", "litellm", "customfolder")
MAX_EXTRA_INSTANCES = 10
_EXTRA_INSTANCE_ID = re.compile(rf"({'|'.join(MULTI_INSTANCE_APPS)})-([a-z0-9]+(?:-[a-z0-9]+)*)")
_MAX_INSTANCE_ID_LENGTH = 40
# Apps Prowlarr discovery can fill in: its Applications, then its download
# clients. Each one's Prowlarr implementation, lowercased, is its app id.
DISCOVERABLE_APPS = ("radarr", "sonarr", "lidarr", "whisparr", "lazylibrarian", "sabnzbd", "nzbget")
# An extra instance also has a display name, e.g. "Radarr 4K".
DEFAULT_INSTANCE = {**DEFAULT_APP, "name": ""}

# Radarr, Sonarr, Lidarr, Whisparr, Prowlarr and Bookshelf: their own login, only for
# downloading backups when Authentication Required is Enabled (apps/servarr.py).
# "login_only" fields stay hidden on the card until a test finds a login, or
# once they hold a value, and aren't asked for by the Restore tab.
SERVARR_LOGIN_FIELDS = [
    {"name": "username", "label": "Username", "type": "text", "login_only": True,
     "help": "the app's own login"},
    {"name": "password", "label": "Password", "type": "password", "login_only": True,
     "help": "the app's own login"},
]
# The settings of the database an app keeps its data in, when that's
# PostgreSQL (#301, apps/postgres.py). "database" fields stay hidden on the
# card until a Test connection finds the app uses PostgreSQL, its
# reveals_database switch is on, or once they hold a value. The login
# ("database_login") is the app's own, used by its backups and restores;
# Restore to a different target gives one for another database, never
# saved.
def postgres_fields(main_database, name_help="the app's main database, not its log database"):
    return [
        {"name": "db_host", "label": "Database host", "type": "text", "database": True, "placeholder": "postgres",
         "help": "PostgreSQL's host name or address"},
        {"name": "db_port", "label": "Database port", "type": "text", "database": True, "placeholder": "5432"},
        {"name": "db_name", "label": "Database name", "type": "text", "database": True, "placeholder": main_database,
         "help": name_help},
        {"name": "db_username", "label": "Database username", "type": "text", "database": True, "database_login": True,
         "help": "the app's own login, which owns its tables"},
        {"name": "db_password", "label": "Database password", "type": "password", "database": True,
         "database_login": True},
        {"name": "db_tls", "label": "Require TLS", "type": "switch", "default": False, "database": True,
         "help": "off: used if PostgreSQL offers it, without checking its certificate"},
    ]


def only_postgres_fields(main_database, name_help):
    """postgres_fields() of an app that keeps its data nowhere else (LiteLLM,
    #385): always shown, and required, all but the port and Require TLS."""
    optional = ("db_port", "db_tls")
    return [{**{key: value for key, value in field.items() if key != "database"},
             **({} if field["name"] in optional else {"required": True})}
            for field in postgres_fields(main_database, name_help)]


# Apps that can keep their data in PostgreSQL, by app type, and the main
# database's name in their guides (#301).
POSTGRES_APPS = {"radarr": "radarr-main", "sonarr": "sonarr-main", "lidarr": "lidarr-main",
                 "whisparr": "whisparr-main", "prowlarr": "prowlarr-main", "bookshelf": "readarr-main",
                 "bazarr": "bazarr", "seerr": "seerr", "vaultwarden": "vaultwarden", "mealie": "mealie",
                 "litellm": "litellm"}

# Apps whose "password" extra field is encrypted at rest.
PASSWORD_APPS = ("bazarr", "nzbget", "radarr", "sonarr", "lidarr", "whisparr", "prowlarr", "bookshelf", "pfsense", "unifi", "unraid", "synology", "qnap", "adguardhome")
# Other extra fields encrypted at rest, by app type.
SECRET_EXTRA_FIELDS = {"opnsense": ("api_secret",), "synology": ("device_token",), "qnap": ("device_token",),
                       "portainer": ("backup_password",),
                       **{app: ("db_password",) for app in POSTGRES_APPS},
                       "litellm": ("db_password", "salt_key")}

# Settings, History and the Restore and Run & Status pickers group the apps
# under these, in this order (#148). A category with no apps isn't shown, so
# the later ones wait for their apps. A category with an "icon" shows that
# image (style.css picks it per theme) in place of an emoji (#189). The
# pickers' group labels show just the name.
APP_CATEGORIES = [
    {"id": "media-management", "label": "Media Management", "emoji": "🎬"},
    {"id": "downloaders", "label": "Downloaders", "emoji": "⬇️"},
    {"id": "media-servers", "label": "Media Servers", "emoji": "▶️"},
    {"id": "network", "label": "Network", "emoji": "🌐"},
    {"id": "security", "label": "Security", "emoji": "🛡️"},
    {"id": "home-automation", "label": "Home Automation", "emoji": "🏠"},
    {"id": "productivity", "label": "Productivity", "emoji": "💻"},
    {"id": "server", "label": "Server", "icon": "server"},
]
# Each app's category: a new app adds one line here.
_APP_CATEGORY = {
    "prowlarr": "media-management", "radarr": "media-management", "sonarr": "media-management",
    "lidarr": "media-management", "whisparr": "media-management", "profilarr": "media-management",
    "bazarr": "media-management", "tdarr": "media-management", "lazylibrarian": "media-management",
    "bookshelf": "media-management",
    "sabnzbd": "downloaders", "nzbget": "downloaders",
    "plex": "media-servers", "jellyfin": "media-servers", "emby": "media-servers", "tautulli": "media-servers",
    "seerr": "media-servers", "immich": "media-servers", "dispatcharr": "media-servers",
    "audiobookshelf": "media-servers", "navidrome": "media-servers", "jellystat": "media-servers",
    "adguardhome": "network", "pihole": "network", "opnsense": "network", "pfsense": "network", "unifi": "network",
    "technitium": "network",
    "bitwarden": "security", "vaultwarden": "security",
    "homeassistant": "home-automation",
    "gitlab": "productivity", "mealie": "productivity", "reactiveresume": "productivity",
    "stirlingpdf": "productivity", "silverbullet": "productivity",
    "portainer": "server", "qnap": "server", "synology": "server", "truenas": "server", "unraid": "server",
    "litellm": "server", "customfolder": "server",
}

# An app's "icon_dark", if any, replaces its "icon" in the dark theme: the
# card, the Overview and the status bar follow the theme toggle.
# Drives the web UI's forms generically. restore_warning is shown on the
# Restore tab before an app's restore; for an app with two kinds of backup
# (AdGuard Home's folders and its API, #294) it's a list, each with "files",
# a pattern of the backup names it's for (restore_warning_for()).
# manual_restore: an app Backuparr can't
# restore itself - the Restore tab offers the backup's download, its "steps"
# (one or more titled lists) and a link to its "docs" page (#151); with
# "alongside_restore" they're shown under a Manual restore heading beside
# Backuparr's own restore (#283), and with "files" only for the backups whose
# names match that pattern (#294). restore_fields: inputs the Restore tab asks
# for, for that restore only and never saved (Portainer's setup token); a
# "switch" one is a tick, and an "asked" one is shown only when the restore
# check names it (the driver's restore_asks(): Technitium's cluster tick,
# #288), and a "required" one has to be ticked or filled in. restore_trusts_certificate: its backup brings back its own
# certificate, or the restore can go to a server with another, so a new
# install's is trusted on the Restore tab for that restore only.
# restore_without_key: its restore goes onto a new install, which has no key
# yet, so Restore to a different target needs none.
# restore_needs_own_key: the card's key never restores (Technitium makes the
# user running a restore an administrator, #288): Restore to a different
# target gives a one-off key, even at the card's URL.
# always_encrypted: True for an app whose backups hold secrets that must never
# sit readable on a destination (#147) - its card has no "Encrypt backup"
# toggle. pins_certificate: its self-signed HTTPS certificate can be trusted
# on the card and is then pinned (trusted_cert, apps/cert_pin.py, #153).
# https_only: its card takes only an https:// URL, as the app revokes a key
# sent over plain HTTP (TrueNAS, #293); the driver refuses one too.
# no_url: there's no app to reach, only a folder (Custom folder, #338): no URL
# is asked for or needed. named: its first card has a name too, as extra ones
# do. no_version: it can't say its version, so its backups record none and its
# restores don't compare one.
# postgres: it can keep its data in PostgreSQL (#301): its extra_fields hold
# postgres_fields(), and its database's certificate can be pinned the same
# way (db_trusted_cert).
#
# extra_fields are text or password inputs, unless "type" says otherwise
# (#155): "switch" (on/off, "default"), "select" ("choices", "default"),
# "app_list" (the apps a Test connection listed, [{"slug", "name"}], shown
# while the select before it is "chosen") or "hidden" (set by a Test
# connection: one of "choices", or any short text without them, e.g.
# Synology's 2FA device token). A "locked" switch is shown on and saves
# nothing; a "not_saved" field is sent with a Test connection only (a 2FA
# code). "option": a backup option, never asked for by the Restore tab.
# "only_install": shown once a Test connection (install_type) found that
# kind of install. "show_if": [{field: [values]}, ...], shown while every
# field of any one condition has one of its values (UniFi's History, #161;
# AdGuard Home's folders, only for its Mounted folders method, #294); a
# field it hides is neither required nor used (field_shown()).
# "reveals_database": a switch saying the app keeps its data in PostgreSQL,
# for an app that doesn't say so itself (Seerr and Vaultwarden, #301):
# turned on, its database fields are shown.
APP_META = [
    {"id": "radarr", "label": "Radarr", "icon": "radarr.svg", "key_required": True, "url_placeholder": "http://radarr:7878", "extra_fields": SERVARR_LOGIN_FIELDS + postgres_fields("radarr-main"), "postgres": True, "multi_instance": True, "max_extra_instances": MAX_EXTRA_INSTANCES},
    {"id": "sonarr", "label": "Sonarr", "icon": "sonarr.svg", "key_required": True, "url_placeholder": "http://sonarr:8989", "extra_fields": SERVARR_LOGIN_FIELDS + postgres_fields("sonarr-main"), "postgres": True, "multi_instance": True, "max_extra_instances": MAX_EXTRA_INSTANCES},
    {"id": "lidarr", "label": "Lidarr", "icon": "lidarr.svg", "key_required": True, "url_placeholder": "http://lidarr:8686", "extra_fields": SERVARR_LOGIN_FIELDS + postgres_fields("lidarr-main"), "postgres": True, "multi_instance": True, "max_extra_instances": MAX_EXTRA_INSTANCES},
    {"id": "whisparr", "label": "Whisparr", "icon": "whisparr.svg", "key_required": True, "url_placeholder": "http://whisparr:6969", "extra_fields": SERVARR_LOGIN_FIELDS + postgres_fields("whisparr-main"), "postgres": True, "multi_instance": True, "max_extra_instances": MAX_EXTRA_INSTANCES},
    {
        "id": "bookshelf",
        "label": "Bookshelf",
        "icon": "bookshelf.svg",
        "key_required": True,
        "url_placeholder": "http://bookshelf:8787",
        "extra_fields": SERVARR_LOGIN_FIELDS + postgres_fields("readarr-main"),
        "postgres": True,
        "multi_instance": True,
        "max_extra_instances": MAX_EXTRA_INSTANCES,
        # Its API key, the web login's password hash, a Calibre login and the
        # indexers' and download clients' keys and logins (#286).
        "always_encrypted": True,
        "restore_warning": {"lead": "Replaces Bookshelf's database and settings", "text": "with the backup's, its API key and login included, and Bookshelf restarts to apply them - restore onto the same image type (softcover or hardcover) the backup came from."},
    },
    {"id": "prowlarr", "label": "Prowlarr", "icon": "prowlarr.svg", "key_required": True, "url_placeholder": "http://prowlarr:9696", "extra_fields": SERVARR_LOGIN_FIELDS + postgres_fields("prowlarr-main"), "postgres": True},
    {
        "id": "profilarr",
        "label": "Profilarr",
        "icon": "profilarr.svg",
        "key_required": True,
        "url_placeholder": "http://profilarr:6868",
        "extra_fields": [],
        # Profilarr's restore is a form on its own Backups page, applied when
        # it restarts - no API. The Restore tab offers the download and these
        # steps instead (#151), from https://profilarr.com/installation/backups.
        "manual_restore": {
            "docs": "https://docs.backuparr.com/apps/profilarr/",
            "steps": [
                {"title": "Restore in Profilarr", "steps": [
                    "Download the backup.",
                    "In Profilarr, open Settings > Backups. The restore replaces all of Profilarr's data, so click Create Backup first if you might need it.",
                    "Click Upload Backup and pick the downloaded file.",
                    "Click Restore on its row, then restart Profilarr (for example docker restart profilarr).",
                    "If Profilarr asks, create an account on its setup page. Then add back what its backups leave out: the Arr instances, notification services and API keys.",
                ]},
            ],
        },
    },
    {
        "id": "bazarr",
        "label": "Bazarr",
        "icon": "bazarr.svg",
        "key_required": True,
        "url_placeholder": "http://bazarr:6767",
        "extra_fields": [
            {"name": "username", "label": "Basic auth username", "type": "text",
             "help": "Only if Settings > General > Security is set to Basic"},
            {"name": "password", "label": "Basic auth password", "type": "password",
             "help": "Only if Settings > General > Security is set to Basic"},
            *postgres_fields("bazarr", name_help="Bazarr's database"),
        ],
        "postgres": True,
    },
    {
        "id": "tdarr",
        "label": "Tdarr",
        "icon": "tdarr.png",
        "key_required": False,
        "url_placeholder": "http://192.168.1.10:8266",
        "extra_fields": [],
        "key_help": "Tools > API Keys - needed when Tdarr's authentication is on, the default from Tdarr 3",
        "restore_warning": {"lead": "Destructive:", "text": "this wipes each Tdarr database collection before repopulating it from the backup.", "danger": True},
    },
    {"id": "sabnzbd", "label": "SABnzbd", "icon": "sabnzbd.svg", "key_required": True, "url_placeholder": "http://sabnzbd:8080", "extra_fields": []},
    {
        "id": "nzbget",
        "label": "NZBGet",
        "icon": "nzbget.svg",
        # NZBGet has no API key: its JSON-RPC API takes the username and
        # password of the Control user - see apps/nzbget.py.
        "key_required": False,
        "no_api_key": True,
        "url_placeholder": "http://nzbget:6789",
        "extra_fields": [
            {"name": "username", "label": "Username", "type": "text",
             "help": "Settings > Security > ControlUsername"},
            {"name": "password", "label": "Password", "type": "password",
             "help": "Settings > Security > ControlPassword"},
        ],
        "restore_warning": {"lead": "Replaces NZBGet's settings", "text": "with the backup's - news servers and their passwords, categories, paths, extension settings, and the username and password. NZBGet reloads to apply them; the queue and history are kept. If the backup's username or password differ from the ones in Settings, update them there afterwards."},
    },
    {
        "id": "tautulli",
        "label": "Tautulli",
        "icon": "tautulli.svg",
        "key_required": True,
        "url_placeholder": "http://tautulli:8181",
        "extra_fields": [],
        # Asked for before 2.19.2, when it has a login: only its web UI can
        # apply a config then.
        "restore_fields": [
            {"name": "username", "label": "Tautulli username", "type": "text", "asked": True,
             "help": "Tautulli's own login, never saved"},
            {"name": "password", "label": "Tautulli password", "type": "password", "asked": True,
             "help": "Tautulli's own login, never saved"},
        ],
        "restore_warning": {"lead": "Replaces Tautulli's history, users and settings", "text": "with the backup's, its API key included, and Tautulli restarts. Its login stays as it is."},
    },
    {
        "id": "jellyfin",
        "label": "Jellyfin",
        "icon": "jellyfin.svg",
        "key_required": True,
        "url_placeholder": "http://jellyfin:8096",
        "key_help": "Dashboard > API Keys",
        # Jellyfin's API can't download a backup, so its backups folder is
        # mounted into this container - see apps/jellyfin.py. Include
        # metadata (#196) asks for Jellyfin's Metadata option, and for Emby
        # and Plex adds their metadata folder.
        "extra_fields": [
            {"name": "backup_dir", "label": "Backups folder", "type": "text", "required": True,
             "placeholder": "/mnt/jellyfin-backups",
             "help": "Jellyfin's backups folder as mounted here; read-write to restore"},
            {"name": "metadata", "label": "Include metadata", "type": "switch", "default": False, "option": True,
             "help": "posters and artwork; can make backups many times larger"},
        ],
        "restore_warning": {"lead": "Replaces Jellyfin's database and settings", "text": "with the backup's - users, watch history, libraries and API keys. A backup with metadata puts it back too. Anything added since is lost. Jellyfin restarts to apply it."},
    },
    {
        "id": "emby",
        "label": "Emby",
        "icon": "emby.svg",
        "key_required": True,
        "url_placeholder": "http://emby:8096",
        "key_help": "Settings > Advanced > API Keys",
        # Emby has no backup API, so its data folder is mounted into this
        # container - see apps/emby.py.
        "extra_fields": [
            {"name": "data_dir", "label": "Data folder", "type": "text", "required": True,
             "placeholder": "/mnt/emby",
             "help": "Emby's /config folder as mounted here; read-write to restore"},
            {"name": "metadata", "label": "Include metadata", "type": "switch", "default": False, "option": True,
             "help": "posters and artwork; can make backups many times larger"},
        ],
        "restore_warning": {"lead": "Stop Emby first", "text": "- the restore is refused while it's running. It replaces Emby's databases and settings with the backup's - users, watch history, playlists, collections and API keys. A backup with metadata puts it back too. Anything added since is lost. Start Emby again afterwards."},
    },
    {
        "id": "plex",
        "label": "Plex",
        "icon": "plex.svg",
        "key_required": True,
        "key_label": "Plex token",
        "url_placeholder": "http://plex:32400",
        # The database comes from Plex's API; the server's settings and
        # identity (Preferences.xml) from its mounted data folder - see
        # apps/plex.py.
        "extra_fields": [
            {"name": "data_dir", "label": "Data folder", "type": "text", "required": True,
             "placeholder": "/mnt/plex",
             "help": "Plex's \"Plex Media Server\" folder as mounted here; read-write to restore"},
            {"name": "metadata", "label": "Include metadata", "type": "switch", "default": False, "option": True,
             "help": "posters and artwork; can make backups many times larger"},
        ],
        "restore_warning": {"lead": "Stop Plex first", "text": "- the restore is refused while it's running. It replaces Plex's library database and settings with the backup's - libraries, playlists, collections, every user's watched state, and the server's identity, so a rebuilt server comes back as the same server with its shared users. A backup with metadata puts it back too. Anything added since is lost. Never run the original server at the same time. Start Plex again afterwards."},
    },
    {
        "id": "seerr",
        "label": "Seerr",
        "icon": "seerr.svg",
        "key_required": True,
        "url_placeholder": "http://seerr:5055",
        "key_help": "Settings > General > API Key",
        # Seerr has no backup API, so its config folder is mounted into this
        # container - see apps/seerr.py. Its API doesn't say which database
        # it uses, so a switch does (#301).
        "extra_fields": [
            {"name": "data_dir", "label": "Data folder", "type": "text", "required": True,
             "placeholder": "/mnt/seerr",
             "help": "Seerr's /app/config folder as mounted here; read-write to restore"},
            {"name": "db_postgresql", "label": "Uses PostgreSQL", "type": "switch", "default": False,
             "reveals_database": True, "help": "Seerr's DB_TYPE is postgres"},
            *postgres_fields("seerr", name_help="Seerr's DB_NAME, seerr unless it's set"),
        ],
        "postgres": True,
        # Its database holds password hashes, Plex and Jellyfin tokens and
        # signed-in sessions; settings.json its API key and other services'.
        "always_encrypted": True,
        "restore_warning": {"lead": "Stop Seerr first", "text": "- the restore is refused while it's running. It replaces Seerr's database and settings with the backup's - users, requests, issues, the media server and Radarr/Sonarr connections, notifications and the API key. Anything added since is lost. Start Seerr again afterwards."},
    },
    {
        "id": "lazylibrarian",
        "label": "LazyLibrarian",
        "icon": "lazylibrarian.png",
        "key_required": True,
        "url_placeholder": "http://lazylibrarian:5299",
        "key_help": "Config > Interface > API > API Key",
        # LazyLibrarian's backup API only says where it wrote the file, so its
        # data folder is mounted into this container - see apps/lazylibrarian.py.
        "extra_fields": [
            {"name": "data_dir", "label": "Data folder", "type": "text", "required": True,
             "placeholder": "/mnt/lazylibrarian",
             "help": "LazyLibrarian's /config folder as mounted here; read-write to restore"},
        ],
        "restore_warning": {"lead": "Stop LazyLibrarian first", "text": "- the restore is refused while it's running. It replaces LazyLibrarian's database and settings with the backup's, its API key included. Anything added since is lost. Start LazyLibrarian again afterwards."},
    },
    {
        "id": "adguardhome",
        "label": "AdGuard Home",
        "icon": "adguard-home.svg",
        # No backup API (#294): its mounted folders, or only the settings its
        # API returns - see apps/adguardhome.py. A login, as it has no API
        # keys; every user can change every setting.
        "key_required": False,
        "no_api_key": True,
        "url_placeholder": "http://adguardhome",
        "extra_fields": [
            {"name": "username", "label": "Username", "type": "text", "required": True,
             "help": "a dedicated AdGuard Home user - see the docs"},
            {"name": "password", "label": "Password", "type": "password", "required": True},
            {"name": "method", "label": "Backup method", "type": "select", "default": "folders", "option": True,
             "help": "API for AdGuard Home on another machine",
             "choices": [{"value": "folders", "label": "Mounted folders"},
                         {"value": "api", "label": "API (settings only)"}]},
            {"name": "config_dir", "label": "Config folder", "type": "text", "required": True,
             "placeholder": "/mnt/adguardhome/conf", "show_if": [{"method": ["folders"]}],
             "help": "AdGuard Home's /opt/adguardhome/conf as mounted here; read-write to restore"},
            {"name": "work_dir", "label": "Work folder", "type": "text", "required": True,
             "placeholder": "/mnt/adguardhome/work", "show_if": [{"method": ["folders"]}],
             "help": "AdGuard Home's /opt/adguardhome/work as mounted here; read-write to restore"},
            {"name": "querylog", "label": "Include query log and statistics", "type": "switch", "default": False,
             "option": True, "show_if": [{"method": ["folders"]}]},
        ],
        "multi_instance": True,
        "max_extra_instances": MAX_EXTRA_INSTANCES,
        # Folder backups: every web user's password hash, a pasted-in TLS
        # private key and any proxy login; both kinds: tokens in the
        # addresses of DNS servers and filter lists.
        "always_encrypted": True,
        "pins_certificate": True,
        # Its two kinds of backup, by name: a folder backup is a zip, an API
        # backup JSON (apps/adguardhome.py's FOLDER_FILES and API_FILES).
        "restore_warning": [
            {"files": r"\.zip(\.enc)?$", "lead": "Stop AdGuard Home first",
             "text": "- the restore is refused while it's running, and devices that only use it for DNS have none "
                     "until it's started again. It replaces AdGuard Home's settings with the backup's: users, DNS "
                     "settings, filter lists and rules, clients, rewrites, DHCP settings and leases. It also "
                     "replaces the query log and statistics if they're in the backup. Anything changed since is "
                     "lost. On another server, check its web and DNS addresses in AdGuardHome.yaml before starting "
                     "it."},
            {"files": r"\.json(\.enc)?$", "lead": "Replaces AdGuard Home's settings",
             "text": "- those in the backup replace its current ones, and filter lists, rules, rewrites, clients "
                     "and static leases that aren't in the backup are removed. Changes affect your network straight "
                     "away and can't be undone. Users, TLS and settings only its file has don't change. DHCP is "
                     "never turned on; if it's already on, its settings and leases are skipped. If it stops "
                     "partway, some settings may already have changed: run it again."},
        ],
        # Backuparr's restore, and for folder backups the same by hand.
        "manual_restore": {
            "alongside_restore": True,
            "files": r"\.zip(\.enc)?$",
            "docs": "https://docs.backuparr.com/apps/adguardhome/",
            "steps": [
                {"title": "Restore the folders by hand", "steps": [
                    "Install and set up the backup's exact version.",
                    "Download the backup (it comes back decrypted) and unzip it.",
                    "Stop AdGuard Home.",
                    "Copy AdGuardHome.yaml into its config folder, and data and userfilters (if included) into its "
                    "work folder. Anything not in the backup stays.",
                    "Set the copied files' owner to the user AdGuard Home runs as.",
                    "On another server, check its web and DNS addresses in AdGuardHome.yaml.",
                    "Start AdGuard Home.",
                ]},
            ],
        },
    },
    {
        "id": "technitium",
        "label": "Technitium DNS Server",
        "icon": "technitium.svg",
        # Technitium's own backup zip over its API (15.0 and newer, #288),
        # with a token of a dedicated user with only Settings: Delete: see
        # apps/technitium.py.
        "key_required": True,
        "key_label": "API token",
        "key_help": "a token of a user with only Settings: Delete - see the docs",
        "url_placeholder": "http://technitium:5380",
        "extra_fields": [
            {"name": "include_logs", "label": "Include log files", "type": "switch", "default": False, "option": True,
             "help": "Technitium's own log files; can make backups larger"},
        ],
        "multi_instance": True,
        "max_extra_instances": MAX_EXTRA_INSTANCES,
        # API tokens, password hashes, TOTP secrets, TSIG keys, certificates
        # and their passwords, DNSSEC private keys and the DNS apps' settings,
        # which can hold database logins.
        "always_encrypted": True,
        "pins_certificate": True,
        # A different target's or a new install's certificate is trusted on
        # the Restore tab for that restore only.
        "restore_trusts_certificate": True,
        # Restoring auth.config makes the user running it an administrator,
        # so the card's token never restores: Restore to a different target
        # gives an administrator's one-off token, even at the card's URL.
        "restore_needs_own_key": True,
        "restore_key_note": "Technitium restores only with an administrator's token made for this restore, never the one in Settings.",
        "restore_key_help": "an administrator's one-off token, never saved",
        # Asked when the backup holds cluster.config or the target is in a cluster.
        "restore_fields": [
            {"name": "confirm_cluster", "type": "switch", "asked": True, "label": "Confirm the cluster restore",
             "lead": "This is a cluster restore.",
             "text": "On the primary node it reaches the other nodes, a secondary node's can be overwritten by the primary, and two servers can end up with the same cluster identity."},
        ],
        "restore_warning": {"lead": "Replaces Technitium's settings, zones and users", "text": "with the backup's. Restoring its web service settings can change its ports and certificate."},
    },
    {
        "id": "pihole",
        "label": "Pi-hole",
        "icon": "pi-hole.svg",
        "key_required": True,
        # Pi-hole v6's Teleporter, over its API - see apps/pihole.py. The
        # archive holds its password hashes and 2FA secret.
        "key_label": "App password",
        "key_help": "Settings > Web interface / API > Configure app password (Expert mode)",
        "url_placeholder": "http://pihole",
        "extra_fields": [],
        "multi_instance": True,
        "max_extra_instances": MAX_EXTRA_INSTANCES,
        "always_encrypted": True,
        "restore_warning": {"lead": "Replaces Pi-hole's settings", "text": "with the backup's - DNS and DHCP settings, local DNS records, adlists, domains, groups and clients, DHCP leases, and its web password, app password and 2FA. Settings set by environment variables (FTLCONF_...) are kept. Pi-hole restarts to apply it. If the backup's app password differs from the one in Settings, update it there afterwards."},
    },
    {
        "id": "opnsense",
        "label": "OPNsense",
        "icon": "opnsense.svg",
        "key_required": True,
        # GET /api/core/backup/download/this with an API key and secret of a
        # user holding only "Diagnostics: Configuration History" and "Lobby:
        # Dashboard" (the version) - see apps/opnsense.py. config.xml holds
        # private keys and password hashes.
        "key_help": "a user with Diagnostics: Configuration History and Lobby: Dashboard - see the docs",
        "url_placeholder": "https://192.168.1.1",
        "extra_fields": [
            {"name": "api_secret", "label": "API secret", "type": "password", "required": True,
             "help": "from the same API key file"},
        ],
        "multi_instance": True,
        "max_extra_instances": MAX_EXTRA_INSTANCES,
        "always_encrypted": True,
        "pins_certificate": True,
        "manual_restore": {
            "docs": "https://docs.backuparr.com/apps/opnsense/",
            "steps": [
                {"title": "Firewall still running", "steps": [
                    "Download the backup.",
                    "In OPNsense, open System > Configuration > Backups.",
                    "Under Restore, leave Restore areas at All and Reboot after a successful restore ticked.",
                    "Choose the downloaded file and click Restore configuration. The firewall reboots.",
                    "If OPNsense asks you to assign the interfaces again, do so.",
                ]},
                {"title": "New install", "steps": [
                    "Download the backup and rename it config.xml.",
                    "On a second USB stick formatted FAT32, make a folder named conf and put config.xml in it.",
                    "Boot the OPNsense installer with both sticks plugged in.",
                    "At \"Press any key to start the configuration importer\", press a key and enter the second stick's device name (for example da1).",
                    "Log in as installer with the backup's root password and install.",
                ]},
            ],
        },
    },
    {
        "id": "pfsense",
        "label": "pfSense",
        "icon": "pfsense.svg",
        # No official API: the web UI's own backup page, signed in the way
        # Netgate documents for scripted backups - see apps/pfsense.py.
        "key_required": False,
        "no_api_key": True,
        "url_placeholder": "https://192.168.1.1",
        "extra_fields": [
            {"name": "username", "label": "Username", "type": "text", "required": True,
             "help": "a user with WebCfg - Diagnostics: Backup & Restore and WebCfg - System: Login / Logout / Dashboard - see the docs"},
            {"name": "password", "label": "Password", "type": "password", "required": True},
        ],
        "multi_instance": True,
        "max_extra_instances": MAX_EXTRA_INSTANCES,
        "always_encrypted": True,
        "pins_certificate": True,
        "manual_restore": {
            "docs": "https://docs.backuparr.com/apps/pfsense/",
            "steps": [
                {"title": "Firewall still running", "steps": [
                    "Download the backup.",
                    "In pfSense, open Diagnostics > Backup & Restore.",
                    "Under Restore Backup, leave Restore area at All, choose the downloaded file and click Restore Configuration. The firewall reboots.",
                ]},
                {"title": "New install", "steps": [
                    "Download the backup and rename it config.xml.",
                    "On a USB stick formatted FAT or FAT32, make a folder named config and put config.xml in it.",
                    "Install pfSense. Then plug in the stick and boot the firewall: pfSense copies the configuration from it.",
                    "Remove the stick once the firewall is up, or pfSense copies it again at every boot.",
                ]},
            ],
        },
    },
    {
        "id": "unifi",
        "label": "UniFi",
        "icon": "ubiquiti-unifi.svg",
        # No documented backup API: UniFi OS's own backup (everything, a Super
        # Admin) or the Network app's (Network only), signed in as a local
        # admin; the standalone UniFi Network Server only has the Network
        # one - see apps/unifi.py. The backups hold Wi-Fi passwords, VPN keys
        # and admin logins. A Test connection finds the install type, which
        # picks the options shown.
        "key_required": False,
        "no_api_key": True,
        "url_placeholder": "https://192.168.1.1",
        "extra_fields": [
            {"name": "username", "label": "Username", "type": "text", "required": True,
             "help": "a local admin - see the docs for its role"},
            {"name": "password", "label": "Password", "type": "password", "required": True},
            {"name": "backup", "label": "Backup", "type": "select", "default": "everything", "option": True,
             "only_install": "unifi-os", "help": "everything needs a Super Admin",
             "choices": [{"value": "everything", "label": "Everything"}, {"value": "network", "label": "Network only"}]},
            {"name": "history", "label": "History", "type": "select", "default": "settings", "option": True,
             "help": "statistics kept with the Network settings",
             "show_if": [{"install_type": ["standalone"]}, {"install_type": ["unifi-os"], "backup": ["network"]}],
             "choices": [{"value": "settings", "label": "Settings only"}, {"value": "7", "label": "Last 7 days"},
                         {"value": "30", "label": "Last 30 days"}, {"value": "90", "label": "Last 90 days"},
                         {"value": "365", "label": "Last 365 days"}, {"value": "all", "label": "Everything"}]},
            {"name": "install_type", "type": "hidden", "option": True, "choices": ["unifi-os", "standalone"]},
        ],
        "multi_instance": True,
        "max_extra_instances": MAX_EXTRA_INSTANCES,
        "always_encrypted": True,
        "pins_certificate": True,
        "manual_restore": {
            "docs": "https://docs.backuparr.com/apps/unifi/",
            "steps": [
                {"title": "UniFi OS", "steps": [
                    "Download the backup: a .unifi file holds everything, a .unf file UniFi Network only.",
                    "On a new install, finish the setup first (Proceed Without a UI Account works) and update it to the backup's versions or newer.",
                    "Open Settings > Control Plane > Backups and click Upload & Restore.",
                    "Choose the downloaded file. For a .unifi file, leave Restore All Applications and Settings ticked.",
                    "Click Restore. UniFi restarts with the backup's settings.",
                ]},
                {"title": "Standalone app", "steps": [
                    "Download the backup.",
                    "On a new install, click Restore Server from a Backup on the setup's first page, choose the downloaded file and click Confirm.",
                    "Otherwise, open Settings > System > Backups, click Restore, choose the file and click Restore.",
                ]},
            ],
        },
    },
    {
        "id": "bitwarden",
        "label": "Bitwarden",
        "icon": "bitwarden.svg",
        # Bitwarden has no backup API (#194): the standard install's bwdata
        # or lite's backups folder is mounted into this container, and the
        # driver tells which it is - see apps/bitwarden.py. The URL only gives
        # its version. The backup holds the database and certificate
        # passwords and the data-protection keys. Bitwarden's installers
        # offer a self-signed certificate, so it can be trusted (#153).
        "key_required": False,
        "no_api_key": True,
        "url_placeholder": "https://bitwarden:8443",
        "extra_fields": [
            {"name": "data_dir", "label": "Folder", "type": "text", "required": True,
             "placeholder": "/mnt/bitwarden",
             "help": "Bitwarden's bwdata folder, or lite's backups folder, as mounted here"},
        ],
        "always_encrypted": True,
        "pins_certificate": True,
        "manual_restore": {
            "docs": "https://docs.backuparr.com/apps/bitwarden/",
            "steps": [
                {"title": "Standard install", "steps": [
                    "Stop Bitwarden with ./bitwarden.sh stop. On a new server, download bitwarden.sh but don't run its install.",
                    "Download the backup and unzip it into bwdata, replacing what's there (on a new server, an empty bwdata next to bitwarden.sh).",
                    "Start Bitwarden with ./bitwarden.sh start and give it a minute.",
                    "Restore the database from the .BAK file in mssql/backups with sqlcmd, as the Bitwarden page in Backuparr's docs shows.",
                    "Restart Bitwarden with ./bitwarden.sh restart, then sign in and open an item to check.",
                ]},
                {"title": "Bitwarden lite", "steps": [
                    "Download the backup and put it in lite's backups folder.",
                    "Stop lite with docker compose stop bitwarden.",
                    "Run docker compose run --rm --no-deps --entrypoint /restore-db.sh bitwarden /backups/<file> --clean --yes.",
                    "Start lite with docker compose up -d, then sign in and open an item to check.",
                ]},
            ],
        },
    },
    {
        "id": "vaultwarden",
        "label": "Vaultwarden",
        "icon": "vaultwarden.svg",
        # Vaultwarden has no backup API, so its data folder is mounted into
        # this container; the URL only gives its version and whether it's
        # running - see apps/vaultwarden.py. The backup holds its RSA key and
        # config.json (admin token, SMTP password) in plain text. Its API
        # doesn't say which database it uses, so a switch does (#301).
        "key_required": False,
        "no_api_key": True,
        "url_placeholder": "http://vaultwarden",
        "extra_fields": [
            {"name": "data_dir", "label": "Data folder", "type": "text", "required": True,
             "placeholder": "/mnt/vaultwarden",
             "help": "Vaultwarden's /data folder as mounted here; read-write to restore"},
            {"name": "db_postgresql", "label": "Vaultwarden uses PostgreSQL", "type": "switch", "default": False,
             "reveals_database": True, "help": "its DATABASE_URL starts with postgresql:// or postgres://"},
            *postgres_fields("vaultwarden", name_help="the database in Vaultwarden's DATABASE_URL"),
        ],
        "postgres": True,
        "always_encrypted": True,
        "restore_warning": {"lead": "Stop Vaultwarden first", "text": "- the restore is refused while it's running. It replaces Vaultwarden's database with the backup's - users, organisations, every vault item, devices and 2FA - and writes back its RSA key, admin page settings, attachments and Send files. Anything added since is lost. Start Vaultwarden again afterwards."},
    },
    {
        "id": "immich",
        "label": "Immich",
        "icon": "immich.svg",
        "key_required": True,
        # Immich's database backup API (2.5.0 and newer) - see apps/immich.py.
        # The database only: photos and videos are files, not in the backup.
        "key_help": "an admin's key with job.create, queue.read, maintenance, backup.download, backup.upload and backup.delete",
        "url_placeholder": "http://immich:2283",
        "extra_fields": [],
        "multi_instance": True,
        "max_extra_instances": MAX_EXTRA_INSTANCES,
        "restore_warning": {"lead": "Replaces Immich's database", "text": "with the backup's - users, albums, people and faces, shared links, settings and API keys. Photos and videos aren't in the backup and stay where they are; ones uploaded since the backup won't be in the restored library. Immich goes into maintenance mode while it restores, then restarts."},
    },
    {
        "id": "dispatcharr",
        "label": "Dispatcharr",
        "icon": "dispatcharr.svg",
        "icon_dark": "dispatcharr-light.svg",
        "key_required": True,
        # Dispatcharr's backup API (0.20.0 and newer) - see apps/dispatcharr.py.
        # Its /data folder, optional, adds the files its backups leave out.
        # The dump holds the M3U and EPG sources' logins, users' API keys
        # and password hashes; plugin data and scripts can hold other logins.
        "key_help": "a key of a user at the Admin level, from its API & XC tab",
        "url_placeholder": "http://dispatcharr:9191",
        "extra_fields": [
            {"name": "data_dir", "label": "Data folder", "type": "text", "placeholder": "/mnt/dispatcharr",
             "help": "optional: Dispatcharr's /data folder as mounted here, for its logos, uploads, plugins and "
                     "scripts; read-write to restore"},
        ],
        "multi_instance": True,
        "max_extra_instances": MAX_EXTRA_INSTANCES,
        "always_encrypted": True,
        "pins_certificate": True,
        "restore_warning": {"lead": "Replaces all of Dispatcharr's channels, sources, users, API keys and settings", "text": "with the backup's, and, with a Data folder, writes its files back."},
    },
    {
        "id": "audiobookshelf",
        "label": "Audiobookshelf",
        "icon": "audiobookshelf.svg",
        "key_required": True,
        # Audiobookshelf's own backup over its API (2.26.0 and newer, #284),
        # for admins only - see apps/audiobookshelf.py. The audiobooks, ebooks
        # and podcasts themselves are files, not in the backup.
        "key_help": "an admin user's API key, from Settings > API Keys",
        "url_placeholder": "http://audiobookshelf",
        "extra_fields": [],
        "multi_instance": True,
        "max_extra_instances": MAX_EXTRA_INSTANCES,
        # The secret that signs every login and API key, the OpenID client
        # secret and password hashes.
        "always_encrypted": True,
        "pins_certificate": True,
        "restore_warning": {"lead": "Restore onto the same installation method and operating system:", "text": "Audiobookshelf can't move a backup between them."},
    },
    {
        "id": "navidrome",
        "label": "Navidrome",
        "icon": "navidrome.svg",
        # Navidrome's own backups hold only its database, so its data folder
        # is mounted into this container; the URL only gives its version and
        # whether it's running (0.44.0 and newer, #290) - see apps/navidrome.py.
        "key_required": False,
        "no_api_key": True,
        "url_placeholder": "http://navidrome:4533",
        "extra_fields": [
            {"name": "data_dir", "label": "Data folder", "type": "text", "required": True,
             "placeholder": "/mnt/navidrome",
             "help": "Navidrome's /data folder as mounted here; read-write to restore"},
        ],
        # Users' passwords and the key that opens them, the secret that signs
        # logins, and the keys of the services it and its plugins use.
        "always_encrypted": True,
        "restore_warning": {"lead": "Stop Navidrome first", "text": "- the restore is refused while it's running. It replaces Navidrome's database with the backup's - users, playlists, play counts and ratings - and writes back its uploaded images, plugins, navidrome.toml and resources/. Anything added since is lost. Put its music back before starting it again."},
    },
    {
        "id": "jellystat",
        "label": "Jellystat",
        "icon": "jellystat.png",
        "key_required": True,
        # Jellystat 2's own backup over its API (#291) - see
        # apps/jellystat.py. Its backup and restore routes take only a key
        # with full admin access.
        "key_help": "a key with Full admin access, from Settings > Integrations",
        "url_placeholder": "http://jellystat:8080",
        "extra_fields": [],
        "multi_instance": True,
        "max_extra_instances": MAX_EXTRA_INSTANCES,
        # Its accounts' password hashes, and viewers' IP addresses and devices.
        "always_encrypted": True,
        "pins_certificate": True,
        "restore_warning": {"lead": "Adds to Jellystat's data", "text": "- the backup's accounts (with their passwords), media servers, users, libraries and watch history are added, and matching ones replaced. Nothing added since is removed, and this can't be undone."},
    },
    {
        "id": "litellm",
        "label": "LiteLLM",
        "icon": "litellm.svg",
        "icon_dark": "litellm-light.svg",
        # LiteLLM's proxy server (1.84.0 and newer, #385) has no backup of its
        # own: its PostgreSQL database is dumped, with its salt key and
        # config.yaml beside it - see apps/litellm.py. The key only reads its
        # version, and proves the database is this LiteLLM's.
        "key_required": True,
        "key_label": "Virtual key",
        "key_help": "a key that only reads LiteLLM's version - see the docs",
        "url_placeholder": "http://litellm:4000",
        "extra_fields": [
            {"name": "salt_key", "label": "Salt key", "type": "password", "option": True,
             "help": "LITELLM_SALT_KEY, or your master key"},
            {"name": "config_file", "label": "Config file", "type": "text", "option": True,
             "placeholder": "/mnt/litellm/config.yaml", "help": "optional: config.yaml as mounted here"},
            *only_postgres_fields("litellm", "the database in LiteLLM's DATABASE_URL"),
        ],
        "postgres": True,
        "multi_instance": True,
        "max_extra_instances": MAX_EXTRA_INSTANCES,
        # Password and key hashes, the providers' and SSO credentials with the
        # salt key that opens them, and any prompts in the request logs.
        "always_encrypted": True,
        "pins_certificate": True,
        "restore_warning": {"lead": "Stop LiteLLM first", "text": "- the restore is refused while it's running. It replaces everything in LiteLLM's database with the backup's - models, virtual keys, users, teams, budgets, spend and request logs. Anything added since is lost. LiteLLM needs the same salt key to read the restored credentials. Start LiteLLM again afterwards."},
    },
    {
        "id": "homeassistant",
        "label": "Home Assistant",
        "icon": "home-assistant.svg",
        # Home Assistant's own backup API (2025.5 and newer) over its
        # WebSocket - see apps/homeassistant.py. The options mirror its own
        # backup page; the ones only HA OS and Supervised have show once a
        # Test connection found such an install.
        "key_required": True,
        "key_label": "Access token",
        "key_help": "a long-lived access token of an administrator, from your profile's Security tab",
        "url_placeholder": "http://homeassistant:8123",
        "extra_fields": [
            {"name": "settings", "label": "Settings", "type": "switch", "locked": True, "option": True},
            {"name": "history", "label": "History", "type": "switch", "default": True, "option": True,
             "help": "history, statistics and energy"},
            {"name": "media", "label": "Media", "type": "switch", "default": False, "option": True,
             "only_install": "supervisor"},
            {"name": "share", "label": "Share folder", "type": "switch", "default": False, "option": True,
             "only_install": "supervisor"},
            {"name": "local_apps", "label": "Local apps folder", "type": "switch", "default": False, "option": True,
             "only_install": "supervisor", "help": "apps you built"},
            {"name": "apps", "label": "Apps", "type": "select", "default": "none", "option": True,
             "only_install": "supervisor",
             "choices": [{"value": "none", "label": "None"}, {"value": "all", "label": "All"},
                         {"value": "chosen", "label": "Chosen apps"}]},
            {"name": "chosen_apps", "label": "Chosen apps", "type": "app_list", "option": True,
             "only_install": "supervisor"},
            {"name": "install_type", "type": "hidden", "option": True, "choices": ["core", "supervisor"]},
        ],
        "multi_instance": True,
        "max_extra_instances": MAX_EXTRA_INSTANCES,
        "always_encrypted": True,
        "pins_certificate": True,
        "restore_warning": {"lead": "Home Assistant restarts", "text": "and is offline for a few minutes. The backup replaces its settings, and its history if the backup has it - on HA OS its apps and folders too. A token made after the backup stops working."},
    },
    {
        "id": "portainer",
        "label": "Portainer",
        "icon": "portainer.svg",
        # Portainer Community Edition's backup API (2.21.0 and newer, #283) -
        # see apps/portainer.py. Backups need an admin's access token; the
        # backup password is Portainer's own, optional.
        "key_required": True,
        "key_label": "Access token",
        "key_help": "an admin's access token, from My account > Access tokens",
        "url_placeholder": "https://portainer:9443",
        "extra_fields": [
            {"name": "backup_password", "label": "Backup password", "type": "password",
             "help": "optional - Portainer encrypts its backups with it too"},
        ],
        "multi_instance": True,
        "max_extra_instances": MAX_EXTRA_INSTANCES,
        # Registry and Git logins, the users' password hashes, portainer.key,
        # its HTTPS key, the Edge tunnel's key and the environments' TLS keys.
        "always_encrypted": True,
        "pins_certificate": True,
        # Its backup brings back its own certificate, so a new install's is
        # trusted on the Restore tab for that restore only, never saved.
        "restore_trusts_certificate": True,
        # Its restore goes onto a new install, which has no token yet.
        "restore_without_key": True,
        # Asked for on the Restore tab, for that restore only, never saved.
        "restore_fields": [
            {"name": "setup_token", "label": "Setup token", "type": "password",
             "help": "the setup_token=... line in Portainer's log"},
        ],
        "restore_warning": {"lead": "Restore within 5 minutes of starting the new Portainer.", "text": ""},
        # Backuparr's restore, and Portainer's own from its setup screen.
        "manual_restore": {
            "alongside_restore": True,
            "docs": "https://docs.backuparr.com/apps/portainer/",
            "steps": [
                {"title": "Restore in Portainer", "steps": [
                    "Download the backup.",
                    "Start a new Portainer of this backup's version, with the same database secret if the old one used one.",
                    "Within 5 minutes of its start, expand Restore Portainer from backup on its setup screen and select the file.",
                    "Enter the backup password if one was set and the setup token from the setup_token=... line in Portainer's log, then click Restore Portainer.",
                ]},
            ],
        },
    },
    {
        "id": "qnap",
        "label": "QNAP QuTS hero",
        "icon": "qnap.svg",
        "icon_dark": "qnap-light.svg",
        # QuTS hero's system configuration file (.bin) - its settings, not the
        # data in its shared folders - from the Control Panel's own export
        # (/qmigrate/v1/backup/download), signed in as an administrator or an
        # account with the System Management role: see apps/qnap.py. A 2FA code
        # is asked for once; QNAP's remembered sign-in (set by Test connection)
        # signs in after.
        "key_required": False,
        "no_api_key": True,
        "url_placeholder": "https://192.168.1.30",
        "extra_fields": [
            {"name": "username", "label": "Username", "type": "text", "required": True,
             "help": "an administrator, or an account with the System Management role"},
            {"name": "password", "label": "Password", "type": "password", "required": True},
            {"name": "otp_code", "label": "2FA code", "type": "text", "login_only": True, "not_saved": True,
             "help": "from the account's authenticator app, asked for once"},
            {"name": "device_token", "type": "hidden"},
        ],
        "multi_instance": True,
        "max_extra_instances": MAX_EXTRA_INSTANCES,
        "always_encrypted": True,
        "pins_certificate": True,
        "manual_restore": {
            "docs": "https://docs.backuparr.com/apps/qnap/",
            "steps": [
                {"title": "QuTS hero h5.2 or later", "steps": [
                    "Download the backup: QNAP's .bin system configuration file. It holds the NAS's settings, not the data in its shared folders.",
                    "On a NAS running QuTS hero, the same version or newer, open Control Panel > System > Backup / Restore > Backup/Restore Settings. Under Restore System Settings, click Restore.",
                    "Choose Upload file from computer, browse to the .bin and click Next.",
                    "Choose what to restore on each page (General, Users / Groups, Shared Folders, Network, Apps), or click Skip to keep the NAS's own. Shared folders and apps that aren't in the backup are removed.",
                    "On Summary, click Restore, confirm with your password and click OK: the NAS restarts.",
                ]},
            ],
        },
    },
    {
        "id": "synology",
        "label": "Synology DSM",
        "icon": "synology.png",
        # DSM's own Configuration Backup (.dss) - its settings, not the data in
        # its shared folders - over the Control Panel's Web API calls, signed
        # in as an administrator: see apps/synology.py. A 2FA code is asked
        # for once; DSM's device token (set by Test connection) signs in after.
        "key_required": False,
        "no_api_key": True,
        "url_placeholder": "https://192.168.1.20:5001",
        "extra_fields": [
            {"name": "username", "label": "Username", "type": "text", "required": True,
             "help": "an account in the administrators group"},
            {"name": "password", "label": "Password", "type": "password", "required": True},
            {"name": "otp_code", "label": "2FA code", "type": "text", "login_only": True, "not_saved": True,
             "help": "from the account's authenticator app, asked for once"},
            {"name": "device_token", "type": "hidden"},
        ],
        "multi_instance": True,
        "max_extra_instances": MAX_EXTRA_INSTANCES,
        "always_encrypted": True,
        "pins_certificate": True,
        "manual_restore": {
            "docs": "https://docs.backuparr.com/apps/synology/",
            "steps": [
                {"title": "DSM 7", "steps": [
                    "Download the backup: DSM's .dss configuration file. It holds DSM's settings, not the files in its shared folders.",
                    "In DSM, open Control Panel > Update & Restore > Configuration Backup. Under Restore DSM Configurations, click Restore.",
                    "Choose Restore from a configuration file on your computer, browse to the .dss and click Next.",
                    "Tick the settings to restore, and Overwrite conflicting settings to replace ones that exist now. Click Done, then Yes: DSM stops its services while it restores.",
                ]},
                {"title": "DSM 6.2", "steps": [
                    "Download the backup: DSM's .dss configuration file.",
                    "In DSM, open Control Panel > Update & Restore > Configuration Backup and click Restore configuration.",
                    "Browse to the .dss, tick the settings to restore, and Overwrite conflicting settings to replace ones that exist now. Click OK, then Yes: DSM stops its services while it restores.",
                ]},
            ],
        },
    },
    {
        "id": "truenas",
        "label": "TrueNAS",
        "icon": "truenas.svg",
        # TrueNAS's configuration (25.10 and newer, #293) - its settings, not
        # the data in its pools - over its JSON-RPC API, with the API key of an
        # account with the Full Admin role: see apps/truenas.py.
        "key_required": True,
        "key_help": "the API key of an account with the Full Admin role",
        "url_placeholder": "https://192.168.1.40",
        # TrueNAS revokes an API key sent over plain HTTP.
        "https_only": True,
        "extra_fields": [
            {"name": "username", "label": "Username", "type": "text", "required": True,
             "help": "the account the API key belongs to"},
        ],
        "multi_instance": True,
        "max_extra_instances": MAX_EXTRA_INSTANCES,
        # The secret seed, password hashes, the keys of key-encrypted datasets,
        # SSH keys, certificates' private keys and stored credentials.
        "always_encrypted": True,
        "pins_certificate": True,
        # The restored configuration brings back its own web UI certificate,
        # so a new install's is trusted on the Restore tab for that restore only.
        "restore_trusts_certificate": True,
        "restore_warning": {"lead": "Replaces TrueNAS's whole configuration", "text": "with the backup's - accounts, shares, network, apps' settings, API keys and dataset keys - and reboots the NAS; the API key in Settings works afterwards only if it's in the backup."},
        # Backuparr's restore, and TrueNAS's own Upload File.
        "manual_restore": {
            "alongside_restore": True,
            "docs": "https://docs.backuparr.com/apps/truenas/",
            "steps": [
                {"title": "Upload it in TrueNAS", "steps": [
                    "Download the backup: TrueNAS's configuration with its secret seed and the accounts' SSH keys. It holds TrueNAS's settings, not the data in its pools.",
                    "Install the TrueNAS version this backup came from, or a newer one: TrueNAS refuses a configuration from a newer version.",
                    "In TrueNAS, open System > Advanced Settings, click Manage Configuration and choose Upload File.",
                    "Select the file and click Upload: TrueNAS checks it, then reboots with the restored configuration.",
                ]},
            ],
        },
    },
    {
        "id": "unraid",
        "label": "Unraid",
        "icon": "unraid.svg",
        # The web UI's own Boot Device Backup, signed in as root: Unraid's web
        # UI has only that user, its API has no boot backup, and /boot is
        # root-only - see apps/unraid.py. The zip is kept as Unraid makes it,
        # so the USB Flash Creator restores it in one step.
        "key_required": False,
        "no_api_key": True,
        "url_placeholder": "http://192.168.1.10",
        "extra_fields": [
            {"name": "password", "label": "Root password", "type": "password", "required": True,
             "help": "Unraid's web UI has only the root user"},
        ],
        "multi_instance": True,
        "max_extra_instances": MAX_EXTRA_INSTANCES,
        "always_encrypted": True,
        "pins_certificate": True,
        "manual_restore": {
            "docs": "https://docs.backuparr.com/apps/unraid/",
            "steps": [
                {"title": "New or replacement drive", "steps": [
                    "Download the backup: a .zip of the whole boot device.",
                    "In the Unraid USB Flash Creator, choose Use custom, pick the downloaded .zip and write it to the USB flash drive.",
                    "Boot the server from it. On a new drive, move the license to it with Tools > Registration > Replace Key.",
                    "Check the disk assignments on Main before starting the array.",
                ]},
                {"title": "Internal boot", "steps": [
                    "Restore the backup to a USB flash drive as above and boot from it.",
                    "Switch to internal boot again (Tools > Internal Boot): Unraid copies the restored setup to the internal drive.",
                ]},
                {"title": "Single files", "steps": [
                    "Download the backup and open the .zip.",
                    "Copy the files you need from its config folder back to the same place on the boot device (the flash share, or /boot/config), then reboot.",
                ]},
            ],
        },
    },
    {
        "id": "customfolder",
        "label": "Custom folder",
        "icon": "custom-folder.svg",
        # Any one mounted folder, of an app Backuparr doesn't know (#338) - see
        # apps/customfolder.py. It isn't counted as an app in the docs.
        "key_required": False,
        "no_api_key": True,
        "no_url": True,
        "named": True,
        "no_version": True,
        "extra_fields": [
            {"name": "data_dir", "label": "Folder", "type": "text", "required": True, "placeholder": "/mnt/myapp",
             "help": "the app's folder as mounted here; read-write to restore"},
            {"name": "leave_out", "label": "Leave out", "type": "text", "option": True, "placeholder": "cache, logs",
             "help": "optional: files or folders in it to skip, separated by commas"},
        ],
        "multi_instance": True,
        "max_extra_instances": MAX_EXTRA_INSTANCES,
        "restore_fields": [
            {"name": "app_stopped", "type": "switch", "required": True, "label": "The app is stopped",
             "help": "nothing is using this folder"},
        ],
        "restore_warning": {"lead": "Stop the app first", "text": "- Backuparr can't always tell that it's running. The backup's files replace the ones in the folder, and files that aren't in the backup are left alone. Start the app again afterwards."},
    },
    {
        "id": "gitlab",
        "label": "GitLab",
        "icon": "gitlab.svg",
        # GitLab has no backup API (#269): it makes its own backups from cron,
        # with gitlab-ctl backup-etc for /etc/gitlab, into its backups folder,
        # mounted here read-only - see apps/gitlab.py. The token only reads
        # its version. The configuration backup holds gitlab-secrets.json, the
        # SSH host keys in Docker and the TLS keys in /etc/gitlab/ssl.
        "key_required": True,
        "key_label": "Access token",
        "key_help": "a token with only Metadata: Read, or read_user before GitLab 19.2 - see the docs",
        "url_placeholder": "http://gitlab",
        "extra_fields": [
            {"name": "data_dir", "label": "Backups folder", "type": "text", "required": True,
             "placeholder": "/mnt/gitlab-backups",
             "help": "GitLab's backups folder, as mounted here"},
        ],
        "always_encrypted": True,
        "pins_certificate": True,
        # GitLab's own restore, in the order its docs give: the secrets back
        # and reconfigured before the restore task.
        "manual_restore": {
            "docs": "https://docs.backuparr.com/apps/gitlab/",
            "steps": [
                {"title": "Docker", "steps": [
                    "Run the GitLab image of exactly this backup's version and edition, and let it start once.",
                    "Download the backup and unzip it: it holds GitLab's _gitlab_backup.tar and a gitlab_config_ tar of /etc/gitlab.",
                    "Put gitlab-secrets.json and gitlab.rb from that gitlab_config_ tar into GitLab's config volume, then restart the container.",
                    "Copy the _gitlab_backup.tar into GitLab's backups folder, then run docker exec -t gitlab chown git:git /var/opt/gitlab/backups/<file>.",
                    "Run docker exec -t gitlab gitlab-ctl stop puma, then the same with sidekiq.",
                    "Run docker exec -it gitlab gitlab-backup restore BACKUP=<the file's name without _gitlab_backup.tar>, with the DECOMPRESS_CMD matching GitLab's COMPRESS_CMD if its cron line sets one.",
                    "Prepare the database for queries: docker exec -t gitlab gitlab-psql -c 'SET statement_timeout = 0; ANALYZE;'.",
                    "Restart the container, then check it with docker exec -t gitlab gitlab-rake gitlab:check SANITIZE=true and gitlab-rake gitlab:doctor:secrets the same way.",
                ]},
                {"title": "Linux package", "steps": [
                    "Install exactly this backup's version and edition of GitLab, and run sudo gitlab-ctl reconfigure once.",
                    "Download the backup and unzip it: it holds GitLab's _gitlab_backup.tar and a gitlab_config_ tar of /etc/gitlab.",
                    "Put gitlab-secrets.json and gitlab.rb from that gitlab_config_ tar back in /etc/gitlab, then run sudo gitlab-ctl reconfigure.",
                    "Copy the _gitlab_backup.tar into /var/opt/gitlab/backups and run sudo chown git:git on it.",
                    "Run sudo gitlab-ctl stop puma, then sudo gitlab-ctl stop sidekiq.",
                    "Run sudo gitlab-backup restore BACKUP=<the file's name without _gitlab_backup.tar>, with the DECOMPRESS_CMD matching GitLab's COMPRESS_CMD if its cron line sets one.",
                    "Prepare the database for queries: sudo gitlab-psql -c 'SET statement_timeout = 0; ANALYZE;'.",
                    "Run sudo gitlab-ctl reconfigure and sudo gitlab-ctl restart, then check it with sudo gitlab-rake gitlab:check SANITIZE=true and sudo gitlab-rake gitlab:doctor:secrets.",
                ]},
            ],
        },
    },
    {
        "id": "mealie",
        "label": "Mealie",
        "icon": "mealie.svg",
        # Mealie's backup API (3.25.0 and newer, #287) - see apps/mealie.py.
        # Its database login is used only by restores on PostgreSQL, to check
        # it can restore.
        "key_required": True,
        "key_label": "API token",
        "key_help": "a long-lived API token of a dedicated admin account, from its profile's API Tokens page",
        "url_placeholder": "http://mealie:9000",
        "extra_fields": postgres_fields("mealie", name_help="Mealie's POSTGRES_DB; only restores use the database"),
        "postgres": True,
        "multi_instance": True,
        "max_extra_instances": MAX_EXTRA_INSTANCES,
        # Its signing key (.secret), API tokens, password hashes, reset and
        # invite tokens, AI providers' keys and notification URLs.
        "always_encrypted": True,
        "pins_certificate": True,
        "restore_warning": {"lead": "Replaces everything in Mealie", "text": "with the backup's - recipes, meal plans, users, households, settings, API tokens and files - and signs everyone out; Mealie makes a backup of its data first."},
    },
    {
        "id": "reactiveresume",
        "label": "Reactive Resume",
        "icon": "reactive-resume.svg",
        "icon_dark": "reactive-resume-light.svg",
        # One account per card (#270): its export over the API, saved as
        # Reactive Resume's own Export everything zip - see
        # apps/reactiveresume.py. A Read only key is enough.
        "key_required": True,
        "key_help": "a Read only key, from Settings > Developer > API keys",
        "url_placeholder": "http://reactive-resume:3000",
        "extra_fields": [],
        "multi_instance": True,
        "max_extra_instances": MAX_EXTRA_INSTANCES,
        # Resumes, letters, job applications with their contacts, and Career
        # notes are personal data.
        "always_encrypted": True,
        "pins_certificate": True,
        # Reactive Resume has no account import: each resume or letter is
        # imported from its JSON file as a new document.
        "manual_restore": {
            "docs": "https://docs.backuparr.com/apps/reactive-resume/",
            "steps": [
                {"title": "Import into Reactive Resume", "steps": [
                    "Download the backup and unzip it.",
                    "Sign in to Reactive Resume as the account to restore into.",
                    "On Documents, select Import (Choose a file in an account with no documents yet) and pick a JSON file from the backup's resumes folder: it comes back as a new resume, named after the person in it. Repeat for each one you want.",
                    "Import cover letters the same way, from its letters folder.",
                    "Add photos and attachments again by hand: they're in its uploads folder, and upload-manifest.json says which is which.",
                    "Job applications, Career data and account and sharing settings aren't imported: they stay in the backup as records.",
                ]},
            ],
        },
    },
    {
        "id": "stirlingpdf",
        "label": "Stirling-PDF",
        "icon": "stirling-pdf.svg",
        # Stirling-PDF's own database backup over its API (2.4.0 and newer,
        # #285), with login on and its built-in database - see
        # apps/stirlingpdf.py. The backup API is for admins only.
        "key_required": True,
        "key_help": "an admin's API key, from Settings > Preferences > API Keys",
        "url_placeholder": "http://stirling-pdf:8080",
        "extra_fields": [],
        "multi_instance": True,
        "max_extra_instances": MAX_EXTRA_INSTANCES,
        # The older API keys in plain text, password hashes, TOTP secrets
        # and the JWT signing keys.
        "always_encrypted": True,
        "pins_certificate": True,
        "restore_warning": {"lead": "Replaces Stirling-PDF's whole database", "text": "with the backup's: users, teams, API keys, shares, signing requests and settings; Stirling-PDF makes a backup of its data first."},
    },
    {
        "id": "silverbullet",
        "label": "SilverBullet",
        "icon": "silverbullet.svg",
        # SilverBullet has no backup API, so its data folder is mounted into
        # this container; the URL only gives its version and whether it's
        # running (3.0.0 and newer, #383) - see apps/silverbullet.py.
        "key_required": False,
        "no_api_key": True,
        "url_placeholder": "http://silverbullet:3000",
        "extra_fields": [
            {"name": "data_dir", "label": "Data folder", "type": "text", "required": True,
             "placeholder": "/mnt/silverbullet",
             "help": "SilverBullet's data folder (SB_FOLDER) as mounted here; read-write to restore"},
        ],
        # User password hashes, API tokens, SSO secrets and git keys.
        "always_encrypted": True,
        "restore_warning": {"lead": "Stop SilverBullet first", "text": "- the restore is refused while it's running. It writes the backup's whole data folder back, replacing each space's .git wholesale. Files that appeared after the backup are kept, except inside a space's .git. Start SilverBullet again afterwards."},
    },
]
# Backuparr's own backup, shown as an app card in Server (#165). Not an
# APP_META app: it has no URL or key, its switch is cfg["self_backup"], and
# its backups are always encrypted (self_backup.py).
SELF_APP = {"id": "backuparr", "label": "Backuparr", "icon": "logo.png", "category": "server", "always_encrypted": True}

# Each card's "?" opens its app's page on the docs site at "Setting it up".
# Radarr, Sonarr, Lidarr and Prowlarr share one page; every other app's page
# is named after its id. Backuparr's card links to its own backup's section.
DOCS_URL = "https://docs.backuparr.com/"
SETUP_SECTION = "setting-it-up"
_DOCS_PAGE = {"radarr": "servarr", "sonarr": "servarr", "lidarr": "servarr", "prowlarr": "servarr",
              "reactiveresume": "reactive-resume", "stirlingpdf": "stirling-pdf", "customfolder": "custom-folder"}


def docs_page(app_type):
    """The docs page (docs/apps/<page>.md) an app's card links to."""
    return _DOCS_PAGE.get(app_type, app_type)


SELF_APP["help_url"] = f"{DOCS_URL}security/#backuparrs-own-backup"
for _meta in APP_META:
    _meta["discoverable"] = _meta["id"] in DISCOVERABLE_APPS
    _meta["category"] = _APP_CATEGORY[_meta["id"]]
    _meta["help_url"] = f"{DOCS_URL}apps/{docs_page(_meta['id'])}/#{SETUP_SECTION}"

DEST_NAMES = ["local", "gdrive", "onedrive", "dropbox", "proton", "s3"]

# Default local-destination backup path - same volume as config.json.
DEFAULT_LOCAL_DIR = "/config/backuparr/backups"

# retention_days on a destination overrides the global one; None uses it (#133).
DEFAULT_DEST = {
    "local": {"enabled": True, "path": "", "retention_days": None},
    "gdrive": {
        "enabled": False,
        "client_id": "",
        "client_secret": "",
        "developer_key": "",
        "refresh_token": "",
        "folder_id": "",
        "folder_name": "",
        "retention_days": None,
    },
    "dropbox": {"enabled": False, "token": "", "retention_days": None},
    "onedrive": {
        "enabled": False,
        "token": "",
        "drive_id": "",
        "drive_type": "",
        "item_id": "",
        "retention_days": None,
    },
    # Its session is a file of its own (destinations/proton_cli.py), which says
    # whether it's connected. signed_in_at: when, to tell it from others in
    # the user's Proton account.
    "proton": {"enabled": False, "signed_in_at": "", "retention_days": None},
    "s3": {
        "enabled": False,
        **dict.fromkeys(s3_storage.SETTING_FIELDS, ""),
        "retention_days": None,
    },
}

# Fields POST /api/config can write per destination - excludes OAuth
# state (tokens, folder IDs), which only the dedicated connect routes set.
DEST_EDITABLE_FIELDS = {
    "local": {"enabled", "path", "retention_days"},
    "gdrive": {"enabled", "client_id", "client_secret", "developer_key", "retention_days"},
    "dropbox": {"enabled", "retention_days"},
    "onedrive": {"enabled", "retention_days"},
    "proton": {"enabled", "retention_days"},
    "s3": {"enabled", "retention_days", *s3_storage.SETTING_FIELDS},
}

# Drives the Settings > Destinations card generically.
DESTINATION_META = [
    {
        "id": "local",
        "label": "Local Storage",
        "icon": "local.svg",
        "description": "Written straight to this container's own volume - nothing to connect. Download any backup from the History tab.",
        "setup_help": {
            "title": "Local Storage",
            "intro": "No setup needed.",
            "steps": [
                {
                    "text": "Backups are written here, on the volume already mounted for this container:",
                    "code": "/config/backuparr/backups",
                    "link": None,
                },
                "To use another mounted volume, such as a NAS share, set a custom path below.",
            ],
            "links": [],
        },
    },
    {
        "id": "gdrive",
        "label": "Google Drive",
        "icon": "google-drive.svg",
        "description": "Backed up to a folder in your Google Drive. Click-through OAuth - no rclone config, no terminal.",
        "setup_help": {
            "title": "Connect Google Drive",
            "intro": "Google needs an OAuth client of your own for Backuparr: a one-time setup of about 5 minutes in Google Cloud Console.",
            "steps": [
                {
                    "text": "Create a Google Cloud project, or pick one you have. Billing isn't needed.",
                    "link": {"label": "Create a project", "url": "https://console.cloud.google.com/projectcreate"},
                },
                {
                    "text": "Enable the Google Drive API for that project.",
                    "link": {"label": "Enable the Google Drive API", "url": "https://console.cloud.google.com/apis/library/drive.googleapis.com"},
                },
                {
                    "text": "Enable the Google Picker API too: the Choose folder button uses it.",
                    "link": {"label": "Enable the Google Picker API", "url": "https://console.cloud.google.com/apis/library/picker.googleapis.com"},
                },
                {
                    "text": "Set up the Google Auth Platform: click Get started, enter an app name and your support email, and choose External under Audience. External doesn't make the app public.",
                    "link": {"label": "Google Auth Platform - Branding", "url": "https://console.cloud.google.com/auth/branding"},
                },
                {
                    "text": "On the Audience tab, add your Google account under Test users.",
                    "link": {"label": "Google Auth Platform - Audience", "url": "https://console.cloud.google.com/auth/audience"},
                },
                {
                    "text": "Still on the Audience tab, click Publish App and confirm. Don't skip this: while the app is in Testing, Google ends its connection every 7 days.",
                    "link": {"label": "Google Auth Platform - Audience", "url": "https://console.cloud.google.com/auth/audience"},
                },
                {
                    "text": "On the Data access tab, click Add or remove scopes, filter by Google Drive API, tick this scope (not .../auth/drive, which is full access) and click Update:",
                    "code": "https://www.googleapis.com/auth/drive.file",
                    "link": {"label": "Google Auth Platform - Data access", "url": "https://console.cloud.google.com/auth/scopes"},
                },
                {
                    "text": "On the Clients tab, click Create Client, choose Web application, and add this redirect URI:",
                    "redirect_uri": True,
                    "link": {"label": "Google Auth Platform - Clients", "url": "https://console.cloud.google.com/auth/clients"},
                },
                {
                    "text": "Click Create, and copy the Client ID and Client Secret now: Google shows the secret only once.",
                    "link": None,
                },
                {
                    "text": "Create an API key for the Choose folder button: Create Credentials > API key.",
                    "link": {"label": "Credentials", "url": "https://console.cloud.google.com/apis/credentials"},
                },
                {
                    "text": "Under API restrictions, choose Restrict key and select only Google Picker API.",
                    "link": None,
                },
                {
                    "text": "Leave Application restrictions at None.",
                    "link": None,
                },
                {
                    "text": "Paste the Client ID, Client Secret and API key below, save, and click Connect Google Drive. Google warns that the app isn't verified: click Advanced, then Go to (your app name) (unsafe).",
                    "link": None,
                },
            ],
            "links": [
                {"label": "Google Auth Platform - Clients", "url": "https://console.cloud.google.com/auth/clients"},
                {"label": "Google's guide to creating OAuth credentials", "url": "https://developers.google.com/identity/protocols/oauth2/web-server#creatingcred"},
                {"label": "Credentials - API keys", "url": "https://console.cloud.google.com/apis/credentials"},
            ],
        },
    },
    {
        "id": "onedrive",
        "label": "Microsoft OneDrive",
        "icon": "microsoft-onedrive.svg",
        "description": "Backed up to a dedicated app folder in your personal OneDrive. Uses rclone's own built-in Microsoft app - no Azure account, no app registration. Personal Microsoft accounts only, not work/school (Microsoft 365) accounts.",
        "setup_help": {
            "title": "Connect OneDrive",
            "intro": "Uses rclone's built-in Microsoft app, so there's nothing to register: you run one command on any computer with a browser.",
            "steps": [
                {
                    "text": "Download rclone on any computer with a web browser. It doesn't have to be the one Backuparr runs on.",
                    "link": {"label": "Download rclone", "url": "https://rclone.org/downloads/"},
                },
                {
                    "text": "Open a terminal there and run:",
                    "code": "rclone authorize onedrive",
                    "link": None,
                },
                {
                    "text": "Open the link it prints, sign in with your personal Microsoft account and approve access.",
                    "link": None,
                },
                {
                    "text": "Copy the block rclone then prints after \"Paste the following into your remote machine --->\", paste it below and click Connect OneDrive.",
                    "link": None,
                },
            ],
            "links": [
                {"label": "rclone downloads", "url": "https://rclone.org/downloads/"},
                {"label": "rclone's remote setup docs", "url": "https://rclone.org/remote_setup/"},
            ],
        },
    },
    {
        "id": "dropbox",
        "label": "Dropbox",
        "icon": "dropbox.svg",
        "description": "Backed up to a Backuparr folder in your Dropbox. Uses rclone's own built-in Dropbox app - no Dropbox developer account, no app registration.",
        "setup_help": {
            "title": "Connect Dropbox",
            "intro": "Uses rclone's built-in Dropbox app, so there's nothing to register: you run one command on any computer with a browser.",
            "steps": [
                {
                    "text": "Download rclone on any computer with a web browser. It doesn't have to be the one Backuparr runs on.",
                    "link": {"label": "Download rclone", "url": "https://rclone.org/downloads/"},
                },
                {
                    "text": "Open a terminal there and run:",
                    "code": "rclone authorize dropbox",
                    "link": None,
                },
                {
                    "text": "Open the link it prints, sign in to Dropbox and approve access.",
                    "link": None,
                },
                {
                    "text": "Copy the block rclone then prints after \"Paste the following into your remote machine --->\", paste it below and click Connect Dropbox.",
                    "link": None,
                },
                {
                    "text": "Backups are written to a folder named Backuparr in your Dropbox, created on the first backup.",
                    "link": None,
                },
            ],
            "links": [
                {"label": "rclone downloads", "url": "https://rclone.org/downloads/"},
                {"label": "rclone's Dropbox docs", "url": "https://rclone.org/dropbox/"},
                {"label": "rclone's remote setup docs", "url": "https://rclone.org/remote_setup/"},
            ],
        },
    },
    {
        "id": "proton",
        "label": "Proton Drive",
        "icon": "proton-drive.svg",
        "description": "Backed up to a Backuparr folder in your Proton Drive. You sign in on Proton's own page, so Backuparr never sees your password.",
        "setup_help": {
            "title": "Connect Proton Drive",
            "intro": "This is a third-party application not officially supported by Proton.",
            "steps": [
                {
                    "text": "Click Connect Proton Drive below. Proton's sign-in page opens in a new window. If your browser blocks it, click Open sign-in page.",
                    "link": None,
                },
                {
                    "text": "Sign in to Proton, with your 2FA code if you use one.",
                    "link": None,
                },
                {
                    "text": "On Confirm sign in, click Confirm. Proton calls Backuparr \"Proton Drive (third-party app)\", so only confirm a sign-in you've just started here.",
                    "link": None,
                },
                {
                    "text": "Close Proton's window. This page says Connected within a few seconds.",
                    "link": None,
                },
            ],
            "links": [{"label": "Proton Drive documentation", "url": f"{DOCS_URL}destinations/#proton-drive"}],
        },
    },
    {
        "id": "s3",
        "label": "Cloud Storage",
        "icon": "cloud-storage.svg",
        "description": "Back up to an S3-compatible bucket.",
        "providers": s3_storage.PROVIDERS,
        "setup_help": {
            "title": "Set up Cloud Storage",
            "intro": "Create a bucket and an access key pair with permission to list, read, write and delete its objects.",
            "steps": [
                "Choose a provider and enter the bucket name. For a service without a preset, choose Other S3-compatible "
                "and enter its endpoint and signing region.",
                "Enter the access key ID and secret access key. Use Test to check that Backuparr can list the bucket prefix.",
                "Click Save settings to start using this destination.",
            ],
            "links": [{"label": "Cloud Storage documentation", "url": f"{DOCS_URL}destinations/#cloud-storage"}],
        },
    },
]

def folder_in_use(cfg, app_id, field, folder, fields=()):
    """Another instance of app_id's app whose folder setting field is
    folder, holds it or is inside it, or None: each instance's mounted
    folder is its own (Dispatcharr's Data folder, #292), as a restore
    writes there. fields: the app's extra_fields, so a folder another
    instance's card hides (field_shown, #294) doesn't count."""
    if not folder or not isinstance(folder, str):
        return None
    mine = os.path.realpath(folder)
    spec = next((f for f in fields if f["name"] == field), None)
    for other in instance_ids(cfg):
        values = cfg["apps"].get(other) or {}
        theirs = values.get(field)
        if other == app_id or instance_type(other) != instance_type(app_id) or not isinstance(theirs, str) or not theirs:
            continue
        if spec is not None and not field_shown(fields, spec, values):
            continue
        theirs = os.path.realpath(theirs)
        if mine == theirs or mine.startswith(theirs.rstrip("/") + "/") or theirs.startswith(mine.rstrip("/") + "/"):
            return other
    return None


def valid_schedule(schedule):
    """Whether cron_schedule is the 5-field cron schedule Settings accepts. One
    saved before an update can stop being one: croniter 7.0 rejects some forms
    6.x took, such as non-ASCII digits (#166)."""
    return isinstance(schedule, str) and len(schedule.split()) == 5 and croniter.is_valid(schedule)


def next_run(schedule, now=None):
    """When the schedule next runs, as an ISO time with its UTC offset, or None
    for one that isn't valid or never comes. The schedule is in this
    container's time zone, which can differ from the browser's."""
    if not valid_schedule(schedule):
        return None
    try:
        return croniter(schedule, now or datetime.now()).get_next(datetime).astimezone().isoformat(timespec="minutes")
    except CroniterBadDateError:  # a date that never comes, such as 30 February
        return None


DEFAULTS = {
    "request_headers": [],
    "retention_days": 7,
    "cron_schedule": "0 3 * * *",
    "notify_url": "",
    "bazarr_backup_dir": "",
    # Ids of removed extra instances. Their backups are kept, so an id is
    # never given to another instance.
    "removed_instances": [],
    # Back up Backuparr's own configuration at the end of each full run (#110).
    "self_backup": True,
    # Home Assistant's read-only status routes (#170): on, and the SHA-256 of
    # their bearer token. Set only by /api/ha/token and /api/ha/disable.
    "ha_enabled": False,
    "ha_token_hash": "",
    # Plain HTTP closed, HTTPS only (#177). Set only by /api/https/only;
    # BACKUPARR_HTTPS_ONLY overrides it.
    "https_only": False,
    # Whether the user has confirmed saving the encryption key; until then
    # the web UI shows it and allows nothing else. Set by Backuparr only.
    "secrets_key_acknowledged": False,
    # Whether the "Backups are now encrypted" notice has been seen (#147). A
    # config from before 3.0 has no value, so it shows once; a new install
    # starts with it seen.
    "encryption_notice_acknowledged": False,
    # The first start of 3.0 makes Backuparr's own backup once, as those from
    # before 3.0 no longer restore (#162): whether that's been tried (a config
    # from before 3.0 has no value; a new install starts with it tried), and
    # whether it worked (the notice above then says so). Set by Backuparr only.
    "upgrade_self_backup_tried": False,
    "upgrade_self_backup_made": False,
    "apps": {name: dict(DEFAULT_APP) for name in APP_NAMES},
    "destinations": {name: dict(DEFAULT_DEST[name]) for name in DEST_NAMES},
}

_key_acknowledged = False


def secrets_key_acknowledged():
    """Checked on every API request, so it reads only this one field and
    remembers a yes. No config.json yet is a new install: not saved. One
    that can't be read counts as saved, as in holds_settings() (#262):
    otherwise the key would be shown again and every call refused with
    that, hiding the real error. That yes isn't remembered, so once the
    file is fixed, or deleted to start over, its own answer counts."""
    global _key_acknowledged
    if not _key_acknowledged:
        try:
            with open(CONFIG_PATH, encoding="utf-8") as f:
                _key_acknowledged = json.load(f).get("secrets_key_acknowledged") is True
        except FileNotFoundError:
            return False
        except (OSError, ValueError, AttributeError):
            return True
    return _key_acknowledged


def holds_settings():
    """True once Backuparr holds stored secrets, or its key was confirmed
    saved. A lost login is then only replaced with the encryption key (#123):
    without it, deleting auth.json would hand those secrets to whoever sets
    up next. Read from the file itself, not the cached flag; an unreadable
    config.json counts as holding settings."""
    try:
        with open(CONFIG_PATH, encoding="utf-8") as f:
            raw = f.read()
    except FileNotFoundError:
        return False
    except OSError:
        return True
    if secrets_crypto.PREFIX in raw:
        return True
    try:
        return json.loads(raw).get("secrets_key_acknowledged") is True
    except (ValueError, AttributeError):
        return True


def acknowledge_secrets_key():
    global _key_acknowledged
    with editing_config() as cfg:
        cfg["secrets_key_acknowledged"] = True
    _key_acknowledged = True


def forget_secrets_key_acknowledged():
    """Reset: the next install's key has to be saved again."""
    global _key_acknowledged
    _key_acknowledged = False


def instance_type(instance_id):
    """The app an instance id runs ("radarr" for radarr-4k), or None if
    it isn't a well-formed instance id."""
    if instance_id in APP_NAMES:
        return instance_id
    if not isinstance(instance_id, str) or len(instance_id) > _MAX_INSTANCE_ID_LENGTH:
        return None
    match = _EXTRA_INSTANCE_ID.fullmatch(instance_id)
    return match.group(1) if match else None


def instance_ids(cfg):
    """Every configured instance id, each app's extra instances right after
    its first one."""
    extras = {}
    for instance_id in cfg["apps"]:
        if instance_id not in APP_NAMES and instance_type(instance_id):
            extras.setdefault(instance_type(instance_id), []).append(instance_id)
    return [i for name in APP_NAMES for i in [name, *sorted(extras.get(name, []))]]


def _secret_fields(cfg):
    """(ref, container_dict, key) for every value encrypted at rest - an
    explicit allowlist, not "encrypt everything". `ref` names the field the
    same way across saves, so adding or removing an instance never lines up
    one field's stored value with another."""
    fields = []
    for instance_id in instance_ids(cfg):
        app = cfg["apps"][instance_id]
        fields.append((("apps", instance_id, "api_key"), app, "api_key"))
        if instance_type(instance_id) in PASSWORD_APPS:
            fields.append((("apps", instance_id, "password"), app, "password"))
        for key in SECRET_EXTRA_FIELDS.get(instance_type(instance_id), ()):
            if key in app:  # extra fields aren't in DEFAULT_APP until a card saves one
                fields.append((("apps", instance_id, key), app, key))
    for dest, key in (("gdrive", "client_secret"), ("gdrive", "developer_key"), ("gdrive", "refresh_token"),
                      ("onedrive", "token"), ("dropbox", "token"),
                      ("s3", "access_key_id"), ("s3", "secret_access_key")):
        fields.append((("destinations", dest, key), cfg["destinations"][dest], key))
    fields.append((("notify_url",), cfg, "notify_url"))
    rows = cfg.get("request_headers", [])
    if not isinstance(rows, list) or any(not isinstance(row, dict) or not isinstance(row.get("value"), str) for row in rows):
        raise ConfigError("request_headers must be a list of name/value pairs")
    # A header row is the same field only at the same position with the same name.
    fields.extend((("request_headers", index, row.get("name")), row, "value") for index, row in enumerate(rows))
    return fields


def _merge_defaults(data):
    merged = copy.deepcopy(DEFAULTS)
    for key, value in data.items():
        if key not in ("apps", "destinations"):
            merged[key] = value
    apps = data.get("apps", {})
    for name in APP_NAMES:
        merged["apps"][name].update(apps.get(name, {}))
    for instance_id, app_data in apps.items():
        if instance_id not in APP_NAMES and instance_type(instance_id):
            merged["apps"][instance_id] = {**DEFAULT_INSTANCE, **app_data}
    destinations = data.get("destinations", {})
    for name in DEST_NAMES:
        merged["destinations"][name].update(destinations.get(name, {}))
    return merged


def _stored_secret_fields():
    """The secret fields as config.json holds them now (still encrypted),
    by _secret_fields() ref, or {} if it can't be read."""
    try:
        with open(CONFIG_PATH) as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return {}
        return {ref: (container, key) for ref, container, key in _secret_fields(_merge_defaults(data))}
    except (OSError, ValueError, ConfigError, AttributeError, TypeError):
        return {}


def _read_stored():
    """config.json as it's stored: its secrets still encrypted, no defaults
    filled in. Raises FileNotFoundError, or ConfigError saying what to do."""
    try:
        with open(CONFIG_PATH) as f:
            data = json.load(f)
    except json.JSONDecodeError as exc:
        raise ConfigError(
            f"{CONFIG_PATH} isn't valid JSON ({exc.msg}, line {exc.lineno}) - fix it, or delete the file to start over with defaults"
        ) from exc
    if not isinstance(data, dict):
        raise ConfigError(f"{CONFIG_PATH} should hold a JSON object - fix it, or delete the file to start over with defaults")
    return data


def stored_setting(key):
    """One plain setting as config.json holds it, or None when it or the file
    isn't there - without decrypting every secret, as load_config() does.
    Raises ConfigError (or OSError) like load_config() for a file that can't
    be used."""
    try:
        return _read_stored().get(key)
    except FileNotFoundError:
        return None


def load_config():
    # Under the lock: a first start, or a legacy plaintext secret, saves.
    with CONFIG_LOCK:
        return _load_config()


def _load_config():
    try:
        data = _read_stored()
    except FileNotFoundError:  # any other error is raised: the settings are there
        cfg = copy.deepcopy(DEFAULTS)
        cfg["encryption_notice_acknowledged"] = True  # new: there's no change to tell about
        cfg["upgrade_self_backup_tried"] = True  # nor old backups of itself
        save_config(cfg)
        return cfg

    merged = _merge_defaults(data)

    # Decrypt in place; a legacy plaintext value gets re-saved encrypted.
    needs_migration = False
    for _ref, container, key in _secret_fields(merged):
        raw = container.get(key, "")
        if raw and not raw.startswith(secrets_crypto.PREFIX):
            needs_migration = True
        container[key] = secrets_crypto.decrypt(raw)

    try:
        validate_request_headers(merged["request_headers"], instance_ids(merged))
    except RequestHeadersError as exc:
        raise ConfigError(str(exc)) from None
    if needs_migration:
        save_config(merged)

    return merged


@contextlib.contextmanager
def editing_config():
    """The config to change in the with block, saved at its end (not if it
    raises), with no other change to config.json in between."""
    with CONFIG_LOCK:
        cfg = load_config()
        yield cfg
        save_config(cfg)


def save_config(cfg):
    with CONFIG_LOCK:
        _save_config(cfg)


def _save_config(cfg):
    try:
        validate_request_headers(cfg.get("request_headers", []), instance_ids(cfg))
    except RequestHeadersError as exc:
        raise ConfigError(str(exc)) from None
    to_write = copy.deepcopy(cfg)
    stored = _stored_secret_fields()
    kept = 0
    for ref, container, key in _secret_fields(to_write):
        value = container.get(key, "")
        old = stored.get(ref)
        # A secret the current key can't decrypt loads as "" - saving that
        # would erase it for good. Keep it encrypted as it is, unless a new
        # value was entered (or a header row was replaced).
        if not value and old is not None and secrets_crypto.undecryptable(old[0].get(old[1], "")):
            container[key] = old[0][old[1]]
            kept += 1
            continue
        container[key] = secrets_crypto.encrypt(value)
    if kept:
        log.warning("kept %d stored secret(s) that the current encryption key can't decrypt - "
                    "restore the original key (secrets.key or BACKUPARR_SECRETS_KEY) to use them again", kept)

    atomic_file.write_private(CONFIG_PATH, json.dumps(to_write, indent=2))


def enabled_apps(cfg):
    """Enabled instance ids, e.g. ["radarr", "radarr-4k", "sonarr"]."""
    return [name for name in instance_ids(cfg) if cfg["apps"][name].get("enabled")]


def self_backup_on(cfg):
    """Whether Backuparr's own backup is on (#110): its card's switch, on
    unless it's turned off."""
    return cfg.get("self_backup", True) is not False


def run_app_ids(cfg):
    """What a full run backs up: each enabled app and instance, then
    Backuparr itself while its own backup is on."""
    return [*enabled_apps(cfg), *([SELF_APP["id"]] if self_backup_on(cfg) else [])]


# These take an app or an instance id: an instance shares its app's metadata.
def app_meta(name):
    return next((m for m in APP_META if m["id"] == instance_type(name)), None)


def field_shown(fields, field, values):
    """Whether field, one of an app's extra_fields (fields), is shown on its
    card for these settings (a card's values): one without show_if always
    is; one with it while every field of any one condition has one of its
    values, an unset one taken at its field's default. A hidden field is
    neither required nor used (#294)."""
    conditions = field.get("show_if")
    if not conditions:
        return True
    defaults = {f["name"]: f.get("default", "") for f in fields}

    def value(name):
        found = values.get(name)
        return found if found not in (None, "") else defaults.get(name, "")
    return any(all(value(name) in allowed for name, allowed in condition.items()) for condition in conditions)


def restore_warning_for(name, file):
    """The Restore tab's warning for this backup of app name, or None: its
    restore_warning, or for an app with two kinds of backup (#294) the one
    whose "files" pattern matches the backup's name."""
    warning = (app_meta(name) or {}).get("restore_warning")
    if isinstance(warning, list):
        return next((w for w in warning if re.search(w["files"], file or "")), None)
    return warning


def has_metadata_option(name):
    """Whether the app's card has Include metadata (#196): Jellyfin, Emby, Plex."""
    return any(f["name"] == "metadata" for f in (app_meta(name) or {}).get("extra_fields", []))


def recorded_metadata(name, entry):
    """Whether a backup holds the app's metadata, from its manifest entry: a
    Jellyfin, Emby or Plex backup recorded before the switch existed holds
    none; None for an unrecorded backup or any other app."""
    if entry is None or not has_metadata_option(name):
        return None
    return entry.get("metadata", False)


def app_label(app_id, app_cfg=None):
    """An app or instance id's name as its card shows it: "Pi-hole",
    "Radarr (4K)" - an instance's own name from its settings, or the end of
    its id. A "named" app's first card has a name too (#338)."""
    if app_id == SELF_APP["id"]:
        return SELF_APP["label"]
    meta = app_meta(app_id)
    if not meta:
        return app_id
    first = instance_type(app_id) == app_id
    own = (app_cfg or {}).get("name") if meta.get("named") or not first else None
    name = own or app_id[len(meta["id"]) + 1:]
    return f"{meta['label']} ({name})" if name else meta["label"]


def key_required(name):
    return (app_meta(name) or {}).get("key_required", True)


def needs_url(name):
    """Whether an app is reached at a URL: all but Custom folder (#338)."""
    return not (app_meta(name) or {}).get("no_url")


def has_version(name):
    """Whether an app can say its version, which its restores compare: all but
    Custom folder (#338)."""
    return not (app_meta(name) or {}).get("no_version")


def restore_supported(name):
    """Whether Backuparr restores the app itself. An app with manual_restore
    gets a download and steps on the Restore tab instead (#151), or beside
    Backuparr's restore when they're "alongside_restore" (#283)."""
    manual = (app_meta(name) or {}).get("manual_restore")
    return not manual or bool(manual.get("alongside_restore"))


def always_encrypted(name):
    return bool((app_meta(name) or {}).get("always_encrypted"))


def encrypts(cfg, name):
    """Whether an app or instance's backups are encrypted (#147): always for an
    always_encrypted app, otherwise unless its card turned it off."""
    return always_encrypted(name) or cfg["apps"].get(name, {}).get("encrypt", True) is not False


def acknowledge_encryption_notice():
    with editing_config() as cfg:
        cfg["encryption_notice_acknowledged"] = True


def mark_upgrade_self_backup(made=False):
    """Records that the first start of 3.0 tried its self-backup (#162), and
    that it worked when made."""
    with editing_config() as cfg:
        cfg["upgrade_self_backup_tried"] = True
        cfg["upgrade_self_backup_made"] = cfg.get("upgrade_self_backup_made") is True or made


def enabled_destinations(cfg):
    return [name for name in DEST_NAMES if cfg["destinations"][name].get("enabled")]


# Settings takes any positive number of days, such as 999999 for "keep
# forever": counted back from now, a century still gives a date.
MAX_RETENTION_DAYS = 36_500


def retention_days(cfg, dest_id):
    """How many days a destination keeps backups: its own retention_days,
    or the global one when it has none (#133) - or a hand-edited one that
    isn't a positive whole number, as the default is used for a global one
    that isn't. MAX_RETENTION_DAYS at most."""
    own = cfg["destinations"].get(dest_id, {}).get("retention_days")
    if not (isinstance(own, int) and not isinstance(own, bool) and own >= 1):
        value = cfg.get("retention_days")
        try:
            own = 0 if isinstance(value, bool) else int(value)
        except (TypeError, ValueError, OverflowError):
            own = 0
        if own < 1:
            own = DEFAULTS["retention_days"]
    return min(own, MAX_RETENTION_DAYS)

