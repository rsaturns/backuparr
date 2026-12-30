---
title: LazyLibrarian
parent: Apps
nav_order: 13
---

# LazyLibrarian

## Setting it up

1. Mount the folder LazyLibrarian has at `/config` into Backuparr. It's
   LazyLibrarian's
   [datadir](https://lazylibrarian.gitlab.io/config_commandline/#-datadir),
   which holds its database and config. LazyLibrarian's docs have no page on
   backups.
2. On LazyLibrarian's card, enter its URL, for example
   `http://lazylibrarian:5299`, and the **full-access** API key (Config >
   Interface > API).
3. Set that folder as the **Data folder**, then click **Test connection**.

{: .important }
Mount the folder read-write. LazyLibrarian writes each backup into it, and
Backuparr removes it once its own backup is confirmed good. With a read-only
mount the files stay there, and restores don't work.

After a failed run, one copy stays until a backup works: see
[The app's own copy](../backups.md#the-apps-own-copy).

## What's in a backup

LazyLibrarian's own backup:

| What | In the backup |
|---|---|
| Its database | Yes |
| `config.ini` | Yes |
| Any `dicts.json`, `genres.json` and file/login templates | Yes |
| Books, magazines and covers | No |

Backups are encrypted unless you turn off **Encrypt backup** on the card.

## Restoring

Restore only while LazyLibrarian is stopped. A restore replaces the database
and settings, the API key included.

**To restore by hand,** as for a [backup without a record](../restoring.md#backups-without-a-record):

1. Download the backup from History (it comes back decrypted).
2. Stop LazyLibrarian.
3. Extract the `.tgz` into its data folder, and delete any
   `lazylibrarian.db-wal` and `lazylibrarian.db-shm` there.
4. Start LazyLibrarian.
