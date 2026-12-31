---
title: PostgreSQL databases
nav_order: 4.5
---

# PostgreSQL databases

Radarr, Sonarr, Lidarr, Whisparr, Prowlarr, Bookshelf, Bazarr, Seerr and
Vaultwarden can keep their data in PostgreSQL instead of SQLite. Their own
backups, and Seerr's and Vaultwarden's folders, then hold everything but the
database, so Backuparr also dumps the app's database and keeps both in one
backup.

LiteLLM keeps its data nowhere else, so its card always shows the database's
fields: see [LiteLLM](apps/litellm.md).

Mealie's own backups hold its database, on SQLite or PostgreSQL alike. Its
card takes the database login only for restores, which check it first: see
[Restoring on PostgreSQL](apps/mealie.md#restoring-on-postgresql).

## Setting it up

1. Let Backuparr reach the database: see [Networking](#networking).
2. Find the app's own database login: see
   [The database login](#the-database-login).
3. On the app's card, click **Test connection**. It says the app uses
   PostgreSQL and shows the database's fields. Seerr's and Vaultwarden's
   APIs don't say: turn on Seerr's **Uses PostgreSQL** or **Vaultwarden uses
   PostgreSQL** on their cards instead.
4. Fill them in, then click **Test connection** again. It should say the
   database is readable.
5. Click **Save settings**.

| Field | What to enter |
|---|---|
| Database host | PostgreSQL's host name or address, such as `postgres` |
| Database port | Its port: `5432` unless you changed it |
| Database name | The app's main database, such as `radarr-main` (not its log database), Bazarr's `bazarr`, Seerr's `seerr` or the one in Vaultwarden's or LiteLLM's `DATABASE_URL` |
| Database username and password | The app's own database login. The password is encrypted at rest |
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

## The database login

Backups and restores use the app's own database login, the role that owns
its tables: the one in the app's `config.xml` or Bazarr's `config.yaml`, or
in its environment variables, such as `RADARR__POSTGRES__USER`, Bazarr's
`POSTGRES_USERNAME`, Seerr's `DB_USER` or the user in Vaultwarden's or LiteLLM's
`DATABASE_URL`. Test connection refuses another, naming the one to use.

The app's login can put code in its own database, such as a function an
index or a table's check calls. With any other login, a superuser's say,
that code would run with more rights than the app's own.

Good to know:

- **In the Servarr and Bazarr wikis' setups,** and Seerr's compose example,
  the app's login is PostgreSQL's superuser: then any superuser's login
  works.
- **Row-level security** that binds a table's owner too stops the dump, so
  Test connection refuses it. None of these apps uses it.
- **The `public` schema:** Backuparr reads the app's tables in PostgreSQL's
  `public` schema, where they are by default. A Vaultwarden set up with
  another schema (`search_path` in its `DATABASE_URL`) is refused, and so is a
  LiteLLM (`DATABASE_SCHEMA`, or `schema=` in its `DATABASE_URL`).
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
| 17, 18 and 19 | Supported |
| 15 and 16 | Not supported: upgrade PostgreSQL. Backuparr's image has no client for them |
| 14 and older | Past their end of life: upgrade PostgreSQL |

A dump and its restore always use the client of the server's own version. A
version is dropped in the Backuparr release after its
[end of life](https://www.postgresql.org/support/versioning/), or sooner when
Alpine, which Backuparr's image is built on, no longer has its client.

## What's in a backup

| What | In the backup |
|---|---|
| The app's own backup, `config.xml` or Bazarr's `config.yaml` included | Yes, unchanged |
| Seerr's `settings.json` | Yes, in `seerr.zip` |
| Vaultwarden's RSA key, `config.json`, attachments and Sends | Yes, in `vaultwarden.zip` |
| LiteLLM's version, and its salt key and `config.yaml` when they're on its card | Yes, in `litellm.zip` |
| The app's main database | Yes: `postgresql.dump`, made by `pg_dump` |
| The log database, and Bookshelf's cache database | No |
| PostgreSQL's logins and its other databases | No |

Each backup checks the database is the app's own before dumping it: the log
database is refused, and so is one without a record of the backup the app
just made. Bazarr keeps no such record, so its database must have Bazarr's
tables and, when Bazarr lists any, some of its series and movies. Before
it's uploaded, the dump is read whole.

Seerr keeps no such record either: its owner account and its counts of
media, requests by status, users and issues must match what Seerr's API
says. Vaultwarden's card has no login: Backuparr asks its `/alive`, which
makes it check one of its database connections, and that connection must
show on the database. LiteLLM's database must hold the virtual key on its card.

## Restoring

1. On the Restore tab, pick the backup while the app is still running, so its
   version is checked.
2. Stop the app.
3. Click **Restore**, and start the app again when the log says so. Backuparr
   waits up to 15 minutes.
4. The app restarts to apply its settings. Sonarr 4, Whisparr and Bookshelf
   in a container don't restart themselves: restart the app's container when
   the log says so, and Backuparr waits up to 15 minutes. Backuparr restarts
   the others, and Bazarr restarts itself: see [Bazarr](apps/bazarr.md#restoring).

Seerr and Vaultwarden are restored while they're stopped, the database
first, then Seerr's `settings.json` or Vaultwarden's files: start the app
again once the restore is done. See [Seerr](apps/seerr.md#restoring) and
[Vaultwarden](apps/vaultwarden.md#restoring).
LiteLLM is restored while it's stopped too, and only its database: see
[LiteLLM](apps/litellm.md#restoring).

Before changing anything, Backuparr refuses, saying why:

- another PostgreSQL version than the backup's
- any other session on the database
- another login than the app's own
- a database with a table the backup doesn't have, such as another app's
- a view the backup doesn't have that uses the app's tables, and tables split
  into partitions, as PostgreSQL can't replace those

It then replaces the database in one transaction, so a failure changes nothing,
and so does a session that holds a lock on it for 30 seconds during the restore.

A restore runs code from the backup, so it takes the app's own login, the
one on its card: another, a superuser's say, would run that code with its
own rights. When
the app's login is PostgreSQL's superuser, as in the Servarr wiki's setup,
any superuser's login works. Into a database without tables yet, the app's
login is the one that owns the backup's objects.

A restore can run code from the dump, so, as for every app, only a backup
Backuparr recorded when it made it is restored. See
[Backups without a record](restoring.md#backups-without-a-record).

Good to know:

- **Not started within 15 minutes:** the database is restored, and the app
  keeps the settings it had.
- **Started without PostgreSQL:** if the app comes back on SQLite instead,
  the database is restored, and the app keeps the settings it had.
- **The API key:** if the backup's settings bring back another API key than
  the one in Settings, the restore says so: enter that one in Settings.
- **Restore to a different target:** enter the other database's host, port,
  name and login, as the saved ones are never used there. That login is used
  for that restore only, and never saved. If the backup's `config.xml` or
  `config.yaml` names a database, the app's settings aren't restored, as
  they'd point it at the original database; nor is Vaultwarden's
  `config.json` when it names another database or storage than the
  target's own, while its other files are.
- **Database settings in `config.xml` or `config.yaml`,** as the apps' wikis
  set them up, travel in the app's own backup, password included.
  Environment variables, such as `RADARR__POSTGRES__HOST` or Bazarr's
  `POSTGRES_HOST`, don't.
- **SQLite and PostgreSQL don't mix:** a SQLite backup onto an app now on
  PostgreSQL is refused, and the other way round. A backup from 3.0.x holds
  only the app's settings, and restores them with a warning.

### Restoring by hand

As for a [backup without a record](restoring.md#backups-without-a-record).
[Seerr](apps/seerr.md#restoring), [Vaultwarden](apps/vaultwarden.md#restoring)
and [LiteLLM](apps/litellm.md#by-hand) have their own steps. For the others:

1. Download the backup from History (it comes back decrypted) and unzip it. It
   holds the app's own backup, a `.zip`, and `postgresql.dump`.
2. Stop the app.
3. Restore the dump with the app's own database login and the `pg_restore` of
   the PostgreSQL version that `backuparr-postgresql.json` names:

   ```sh
   pg_restore --clean --if-exists --single-transaction -h <host> -U <login> -d <database> postgresql.dump
   ```

4. Start the app and restore its own `.zip` in it: **System > Backup >
   Restore Backup**.

Bazarr doesn't restore its own backup on PostgreSQL: instead of step 4, put
`config.yaml` from its `.zip` in the `config` folder inside Bazarr's config
folder, then start it.
