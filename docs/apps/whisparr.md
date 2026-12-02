---
title: Whisparr
parent: Apps
nav_order: 24
---

# Whisparr

## Setting it up

1. On Whisparr's card, enter its URL, for example `http://whisparr:6969`.
2. Enter its API key, from Whisparr's **Settings > General > Security > API
   Key**.
3. Click **Test connection**.

Good to know:

- **Whisparr v2 and v3** are both supported. To back up both, add the second
  with **Add another Whisparr**.
- **A login for every address:** like Radarr and Sonarr, if Whisparr asks
  every address to log in, it needs its login on the card or **Disabled for
  Local Addresses** - see the
  [Radarr, Sonarr, Lidarr and Prowlarr note](servarr.md).
- **Whisparr's own guide:** [How do I Backup/Restore
  Whisparr?](https://wiki.servarr.com/whisparr/faq#how-do-i-backuprestore-whisparr)

## What's in a backup

Whisparr's own backup, a `.zip`, as Whisparr makes it:

| What | In the backup |
|---|---|
| The database: `whisparr2.db` on v2, `whisparr3.db` on v3 | Yes, when it's SQLite (the default) |
| `config.xml`: Whisparr's startup settings, its API key included | Yes |
| A database in PostgreSQL | No |

It holds Whisparr's API key, so leave **Encrypt backup** on (the default).

**Whisparr's copy** of each backup is deleted once Backuparr's own is
confirmed good: see [The app's own copy](../backups.md#the-apps-own-copy).

## Good to know

- **v3 restores:** Whisparr v3's own restore skips the database in its backups
  (they hold `whisparr3.db`, but it only accepts `whisparr.db`) and still
  reports success. Backuparr renames the file when it uploads the backup, so
  the database is restored too.
- **hotio image:** after Whisparr restarts, such as after a restore, the
  container logs `address already in use` every few seconds. Whisparr keeps
  working; restart the container to stop it.
