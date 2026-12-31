---
title: Apps
nav_order: 4
has_children: true
has_toc: false
---

# Apps

How each app is backed up and restored. Each app's page has its setup and
the details. For an app that isn't here, see [Any other app](#any-other-app).

## Media Management

| App | Backed up | Restored |
|---|---|---|
| [Radarr, Sonarr, Lidarr and Prowlarr](servarr.md) | Their own backup, over the API | From the web UI |
| [Whisparr](whisparr.md) (v2 and v3) | Its own backup, over the API | From the web UI |
| [Bookshelf](bookshelf.md) (0.4.19.39+) | Its own backup, over the API | From the web UI |
| [Profilarr](profilarr.md) | Its own backup, over the API | By hand |
| [Bazarr](bazarr.md) | Its own backup, over the API | From the web UI, with its backup folder mounted |
| [Tdarr](tdarr.md) (2 and 3) | Its database, over the API | From the web UI |
| [LazyLibrarian](lazylibrarian.md) | Its own backup, from its mounted folder | From the web UI, while it's stopped |

If Radarr, Sonarr, Lidarr, Whisparr or Prowlarr asks every address to log
in, it needs its login on the card or **Disabled for Local Addresses** - see
[the note](servarr.md). Bookshelf needs its login on the card - see
[Bookshelf](bookshelf.md).

## Downloaders

| App | Backed up | Restored |
|---|---|---|
| [SABnzbd](sabnzbd.md) | Its settings, without passwords, over the API | From the web UI |
| [NZBGet](nzbget.md) | Its settings, over the API | From the web UI |

## Media Servers

| App | Backed up | Restored |
|---|---|---|
| [Plex](plex.md) | Its database over the API, its settings from its mounted folder | From the web UI, while it's stopped |
| [Jellyfin](jellyfin.md) (10.11+) | Its own backup, from its mounted folder | From the web UI |
| [Emby](emby.md) | Its databases and settings, from its mounted folder | From the web UI, while it's stopped |
| [Tautulli](tautulli.md) | Its database and config, over the API | From the web UI |
| [Seerr](seerr.md) | Its database and settings, from its mounted folder | From the web UI, while it's stopped |
| [Immich](immich.md) (2.5.0+) | Its database, not photos, over the API | From the web UI |
| [Dispatcharr](dispatcharr.md) (0.20.0+) | Its own backup over the API, and its files from its mounted Data folder (optional) | From the web UI |
| [Audiobookshelf](audiobookshelf.md) (2.26.0+) | Its own backup, not your audiobooks and podcasts, over its API | From the web UI |
| [Jellystat](jellystat.md) (2.0.0+) | Its own backup, over its API | From the web UI |
| [Navidrome](navidrome.md) (0.44.0+) | Its database, uploaded images, plugins and settings, not your music, from its mounted folder | From the web UI, while it's stopped |

## Network

| App | Backed up | Restored |
|---|---|---|
| [AdGuard Home](adguardhome.md) (v0.107.29+) | Its settings and data from its mounted folders, or only its settings over its API (v0.107.68+) | From the web UI: from the folders while it's stopped, over the API while it runs; or by hand |
| [Pi-hole](pihole.md) (v6+) | Teleporter, over the API | From the web UI |
| [Technitium DNS Server](technitium.md) (15.0+) | Its own backup, over its API | From the web UI, with an administrator's token |
| [OPNsense](opnsense.md) (24.7+) | `config.xml`, over the API | By hand |
| [pfSense](pfsense.md) (CE and Plus) | `config.xml`, from its web UI | By hand |
| [UniFi](unifi.md) | Its own backup, from its web UI | By hand |

## Security

| App | Backed up | Restored |
|---|---|---|
| [Bitwarden](bitwarden.md) (self-hosted) | Its data and database backup, from its mounted folder | By hand |
| [Vaultwarden](vaultwarden.md) | Its data, from its mounted folder | From the web UI, while it's stopped |

## Home Automation

| App | Backed up | Restored |
|---|---|---|
| [Home Assistant](homeassistant.md) (2025.5+) | Its own backup, over its API | From the web UI |

## Productivity

| App | Backed up | Restored |
|---|---|---|
| [GitLab](gitlab.md) (self-hosted, 15.2+) | Its own backup and configuration backup, from its mounted backups folder | By hand |
| [Mealie](mealie.md) (3.25.0+) | Its own backup, over the API | From the web UI |
| [Reactive Resume](reactive-resume.md) (self-hosted, 6.1.0+) | One account's Export everything zip, over its API | By hand |
| [Stirling-PDF](stirling-pdf.md) (2.4.0+) | Its own database backup, over the API | From the web UI |
| [SilverBullet](silverbullet.md) (3.0.0+) | Its whole data folder: spaces, notes, each space's `.git`, settings and keys, from its mounted folder | From the web UI, while it's stopped |

## Server

| App | Backed up | Restored |
|---|---|---|
| [LiteLLM](litellm.md) (1.84.0+) | Its PostgreSQL database, with its salt key and `config.yaml` | From the web UI, while it's stopped |
| [Portainer](portainer.md) (Community Edition, 2.21.0+) | Its own backup, over its API | From the web UI onto a new install, or by hand |
| [Unraid](unraid.md) | Its boot device, from its web UI | By hand |
| [Synology DSM](synology.md) (7 and 6.2) | Its settings, not your data, from its web UI | By hand |
| [QNAP QuTS hero](qnap.md) (h5.2+) | Its settings, not your data, from its web UI | By hand |
| [TrueNAS](truenas.md) (25.10+) | Its configuration, not your data, over its API | From the web UI, or by hand |

## Any other app

| | Backed up | Restored |
|---|---|---|
| [Custom folder](custom-folder.md) | Any folder you mount, with its SQLite databases copied safely | From the web UI, while the app is stopped, or by hand |

It's under **Server** on the Settings tab. Database servers' folders, such as
PostgreSQL's, can't be backed up this way.

## Good to know

- Backups of Bookshelf, Audiobookshelf, Navidrome, Jellystat, AdGuard Home, Pi-hole, Technitium DNS Server, Bitwarden, Vaultwarden, OPNsense, pfSense,
  UniFi, Home Assistant, GitLab, Mealie, Reactive Resume, Stirling-PDF,
  SilverBullet, LiteLLM, Portainer, Unraid, Synology
  DSM, QNAP QuTS hero and TrueNAS are always encrypted -
  see [Encrypted backups](../security.md#encrypted-backups).
- [What each restore does](../restoring.md#what-each-restore-does) lists what
  happens when each app is restored.
- For the apps with a mounted folder, read-only is enough for backups;
  restoring from the web UI needs it read-write, with Backuparr running as the
  app's `PUID`/`PGID` (or otherwise able to write the app's files).
- Running more than one instance of an app? See
  [More than one instance](../settings.md#more-than-one-instance).
