---
title: Bazarr
parent: Apps
nav_order: 1
---

# Bazarr

## Setting it up

On Bazarr's card, enter its URL - for example `http://bazarr:6767` - and its
API key, from Bazarr's **Settings > General > Security > API Key**. Click
**Test connection**.

Bazarr's copy of each backup is deleted once Backuparr's own is confirmed
good: see [The app's own copy](../backups.md#the-apps-own-copy).

## Backup downloads and Bazarr's web auth

Bazarr's backup download follows its **Settings > General > Security**, not
the API key:

- `None` - works as is.
- `Basic` - fill in the Basic auth username and password on Bazarr's card.
- `Forms` - not supported; switch to `None` or `Basic`, or authenticate at
  your reverse proxy.

## Restore

A restore needs Bazarr's config/backup folder mounted into Backuparr:

```yaml
    volumes:
      - /share/Container/bazarr/backup:/mnt/bazarr-backup
```

Enter it under **Bazarr backup folder** on the Restore tab, unless it's set in
Settings.

Bazarr's own guide: [Backups](https://wiki.bazarr.media/Additional-Configuration/Settings/Application/#backups)
in its Application settings.
