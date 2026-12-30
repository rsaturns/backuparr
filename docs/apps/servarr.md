---
title: Radarr, Sonarr, Lidarr and Prowlarr
parent: Apps
nav_order: 26
---

# Radarr, Sonarr, Lidarr, Whisparr and Prowlarr

Backuparr asks the app to make a backup over its API, then downloads the file
from the app's web UI, which doesn't accept the API key. Restores go through
the API.

## Setting it up

1. On the app's card, enter its URL, for example `http://radarr:7878`.

   | App | Port |
   |---|---|
   | Radarr | 7878 |
   | Sonarr | 8989 |
   | Lidarr | 8686 |
   | Prowlarr | 9696 |

2. Enter its API key, from the app's **Settings > General > Security > API
   Key**.
3. Click **Test connection**. If the app asks every address to log in, it says
   so and shows **Username** and **Password** on the card: pick one of the
   two options below. Restores work either way.
4. If the app keeps its data in PostgreSQL, Test connection says so and shows
   the database's fields: see [PostgreSQL databases](../postgresql.md).

Good to know:

- **Using Prowlarr?** Fill in its card first and click **Discover services**.
  It fills in the cards of the apps Prowlarr knows, API keys included - see
  [Prowlarr discovery](../settings.md#prowlarr-discovery).
- **Whisparr** has its own page: [Whisparr](whisparr.md).

Each app's own guide to its backups and restores:
[Radarr](https://wiki.servarr.com/radarr/faq#how-do-i-backuprestore-radarr),
[Sonarr](https://wiki.servarr.com/sonarr/faq#how-do-i-backuprestore-my-sonarr),
[Lidarr](https://wiki.servarr.com/lidarr/system#backup),
[Whisparr](https://wiki.servarr.com/whisparr/faq#how-do-i-backuprestore-whisparr) and
[Prowlarr](https://wiki.servarr.com/prowlarr/faq#how-do-i-backuprestore-prowlarr).

## What's in a backup

The app's own backup, a `.zip`, as the app makes it:

| What | In the backup |
|---|---|
| The app's database, for example `radarr.db`: what you've added and set up in the app | Yes, when it's SQLite (the default) |
| `config.xml`: the app's startup settings, its API key included | Yes |
| A database in PostgreSQL | Yes: Backuparr dumps it beside the app's own backup, as described in [PostgreSQL databases](../postgresql.md) |
| The logs database | No |

It holds the app's API key, so leave **Encrypt backup** on (the default).

## Each backup run

Each run asks the app for a manual backup, waits up to 15 minutes for it, and
downloads the one backup that wasn't in the app's list before. The app's own
cleanup skips manual backups, so Backuparr deletes its copy once its own
backup is confirmed good: see
[The app's own copy](../backups.md#the-apps-own-copy).

Good to know:

- **A backup you start in the app** while the app is still making Backuparr's
  (usually a few seconds) is the same backup: the app makes one for both. It's
  deleted from the app with Backuparr's copy, and kept on Backuparr's
  destinations. One you start later in the run is separate, and stays in the
  app.
- **A backup the app was already making** when Backuparr asked is the one
  Backuparr uploads, and it stays in the app.
- **More than one new backup:** Backuparr can't tell which is its own, so the
  run fails, and uploads and deletes none of them. Delete the extras in the
  app, then run it again.
- **No new backup, or the backup failed in the app:** the run fails, and the
  app's log says why. Check the **Folder** under **Backups** in the app's
  **Settings > General** (shown with **Show Advanced**): the app has to be able
  to write to it.
- **Through a proxy:** it has to pass the `UserAgent` and `User-Agent`
  headers unchanged, as they tell Backuparr's backup apart. If it drops or
  changes them, each backup stays in the app and the run's log warns.

## Restoring

Backuparr uploads the backup, and the app restarts to apply it. On
PostgreSQL, the database is restored first: see
[Restoring](../postgresql.md#restoring).

- **In a container:** Sonarr 4 and Whisparr restart by starting a second copy
  of themselves, which loops in a container, as the image starts the app
  again too. So Backuparr doesn't ask them to: the log says to restart the
  app's container, and Backuparr waits up to 15 minutes. Until you do, the
  app runs as before and its backups fail.
- **Radarr, Lidarr, Prowlarr and Sonarr 5** restart themselves, twice on
  SQLite. After one restart, they can still show the data from before the
  restore, mostly when they had only just started. So Backuparr waits up to 15
  minutes for the app, asks it for a backup, which makes it let go of the old
  database, deletes that backup and restarts it again. If a step fails,
  Backuparr says to stop the app and start it again.
- **The API key:** the restored `config.xml` brings back the key the backup
  was made with. If that isn't the key on the card, Backuparr says so: put it
  on the card.

**To restore by hand,** as for a [backup without a record](../restoring.md#backups-without-a-record):

1. Download the backup from History (it comes back decrypted).
2. Whisparr v3 only: unzip it, rename `whisparr3.db` to `whisparr.db` and zip
   the files again. Its restore skips the database under the first name, and
   doesn't say so.
3. In the app, open **System > Backup** and choose **Restore Backup**. Pick
   the file, then **Restore**.
4. Stop the app and start it again, as it can keep the old database open.

On PostgreSQL, the backup holds the app's own `.zip` and its database: see
[Restoring by hand](../postgresql.md#restoring-by-hand).

## Option 1: enter the app's login

Type the username and password you use to sign in to the app, then click
**Test connection** again. It should say `signed in`. Backuparr finds out by
itself whether the app uses Forms (a login page) or Basic, and only sends the
login to the app's own address, to download the backup.

- A wrong username or password is tried once per backup, not retried. The app
  logs each failed attempt, so check the card if you use fail2ban.
- If you change the app's password, update it on the card too.

## Option 2: let Backuparr through without a login

In each app, open **Settings > General > Security** and set **Authentication
Required** to **Disabled for Local Addresses**. It's listed once
**Authentication** is Forms or Basic.

Backuparr reaches the app from a private address (its Docker network or your
LAN), so it counts as local.

{: .warning }
Anyone else on your local network can then open the app without logging in
too. From outside, it still asks.

- **Allowed Hosts:** if you fill it in, include the name in the URL on the
  app's card in Backuparr, such as `sonarr` for `http://sonarr:8989`.
  Otherwise the app turns Backuparr away.
- **Through a reverse proxy:** if Backuparr reaches the app through a proxy,
  add the proxy's address to **Trusted Networks**. Since the 2026 security fix
  (CVE-2026-30975), Radarr, Sonarr, Lidarr and Prowlarr only count a proxied
  request as local when the proxy is trusted.
- **External** authentication (set in `config.xml` when a proxy handles the
  login) works as it is.
