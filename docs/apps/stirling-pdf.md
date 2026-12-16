---
title: Stirling-PDF
parent: Apps
nav_order: 23
---

# Stirling-PDF

Stirling-PDF 2.4.0 or newer is backed up over its API: Backuparr has
Stirling-PDF make a backup of its built-in database, downloads it, then
deletes that copy from Stirling-PDF once its own backup is confirmed good
([The app's own copy](../backups.md#the-apps-own-copy)). The database holds
its users, teams, API keys, shares, signing requests and settings. Backups
need login on, which is Stirling-PDF's default.

## Setting it up

1. In Stirling-PDF, open **Settings** > **Workspace** > **Users** and click
   **Invite people**. Give the account a username and password, pick the **Admin**
   role and click **Create account**
   ([Stirling-PDF's guide](https://docs.stirlingpdf.com/Server/Security/Sign-in-and-Security/#add-users)).
   Its backups are for admins only, so there's no narrower access.
2. Sign in as that account (set a new password if it asks), open **Settings**
   > **Preferences** > **API Keys** and click **Create key**. Copy the key
   ([Stirling-PDF's API guide](https://docs.stirlingpdf.com/Developers/API/)).
3. On Backuparr's Stirling-PDF card, enter Stirling-PDF's own address (for
   example `http://stirling-pdf:8080`) and the key, then click **Test
   connection**. It checks that login is on, that the key is an admin's and
   that Stirling-PDF uses its built-in database, and changes nothing.

Good to know:

- **The key** can do everything its admin can. Delete it on the same page to
  stop Backuparr's access. The account takes one of the Free plan's 5 users
  ([Plans and licences](https://docs.stirlingpdf.com/Server/Licensing/Plans-and-Licences/)).
- **Login off,** or a build without login such as `latest-ultra-lite`, can't
  be backed up: only an admin can, and Test connection says so.
- **For a second Stirling-PDF,** use **Add instance** on the card.
- **Self-signed HTTPS:** trust its certificate on the card
  ([Trusting a certificate](../settings.md#trusting-a-certificate)).
- **Not covered:** installs with login off, installs on their own PostgreSQL
  database, the files in `configs/` (`settings.yml`, custom files and
  `credential-encryption.key`) and stored files (`./storage` by default).

## What's in a backup

Backuparr's backup is Stirling-PDF's own backup file, a SQL script,
unchanged:

| What | In the backup |
|---|---|
| Users, teams, roles, API keys, two-step login and each user's settings | Yes |
| Signing requests, shares and folders, policies, integration settings and the audit log | Yes |
| The server's settings (`configs/settings.yml`) and custom files | No: they're files in its `configs` folder |
| The credential key (`configs/credential-encryption.key`) | No: back it up with `configs` |
| Stored files (`./storage` by default) | No: they're files on disk |
| An install on its own PostgreSQL database | No: only the built-in database has backups |

Before upload, Backuparr checks that the file is a whole Stirling-PDF
database script: H2's header, a users table with a user in it, every quote
closed, and a last statement that ends.

It's always encrypted: the backup holds the older API keys in plain text,
password hashes, two-step login secrets, the keys that sign Stirling-PDF's
logins, users' signing certificates, and sign-in and invite tokens.

## Stirling-PDF's own backups

Stirling-PDF makes a backup of its database every day at midnight and after
changes to user accounts, and keeps the six newest
([Stirling-PDF's backups](https://docs.stirlingpdf.com/Server/Storage/Database/#backups)).
Backuparr's backup shows with them, on **Settings** > **Server** >
**Database** > **Backups & Restore**, until Backuparr deletes it.

- **Each run** takes the place of Stirling-PDF's oldest backup, which it
  deletes when it makes Backuparr's: you have one fewer of its own until it
  makes its next.
- **Named by the minute:** a backup made in the same minute as one of
  Stirling-PDF's own is saved over it, as `backup_<date><time>.sql`.
  Backuparr leaves that file there, as it's Stirling-PDF's own. It also
  leaves its copy if Stirling-PDF saves a backup over it later.
- **After a failed run,** the copy Backuparr keeps stays in Stirling-PDF
  until a backup works, unless Stirling-PDF deletes it first as its oldest.
- **Each restore** also has Stirling-PDF make a backup first, which stays
  with its own backups until it drops it as its oldest.
- **No new file:** Stirling-PDF answers that it made a backup even when it
  failed, and says why only in its log, so the run fails with "Stirling-PDF
  didn't make a backup: see its log."
- **More than one new file:** if Stirling-PDF made another backup during the
  run, the run fails: "Stirling-PDF made more than one backup during this
  run: run it again."

## Restoring

{: .important }
A restore replaces Stirling-PDF's whole database: users, teams, API keys,
shares, signing requests and settings. Only backups Backuparr recorded when
it made them are restored, and only onto the Stirling-PDF version they came
from ([The version check](../restoring.md#the-version-check)). For any other,
see [By hand](#by-hand).

Stirling-PDF keeps running. Backuparr:

1. checks the backup again,
2. has Stirling-PDF make a backup of its data as it is now, which stays on
   its **Backups & Restore** list with its own backups until it drops it as
   its oldest. If that fails, nothing is restored.
3. sends Stirling-PDF a copy of the backup to import, waiting up to 30
   minutes,
4. checks the card's key, and while it works, deletes the import's copy
   (`backup_user_<date><time>.sql`), which Stirling-PDF never drops itself,
5. asks you to restart Stirling-PDF: it keeps its users cached until then.

Good to know:

- **The copy it imports:** Stirling-PDF's import check can't read a value over
  about 1,500 characters, which every backup from 3.0.0 holds, nor one with
  `;`, `--`, `/*` or `*/` in it
  ([Stirling-PDF issue #8244](https://github.com/Stirling-Tools/Stirling-PDF/issues/8244)).
  Backuparr sends a copy with those values written in shorter pieces and
  escapes, which Stirling-PDF reads back as the same values. The backup
  itself isn't changed.
- **A statement that fails** during the import shows only in Stirling-PDF's
  log: it still answers that the import worked. Check its log after a
  restore, and if one failed, see [If the restore fails](#if-the-restore-fails).
- **Stored files** aren't in the backup: files added since it was made stay
  on disk without their records, and records of files deleted since come
  back without them. With encryption at rest (a Pro or Enterprise feature),
  file keys made or rotated since the backup are replaced too, so files
  encrypted with them can't be read: restore a backup made after the last
  key change.
- **API keys:** the restored database has the keys it was backed up with,
  and they work at once. If the card's key isn't one of them, Backuparr says
  so and names the file to delete: make a key for an admin of the restored
  Stirling-PDF and enter it on the card.
- **Two restores in one minute:** Stirling-PDF names its copy of an import by
  the minute, so it can't keep the second one's. The data is still restored,
  and Backuparr says so.
- **A restore cut off** by a timeout or a proxy may still be running in
  Stirling-PDF: Backuparr says so. Check its log before trying again.
- **Integration logins** need the same `configs/credential-encryption.key`
  (or `STIRLING_CREDENTIAL_ENCRYPTION_KEY`) they were saved with: on a new
  install, copy it from the old one before you restore.

### If the restore fails

If Stirling-PDF's data isn't as it was, restore Backuparr's newest backup
from before the restore, then restart Stirling-PDF: Backuparr sends a copy
Stirling-PDF's import can read.

Backuparr also names the backup Stirling-PDF made first, unless Stirling-PDF
has saved over it since. Importing that file on **Settings** > **Server** >
**Database** > **Backups & Restore** works on 2.x. On 3.0.0 and newer,
Stirling-PDF's own import of it fails until Java has warmed up, and every
time a value holds `;` or `--` (issue #8244).

### Restore to a different target

For a new install, or another Stirling-PDF, tick **Restore to a different
target** on the Restore tab and enter its URL and an API key of one of its
admins, for this restore only, even at the card's own URL. The card keeps
its own key.

The restored Stirling-PDF then has the backup's users and keys: the key you
entered stops working unless the backup has it, and the card's key works if
the backup has it. Backuparr names the import's copy to delete on its
**Backups & Restore** list. A new install needs the same version as the backup, with
login on.

### By hand

For a backup Backuparr won't restore, download it from **History** (it comes
decrypted). It's Stirling-PDF's own backup script: import it with **Upload &
import** on **Settings** > **Server** > **Database** > **Backups & Restore**,
on the version that made it
([Stirling-PDF's guide](https://docs.stirlingpdf.com/Server/Storage/Database/#backups)).
On 3.0.0 and newer, the same limits as above apply (issue #8244).
