---
title: NZBGet
parent: Apps
nav_order: 10
---

# NZBGet

## Setting it up

NZBGet has no API key, so its card takes a login.

1. On NZBGet's card, enter its URL, for example `http://nzbget:6789`.
2. Enter the **Control** username and password from **Settings > Security**
   (defaults `nzbget`/`tegbzn6789`). The restricted and add-only users can't
   read every setting, so they're refused. Leave both blank only if NZBGet has
   no password.
3. Click **Test connection**.

**Reverse proxy:** NZBGet's login uses the `Authorization` header, so a proxy
credential needs another header name.

## What's in a backup

Every setting in `nzbget.conf`, in NZBGet's **Backup settings** format, so
NZBGet's own **Restore settings** can load it too (see NZBGet's [Backup and
Restore
Settings](https://nzbget.com/documentation/backup-and-restore-settings/)).

| What | In the backup |
|---|---|
| News servers, with their passwords | Yes |
| Categories, paths, RSS feeds and scheduler tasks | Yes |
| Extension settings | Yes |
| NZBGet's own logins | Yes |
| The queue and history | No |
| Extension scripts | No |

Backups are encrypted unless you turn off **Encrypt backup** on the card.

**Emoji and other characters outside Unicode's basic range** can't pass
through NZBGet's API: NZBGet itself turns each one into `.` (its own Backup
settings does the same). Accented and non-Latin text is fine.

## Restoring

A restore replaces every setting and reloads NZBGet. The queue and history
are kept.

- **Paths come back as they were,** so keep NZBGet's volume mounts the same.
- **The backup's username and password come back too:** update the card if
  they differ.
