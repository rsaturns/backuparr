---
title: Dispatcharr
parent: Apps
nav_order: 7
---

# Dispatcharr

Dispatcharr 0.20.0 or newer is backed up over its API: Backuparr has
Dispatcharr make a backup, downloads it, then deletes that copy from
Dispatcharr once its own backup is confirmed good
([The app's own copy](../backups.md#the-apps-own-copy)). Its backups hold its database. With
a **Data folder**, Backuparr also copies the files they leave out: logos,
uploaded and watched M3U and EPG files, plugins and scripts.

## Setting it up

1. In Dispatcharr, open **Users**, click **Add User** and give it a username
   and password. On its **Permissions** tab, set **User Level** to **Admin**
   ([Dispatcharr's guide](https://dispatcharr.github.io/Dispatcharr-Docs/system/#users)).
   A Standard User's key can't use the backup API.
2. On that user's **API & XC** tab, generate its **API Key** and copy it.
3. On Backuparr's Dispatcharr card, enter the URL (for example
   `http://dispatcharr:9191`) and the key, then click **Test connection**. It
   checks that the key can use Dispatcharr's backups, and changes nothing.
4. Optional, for the files: mount Dispatcharr's `/data` folder into Backuparr,
   set **Data folder** to `/mnt/dispatcharr` and test again:

   ```yaml
       volumes:
         - /share/Container/dispatcharr/data:/mnt/dispatcharr:ro   # drop :ro to restore from the web UI
   ```

   If Dispatcharr runs on another computer, such as your NAS, keep `:ro` except
   while restoring: reading its plugins' databases over a writable network
   share can crash Dispatcharr.

With a Data folder, **Test connection** and each backup also check the files
Dispatcharr lists (its logos, and its M3U and EPG sources' files) in the
folder:

- **One Backuparr can't read** stops it, named, as does **none of them being
  there**: the folder isn't Dispatcharr's `/data`.
- **Some not there** are named, and the backup goes ahead. Dispatcharr keeps a
  logo whose file was deleted from its watched folder, so delete that logo in
  Dispatcharr. A file that's a link isn't backed up either.

Good to know:

- **Run both apps as the same user,** so Backuparr can read Dispatcharr's
  files: Dispatcharr's image gives its folders in `/data` to its `PUID` and
  `PGID` ([its start-up
  script](https://github.com/Dispatcharr/Dispatcharr/blob/7448c4ad4e39/docker/init/03-init-dispatcharr.sh#L14-L33)).
- **The modular setup** runs Dispatcharr's background workers as root
  ([their start-up
  script](https://github.com/Dispatcharr/Dispatcharr/blob/7448c4ad4e39/docker/entrypoint.celery.sh)),
  so the plugin data they make is root's. Backups read it, but a restore
  can't replace it: Test connection names what Backuparr can't write, and a
  restore refuses before anything changes. Give those files to Dispatcharr's
  `PUID` and `PGID` before restoring.
- **On Unraid,** mount the folder into Backuparr by the same kind of path
  Dispatcharr has, such as `/mnt/user/appdata/dispatcharr` for both: the user
  shares don't pass SQLite's locks on plugin databases between a `/mnt/user`
  path and a disk or pool path. Backuparr catches most of what that mix
  causes, but not all: a plugin writing its database during a backup or a
  restore can still leave a damaged copy, or a damaged database.
- **For a second Dispatcharr,** use **Add instance** on the card. Each
  instance has its own Data folder: Test connection, Settings and restores
  refuse one another instance uses.
- **PostgreSQL 18:** Dispatcharr's own `pg_dump` is version 17, so in its
  [modular setup](https://dispatcharr.github.io/Dispatcharr-Docs/installation/#modular-deployment)
  its backups fail on PostgreSQL 18
  ([Dispatcharr#1060](https://github.com/Dispatcharr/Dispatcharr/issues/1060)).
  Backuparr says so, and points to Dispatcharr's log.
- **Wrong keys:** after 10 wrong keys in a minute from one address, Dispatcharr
  refuses even the right one for about a minute. Backuparr says so.
- **Self-signed HTTPS:** trust its certificate on the card
  ([Trusting a certificate](../settings.md#trusting-a-certificate)).

## What's in a backup

Backuparr's backup holds Dispatcharr's own backup file, unchanged, and with a
Data folder the files below:

| What | In the backup |
|---|---|
| The database: channels, streams, M3U accounts and EPG sources with their logins, users, API keys and settings | Yes |
| Logos (`logos`), uploaded M3U and EPG files (`uploads`), watched ones (`m3us`, `epgs`), plugins and their data (`plugins`) and scripts (`scripts`) | Only with a Data folder |
| Recordings (`recordings`) | No: they can be large; back them up with your media |
| Caches, logs and models (`cache`, `logs`, `models`) | No: Dispatcharr makes them again |
| The secret key (`jwt`) | No: a new install makes its own |
| Dispatcharr's own backups (`backups`) and its database's files (`db`) | No: the database is in Dispatcharr's backup |

Plugin databases (SQLite files in `plugins/_data`) are copied with SQLite's
online backup while Dispatcharr runs, and checked. A file whose name a backup
can't hold (one that isn't UTF-8, or has a backslash in it) is left out and
named in the log: rename it to back it up. Before upload, Backuparr
also reads Dispatcharr's whole database dump with PostgreSQL's own tools, so
a damaged one is caught the night it's made.

It's always encrypted: the database holds the M3U and EPG sources' logins,
users' API keys and password hashes, and plugin data and scripts can hold
other services' logins.

## Dispatcharr's own backups

Dispatcharr can make backups on its own schedule (**Backup & Restore**,
[Dispatcharr's
guide](https://dispatcharr.github.io/Dispatcharr-Docs/system/#backup-restore)),
keeping its newest ones up to its **Retention** count. The backup Backuparr
asks for is named like Dispatcharr's own and shows on that page until
Backuparr deletes it, once its own backup is confirmed good.

- **Two backups in the same second** share one file. A run never starts in a
  minute's first 15 seconds, when Dispatcharr's schedule starts its own, but
  give the two schedules different times anyway.
- **After a failed run,** the copy Backuparr keeps stays in Dispatcharr until
  a backup works. Dispatcharr's **Retention** counts it, so its cleanup can
  delete one of its own backups, or Backuparr's copy. Set **Retention** one
  higher to always keep that many of its own.

## Restoring

{: .important }
Only backups Backuparr recorded when it made them are restored, and only onto
the same Dispatcharr version. For any other, see [By hand](#by-hand).

Dispatcharr keeps running. Backuparr:

1. checks the backup and its whole database dump again,
2. has Dispatcharr make a backup of its data as it is now, which stays on its
   **Backup & Restore** page. If that fails, nothing is restored.
3. uploads the backup, downloads it again to check Dispatcharr saved exactly
   that, and has Dispatcharr restore it,
4. checks that Dispatcharr has an admin, whatever its restore reported,
5. with a Data folder, writes the backup's files back, and has Dispatcharr
   reload its plugins,
6. deletes the uploaded backup from Dispatcharr, once the key works.

Good to know:

- **Everything is replaced:** channels, sources, users, API keys and settings
  come from the backup. Anything added since is gone.
- **Writing the files back needs write access:** mount the Data folder without
  `:ro`, with both apps as the same user. Test connection says when Backuparr
  can't write there. A read-only folder is refused before anything changes.
- **Plugin databases** go back through SQLite, so a plugin that has one open
  sees the change cleanly. If Backuparr can't see the plugin's lock on an open
  one (Dispatcharr reaches the folder by another kind of path, say), it's left
  as it is and named in the log: copy it from the backup by hand with
  Dispatcharr stopped.
- **The files:** files of the same name are replaced and others are kept.
  Each goes back with the mode it had when it was backed up, so scripts still
  run and private files stay private, but never writable by the group or
  others. Backuparr never writes through a link.
- **API keys:** the restored database has the keys it was backed up with. If
  the key used no longer works, Backuparr says so and names the uploaded
  backup to delete on the **Backup & Restore** page: add a key from the
  restored Dispatcharr to the card, and restart Dispatcharr if it lists the
  plugins written back as missing.

### If the restore fails

- **No admin afterwards:** Backuparr says so. Open Dispatcharr straight away,
  set it up if it shows its setup page, then restore the backup it made
  first, which the log names, on its **Backup & Restore** page.
- **Another failure:** the log names the backup Dispatcharr made first.
  Restore it there if Dispatcharr's data isn't as it was.

### Restore to a different target

Tick **Restore to a different target** on the Restore tab and enter the other
Dispatcharr's URL and a key of its Admin-level user, for this restore only,
and its Data folder for the files. The card keeps its own key.

That Dispatcharr then has the backup's users and keys, so the key you entered
stops working: Backuparr says so, and names the uploaded backup to delete
there. A new install needs its admin and key first, and the same version as
the backup.

### By hand

For a backup Backuparr won't restore, download it from **History** (it comes
decrypted) and unzip it:

1. In Dispatcharr's **Backup & Restore**, upload the `dispatcharr-backup-*.zip`
   inside it, then restore that backup there.
2. With Dispatcharr running, copy the `data` folder's contents into
   Dispatcharr's `/data`. Make scripts executable again (`chmod +x`).
