---
title: Vaultwarden
parent: Apps
nav_order: 23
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

2. On Vaultwarden's card, enter the URL: the address Backuparr reaches it on,
   for example `http://vaultwarden`. No login is needed. The URL is only used
   for Vaultwarden's version and, before a restore, to check that it's
   stopped.
3. Set **Data folder** to `/mnt/vaultwarden`.

{: .important }
Only SQLite is supported (Vaultwarden's default). With PostgreSQL or MySQL,
the database isn't in the folder: dump it as Vaultwarden's guide describes.

## What's in a backup

What [Vaultwarden's backup
guide](https://github.com/dani-garcia/vaultwarden/wiki/Backing-up-your-vault)
lists:

| What | In the backup |
|---|---|
| The database: users, organisations, every vault item, devices and 2FA | Yes |
| The `rsa_key` files that sign logins | Yes |
| `config.json`: the admin page's settings, including the admin token and SMTP password | Yes |
| The `attachments` and `sends` folders | Yes |
| The icon cache and `tmp` | No: Vaultwarden rebuilds them |

`config.json` and the RSA key are plain text in Vaultwarden's folder, so its
backups are always encrypted with your
[encryption key](../security.md#your-encryption-key).

## Restoring

{: .important }
A restore needs Vaultwarden stopped (`docker stop vaultwarden`): Backuparr
refuses while it's running. The backup must come from the same Vaultwarden
version.

A restore replaces the database and writes back the backup's other files,
then you start Vaultwarden. Files the backup doesn't have (an attachment
added since, say) are left alone.

- **Restoring from the web UI needs write access** to Vaultwarden's files.
  Vaultwarden runs as root by default, so its files are root's. Run it as
  Backuparr's `PUID`/`PGID` instead (see Vaultwarden's [non-root
  guide](https://github.com/dani-garcia/vaultwarden/wiki/Running-docker-container-with-non-root-user)),
  or restore by hand. Test connection says when Backuparr can't write them.
- **Rebuilding:** start the new Vaultwarden once, so it creates its database,
  stop it, then restore.

**To restore by hand:**

1. Download the backup from History (it comes back decrypted) and unzip it.
2. Stop Vaultwarden.
3. Put `db.sqlite3` in its data folder, and delete any `db.sqlite3-wal` and
   `db.sqlite3-shm` there.
4. Put the `rsa_key` files, `config.json`, `attachments` and `sends` there
   too.
5. Start Vaultwarden.
