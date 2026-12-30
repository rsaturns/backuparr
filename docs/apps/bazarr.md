---
title: Bazarr
parent: Apps
nav_order: 3
---

# Bazarr

## Setting it up

1. On Bazarr's card, enter its URL, for example `http://bazarr:6767`.
2. Enter its API key, from Bazarr's **Settings > General > Security > API
   Key**.
3. Click **Test connection**.
4. If Bazarr keeps its data in PostgreSQL, Test connection says so and shows
   the database's fields: enter Bazarr's own database login there. See
   [PostgreSQL databases](../postgresql.md).

## What's in a backup

Bazarr's own backup, a `.zip`, as Bazarr makes it:

| What | In the backup |
|---|---|
| `bazarr.db`, the database | Only when Bazarr uses SQLite |
| Bazarr's database in PostgreSQL | Only when Bazarr uses PostgreSQL: Backuparr dumps it beside Bazarr's own backup, as described in [PostgreSQL databases](../postgresql.md) |
| `config.yaml`: Bazarr's settings, with its API key, its login, the keys and logins it uses for other apps and subtitle providers, and its PostgreSQL password when it's set there | Yes |

It holds those keys and logins, so leave **Encrypt backup** on (the default).

A backup without Bazarr's database fails, and nothing is uploaded. Bazarr
leaves the database out when its own SQLite backup fails, so see its log. A
Bazarr older than 1.4.5 doesn't say it uses PostgreSQL: update it.

Bazarr's copy of each backup is deleted once Backuparr's own is confirmed
good: see [The app's own copy](../backups.md#the-apps-own-copy).

## Backup downloads and Bazarr's web auth

Bazarr's backup download follows its **Settings > General > Security**, not
the API key:

| Bazarr's authentication | What to do |
|---|---|
| `None` | Nothing: it works as is. |
| `Basic` | Fill in the Basic auth username and password on Bazarr's card. |
| `Forms` | Not supported. Switch to `None` or `Basic`, or authenticate at your reverse proxy. |

## Restoring

A restore needs Bazarr's config/backup folder mounted into Backuparr:

```yaml
    volumes:
      - /share/Container/bazarr/backup:/mnt/bazarr-backup
```

Enter it under **Bazarr backup folder** on the Restore tab, unless it's set in
Settings.

Backuparr copies the backup into that folder and asks Bazarr to restore it.
Bazarr restores it at its next start and restarts itself, in Docker too.
Backuparr waits up to 5 minutes for Bazarr to answer again, checks the API
key in Settings, and deletes the copy it gave Bazarr.

On PostgreSQL, the database is restored first, with Bazarr stopped: see
[Restoring](../postgresql.md#restoring). Start Bazarr again within 15
minutes, and Backuparr then restores its settings the same way.

Good to know:

- **The API key:** if the backup's settings bring back another API key than
  the one in Settings, the restore says so: enter that one in Settings.
- **Database settings:** give Bazarr its PostgreSQL settings in environment
  variables, such as `POSTGRES_HOST`, rather than in `config.yaml`. Those in
  `config.yaml` travel in its backups, password included, and a restore to a
  different target then leaves Bazarr's settings as they are.
- **An empty `bazarr.db`:** Bazarr's restore needs a `bazarr.db` beside its
  settings, which its backups on PostgreSQL don't have, so Backuparr adds an
  empty one. Bazarr leaves it in its `restore` folder, where it does nothing
  while Bazarr uses PostgreSQL. Delete it before moving Bazarr back to
  SQLite.
- **PostgreSQL 14,** which Bazarr's guide uses, is past its end of life:
  upgrade it to 17, 18 or 19.
- **SQLite and PostgreSQL don't mix:** a SQLite backup onto Bazarr on
  PostgreSQL is refused, and the other way round. A backup from 3.0.x of a
  Bazarr on PostgreSQL holds only its settings: it restores them with a
  warning, and is refused onto Bazarr on SQLite, or onto a different target
  when those settings name a database.

**To restore by hand,** as for a [backup without a record](../restoring.md#backups-without-a-record):

1. Download the backup from History (it comes back decrypted), and rename it
   to `bazarr_backup_v1.zip`: Bazarr only lists names that start with
   `bazarr_backup_v`.
2. Put it in Bazarr's backup folder.
3. In Bazarr, open **System > Backups** and restore it from the list.

On PostgreSQL, the backup holds Bazarr's own `.zip` and its database: see
[Restoring by hand](../postgresql.md#restoring-by-hand).

Bazarr's own guides: [Backups](https://wiki.bazarr.media/Additional-Configuration/Settings/Application/#backups)
in its Application settings, and
[PostgreSQL Database](https://wiki.bazarr.media/Additional-Configuration/PostgreSQL-Database/).
