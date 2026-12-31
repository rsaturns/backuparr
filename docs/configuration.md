---
title: Configuration reference
nav_order: 13
---

# Configuration reference

`config.json`, edited in the web UI or by hand. Fields marked "don't edit"
are set by Backuparr.

## Apps

Each app's settings are under `apps.<id>`: the app's id (`radarr`, `pihole`)
or an extra instance's (`radarr-4k`).

| Field | Purpose |
|---|---|
| `enabled`, `url`, `api_key` | As on the Settings tab |
| `encrypt` | Encrypt its backups (default `true`); ignored for an app that's always encrypted - see [Encrypted backups](security.md#encrypted-backups) |
| `name` | An extra instance's name, and the first Custom folder's. Radarr, Sonarr, Lidarr, Whisparr, Bookshelf, Pi-hole, OPNsense, pfSense, UniFi, Immich, Dispatcharr, Home Assistant, Unraid, Synology DSM, QNAP QuTS hero, Reactive Resume, Mealie, Stirling-PDF, Portainer, TrueNAS, AdGuard Home, Technitium DNS Server, Audiobookshelf, Jellystat, LiteLLM and Custom folder can have [extra instances](settings.md#more-than-one-instance), with the same fields as the first |
| `username`, `password` | A login: Radarr's, Sonarr's, Lidarr's, Whisparr's and Prowlarr's own, only if it asks every address to log in ([note](apps/servarr.md)); Bookshelf's own ([note](apps/bookshelf.md)); Bazarr's, only if its web auth is `Basic`; NZBGet's Control user; the pfSense, UniFi, Synology DSM and QNAP QuTS hero account; the TrueNAS account its `api_key` belongs to (a `username` only); Unraid's root `password`; an AdGuard Home user, which can change every setting. Passwords are encrypted at rest |
| `trusted_cert` | The self-signed certificate trusted on the card, for OPNsense, pfSense, UniFi, Unraid, Synology DSM, QNAP QuTS hero, Home Assistant, Bitwarden, Dispatcharr, GitLab, Reactive Resume, Mealie, Stirling-PDF, Portainer, TrueNAS, AdGuard Home, Technitium DNS Server, Audiobookshelf, Jellystat and LiteLLM: `{"sha256", "subject", "not_after"}`; set by **Trust** |
| `db_host`, `db_port`, `db_name`, `db_username`, `db_password`, `db_tls` | The PostgreSQL database of Radarr, Sonarr, Lidarr, Whisparr, Prowlarr, Bookshelf, Bazarr, Seerr or Vaultwarden, when the app keeps its data there, and LiteLLM's, always (all but `db_port` and `db_tls` are required): see [PostgreSQL databases](postgresql.md). Mealie's, for its restores only: see [Restoring on PostgreSQL](apps/mealie.md#restoring-on-postgresql). `db_password` is encrypted at rest; `db_tls` requires TLS (default `false`) |
| `db_trusted_cert` | That database's self-signed certificate, trusted on the card: as `trusted_cert`, set by **Trust** |

These are under `apps.<id>` too, for one app:

| Field | Purpose |
|---|---|
| `jellyfin.backup_dir` | Jellyfin's mounted backups folder - required |
| `emby.data_dir` | Emby's mounted data folder (its `/config`) - required |
| `plex.data_dir` | Plex's mounted `Plex Media Server` folder - required |
| `jellyfin.metadata`, `emby.metadata`, `plex.metadata` | Include metadata: `true` adds the app's metadata (posters and artwork) to its backups; default `false` |
| `seerr.data_dir` | Seerr's mounted config folder (its `/app/config`) - required |
| `seerr.db_postgresql` | Uses PostgreSQL: `true` when Seerr keeps its data in PostgreSQL (its `DB_TYPE` is `postgres`), as Seerr doesn't say; default `false` |
| `lazylibrarian.data_dir` | LazyLibrarian's mounted data folder (its `/config`) - required |
| `navidrome.data_dir` | Navidrome's mounted data folder (its `/data`) - required |
| `silverbullet.data_dir` | SilverBullet's mounted data folder (its `SB_FOLDER`) - required |
| `bitwarden.data_dir` | Bitwarden's mounted `bwdata` folder (standard install) or lite's mounted backups folder - required |
| `vaultwarden.data_dir` | Vaultwarden's mounted data folder (its `/data`) - required |
| `vaultwarden.db_postgresql` | Vaultwarden uses PostgreSQL: `true` when Vaultwarden keeps its data in PostgreSQL (its `DATABASE_URL` starts with `postgresql://` or `postgres://`), as Vaultwarden doesn't say; default `false` |
| `dispatcharr.data_dir` | Dispatcharr's mounted data folder (its `/data`), for the files its backups leave out - optional; each instance has its own |
| `customfolder.data_dir` | A [Custom folder](apps/custom-folder.md)'s mounted folder - required; each has its own. It has no `url` or `api_key` |
| `customfolder.leave_out` | What its backups skip: names or paths from the top of the folder, separated by commas |
| `gitlab.data_dir` | GitLab's mounted backups folder (`/var/opt/gitlab/backups` in GitLab) - required |
| `adguardhome.method` | `folders` (the default: its mounted folders) or `api` (only the settings its API returns); a backup is only restored the way it was made |
| `adguardhome.config_dir`, `adguardhome.work_dir` | AdGuard Home's mounted `/opt/adguardhome/conf` and `/opt/adguardhome/work` - required for `folders`; each instance has its own |
| `adguardhome.querylog` | Include query log and statistics, for `folders`: `true` adds the query log and `stats.db`; default `false` |
| `technitium.include_logs` | Include log files: `true` adds Technitium's own log files; default `false`. Its `api_key` is a token of a user with only Settings: Delete |
| `litellm.salt_key` | LiteLLM's `LITELLM_SALT_KEY`, or its master key without one (encrypted at rest) - optional. Its `api_key` is a virtual key that only reads its version |
| `litellm.config_file` | LiteLLM's mounted `config.yaml` - optional |
| `opnsense.api_secret` | The secret of OPNsense's API key (encrypted at rest) - required |
| `portainer.backup_password` | Portainer's own backup password (encrypted at rest): Portainer encrypts its backups with it too - optional. Its `api_key` is an admin's access token |
| `unifi.backup` | On UniFi OS: `everything` (UniFi OS's own backup, the default; needs a Super Admin) or `network` (UniFi Network's) |
| `unifi.history` | Statistics kept in a UniFi Network backup: `settings` (the default), `7`, `30`, `90`, `365` (days) or `all` |
| `unifi.install_type` | `unifi-os` or `standalone`, set by **Test connection** - don't edit |
| `synology.device_token`, `qnap.device_token` | The remembered sign-in after a 2FA code (encrypted at rest), set by **Test connection** - don't edit |
| `homeassistant.history` | Back up Home Assistant's history (default `true`) |
| `homeassistant.media`, `homeassistant.share`, `homeassistant.local_apps` | Back up the Media, Share and Local apps folders, on HA OS and Supervised (default `false`) |
| `homeassistant.apps` | Apps to back up, on HA OS and Supervised: `none` (the default), `all` or `chosen` |
| `homeassistant.chosen_apps` | The apps picked when `apps` is `chosen`: `[{"slug", "name"}]` |
| `homeassistant.install_type` | `core` or `supervisor`, set by **Test connection** - don't edit |

## Destinations

Each destination's settings are under `destinations.<id>`: `local`,
`gdrive`, `onedrive`, `dropbox`, `proton` or `s3`.

| Field | Purpose |
|---|---|
| `enabled` | Whether the destination is used |
| `retention_days` | This destination's own retention in days; `null` (the default) uses the default retention |
| `local.path` | Local Storage's folder; defaults to `/config/backuparr/backups` |
| `gdrive.client_id`, `gdrive.client_secret`, `gdrive.developer_key` | Google Drive's OAuth client and API key, from the Setup guide |
| `gdrive.refresh_token`, `gdrive.folder_id`, `gdrive.folder_name` | Set by **Connect Google Drive** and **Choose folder** - don't edit |
| `onedrive.token`, `onedrive.drive_id`, `onedrive.drive_type`, `onedrive.item_id` | Set by **Connect OneDrive** - don't edit |
| `dropbox.token` | Set by **Connect Dropbox** - don't edit |
| `proton.signed_in_at` | When **Connect Proton Drive** signed in - don't edit. The session itself is in the `proton-drive` folder beside `config.json`, encrypted |
| `s3.provider` | `aws`, `backblaze`, `cloudflare`, `wasabi`, `minio`, or `other` |
| `s3.endpoint`, `s3.region` | Provider's S3 API endpoint and bucket region, where applicable |
| `s3.bucket`, `s3.prefix` | Existing bucket and relative path within it. A blank prefix uses `Backuparr` |
| `s3.access_key_id`, `s3.secret_access_key` | Bucket access key pair, encrypted at rest |

## Schedule and other settings

| Field | Purpose |
|---|---|
| `retention_days` | The default retention: delete backups older than this, per app and destination, always keeping each app's newest (default 7) |
| `cron_schedule` | 5-field cron schedule (default `0 3 * * *`) |
| `notify_url` | Optional summary after every run - see [Notifications](notifications.md) |
| `request_headers` | [Service authentication headers](settings.md#service-authentication-headers): `[{"name": "Proxy-Authorization", "value": "Basic …", "apps": ["radarr"]}]`; omit `apps` for every app |
| `bazarr_backup_dir` | Bazarr's mounted config/backup folder, for restores |

## Backuparr's own card

| Field | Purpose |
|---|---|
| `self_backup` | Back up Backuparr's own configuration, encrypted, at the end of each full run (default `true`) - see [Backuparr's own backup](security.md#backuparrs-own-backup) |
| `https_only` | Plain HTTP closed, HTTPS only (default `false`); `BACKUPARR_HTTPS_ONLY` overrides it - see [HTTPS](security.md#https) |
| `ha_enabled`, `ha_token_hash` | The [Home Assistant](home-assistant.md) integration's switch and its token's SHA-256 - don't edit |

## Set by Backuparr

| Field | Purpose |
|---|---|
| `secrets_key_acknowledged` | Set once you've confirmed saving your encryption key - don't edit |
| `encryption_notice_acknowledged` | Set once the "Backups Are Now Encrypted" notice has been seen - don't edit |
| `upgrade_self_backup_tried`, `upgrade_self_backup_made` | Set once the first start of 3.0 has made Backuparr's own backup, and whether it worked - don't edit |
| `removed_instances` | The ids of removed extra instances: their backups are kept, so an id isn't used again - don't edit |

## Other files

Beside `config.json`, Backuparr keeps these. Don't edit them.

| File | What it holds |
|---|---|
| `manifest.json` | [The backup record](backups.md#the-backup-record) |
| `run_logs.json` | [Run logs](backups.md#run-logs) |
| `app_copies.json` | The copies apps keep that Backuparr still has to delete: see [The app's own copy](backups.md#the-apps-own-copy). It's there only while there's one. |
