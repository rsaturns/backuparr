---
title: Features
nav_order: 2
---

# Features

## Apps

Backuparr backs up 42 apps:

- Radarr
- Sonarr
- Lidarr
- Whisparr (v2 and v3)
- Bookshelf
- Prowlarr
- Profilarr
- Bazarr
- Tdarr (2 and 3)
- LazyLibrarian
- SABnzbd
- NZBGet
- Tautulli
- Jellyfin
- Emby
- Plex
- Seerr
- Immich (its database)
- Dispatcharr
- Audiobookshelf
- Navidrome
- Jellystat
- AdGuard Home
- Pi-hole (v6)
- Technitium DNS Server
- OPNsense
- pfSense
- UniFi
- Bitwarden (self-hosted)
- Vaultwarden
- Home Assistant
- GitLab (self-hosted)
- Mealie
- Reactive Resume (self-hosted)
- Stirling-PDF
- SilverBullet
- LiteLLM
- Portainer (its settings)
- Unraid (its boot device)
- Synology DSM (its settings)
- QNAP QuTS hero (its settings)
- TrueNAS (its configuration)
{: .columns-2 }

See [Apps](apps/index.md) for how each one is backed up and restored.

- **Any other app's folder,** with [Custom folder](apps/custom-folder.md): mount
  it, and it's backed up, checked, encrypted, kept and restored like the rest.
- **Through each app's own API,** for most apps. Jellyfin, Emby, Plex, Seerr,
  LazyLibrarian, Navidrome, SilverBullet, Bitwarden, Vaultwarden and GitLab
  also need a folder mounted into Backuparr, and Dispatcharr can take one for
  its files. AdGuard Home is
  backed up from its two mounted folders, or only its settings over its API.
- **PostgreSQL databases** of Radarr, Sonarr, Lidarr, Whisparr, Prowlarr,
  Bookshelf, Bazarr, Seerr and Vaultwarden are backed up and restored with
  the app's settings, and LiteLLM's with its salt key and `config.yaml`. Mealie's own backups hold its database, and its
  restores on PostgreSQL check the database login first. See
  [PostgreSQL databases](postgresql.md).
- **Include metadata** on Jellyfin, Emby and Plex adds their posters, artwork
  and saved metadata, custom artwork too. History shows which backups have it.
