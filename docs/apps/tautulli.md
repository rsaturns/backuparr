---
title: Tautulli
parent: Apps
nav_order: 32
---

# Tautulli

## Setting it up

1. In Tautulli, open **Settings > Web Interface**, tick **Enable API** under
   **API** and save.
2. Copy the **API key** shown there.
3. On Tautulli's card, enter its URL, for example `http://tautulli:8181`, and
   the key. Click **Test connection**.

## What's in a backup

Fresh copies from Tautulli's `download_database` and `download_config`:

| What | In the backup |
|---|---|
| `tautulli.db`, the database | Yes, without Plex tokens: `download_database` removes them |
| `config.ini`, the settings | Yes, without `PMS_TOKEN` and `JWT_SECRET`: that's all `download_config` removes |

It holds the credentials below, so leave **Encrypt backup** on (the default).

{: .warning }
The Tautulli API key and any notification credentials are in the backup in
plain text: rotate the key if a destination is ever compromised.

## Restoring

A restore replaces Tautulli's settings, then its history and users. Tautulli
backs up its own first.

1. On the **Restore** tab, pick the backup.
2. If it asks for Tautulli's username and password, enter them. Before 2.19.2,
   only Tautulli's web UI can apply a config, so Backuparr signs in there for
   this restore. The login is never saved.
3. Click **Restore**. Tautulli applies the config and restarts, then imports
   the database. Backuparr waits until that's done.

{: .note }
Since 2.19.0, Tautulli sets a login itself when there is none. It's in
Tautulli's log until you change it in **Settings > Web Interface**. On 2.19.0
and 2.19.1, a restore needs **Allow Tautulli Login** on there.

| After the restore | |
|---|---|
| Tautulli's login, port and HTTPS settings | Stay as they are: a config import leaves them alone |
| The API key | The backup's, unless Tautulli gets its key from `TAUTULLI_API_KEY`. If it isn't the one on Tautulli's card any more, Backuparr says so: enter it there |
| Plex's token | Tautulli keeps its own: the backup has none |

If Tautulli stops while it imports the database, that can be incomplete, and
Backuparr says so: restore again. Tautulli's copy from just before is in its
**Backup Directory** (**Settings > Import & Backups**).

**The config only:** Tautulli before 2.19.0 can't import a database over its
API, and no version takes an upload over 1 GB. Backuparr then restores the
config and says so. Import `tautulli.db` by hand in Tautulli's **Settings >
Import & Backups > Import Database**, as Tautulli's FAQ describes for
[moving or reinstalling Tautulli](https://docs.tautulli.com/support/frequently-asked-questions#general-q11).

**To restore by hand,** as for a [backup without a record](../restoring.md#backups-without-a-record):

1. Download the backup from History (it comes back decrypted) and unzip it.
2. In Tautulli, open **Settings > Import & Backups**.
3. Import `config.ini` as the configuration, then `tautulli.db` as the
   database.
