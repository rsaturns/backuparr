---
title: Mealie
parent: Apps
nav_order: 13
---

# Mealie

Mealie 3.25.0 or newer is backed up over its API: Backuparr has Mealie make a
backup, downloads it, then deletes that copy from Mealie once its own backup is
confirmed good ([The app's own copy](../backups.md#the-apps-own-copy)).
Mealie's backups hold its whole database and its data folder's files, on
SQLite or PostgreSQL.

## Setting it up

1. In Mealie, open **Settings** > **Admin Settings** > **Users** and click
   **Create**. Give the account a name, email and password, and tick
   **Administrator** and **Enable advanced features**
   ([Mealie's guide](https://mealie.io/documentation/getting-started/api-usage/)).
   Mealie's backups are for admins only, so there's no narrower access.
2. Sign in as that account, open **Settings** > **User Settings** > **API
   Tokens**, enter a name and click **Generate**. Copy the token: Mealie shows
   it once.
3. On Backuparr's Mealie card, enter Mealie's own address (for example
   `http://mealie:9000`) and the token, then click **Test connection**. It
   checks that the token is an admin's, and changes nothing.
4. If Mealie uses PostgreSQL, Test connection shows the database's fields,
   filled in from what Mealie reports. Backups don't need them; restores do:
   see [Restoring on PostgreSQL](#restoring-on-postgresql).

Good to know:

- **The token** can do everything its admin can, and lasts 5 years. Delete it
  on the same page to stop Backuparr's access.
- **Use Mealie's own address,** not a reverse proxy's: Mealie answers a backup
  or a restore only once it's done, and Backuparr waits up to 30 minutes for
  each. A proxy that gives up sooner cuts the request off, while Mealie
  carries on.
- **Nightly and development builds** are refused: two of them can report the
  same version with different databases. Use a release.
- **For a second Mealie,** use **Add instance** on the card.
- **Self-signed HTTPS:** trust its certificate on the card
  ([Trusting a certificate](../settings.md#trusting-a-certificate)).
- **Not covered:** Mealie's settings from environment variables, its logs,
  every `.zip` file in its data folder and files directly in a folder named
  `backups` or `.temp`, which Mealie's backups leave out.

## What's in a backup

Backuparr's backup is Mealie's own backup file, unchanged:

| What | In the backup |
|---|---|
| The database: recipes, meal plans, shopping lists, cookbooks, users, households, groups, API tokens and settings | Yes |
| Recipe images and other files in Mealie's data folder, with its signing key (`.secret`) | Yes |
| Settings from environment variables, such as the database, email, LDAP and OpenID Connect logins | No: they're in Mealie's container settings |
| Mealie's logs, and every `.zip` in its data folder, such as data exports | No: Mealie leaves them out |
| Files directly in a folder named `backups` or `.temp` | No: Mealie leaves them out |

Before upload, Backuparr checks that the backup reads back intact, that its
database file names its schema version, and that the signing key is there.

It's always encrypted: the backup holds Mealie's signing key, API tokens in
plain text, password hashes, password-reset and invite tokens, AI providers'
API keys and notification URLs, which can hold logins. After a restore on
SQLite, it can hold a copy of the old database too.

## Mealie's own backups

Mealie has no backup schedule and never deletes old backups, so a run doesn't
push any of its own out. Backuparr's backup shows on Mealie's **Backups** page
(**Settings** > **Admin Settings** > **Backups**) until Backuparr deletes it.

- **Room:** while Mealie makes a backup, its data folder needs room for it,
  and a restore needs room for two more: the uploaded backup and the one
  Mealie makes first.
- **After a failed run,** the copy Backuparr keeps stays in Mealie until a
  backup works.
- **More than one new file:** if Mealie made another backup during the run,
  the run fails and deletes neither: "Mealie made more than one backup during
  this run: run it again." Delete the extra file on the **Backups** page if
  it's not yours.
- **A backup cut off** by a timeout or a proxy may still finish in Mealie:
  Backuparr says so. Check the **Backups** page for a leftover file.

## Restoring

{: .important }
A restore replaces everything in Mealie and signs everyone out. Only backups
Backuparr recorded when it made them are restored, and only onto the same
Mealie version. For any other, see [By hand](#by-hand).

Mealie keeps running. Backuparr:

1. checks the backup again, and on PostgreSQL the database login,
2. uploads the backup under a name of its own, so it never replaces a file
   in Mealie,
3. has Mealie make a backup of its data as it is now, which stays on the
   **Backups** page if anything fails. If that fails, nothing is restored.
4. has Mealie restore the upload, waiting up to 30 minutes,
5. checks the card's token, and while it works, deletes the uploaded backup
   and the one Mealie made first.

Good to know:

- **Tokens:** the restored database has the tokens it was backed up with.
  If the card's token doesn't work afterwards, Backuparr says so and names
  both files to delete: restart Mealie, then run **Test connection**, and
  make a new token if it fails.
- **On SQLite,** Mealie keeps a copy of its old database in its data folder,
  as `mealie_<date>.bak.db`. Backuparr names it: delete it once you've
  checked the restore, as later backups include it.
- **Files in a subfolder of Mealie's `backups` or `.temp` folder** are in the
  backup but aren't restored, and Backuparr names them: Mealie's restore
  replaces each folder a backup holds, so it would delete every backup it
  keeps, the one it makes first included.
- **Upload size:** Mealie refuses uploads over its `MAX_UPLOAD_SIZE_MB`, 1024
  unless it's set ([Mealie's backend
  settings](https://mealie.io/documentation/getting-started/installation/backend-config/)).
  For a larger backup, raise it and restart Mealie first. Nothing is changed
  when it's refused.
- **A restore cut off** by a timeout or a proxy may still be running in
  Mealie: Backuparr says so. Don't restart Mealie or try again until its log
  shows "backup restore complete".

### Restoring on PostgreSQL

Mealie's restore sets `session_replication_role`, which only a superuser or a
login granted that setting may do ([Mealie's
note](https://mealie.io/documentation/getting-started/usage/backups-and-restoring/)).
So before anything changes, Backuparr checks the database login on the card:

1. It's Mealie's own login, the one that owns its tables, and the database
   holds this Mealie's users.
2. It's the only login connected to Mealie's database, beside Backuparr's:
   another tool or a connection pooler on that database stops the restore.
3. It may set `session_replication_role`, tried in a transaction that's
   always rolled back.

Mealie's [Compose example](https://mealie.io/documentation/getting-started/installation/postgres/)
makes its login PostgreSQL's superuser, which passes. A login that isn't a
superuser needs this grant, run once as a superuser
([PostgreSQL's GRANT](https://www.postgresql.org/docs/18/sql-grant.html)):

```sql
GRANT SET ON PARAMETER session_replication_role TO mealie;
```

Fill in the card's database fields as on
[PostgreSQL databases](../postgresql.md#setting-it-up), then click **Test
connection**: it runs the same checks and says the database is ready for
restores. PostgreSQL 17, 18 and 19 are supported
([Versions](../postgresql.md#versions)).

### If the restore fails

Backuparr names the backup Mealie made first and the uploaded one:

- **Mealie's data isn't as it was:** restore the backup it made first, on
  its **Backups** page, then restart Mealie.
- **A missing folder:** Mealie makes only its own folders (`backups`,
  `groups`, `recipes`, `templates`, `users`) at start, and its restore fails
  on another folder the backup holds, such as an old install's `img`.
  Backuparr names such folders before the restore. Create them in Mealie's
  data folder, then restore the uploaded backup again on the **Backups**
  page.

### Restore to a different target

For a new install, or another Mealie, tick **Restore to a different target**
on the Restore tab and enter its URL and a token of one of its admins, for
this restore only, even at the card's own URL. On PostgreSQL, also enter its
database's settings and login. The card keeps its own token.

The restored Mealie then has the backup's users, tokens and signing key, so
the token you entered stops working: restart Mealie so it uses the restored
signing key, then delete the two files Backuparr names on its **Backups**
page. The card's token works after that if it's in the backup. A new install
needs the same version as the backup.

### By hand

For a backup Backuparr won't restore, download it from **History** (it comes
decrypted). It's Mealie's own backup: upload it on Mealie's **Backups** page,
on the version that made it, then restore it there
([Mealie's guide](https://mealie.io/documentation/getting-started/usage/backups-and-restoring/)).
