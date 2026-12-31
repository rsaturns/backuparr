---
title: Vaultwarden
parent: Apps
nav_order: 39
---

# Vaultwarden

## Setting it up

Vaultwarden has no backup API, so Backuparr reads **Vaultwarden's data
folder**: its `/data`.

1. Mount the folder into Backuparr:

   ```yaml
       volumes:
         - /share/Container/vaultwarden/data:/mnt/vaultwarden:ro   # drop :ro to restore from the web UI
   ```

   If Vaultwarden runs on another computer, such as your NAS, keep `:ro` except
   while restoring: reading its database over a writable network share can
   crash Vaultwarden.

2. On Vaultwarden's card, enter the URL: the address Backuparr reaches it on,
   for example `http://vaultwarden`. No login is needed. The URL is only used
   for Vaultwarden's version, to check that it's stopped before a restore,
   and on PostgreSQL that the database is its own.
3. Set **Data folder** to `/mnt/vaultwarden`.
4. If Vaultwarden keeps its data in PostgreSQL (its `DATABASE_URL` starts
   with `postgresql://` or `postgres://`), turn on **Vaultwarden uses
   PostgreSQL**, as Vaultwarden's API doesn't say which database it uses.
   Then enter the database's host, port and name from that URL, and
   Vaultwarden's own database login, the user in it: see
   [PostgreSQL databases](../postgresql.md).
5. Click **Test connection**.

{: .important }
SQLite (Vaultwarden's default) and PostgreSQL 17, 18 and 19 are supported.
MySQL isn't: dump that database as Vaultwarden's guide describes. Vaultwarden's
wiki mentions PostgreSQL 15 and 16, which Backuparr refuses: upgrade
PostgreSQL first.

{: .note }
Backuparr connects to PostgreSQL over the network, so PostgreSQL must accept
TCP connections from Backuparr even when Vaultwarden uses a Unix socket.
Vaultwarden's tables must be in PostgreSQL's `public` schema, the default:
one set up with another (`search_path` in `DATABASE_URL`) is refused.

## What's in a backup

What [Vaultwarden's backup
guide](https://github.com/dani-garcia/vaultwarden/wiki/Backing-up-your-vault)
lists:

| What | In the backup |
|---|---|
| The database: users, organisations, every vault item, devices and 2FA | Yes: `db.sqlite3`, or on PostgreSQL a dump beside the other files, as described in [PostgreSQL databases](../postgresql.md) |
| The `rsa_key` files that sign logins | Yes |
| `config.json`: the admin page's settings, including the admin token and SMTP password | Yes |
| The `attachments` and `sends` folders | Yes |
| The icon cache and `tmp` | No: Vaultwarden rebuilds them |

`config.json` and the RSA key are plain text in Vaultwarden's folder, so its
backups are always encrypted with your
[encryption key](../security.md#your-encryption-key).

A Vaultwarden moved to PostgreSQL keeps its old `db.sqlite3` in the folder,
and its backups copy that old file. With the switch off, Test connection and
backups check that Vaultwarden has that file open, from the lock it holds on
`db.sqlite3-shm` while it runs, and warn when it doesn't: turn on
**Vaultwarden uses PostgreSQL**. The Restore tab refuses a restore then, as
it would replace that file and the live folder's RSA key and attachments.

- **Can't tell, so no warning:** with WAL off (Vaultwarden's default is
  on, `ENABLE_DB_WAL`), or when Backuparr's own path to the folder is a
  network share or a FUSE filesystem, such as Unraid's `/mnt/user` or
  mergerfs.
- **A warning for a good backup:** if Vaultwarden reaches the folder
  through such a share while Backuparr reads the disk under it, the warning
  shows too, though the backup is fine. Mount the folder by Vaultwarden's
  path to clear it.

On PostgreSQL, each backup checks the database is the one Vaultwarden uses
now: Backuparr asks Vaultwarden's `/alive`, which makes it check one of its
database connections, and that connection must show on the database. An old
copy is refused, and so is another Vaultwarden's database, unless that
Vaultwarden happens to check its own in the same moment.

The data folder must be that Vaultwarden's too. When the database has
attachments and the folder has attachment files, one of the database's must
be in the folder: Test connection, backups and the Restore tab check it, and
every check refuses the folder of a Vaultwarden running on SQLite. A
recreated, empty database has no attachments, so a recovery onto one with
the folder that survived still works.

## Restoring

{: .important }
A restore needs Vaultwarden stopped (`docker stop vaultwarden`): Backuparr
refuses while it's running. The backup must come from the same Vaultwarden
version.

A restore replaces the database and writes back the backup's other files,
then you start Vaultwarden. Files the backup doesn't have (an attachment
added since, say) are left alone. On PostgreSQL, the database is restored
first, all or nothing, then the files: see
[Restoring](../postgresql.md#restoring). When you pick the backup on the
Restore tab, while Vaultwarden still runs, Backuparr also checks the
database is that Vaultwarden's, as for a backup.

- **Restoring from the web UI needs write access** to Vaultwarden's files.
  Vaultwarden runs as root by default, so its files are root's. Run it as
  Backuparr's `PUID`/`PGID` instead (see Vaultwarden's [non-root
  guide](https://github.com/dani-garcia/vaultwarden/wiki/Running-docker-container-with-non-root-user)),
  or restore by hand. Test connection says when Backuparr can't write them.
- **Rebuilding:** start the new Vaultwarden once, so it creates its database,
  stop it, then restore.
- **Restore to a different target:** enter the other Vaultwarden's Data
  folder, and on PostgreSQL its database's host, port, name and login.
- **A `config.json` naming where the data is:** `config.json` can hold
  `database_url`, and `data_folder`, `attachments_folder`, `sends_folder`
  and `rsa_key_filename`, which can be S3 storage, and these win over
  Vaultwarden's environment. A backup's `config.json` is restored only when
  it names the same as Vaultwarden's own, so a restore never moves
  Vaultwarden to another database or storage, such as the original's on a
  different target. Otherwise it's left as it is, and the rest is restored.
- **A `config.json` Vaultwarden ignores** (a byte order mark, a setting
  twice, `NaN`) counts as naming none of them, and one over 1 MiB is never
  replaced. Backuparr doesn't check every setting's type, though: one of the
  wrong type also makes Vaultwarden ignore the file.
- **SQLite and PostgreSQL don't mix:** a SQLite backup onto a Vaultwarden
  with **Vaultwarden uses PostgreSQL** on is refused, and the other way
  round.

**To restore by hand,** as for a [backup without a record](../restoring.md#backups-without-a-record):

1. Download the backup from History (it comes back decrypted) and unzip it.
2. Stop Vaultwarden.
3. Put `db.sqlite3` in its data folder, and delete any `db.sqlite3-wal` and
   `db.sqlite3-shm` there.
4. Put the `rsa_key` files, `config.json`, `attachments` and `sends` there
   too.
5. Start Vaultwarden.

On PostgreSQL, the files are in the backup's `vaultwarden.zip`. Instead of
step 3, restore `postgresql.dump` with Vaultwarden's own login and the
`pg_restore` of the PostgreSQL version that `backuparr-postgresql.json`
names:

```sh
pg_restore --clean --if-exists --single-transaction -h <host> -U <login> -d <database> postgresql.dump
```
