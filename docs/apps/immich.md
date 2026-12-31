---
title: Immich
parent: Apps
nav_order: 11
---

# Immich

Immich 2.5.0 or newer is backed up over its API: Backuparr has Immich make a
database dump, downloads it, then deletes that dump from Immich once its own
backup is confirmed good ([The app's own copy](../backups.md#the-apps-own-copy)). No folder is mounted.

{: .important }
The backup is **the database only**. Photos and videos are files in Immich's
upload location and aren't in it: back those up as well, as Immich's [backup
guide](https://docs.immich.app/administration/backup-and-restore/) explains.

## Setting it up

1. Sign in to Immich as an admin and open **Account Settings > API Keys**
   ([Immich's guide](https://docs.immich.app/features/command-line-interface/#obtain-the-api-key)).
2. Click **New API Key** and give it only these permissions: `job.create`,
   `queue.read`, `maintenance`, `backup.download`, `backup.upload` and
   `backup.delete`. Copy the key.
3. On Backuparr's Immich card, enter the URL (for example
   `http://immich:2283`) and the key, then **Test connection**. It names any
   permission the key is missing, and changes nothing in Immich.

Good to know:

- **For a second Immich,** use **Add instance** on the card.
- **Alpha API:** Immich marks its database backup API as alpha, so it can
  change in a new Immich release.

## What's in a backup

Backuparr starts Immich's **Create Database Dump** job, waits for it, and
downloads the `.sql.gz` it writes:

| What | In the backup |
|---|---|
| The database: users, albums, people and faces, shared links, settings and API keys | Yes |
| Photos and videos | No: they're files in Immich's upload location |

It holds your users' details and face data, so leave **Encrypt backup** on
(the default).

## Immich's own dumps

Once Backuparr's own backup is confirmed good, it deletes the dump it asked
for. Backuparr never deletes Immich's own dumps.

Immich keeps only its newest dumps, up to its **keep last** count
(**Administration > Settings > Database Dump Settings**), and the dumps
Backuparr asks for count too:

- **When Immich already holds that many,** making Backuparr's dump deletes
  Immich's oldest one straight away. Backuparr then deletes its own, so
  Immich holds one fewer until its next nightly dump.
- **After a failed run,** the dump Backuparr keeps counts as well, until a
  backup works.
- **To keep a number of Immich's own dumps,** set **keep last** two higher
  than that number.

## Restoring

Immich stays running. Backuparr uploads the backup, and Immich then:

1. goes into maintenance mode and makes a restore point,
2. replaces its database with the backup's and runs its migrations,
3. restarts on the restored database.

{: .warning }
Anything added since the backup is gone from the database. That includes
photos uploaded since: their files stay where they are, but the restored
library doesn't show them.

- **Afterwards,** Backuparr deletes its uploaded copy. The restore point stays
  in Immich's backups folder.
- **API keys:** the restored database has the keys it was backed up with. If
  the key on the card isn't one of them, Backuparr says so: put the old key
  back on the card, or create a new one.

If the restore fails:

- **While the backup is replayed:** nothing was changed, because that step
  runs as one transaction. Backuparr takes Immich out of maintenance mode and
  shows Immich's error.
- **Later, during the migrations or Immich's checks:** Immich puts back its
  restore point and stays in maintenance mode. Its log says why, and has the
  link to its [maintenance page](https://docs.immich.app/administration/maintenance-mode/),
  where you can end maintenance mode or restore the uploaded backup again.

**To restore by hand,** as for a [backup without a record](../restoring.md#backups-without-a-record):

1. Download the backup from History (it comes back decrypted).
2. In Immich, open **Administration > Maintenance** and expand **Restore
   database backup**.
3. Choose **Select from computer**, pick the `.sql.gz`, then **Restore** beside
   it ([Immich's
   guide](https://docs.immich.app/administration/backup-and-restore/)).

### Onto a new install

Restoring onto a new Immich that has no admin yet needs no API key: Backuparr
uses Immich's own **restore from backup** start, the one its setup page offers.

1. Install Immich, and move the old install's `library`, `upload`, `thumbs`,
   `encoded-video`, `profile` and `backups` folders into the new upload
   location first ([Immich's
   steps](https://docs.immich.app/administration/backup-and-restore/#restore-from-onboarding)).
2. Start Immich, but don't create an account.
3. Restore the backup from Backuparr's Restore tab. The card can keep its old
   key: it works again once the database is back.

The [version check](../restoring.md#the-version-check) needs the same Immich
version the backup came from, so install that version first.
