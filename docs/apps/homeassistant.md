---
title: Home Assistant
parent: Apps
nav_order: 10
---

# Home Assistant

Home Assistant 2025.5 or newer is backed up over its own backup API: Backuparr
has Home Assistant make a backup and downloads it. No folder is mounted, and
Home Assistant's own backups and schedule are left alone.

Backuparr deletes its copy from Home Assistant once its own backup is
confirmed good ([The app's own copy](../backups.md#the-apps-own-copy)):

- **Another backup location** of Home Assistant's, such as Home Assistant
  Cloud or a Synology NAS, that can't be reached: the backup's log says so,
  and Backuparr's copy is still deleted.
- **After a failed run,** one copy stays in Home Assistant's backups folder
  until a backup works. It's as large as a backup, so leave room for it:
  while the next backup is made there can be two, the kept copy and the new
  one.
- **Home Assistant's own keep count** only counts its automatic backups, so a
  kept copy never pushes one of those out.

## Setting it up

1. Sign in to Home Assistant as an administrator, open your profile's
   **Security** tab and create a **long-lived access token**
   ([Home Assistant's guide](https://www.home-assistant.io/docs/authentication/#managing-account-access)).
   Every backup command is for administrators only, so the token must be an
   administrator's.
2. On Backuparr's Home Assistant card, enter the URL (for example
   `http://homeassistant:8123`) and the token, then **Test connection**.
3. Pick what to back up. Test connection finds the install type and shows
   the options it has.

Good to know:

- **For a second Home Assistant,** use **Add instance** on the card.
- **Self-signed HTTPS:** trust the certificate on the card, as
  [Trusting a certificate](../settings.md#trusting-a-certificate) describes.

## What's in a backup

You pick what to back up on the card. The options are the ones on Home
Assistant's own backup page
([what each one holds](https://www.home-assistant.io/common-tasks/general/backups/#what-a-backup-contains-and-where-its-stored)):

| Option | Install types |
|---|---|
| Settings (always) | All |
| History (on by default) | All |
| Media | HA OS and Supervised |
| Share folder | HA OS and Supervised |
| Local apps folder | HA OS and Supervised |
| Apps: none, all or chosen ones | HA OS and Supervised |

- **History is only the default database.** One in MariaDB or PostgreSQL
  isn't in the backup. On HA OS, back up its app instead.
- **Always encrypted:** the backup has no Home Assistant password, so
  Backuparr always encrypts it itself. It holds `secrets.yaml` and every
  integration's tokens.

## Restoring

Backuparr uploads the backup and Home Assistant restores what it holds, then
restarts. It's offline for a few minutes. Backuparr waits until it's back,
reads Home Assistant's own result, and deletes the uploaded copy.

| Restored onto | What's restored |
|---|---|
| Container and Core | The settings and history. A backup from HA OS or Supervised is refused: Home Assistant would start with HA OS's settings, including its port. |
| HA OS and Supervised | Also the backup's apps and folders. A backup from Container restores onto HA OS, the move Home Assistant supports. |

- **Network settings come back too,** the port included. If Home Assistant
  answers on another port afterwards (HA OS uses 80, Container 8123), update
  its URL in Settings.
- **Users and tokens come back as they were in the backup.** A token made
  after the backup no longer works afterwards, and the Restore tab says
  **Restored. Make a new token.** Put the new one on the card. The uploaded
  copy is then left in Home Assistant, under **Settings > System > Backups**,
  for you to delete.

**To restore by hand,** as for a [backup without a record](../restoring.md#backups-without-a-record):

1. Download the backup from History (it comes back decrypted).
2. In Home Assistant, open **Settings > System > Backups** and choose **Upload
   backup** from the menu.
3. Pick the file, then restore it from the list ([Home Assistant's
   guide](https://www.home-assistant.io/common-tasks/general/backups/#restoring-a-backup)).
   It has no encryption key of its own.

### Onto a new install

A new Home Assistant that hasn't been set up yet needs no token: Backuparr
restores through its first screen's **Restore from backup**, as Home
Assistant's own
[restore steps](https://www.home-assistant.io/common-tasks/general/backups/#restoring-a-backup)
do.

1. Install Home Assistant, but don't create an account.
2. Restore from Backuparr's Restore tab. The card can keep its old token: it
   works again once the backup is back.

The [version check](../restoring.md#the-version-check) needs the same Home
Assistant version the backup came from, so install that version first.
