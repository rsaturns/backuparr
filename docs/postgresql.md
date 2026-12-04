---
title: PostgreSQL databases
nav_order: 4.5
---

# PostgreSQL databases

Radarr, Sonarr, Lidarr, Whisparr, Prowlarr and Bookshelf can keep their data
in PostgreSQL instead of SQLite. Their own backups then hold only their
settings, so Backuparr also dumps the app's database and keeps both in one
backup.

## Setting it up

1. Let Backuparr reach the database: see [Networking](#networking).
2. Make a read-only login for backups: see
   [The backup login](#the-backup-login).
3. On the app's card, click **Test connection**. It says the app uses
   PostgreSQL and shows the database's fields.
4. Fill them in, then click **Test connection** again. It should say the
   database is readable.
5. Click **Save settings**.

| Field | What to enter |
|---|---|
| Database host | PostgreSQL's host name or address, such as `postgres` |
| Database port | Its port: `5432` unless you changed it |
| Database name | The app's main database, such as `radarr-main`, not its log database |
| Database username and password | The backup login. The password is encrypted at rest |
| Require TLS | Off, unless PostgreSQL has TLS set up: see [TLS](#tls) |

{: .important }
After updating to 3.5.0, backups of an app on PostgreSQL fail until its
database login is added: "Radarr uses PostgreSQL: add its database login."

## Networking

Backuparr connects to PostgreSQL itself, with PostgreSQL's own client. The
safest way is a private Docker network shared by the database, the app and
Backuparr: then enter the database container's name as its host.

```yaml
services:
  postgres:
    image: postgres:17
    networks: [db]
  radarr:
    networks: [default, db]
  backuparr:
    networks: [default, db]

networks:
  db:
    internal: true # nothing outside Docker can reach it
```

### Publishing the port

If Backuparr runs on another host, publish PostgreSQL's port on a private
address, such as `192.168.1.10:5432:5432`, and enter that address as the
host.

{: .warning }
A published port lets anything that reaches it try to log in to PostgreSQL.
Publish it only on a private address, allow only Backuparr's address in
PostgreSQL's `pg_hba.conf`, and turn on TLS.

## The backup login

A login with `pg_read_all_data` reads every database on the server and
changes nothing. Make one as PostgreSQL's superuser, in `psql`:

```sql
CREATE ROLE backuparr LOGIN PASSWORD 'a long random password';
GRANT pg_read_all_data TO backuparr;
```

Good to know:

- **The app's own login** works too, but it can change the app's data. In the
  Servarr wiki's setup it's PostgreSQL's superuser.
- **Large objects and row-level security** can't be read by
  `pg_read_all_data`, so Test connection refuses the backup login then, and
  says to use the app's own. None of these apps uses either.
- **SCRAM only:** Backuparr signs in only with SCRAM, PostgreSQL's default
  since version 14. A login with an MD5 password is refused: set
  `password_encryption` to `scram-sha-256` and set its password again.

## TLS

| Require TLS | Backuparr's connection |
|---|---|
| Off (the default) | TLS if PostgreSQL offers it, without checking its certificate |
| On | TLS required, with a publicly trusted certificate for the host, or a self-signed one you trust |

With TLS on and a self-signed certificate, Test connection shows it with
**Trust**. Backuparr then accepts only that certificate. If it changes,
backups stop until you trust the new one. A certificate signed by a private
CA is refused, and so is an expired one: renew it in PostgreSQL.

{: .note }
With TLS off, someone on the network between Backuparr and PostgreSQL could
read or change what's sent, the app's data included. PostgreSQL's official
image comes with TLS off.

## Versions

| PostgreSQL | |
|---|---|
| 16, 17 and 18 | Supported |
| 15 and 19 | Not yet: refused until Backuparr has a tested client for each |
| 14 and older | Past their end of life: upgrade PostgreSQL |

A dump and its restore always use the client of the server's own version. A
version is dropped in the Backuparr release after its
[end of life](https://www.postgresql.org/support/versioning/).

## What's in a backup

| What | In the backup |
|---|---|
| The app's own backup, `config.xml` included | Yes, unchanged |
| The app's main database | Yes: `postgresql.dump`, made by `pg_dump` |
| The log database, and Bookshelf's cache database | No |
| PostgreSQL's logins and its other databases | No |

Each backup checks the database is the app's own before dumping it: the log
database is refused, and so is one without a record of the backup the app
just made. Before it's uploaded, the dump is read whole.

## Restoring

1. On the Restore tab, pick the backup while the app is still running, so its
   version is checked.
2. Stop the app.
3. Enter the app's own database login, the one that owns its tables. It's
   used for this restore only, and never saved.
4. Click **Restore**, and start the app again when the log says so. Backuparr
   waits up to 15 minutes.
5. In Docker, restart the app's container when the restore says so, to apply
   its settings. Outside Docker, Backuparr restarts the app.

Before changing anything, Backuparr refuses another PostgreSQL version than
the backup's, any other session on the database, another login than the
app's own, and a database with a table the backup doesn't have, such as
another app's. It says why. It then replaces the database in one
transaction, so a failure changes nothing, and so does a session that holds
a lock on it for 30 seconds during the restore.

A restore runs code from the backup, so it takes the app's own login:
another, a superuser's say, would run that code with its own rights. When
the app's login is PostgreSQL's superuser, as in the Servarr wiki's setup,
any superuser's login works.

{: .warning }
Only backups recorded when they were made, and still matching their
checksum, are restored, as a restore can run code from the dump. If
Backuparr's records are lost, those backups can't be restored here.
Restoring [Backuparr's own backup](restoring.md#restoring-backuparr-itself)
brings the records back.

Good to know:

- **Not started within 15 minutes:** the database is restored, and the app
  keeps the settings it had.
- **The API key:** if the backup's settings bring back another API key than
  the one in Settings, the restore says so: enter that one in Settings.
- **Restore to a different target:** enter the other database's host, port
  and name, as the saved ones are never used. If the backup's `config.xml`
  names a database, the app's settings aren't restored, as they'd point it at
  the original database.
- **Database settings in `config.xml`,** as the Servarr wiki sets them up,
  travel in the app's own backup, password included. Environment variables,
  such as `RADARR__POSTGRES__HOST`, don't.
- **SQLite and PostgreSQL don't mix:** a SQLite backup onto an app now on
  PostgreSQL is refused, and the other way round. A backup from 3.0.x holds
  only the app's settings, and restores them with a warning.
