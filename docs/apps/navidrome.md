---
title: Navidrome
parent: Apps
nav_order: 16
---

# Navidrome

## Setting it up

Navidrome's own backups hold only its database, so Backuparr reads
**Navidrome's data folder**: its `/data`. Nothing has to be set up in
Navidrome, and Backuparr needs no login for it.

1. Check Navidrome's version: 0.44.0 or newer. Use 0.66.0 or newer if you can,
   as [it fixes two high-severity
   vulnerabilities](https://github.com/navidrome/navidrome/releases/tag/v0.66.0)
   that need no login.
2. Mount the folder into Backuparr:

   ```yaml
       volumes:
         - /share/Container/navidrome/data:/mnt/navidrome:ro   # drop :ro to restore from the web UI
   ```

   If Navidrome runs on another computer, such as your NAS, keep `:ro` except
   while restoring: reading its database over a writable network share can
   crash Navidrome.

3. If you use plugins, or want to restore from the web UI, run Navidrome as
   the user Backuparr runs as (its `PUID` and `PGID`), with a `user:` line as
   in [Navidrome's Docker
   guide](https://www.navidrome.org/docs/installation/docker/#permissions).
   Its data folder must belong to that user.
4. On Navidrome's card, enter the URL: the address Backuparr reaches it on, for
   example `http://navidrome:4533`, with its base URL if it has one. It's only
   used for Navidrome's version, and to check that it's stopped before a
   restore.
5. Set **Data folder** to `/mnt/navidrome`.
6. Click **Test connection**.

{: .note }
The official image runs Navidrome as root unless you set a user, and keeps its
`plugins` folder private. Without plugins, Backuparr backs it up all the same.
With any installed, it can't read them, so Test connection and backups fail
rather than leave them out.

### What Test connection says

| Message | What to do |
|---|---|
| The folder has no `navidrome.db` | Mount the folder Navidrome has at `/data`. If its [configuration file](https://www.navidrome.org/docs/usage/configuration/options/#configuration-file) sets `DbPath`, the database is somewhere else: take that setting out, or keep the database in the data folder as `navidrome.db`. |
| `navidrome.db` isn't in WAL mode | `DbPath` turned it off. Without it, a copy made while Navidrome runs can be damaged. Take `DbPath` out, or add `_journal_mode=WAL` to it, and restart Navidrome. |
| Navidrome is running but isn't using `navidrome.db` | The folder holds another or older database: mount the one this Navidrome uses. |
| Navidrome may not be using `navidrome.db` (a warning) | Nothing has the file open, as in an old copy of the folder. Backups still run, and restores are refused. On Unraid, it also shows when Navidrome uses a `/mnt/user` path and Backuparr a disk path: use the same path for both. |
| Backuparr can't read `plugins`, or another file or folder | Run Navidrome as Backuparr's user, as in step 3. |
| It isn't a release | A build such as `-SNAPSHOT` or `develop`. Two with the same version can have different databases, so Backuparr can't match a backup to one: install a release. |

## What's in a backup

| What | In the backup |
|---|---|
| The database: users, playlists, play counts, ratings and the plugins' settings | Yes: `navidrome.db`, copied safely while Navidrome runs |
| Uploaded artist, playlist and radio images | Yes: the `artwork` folder |
| [Plugins](https://www.navidrome.org/docs/usage/features/plugins/) and the data they keep | Yes: the `plugins` folder |
| Plugins' waiting tasks (`taskqueue.db`) | No: a restored one could repeat work that's already done, such as sending a message twice. Plugins make their queues again when Navidrome starts |
| `navidrome.toml` and the `resources` folder, if they're in the data folder | Yes |
| Navidrome's own image store and cache (`artwork/hashed`, `cache`) | No: Navidrome fills them again |
| Your music | No |
| Plugin files kept outside the data folder (`ND_PLUGINS_FOLDER`) | No: the log names them. Keep a copy of each |
| Environment variables, a configuration file kept elsewhere, and [Navidrome's own backups](https://www.navidrome.org/docs/usage/admin/backup/) | No |

Its backups are always encrypted with your
[encryption key](../security.md#your-encryption-key). They hold every user's
password, which can be read with a key that's in Navidrome's public code
unless you set your own, and the keys of services Navidrome and its plugins
use.

Good to know:

- **`PasswordEncryptionKey`:** if you [set your
  own](https://www.navidrome.org/docs/usage/admin/security/#encrypted-passwords)
  in the data folder's `navidrome.toml`, it's in the backup. Set anywhere else,
  it isn't: keep a copy, as nobody can sign in after a restore without it.
- **A plugin's `storage` folder** is copied as it is. A database a plugin keeps
  there may not open after a restore if the plugin was writing to it during the
  backup. Its files can also make backups larger.
- **Links** in the data folder aren't followed: what they point to isn't in the
  backup, and the log names them.

## Restoring

{: .important }
A restore needs Navidrome stopped (`docker stop navidrome`): Backuparr refuses
while it's running. The backup must come from the same Navidrome version
([The version check](../restoring.md#the-version-check)).

1. On Backuparr's **Restore** tab, pick Navidrome and the backup while
   Navidrome is still running, so its version can be checked.
2. Stop Navidrome, tick the box and click **Restore**, within 6 hours.
3. Before you start Navidrome again:
   - Make sure its music folder is there, with your music in it.
   - Put back any plugin files the message names.
   - On a different server, check the paths in `navidrome.toml`.
4. Start Navidrome, and sign in with a login from the backup.

{: .warning }
Starting Navidrome without its music can delete data. With
[`Scanner.PurgeMissing`](https://www.navidrome.org/docs/usage/library/missing-files/#automatically-purging-missing-files)
set to `always` or `full`, it deletes the songs it can't find, with their
ratings and play counts, their artists' uploaded images, and playlists synced
from missing files. By default it only marks them as missing.

Good to know:

- **Only backups Backuparr recorded** when it made them are restored, as a
  restore writes plugin files that Navidrome runs. For any other, see
  [By hand](#by-hand).
- **Files the backup doesn't have** are left alone. A plugin installed since
  the backup comes back turned off, without its settings, and tasks already
  waiting there still run.
- **Plugin files:** when Navidrome starts, it deletes the settings of any
  plugin whose file is missing. That's why the ones kept outside the data
  folder go back first.
- **Write access:** Test connection says when Backuparr can't write
  Navidrome's files. Mount the folder read-write, and run Navidrome as
  Backuparr's user.

### Onto a new install

1. Install the backup's exact version, with the same music folder. If
   `PasswordEncryptionKey` was set as an environment variable
   (`ND_PASSWORDENCRYPTIONKEY`), set the same value.
2. Start it once, so it makes its database.
3. Mount its data folder into Backuparr read-write, and point the card at it.
   Or tick **Restore to a different target** and enter its URL and Data folder.
4. Restore as above.

### By hand

1. Download the backup from **History** (it comes back decrypted) and unzip it.
2. Install the version named in its `backuparr-navidrome.json`, start it once,
   then stop it.
3. In its data folder, delete `navidrome.db-wal` and `navidrome.db-shm` if
   they're there, and the same two beside each plugin database you replace.
4. Copy everything from the backup into the data folder except
   `backuparr-navidrome.json`, and make sure Navidrome's user owns it.
5. Put back its music and any plugin files kept elsewhere, then start
   Navidrome.
