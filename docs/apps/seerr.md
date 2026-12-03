---
title: Seerr
parent: Apps
nav_order: 18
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

2. On Seerr's card, enter the URL and the API key from **Settings > General**.
   Seerr only accepts its API key once its setup is finished.
3. Set **Data folder** to `/mnt/seerr`.

{: .important }
Only SQLite is supported (Seerr's default). With PostgreSQL, use `pg_dump` as
Seerr's guide describes.

## What's in a backup

What [Seerr's backup guide](https://docs.seerr.dev/using-seerr/backups/)
lists:

| What | In the backup |
|---|---|
| The database: users, requests, issues and blocklist | Yes |
| `settings.json`: every setting, including the media server, Radarr/Sonarr and notification credentials, and Seerr's API key | Yes |
| The image cache and logs | No |

It holds those credentials, so leave **Encrypt backup** on (the default).

## Restoring

{: .important }
A restore needs Seerr stopped (`docker stop seerr`): Backuparr refuses while
it's running. The backup must come from the same Seerr version.

A restore replaces the database and `settings.json`, then you start Seerr.

- **Run Backuparr as `1000:1000`,** Seerr's user in the official image.
- **Rebuilding:** start the new Seerr once (no need to finish setup), stop
  it, then restore. Its API key comes back too, so keep the original key in
  Settings (unless Seerr's `API_KEY` environment variable sets it).

**To restore by hand:**

1. Stop Seerr.
2. Put `db/db.sqlite3` in its `db` folder, and delete any `db.sqlite3-wal` and
   `db.sqlite3-shm` there.
3. Put `settings.json` in its config folder.
4. Start Seerr.
