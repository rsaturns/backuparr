---
title: Emby
parent: Apps
nav_order: 8
---

# Emby

## Setting it up

Emby has no backup API, so Backuparr reads **Emby's data folder**: its
`/config`, in both the official and linuxserver images.

1. Mount the folder into Backuparr:

   ```yaml
       volumes:
         - /share/Container/emby/config:/mnt/emby:ro   # drop :ro to restore from the web UI
   ```

   If Emby runs on another computer, such as your NAS, keep `:ro` except while
   restoring: reading its database over a writable network share can crash
   Emby.

2. On Emby's card, enter the URL and an API key from **Settings > Advanced >
   API Keys**.
3. Set **Data folder** to `/mnt/emby`, then click **Test connection**. It also
   checks that the folder belongs to this server.

## What's in a backup

The databases and settings are copied safely while Emby runs.

| What | In the backup |
|---|---|
| The databases: users, watched state, favourites, playlists, collections, libraries and API keys | Yes |
| Server and user settings, and plugins | Yes |
| The playlist and collection folders | Yes |
| The `metadata` folder: posters, artwork and people images, artwork you set by hand, and saved metadata | Only with **Include metadata** on the card |
| Images, cache, logs and transcodes | No |

The archive holds password hashes and API keys, so leave **Encrypt backup** on
(the default).

**Include metadata** is off by default:

- **Most metadata downloads again,** and it can make each backup many times
  larger. Retention keeps that many copies.
- **Cache, logs and transcodes** still stay out.
- **Metadata kept elsewhere:** if Emby keeps its metadata outside its data
  folder, mount the folder where it keeps it at `/mnt/emby/metadata` as well.
  **Test connection** says when there's no `metadata` folder to take.

## Restoring

{: .important }
A restore needs Emby stopped (`docker stop emby`): Backuparr refuses while
it's running. The backup must come from the same Emby version.

A restore replaces everything above (the metadata too, if the backup has
it), then you start Emby.

- **On a new install,** start Emby once (the wizard can be skipped) and stop
  it before restoring.
- **API keys come back too,** so keep the original key in Settings.

**To restore by hand,** as for a [backup without a record](../restoring.md#backups-without-a-record):

1. Stop Emby.
2. Extract the archive into its `/config` folder.
3. Delete any `data/*.db-wal` and `data/*.db-shm` files.
4. Start Emby.

Emby's own guide to the same files: [How to Backup Manually](https://emby.media/support/articles/Backup-Manual-Backups.html).