- **Up to 10 extra instances** each of Radarr, Sonarr, Lidarr, Whisparr,
  Bookshelf, AdGuard Home, Pi-hole, Technitium DNS Server, OPNsense, pfSense, UniFi, Immich, Dispatcharr, Audiobookshelf, Jellystat, Home Assistant,
  Mealie, Reactive Resume, Stirling-PDF, LiteLLM, Portainer, Unraid, Synology DSM, QNAP QuTS hero and TrueNAS, such as a 4K Radarr or a second firewall. See
  [More than one instance](settings.md#more-than-one-instance).
- **Prowlarr discovery** fills in the apps Prowlarr already knows, API keys
  included. See [Prowlarr discovery](settings.md#prowlarr-discovery).
- **Test connection** on every app card.
- **Logins and 2FA:** logins for Radarr, Sonarr, Lidarr, Whisparr, Prowlarr
  and Bookshelf when they ask for one (see [the note](apps/servarr.md) and
  [Bookshelf](apps/bookshelf.md)), and 2FA codes for
  [Synology DSM](apps/synology.md#2-factor-sign-in) and
  [QNAP QuTS hero](apps/qnap.md#2-step-verification).
- **Apps behind an authenticating reverse proxy.** See
  [Service authentication headers](settings.md#service-authentication-headers).
- **Self-signed certificates** are trusted on the app's card by their
  fingerprint (pinned), never skipped. A changed one stops backups until it's
  trusted again. See [Trusting a certificate](settings.md#trusting-a-certificate).

## Destinations

- **Local Storage, Google Drive, OneDrive, Dropbox, Proton Drive and
  S3-compatible Cloud Storage.** Every run uploads to each one you enable. See
  [Destinations](destinations.md).
- **Cloud connections** are made in the web UI, with no rclone config.
- **An optional bandwidth cap** for uploads and downloads (`RCLONE_BWLIMIT`),
  except on Proton Drive.

## Backups

- **Scheduled backups** (daily, weekly, every few hours or any cron
  schedule), and **Run backup now** for every app or just one.
- **Checked before upload.** A damaged backup isn't uploaded, and the app
  shows as failed with the reason.
- **Retention by age,** set once or per destination, always keeping each app's
  newest backup.
- **How much room backups need:** what each run uploads and, on each
  destination, the room its retention needs beside what's used and free.
  Settings shows it under each retention field as you change it.
- **The app's own copy** is kept until Backuparr's backup is confirmed good.
  See [The app's own copy](backups.md#the-apps-own-copy).
- **Logs:** a live log while a backup runs, and each app's log from every run,
  kept with its backups.
- **History** lists, downloads and deletes backups on each destination, with
  the app version each backup came from.
- **Notifications:** a summary after every run to Discord, Slack, Telegram,
  Gotify, ntfy or any webhook. See [Notifications](notifications.md).

See [Backups and history](backups.md).

## Restores

- **From the web UI,** with live progress and a log.
- **Apps restored by hand** - Profilarr, OPNsense, pfSense, UniFi,
  Bitwarden, GitLab, Reactive Resume, Unraid, Synology DSM and QNAP QuTS
  hero - get the download (decrypted), the version the backup is from and the
  steps on the Restore tab instead.
- **The exact app version:** a backup is only restored onto the version it
  came from. When the versions differ, the message names the version to
  install.
  [Custom folder](apps/custom-folder.md) can't say its app's version, so it
  isn't checked.
- **Only backups Backuparr made:** each download must match the checksum
  recorded when the backup was made, and one without a record isn't restored.
- **Restore to a different target**: a one-off URL and key (for a Custom folder,
  another folder), for a rebuilt server or a trial restore.

See [Restoring](restoring.md).

## Home Assistant

- **A read-only status** for Home Assistant, opened by a token of its own. See
  [Home Assistant](home-assistant.md).
- **The [Backuparr integration](https://github.com/rsaturns/ha-backuparr)**
  for Home Assistant: a problem sensor for every app's backups, set up from
  Home Assistant's UI.

## Backuparr's own backup

- **At the end of each full run,** Backuparr backs up its own settings, cloud
  connections, login, backup record, run logs and the copies it still has to
  delete in apps to every destination, encrypted with your encryption key.
- **Its own card** is under Server, and Run & Status can back it up on its
  own.
- **To restore it,** use the setup screen on a new install, or Settings on a
  running one.

See [Restoring Backuparr itself](restoring.md#restoring-backuparr-itself).

## Security

- **An admin login,** a lockout after repeated wrong passwords, and a password
  change from the user menu.
- **A forgotten password** can be replaced with your encryption key, keeping
  your settings. See [Forgot your password?](security.md#forgot-your-password).
- **Encrypted backups:** backups are encrypted with your encryption key before
  upload. Turn it off per app, except for apps that are always encrypted. See
  [Encrypted backups](security.md#encrypted-backups).
- **Encrypted at rest:** API keys, passwords and cloud tokens.
- **HTTPS on port 8991** with a certificate Backuparr makes and renews itself,
  or your own. **HTTPS only** closes plain HTTP. See [HTTPS](security.md#https).
- **Local login can be turned off** behind an authenticating reverse proxy.

See [Login and security](security.md).

## Accessibility

- **Screen readers:** every switch and field in the web UI has a name they
  announce.
- **Contrast:** the text meets the WCAG AA contrast minimum in the light and
  dark themes.

## Install

- **A Docker image** for `linux/amd64` and `linux/arm64`, on Docker Hub and
  GitHub Container Registry, with signed build provenance and a list of every
  package in it (an SBOM). See
  [Checking an image](security-principles.md#checking-an-image).
- **An Unraid template** in Community Applications.

See [Getting started](getting-started.md).
