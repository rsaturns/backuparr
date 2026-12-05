---
title: Bazarr
parent: Apps
nav_order: 1
---

# Bazarr

## Setting it up

1. On Bazarr's card, enter its URL, for example `http://bazarr:6767`.
2. Enter its API key, from Bazarr's **Settings > General > Security > API
   Key**.
3. Click **Test connection**.

## What's in a backup

Bazarr's own backup, a `.zip`, as Bazarr makes it:

| What | In the backup |
|---|---|
| `bazarr.db`, the database | Yes |
| `config.yaml`: Bazarr's settings, with its API key, its login, and the keys and logins it uses for other apps and subtitle providers | Yes |

It holds those keys and logins, so leave **Encrypt backup** on (the default).

Bazarr's copy of each backup is deleted once Backuparr's own is confirmed
good: see [The app's own copy](../backups.md#the-apps-own-copy).

## Backup downloads and Bazarr's web auth

Bazarr's backup download follows its **Settings > General > Security**, not
the API key:

| Bazarr's authentication | What to do |
|---|---|
| `None` | Nothing: it works as is. |
| `Basic` | Fill in the Basic auth username and password on Bazarr's card. |
| `Forms` | Not supported. Switch to `None` or `Basic`, or authenticate at your reverse proxy. |

## Restoring

A restore needs Bazarr's config/backup folder mounted into Backuparr:

```yaml
    volumes:
      - /share/Container/bazarr/backup:/mnt/bazarr-backup
```

Enter it under **Bazarr backup folder** on the Restore tab, unless it's set in
Settings.

Bazarr's own guide: [Backups](https://wiki.bazarr.media/Additional-Configuration/Settings/Application/#backups)
in its Application settings.
