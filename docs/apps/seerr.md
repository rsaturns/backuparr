---
title: Seerr
parent: Apps
nav_order: 29
---

# Seerr

## Setting it up

Seerr has no backup API, so Backuparr reads **Seerr's config folder**: its
`/app/config`.

1. Mount the folder into Backuparr:

   ```yaml
       volumes:
         - /share/Container/seerr/config:/mnt/seerr:ro   # drop :ro to restore from the web UI
   ```

   If Seerr runs on another computer, such as your NAS, keep `:ro` except while
   restoring: reading its database over a writable network share can crash
   Seerr.

2. On Seerr's card, enter the URL and the API key from **Settings > General**.
   Seerr only accepts its API key once its setup is finished.
3. Set **Data folder** to `/mnt/seerr`.
4. If Seerr keeps its data in PostgreSQL (its `DB_TYPE` is `postgres`), turn
   on **Uses PostgreSQL**, as Seerr's API doesn't say which database it uses.
   Then enter Seerr's own database login in the database's fields: see
   [PostgreSQL databases](../postgresql.md).
5. Click **Test connection**.

{: .note }
Seerr can reach PostgreSQL through a Unix socket (`DB_SOCKET_PATH`), but
Backuparr connects over the network: PostgreSQL must also accept TCP
connections from Backuparr.

## What's in a backup

What [Seerr's backup guide](https://docs.seerr.dev/using-seerr/backups/)
lists:

| What | In the backup |
|---|---|
| The database: users, requests, issues, the blocklist and signed-in sessions | Yes: `db/db.sqlite3`, or on PostgreSQL a dump beside Seerr's settings, as described in [PostgreSQL databases](../postgresql.md) |
| `settings.json`: every setting, including the media server, Radarr/Sonarr and notification credentials, and Seerr's API key | Yes |
| The image cache and logs | No |

It holds those credentials, password hashes and sessions, so it's always encrypted.

Each backup checks the database is the one Seerr uses now: its owner account
and its counts of media, requests by status, users and issues must match
what Seerr's API says. A Seerr moved to PostgreSQL keeps its old
`db.sqlite3`, so its backups fail until you turn on **Uses PostgreSQL**.

## Restoring

{: .important }
A restore needs Seerr stopped (`docker stop seerr`): Backuparr refuses while
it's running, or when it can't tell it's stopped, such as when it doesn't
answer in time.
The backup must come from the same Seerr version.

A restore replaces the database and `settings.json`, then you start Seerr.
On PostgreSQL, the database is restored first, all or nothing, then
`settings.json`: see [Restoring](../postgresql.md#restoring). When you pick
the backup on the Restore tab, while Seerr still runs, Backuparr also checks
the data folder and database are that Seerr's, as for a backup.

- **Run Backuparr as `1000:1000`,** Seerr's user in the official image.
- **Rebuilding:** start the new Seerr and finish its setup, as Seerr only
  accepts its API key after that. On the Restore tab, use **Restore to a
  different target** with the new install's API key (leave the URL blank),
  pick the backup, then stop Seerr and restore. Its API key comes back too,
  so keep the original key in Settings (unless Seerr's `API_KEY` environment
  variable sets it).
- **Restore to a different target:** Seerr's database settings are only
  environment variables, never in `settings.json`, so its settings are
  restored there too. Enter the other Seerr's Data folder, and on PostgreSQL
  its database's host, port, name and login.
- **SQLite and PostgreSQL don't mix:** a SQLite backup onto a Seerr with
  **Uses PostgreSQL** on is refused, and the other way round.

**To restore by hand,** as for a [backup without a record](../restoring.md#backups-without-a-record):

1. Stop Seerr.
2. Put `db/db.sqlite3` in its `db` folder, and delete any `db.sqlite3-wal` and
   `db.sqlite3-shm` there.
3. Put `settings.json` in its config folder.
4. Start Seerr.

On PostgreSQL, `settings.json` is in the backup's `seerr.zip`. Instead of
step 2, restore `postgresql.dump` with Seerr's own login and the
`pg_restore` of the PostgreSQL version that `backuparr-postgresql.json` names:

```sh
pg_restore --clean --if-exists --single-transaction -h <host> -U <login> -d <database> postgresql.dump
```
