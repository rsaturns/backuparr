---
title: Profilarr
parent: Apps
nav_order: 14
---

# Profilarr

## Setting it up

1. In Profilarr, open **Settings > Security > API Keys > New** and make a
   key:

   | Field | Value |
   |---|---|
   | **Name** | Something like `Backuparr` |
   | **Expires After** | **Never**. A key stops working when it expires (the default is 90 days), and backups with it. |
   | **Access** | Only what Backuparr uses: **System: Read**, **Jobs: Read** and **Backups: Read & write**. Or **Full access**. |

2. Profilarr shows the key once: copy it.
3. On Profilarr's card, enter its URL, for example `http://profilarr:6868`,
   and the key. Click **Test connection**.

## What's in a backup

Profilarr's own backup, a `.tar.gz`. Profilarr strips secrets from it:

| What | In the backup |
|---|---|
| Profilarr's data, without the secrets below | Yes |
| Arr instances: their URLs, API keys and sync settings | No |
| Notification services | No |
| Accounts and sessions, and API keys | No |
| Linked database credentials | No |
| AI and TMDB keys | No |
| Settings in your compose file, such as `ORIGIN`, `AUTH` and the `OIDC_` variables | No: keep that file too |

Re-add the secrets after a restore. Backups are encrypted unless you turn off
**Encrypt backup** on the card.

Profilarr's copy of each backup is deleted once Backuparr's own is confirmed
good: see [The app's own copy](../backups.md#the-apps-own-copy).

## Restoring

Profilarr's restore is a button on its own **Settings > Backups** page,
applied when it restarts, with no API, so Backuparr can't restore it itself.
Pick Profilarr and a backup on Backuparr's **Restore** tab: instead of
**Restore** it shows a **Download** button and these steps.

{% include screenshot.html name="restore-manual" alt="Restore tab with Profilarr picked: a Download button, the steps to restore it in Profilarr, and a link to this page" %}

1. **Download** the backup. An encrypted backup downloads decrypted, as a
   `.tar.gz`. Anyone with access to that computer can read it, so delete it
   when you're done.
2. In Profilarr, open **Settings > Backups**. The restore replaces all of
   Profilarr's data and can't be undone once it restarts, so click **Create
   Backup** first if you might need what's there.
3. Click **Upload Backup** and pick the downloaded file (Profilarr takes only
   `.tar.gz` files, up to 1 GB).
4. Click **Restore** on its row, then restart Profilarr, for example
   `docker restart profilarr`. Until then a banner names the backup and lets
   you cancel.
5. If you sign in with a password, Profilarr sends you to its setup page to
   create an account. Then add back the secrets listed above.

Profilarr's own guide, [Backups](https://profilarr.com/installation/backups),
covers the rest, including moving to a new machine. The same backup can also
be downloaded from **History**.
