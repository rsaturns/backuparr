---
title: Jellyfin
parent: Apps
nav_order: 11
---

# Jellyfin

## Setting it up

Jellyfin creates backups through its API but can't download or upload them,
so Backuparr reads **Jellyfin's backups folder**.

1. Mount the folder into Backuparr. It's `/config/data/backups` in the official
   image, and `/config/data/data/backups` in linuxserver's:

   ```yaml
       volumes:
         # official image, with Jellyfin's /config at /share/Container/jellyfin/config
         - /share/Container/jellyfin/config/data/backups:/mnt/jellyfin-backups
         # or linuxserver image, with Jellyfin's /config at /share/Container/jellyfin
         # - /share/Container/jellyfin/data/data/backups:/mnt/jellyfin-backups
   ```

2. On Jellyfin's card, enter the URL and an API key from **Dashboard > API
   Keys**. A user's sign-in token can't manage backups.
3. Set **Backups folder** to `/mnt/jellyfin-backups`, then click **Test
   connection**. If the path is wrong, it names the folder Jellyfin actually
   uses.

Good to know:

- **Mount the folder read-write.** Backuparr removes Jellyfin's copy of each
  archive once its own backup is confirmed good, and a restore writes into the
  folder. After a failed run, one copy stays until a backup works: see
  [The app's own copy](../backups.md#the-apps-own-copy).
- **Read-only,** backups still work but restores don't, and each archive stays
  in the folder.
- **Reverse proxy:** Jellyfin takes its API key only in the `Authorization`
  header, so a proxy credential needs another header name.

## What's in a backup

Jellyfin's own backup:

| What | In the backup |
|---|---|
| Jellyfin's database: users, watched state, playlists, collections, libraries, settings and API keys | Yes |
| Config files | Yes |
| The metadata folder: posters, artwork and people images, artwork you set by hand, and saved metadata | Only with **Include metadata** on the card |
| Trickplay images and extracted subtitles | No: Jellyfin rebuilds them |
| Images and subtitles | No: a library scan brings them back |

The archive holds password hashes and API keys, so leave **Encrypt backup** on
(the default).

**Include metadata** uses the Metadata option of Jellyfin's own backup:

- **A custom metadata path:** it takes the default metadata folder too.
- **Off by default:** most metadata downloads again, and it can make each
  backup many times larger. Retention keeps that many copies.
- **Room in the backups folder:** Jellyfin writes the archive there first.
- **Jellyfin 10.11.7 or newer:** older versions restored metadata to the
  wrong folder
  ([jellyfin#16425](https://github.com/jellyfin/jellyfin/pull/16425)), so on
  them Backuparr leaves it out and Test connection says so.

## Restoring

A restore replaces Jellyfin's database and settings, and its metadata if the
backup has it. Jellyfin then restarts to apply them, as in Jellyfin's guide,
[Restore from a Built-in Backup](https://jellyfin.org/docs/general/administration/backup-and-restore/#restore-from-a-built-in-backup).

- **The archive stays** in Jellyfin's backups folder: delete it there when
  you're done.
- **API keys come back too.** After rebuilding Jellyfin, enter the new
  install's key under **Restore to a different target**, not in Settings: the
  key from the backup works again afterwards.

**To restore by hand,** as for a [backup without a record](../restoring.md#backups-without-a-record):

1. Download the backup from History (it comes back decrypted).
2. Put the `.zip` in Jellyfin's backups folder (`/config/data/backups` in the
   official image).
3. In Jellyfin's dashboard, open **Backups** and restore it from the list.
