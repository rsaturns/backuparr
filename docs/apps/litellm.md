---
title: LiteLLM
parent: Apps
nav_order: 15
---

# LiteLLM

LiteLLM's proxy server, 1.84.0 or newer, keeps its models, virtual keys,
users, teams, budgets and spend in a PostgreSQL database, and has no backup of
its own. Backuparr dumps that database with LiteLLM's own database login, and
can keep its salt key and `config.yaml` beside it.

LiteLLM without a database isn't supported: its settings are then only in its
`config.yaml`. Nor is its Python SDK, which stores nothing.

## Setting it up

You need PostgreSQL 17, 18 or 19 ([Upgrading PostgreSQL](#upgrading-postgresql)),
which Backuparr can reach ([Networking](../postgresql.md#networking)).

1. In LiteLLM, open **Virtual Keys**, click **Create New Key**, name it
   `backuparr`, click **Create Key** and copy the key.
2. Open that key in the list, then **Settings** > **Edit Settings**. Under
   **Allowed Routes**, enter `/health/readiness/details` and click
   **Save Changes**. The key can now only read LiteLLM's version.
3. On Backuparr's LiteLLM card, enter LiteLLM's address (for example
   `http://litellm:4000`) and the key.
4. Enter the **Salt key**: see [The salt key](#the-salt-key).
5. If LiteLLM uses a `config.yaml`, mount it and enter its path: see
   [config.yaml](#configyaml).
6. Enter the database's host, name, username and password: the ones in
   LiteLLM's `DATABASE_URL`.
7. Click **Test connection**, then **Save settings**.

`DATABASE_URL` reads `postgresql://<username>:<password>@<host>:<port>/<name>`.
Test connection checks the version, that the database is this LiteLLM's and the
salt key, and changes nothing.

Good to know:

- **The master key isn't accepted.** Backuparr recognises the right database by
  the virtual key it holds, and LiteLLM never stores its master key there.
- **A key that can do more** works too, and Test connection says so. One without
  the allowed route is refused.
- **A self-signed certificate** can be trusted on the card, LiteLLM's and
  PostgreSQL's alike ([Trusting a certificate](../settings.md#trusting-a-certificate)).
- **For a second LiteLLM,** use **Add another LiteLLM** on the card.
- **Tested with** LiteLLM 1.84.0 on PostgreSQL 17, and 1.116.0 on PostgreSQL 18
  and 19.

### Upgrading PostgreSQL

LiteLLM's own Compose file comes with PostgreSQL 16, which Backuparr has no
client for ([Versions](../postgresql.md#versions)). A new PostgreSQL version
can't read an older one's data folder, so move the data with a dump:

1. Stop LiteLLM, and leave its database running.
2. Dump the database, here with the names from LiteLLM's Compose file:

   ```sh
   docker compose exec -T db pg_dump -U llmproxy -d litellm > litellm.sql
   ```

3. Stop the database. In the Compose file, change its image to `postgres:18`,
   and give it a new, empty volume mounted at `/var/lib/postgresql`.
4. Start only the database, then load the dump:

   ```sh
   docker compose up -d db
   docker compose exec -T db psql -U llmproxy -d litellm -v ON_ERROR_STOP=1 < litellm.sql
   ```

5. Start LiteLLM and check its models and keys. Keep the old volume and the dump
   until you have.

### The salt key

LiteLLM encrypts the provider credentials in its database with its
`LITELLM_SALT_KEY`, or with its master key when that isn't set. The key is only
in LiteLLM's environment, so a restored database can't use its models without
it.

{: .warning }
Losing the salt key loses every credential stored in LiteLLM. Enter it on the
card, or keep it somewhere safe yourself.

With it on the card, each backup holds it, and Test connection and every backup
check it: Backuparr opens LiteLLM's stored credentials with it and throws the
result away. A wrong key is refused, and so is one LiteLLM had before: its newest
credentials decide. Until LiteLLM has a stored credential, there's nothing to
check it with, and Test connection and the backup's log say so.

{: .note }
Without a `LITELLM_SALT_KEY`, that's the master key, which gives full access to
LiteLLM: keep a downloaded backup as safe as the key itself.

### config.yaml

If LiteLLM starts with a `config.yaml`, mount that file into Backuparr:

```yaml
    volumes:
      - /share/Container/litellm/config.yaml:/mnt/litellm/config.yaml:ro
```

Then enter `/mnt/litellm/config.yaml` as the **Config file**. It must be a
`.yaml` or `.yml` file. A backup fails when the file is set but can't be read,
so it never goes missing unnoticed.

## What's in a backup

A zip with the database's dump and `litellm.zip`, which holds the rest:

| What | In the backup |
|---|---|
| Models, credentials, virtual keys, users, teams, budgets and spend | Yes: `postgresql.dump` |
| Request logs, with prompts and answers if LiteLLM stores them | Yes: `postgresql.dump` |
| LiteLLM's version | Yes, in `litellm.zip` |
| The salt key | If it's on the card: `salt-key.txt` in `litellm.zip` |
| `config.yaml` | If it's on the card, in `litellm.zip` |
| Files that `config.yaml` includes, or a config in a storage bucket | No |
| The master key | Only if it's the salt key on the card, as LiteLLM has no `LITELLM_SALT_KEY` |
| Other environment variables | No |
| Redis, and request logs kept outside the database | No |

It's always encrypted: it holds password and key hashes, the providers' and SSO
credentials with the key that opens them, and any prompts in the logs.

**Request logs can grow large,** and the backups with them. LiteLLM can delete
old ones by itself: see
[its docs](https://docs.litellm.ai/docs/proxy/spend_logs_deletion). In a test, a
583 MB database with 250,000 logs was dumped in 17 seconds while LiteLLM ran. A
dump has up to an hour.

## Restoring

{: .important }
A restore needs LiteLLM stopped, and replaces everything in its database.
Anything added since the backup is lost.

It needs the exact LiteLLM version the backup came from
([The version check](../restoring.md#the-version-check)), and the same
PostgreSQL version.

1. On the **Restore** tab, pick LiteLLM and the backup while LiteLLM is still
   running, so its version and database are checked.
2. Stop LiteLLM, every copy of it if you run more than one.
3. Tick the box and click **Restore**. The database is replaced all or nothing,
   so a failure changes nothing.
4. Start LiteLLM again.

Good to know:

- **The salt key and `config.yaml` aren't put back,** as LiteLLM reads them from
  its own environment and folder. To get them, download the backup from
  **History** and open `litellm.zip` in it.
- **LiteLLM must have the salt key it had** when the backup was made. With
  another, its virtual keys work but its models don't: "There are no healthy
  deployments for this model". Backuparr says when the salt key on the card
  doesn't fit the restored data.
- **A virtual key made after the backup** is gone afterwards, the card's too.
  Backuparr then says to make a new one.
- **Anything else on the database,** such as pgAdmin or a connection pooler,
  stops the restore until it's closed. LiteLLM's built-in PgBouncer stops with
  LiteLLM.
- **Views the backup doesn't have** stop it too, and Backuparr names them. A
  LiteLLM first installed long ago can lack some of the usage views a new install
  makes. Drop the ones it names, then restore again: see
  [Emptying the database](#emptying-the-database).
- **Partitioned request logs** (LiteLLM's `use_spend_logs_partitioning`) can't be
  replaced in place, a limit of PostgreSQL: empty the database first.

### Emptying the database

Only when Backuparr says a restore needs it. The names are from LiteLLM's Compose
file.

{: .warning }
Emptying it deletes everything LiteLLM has now, before the restore: make a backup
first.

1. Pick the backup on the **Restore** tab while LiteLLM is running, so its version
   is checked, then stop LiteLLM.
2. To drop only a view Backuparr named:

   ```sh
   docker compose exec db psql -U llmproxy -d litellm -c 'DROP VIEW "Last30dTopEndUsersSpend"'
   ```

3. Or to empty the whole database:

   ```sh
   docker compose exec db psql -U llmproxy -d litellm -c 'DROP SCHEMA public CASCADE; CREATE SCHEMA public'
   ```

4. Click **Restore**, then start LiteLLM again.

### Onto a new install

1. Install the backup's exact version with a new, empty database, the salt key
   from `salt-key.txt` in the backup, and its `config.yaml` if it had one.
2. Start it, and make a virtual key there as in [Setting it up](#setting-it-up).
3. On the **Restore** tab, tick **Restore to a different target** and enter that
   key. Leave the URL and the database blank where they're the same as on the
   card.
4. Pick the backup, then stop LiteLLM, restore, and start it again. The key on
   the card works again, as it's in the backup.

### By hand

For a [backup without a record](../restoring.md#backups-without-a-record), or
without Backuparr:

1. Download the backup from **History** (it comes decrypted) and unzip it.
   `litellm.zip` in it names LiteLLM's version, in `backuparr-litellm.json`.
2. Install that version with the salt key from `salt-key.txt`, then stop LiteLLM.
3. Restore the dump with LiteLLM's own database login and the `pg_restore` of
   the PostgreSQL version that `backuparr-postgresql.json` names:

   ```sh
   pg_restore --clean --if-exists --single-transaction -h <host> -U <login> -d <database> postgresql.dump
   ```

4. Start LiteLLM.

## If Test connection fails

| It says | What to do |
|---|---|
| This virtual key can't read LiteLLM's version | Add the allowed route: step 2 of [Setting it up](#setting-it-up) |
| This database doesn't hold this virtual key | The host or name is another database's, or the key is the master key |
| PostgreSQL asked for the password in plain text | Cloud logins that use a token instead of a password (AWS IAM, Azure) aren't supported: give LiteLLM a login with a SCRAM password |
| LiteLLM's tables are in another schema | Only PostgreSQL's `public` schema is read, LiteLLM's default |
| This salt key is an older one | LiteLLM's key was changed since: enter the one it has now |
| This isn't the key LiteLLM's credentials are encrypted with | Enter `LITELLM_SALT_KEY`, or the master key if LiteLLM has no salt key |
