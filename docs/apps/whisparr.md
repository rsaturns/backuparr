---
title: Whisparr
parent: Apps
nav_order: 38
---

# Whisparr

## Setting it up

1. On Whisparr's card, enter its URL, for example `http://whisparr:6969`.
2. Enter its API key, from Whisparr's **Settings > General > Security > API
   Key**.
3. Click **Test connection**.

Good to know:

- **Whisparr v2 and v3** are both supported. To back up both, add the second
  with **Add another Whisparr**.
- **A login for every address:** like Radarr and Sonarr, if Whisparr asks
  every address to log in, it needs its login on the card or **Disabled for
  Local Addresses** - see the
  [Radarr, Sonarr, Lidarr and Prowlarr note](servarr.md).
- **Whisparr's own guide:** [How do I Backup/Restore
  Whisparr?](https://wiki.servarr.com/whisparr/faq#how-do-i-backuprestore-whisparr)

## What's in a backup

Whisparr's own backup, a `.zip`, as Whisparr makes it:

| What | In the backup |
|---|---|
| The database: `whisparr2.db` on v2, `whisparr3.db` on v3 | Yes, when it's SQLite (the default) |
| `config.xml`: Whisparr's startup settings, its API key included | Yes |
| A database in PostgreSQL | Yes: Backuparr dumps it beside Whisparr's own backup, as described in [PostgreSQL databases](../postgresql.md) |

It holds Whisparr's API key, so leave **Encrypt backup** on (the default).

## Each backup run

Each run asks Whisparr for a manual backup, waits up to 15 minutes for it, and
downloads the one backup that wasn't in Whisparr's list before. Whisparr's own
cleanup skips manual backups, so Backuparr deletes its copy once its own
backup is confirmed good: see
[The app's own copy](../backups.md#the-apps-own-copy).

Good to know:

- **A backup you start in Whisparr** while Whisparr is still making
  Backuparr's (usually a few seconds) is the same backup: Whisparr makes one
  for both. It's deleted from Whisparr with Backuparr's copy, and kept on
  Backuparr's destinations. One you start later in the run is separate, and
  stays in Whisparr.
- **A backup Whisparr was already making** when Backuparr asked is the one
  Backuparr uploads, and it stays in Whisparr.
- **More than one new backup:** Backuparr can't tell which is its own, so the
  run fails, and uploads and deletes none of them. Delete the extras in
  Whisparr, then run it again.
- **No new backup, or the backup failed in Whisparr:** the run fails, and
  Whisparr's log says why. Check the **Folder** under **Backups** in
  Whisparr's **Settings > General** (shown with **Show Advanced**): Whisparr
  has to be able to write to it.
- **Through a proxy:** it has to pass the `UserAgent` and `User-Agent`
  headers unchanged, as they tell Backuparr's backup apart. If it drops or
  changes them, each backup stays in Whisparr and the run's log warns.

## Good to know

- **v3 restores:** Whisparr v3's own restore skips the database in its backups
  (they hold `whisparr3.db`, but it only accepts `whisparr.db`) and still
  reports success. Backuparr renames the file when it uploads the backup, so
  the database is restored too.
- **A [backup without a record](../restoring.md#backups-without-a-record)** is
  restored by hand: see [Restoring](servarr.md#restoring), as v3's needs a
  file renamed first.
- **Restoring in a container:** Whisparr is restored when you restart its
  container, which Backuparr waits up to 15 minutes for: see
  [Restoring](servarr.md#restoring).
- **In a container,** restart the container rather than using Whisparr's own
  **Restart**, which starts a second copy that keeps failing (`address
  already in use`).
