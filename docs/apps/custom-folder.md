---
title: Custom folder
parent: Apps
nav_order: 6
---

# Custom folder

For an app Backuparr has no card for: it backs up **one folder**, whatever is
in it, and can put it back.

- **Use the app's own card if it has one.** Backuparr can then check the app's
  version, and knows which files matter.
- **If the app can export its own backup into a folder,** use that folder. An
  export is always whole.
- **Try a restore once** before you rely on it. Backuparr can't test every app.

## Setting it up

1. Find the folder the app keeps its data in: the left side of its volume in
   the compose file, such as `/share/Container/paperless/data`.
2. Mount it into Backuparr:

   ```yaml
       volumes:
         - /share/Container/paperless/data:/mnt/paperless:ro   # drop :ro to restore from the web UI
   ```

   On Unraid, use the template's **Custom folder** path.
3. Run Backuparr as the user the app runs as (`PUID` and `PGID`), so it can
   read all of the app's files.
4. Under **Settings → Server**, switch on **Custom folder**, enter a **Name**,
   and set **Folder** to `/mnt/paperless`.
5. In **Leave out**, list what doesn't need backing up, such as `cache, logs`.
6. Click **Test connection**. It shows how many files there are and their size,
   and what won't be in the backup.

**More folders:** click **Add another Custom folder**, up to 11 in all. Each
needs a folder of its own, not one inside another's. The first one's backups
are in the `customfolder` folder, and the others' in `customfolder-<name>`.

### Leave out

Names or paths separated by commas, each from the top of the folder:

| Leave out | Skips |
|---|---|
| `cache` | `cache` at the top of the folder, not `data/cache` |
| `data/cache` | `cache` in `data` |
| `cache, app.log` | Both |

There are no wildcards: `*.log` only means a file with that name. Test
connection says when something you listed isn't in the folder.

### Folders that are refused

Test connection and backups say which folder it is, and why:

| Folder | Why |
|---|---|
| A PostgreSQL, MySQL, MariaDB or MongoDB database's | A copy made while the server runs can start and still be wrong. Back the database up with its own tools ([PostgreSQL](https://www.postgresql.org/docs/current/backup.html), [MariaDB](https://mariadb.com/docs/server/server-usage/backup-and-restore/backup-and-restore-overview), [MySQL](https://dev.mysql.com/doc/refman/8.4/en/backup-methods.html), [MongoDB](https://www.mongodb.com/docs/manual/core/backups/)), and add its folder to **Leave out** |
| Backuparr's own folder, or one holding it, such as all of `appdata` | It holds your encryption key. Mount only the app's folder |
| The Local Storage folder, or one holding it | Each backup would hold all the earlier ones |
| A system folder, such as `/proc` or `/etc` | Mount the app's folder somewhere else, such as under `/mnt` |
| An empty folder | A share that isn't mounted looks the same |

## What's in a backup

A zip of the folder, as it is on the disk:

| What | In the backup |
|---|---|
| Files, with their permissions and times | Yes |
| SQLite databases | Yes, copied safely while the app runs |
| Empty folders | Yes |
| What's in **Leave out** | No |
| Links | No: Backuparr never follows one. Test connection counts them, and the run's log names each one |
| Sockets, pipes and devices | No: they hold no data |
| Who owns each file, and any ACLs or extended attributes | No |
| Files whose name isn't UTF-8 or has a backslash | No: the log names them. Rename them to back them up |

Its backups are encrypted with your
[encryption key](../security.md#your-encryption-key) unless you turn **Encrypt
backup** off. Leave it on if the folder holds passwords, keys or tokens.

Good to know:

- **A file that changes while it's copied** is copied again, up to three times.
  If it still changes, as a busy log does, the last copy is kept and the log
  names the file.
- **The folder isn't copied at a single moment.** Each SQLite database is sound
  by itself, but two files can be from a few seconds or minutes apart.
- **Other databases that keep their files open,** such as InfluxDB's or an
  encrypted SQLite database, can be copied half-written. Have the app export its
  own backup into a folder, and back that folder up instead.
- **A SQLite database on a network share** is only copied while nothing writes
  to it. One that's always being written to fails the backup, which names it.
- **An app that runs on another computer,** such as your NAS: if it crashes in
  the middle of a change while Backuparr copies its database over the share, the
  backup can hold half of that change, with no error. Run Backuparr on the
  computer the app runs on, or stop the app for the backup.
- **On Unraid,** use the path the app's container uses, `/mnt/user/...` or a
  disk's. With one of each, a SQLite database counts as being on a network
  share.

### The room it needs

There's no size limit. While it runs, a backup needs its own size free in the
container's temporary folder, and twice that when it's encrypted. A large
SQLite database needs its full size there too, for a moment. The backup stops
before the disk is full if there isn't enough.

As a guide, 20 GB of mostly video files took 6 minutes to back up on a desktop
computer, needed 32 GB meanwhile, and 2.5 minutes to restore.

## Restoring

{: .important }
Stop the app first. Backuparr can't ask it whether it's running, so the Restore
tab has you tick **The app is stopped**. Restoring under a running app can
damage its data.

1. Install the version of the app the backup came from. Backuparr doesn't know
   it, so it can't check.
2. On the **Restore** tab, pick the Custom folder and the backup.
3. Stop the app, turn on **The app is stopped**, tick the box and click
   **Restore**.
4. Start the app again.

**To try a restore without touching the app,** tick **Restore to a different
target** and enter another folder mounted into Backuparr.

Good to know:

- **Files that aren't in the backup are left alone.** For an exact copy, restore
  into an empty folder.
- **A SQLite database that's in use** stops the restore, when Backuparr can see
  that it is. Some apps leave no sign of it.
- **Permissions and times come back too,** but nothing is made writable by
  everyone that wasn't already.
- **New files belong to Backuparr's user.** If the app runs as another one,
  change their owner before you start it. The restore says so.
- **Write access:** Test connection says when Backuparr can't write here. Mount
  the folder read-write to restore.
- **Links aren't put back.** Certbot's `live` folder [is made of
  them](https://eff-certbot.readthedocs.io/en/stable/using.html#where-are-my-certificates),
  so after a restore into an empty folder, its certificates have to be issued
  again. Nginx Proxy Manager and SWAG use Certbot.
- **Only backups Backuparr recorded** when it made them are restored. For any
  other, see [By hand](#by-hand).

### By hand

1. Download the backup from **History** (it comes back decrypted).
2. Stop the app.
3. If its folder has a SQLite database, delete the files beside it that end in
   `-wal`, `-shm` or `-journal`.
4. Unzip the backup into the folder. The `unzip` most systems have
   ([Info-ZIP's](https://infozip.sourceforge.net/UnZip.html)) puts the
   permissions and times back.
5. Make sure the app's user owns the files, then start the app.
