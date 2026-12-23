---
title: Jellystat
parent: Apps
nav_order: 12
---

# Jellystat

Jellystat 2.0.0 or newer is backed up over its API: Backuparr has Jellystat
make its own backup, downloads it, then deletes that copy from Jellystat once
its own backup is confirmed good
([The app's own copy](../backups.md#the-apps-own-copy)). No folder is mounted,
and Jellystat's PostgreSQL database isn't touched.

{: .note }
**Jellystat 1 isn't supported,** as it's no longer developed. Move to
Jellystat 2 first, with
[Jellystat's migration steps](https://github.com/JellyStat/Jellystat#migrating-from-v1).

## Setting it up

1. In Jellystat, open **Settings** > **Integrations** and click **Create API
   Key**. Enter a name such as `backuparr`, pick **Full admin** under
   **Access** and click **Create**. Copy the key, as it's shown once.
   Jellystat's backups need full admin access: a **Read only** key can't
   make them.
2. On Backuparr's Jellystat card, enter Jellystat's own address (for example
   `http://jellystat:8080`, or `http://192.168.1.10:3000`) and the key, then
   click **Test connection**. It checks the version, that Jellystat is set up
   and that the key has full admin access, and changes nothing.

Good to know:

- **The key** can change settings and delete data in Jellystat. Delete it on
  the same page to stop Backuparr's access.
- **HTTPS:** Jellystat has none of its own. Over plain HTTP the key crosses
  your network unencrypted, so use a reverse proxy if the network isn't yours
  alone. A self-signed certificate on it can be trusted on the card
  ([Trusting a certificate](../settings.md#trusting-a-certificate)).
- **Behind a proxy,** its time limit must fit downloading and uploading a
  whole backup, and its size limit the backup itself.
- **For a second Jellystat,** use **Add another Jellystat** on the card.
- **Tested with** Jellystat 2.0.0 and 2.0.3.

## What's in a backup

Backuparr's backup is Jellystat's own backup file (`.bac`, a SQLite database),
unchanged:

| What | In the backup |
|---|---|
| Watch history, with viewers' IP addresses and devices | Yes |
| Jellystat's accounts, their passwords and permissions | Yes |
| Media servers, their users and libraries, and library sizes over time | Yes |
| Task logs | Yes |
| The media servers' API keys | No: Jellystat leaves them out |
| Jellystat's own API keys, webhooks, reports and task schedules | No |
| Movies, shows and other library items | No: a sync brings them back |

Before upload, Backuparr checks that the file is a sound SQLite database with
every table Jellystat writes.

It's always encrypted: the backup holds the accounts' password hashes, and who
watched what, when and from where.

## Each backup run

Jellystat runs one task at a time, so a backup waits for the syncs and backups
already asked for. Backuparr waits up to an hour for its backup to start, then
up to an hour for it to finish. A media server that's offline can hold up
Jellystat's tasks for minutes.

**Jellystat keeps its newest 5 backups,** whoever made them, and that number
can't be changed. So a run can push out the oldest of Jellystat's own:

| After | Jellystat's own backups left |
|---|---|
| A run that works | 4, as Backuparr deletes its copy |
| A failed run that leaves its copy | 4, beside that copy |
| The next run that works | 3, as Backuparr deletes both copies |

Each backup Jellystat then makes itself brings it back towards 5.

If Jellystat's scheduled backup is already waiting when Backuparr asks for
one, Backuparr can take that one, and the one it asked for stays in Jellystat
in its place. Both are made seconds apart.

## Restoring

{: .important }
A restore adds to the data Jellystat has. It replaces what matches the backup,
removes nothing added since, and can't be undone.

It needs the exact version the backup came from
([The version check](../restoring.md#the-version-check)).

1. On Backuparr's **Restore** tab, pick Jellystat and the backup, tick the box
   and click **Restore**.
2. In Jellystat, open **Settings** > **Background Tasks** and run a full sync.
   Jellystat's backup leaves out whether each play was a movie or an episode,
   and a sync fills that in again. Its daily sync does the same.

Backuparr uploads the backup under a name of its own, has Jellystat restore it,
then deletes the upload.

Good to know:

- **Accounts** in the backup get the backup's password back.
- **Media servers** Jellystat already has keep their API key. For any other,
  Backuparr names it: enter its key under **Settings** > **Servers & Users**.
- **The card's key** keeps working, as keys aren't part of a backup.
- **Only backups Backuparr recorded** when it made them are restored. For any
  other, see [By hand](#by-hand).
- **An old entry in the task logs:** after a restore, Jellystat shows that
  backup's own entry as **In Progress** until it restarts, then as **Failed**.
  Its backup worked, and nothing is running.
- **An empty `backuparr-restore-` file** on Jellystat's **Backups** page is from
  a restore Jellystat didn't start in time. It restored nothing: delete it.

### If the restore fails

| The error says | What it means |
|---|---|
| Nothing was restored, or its data wasn't changed | Jellystat has the data it had before. It undoes a restore that fails. |
| Jellystat has its own account with that name | See [Onto a new install](#onto-a-new-install). |
| The backup is over the 500 MB Jellystat takes | Jellystat accepts no larger upload. Copy the file into its `backups` folder and restore it [by hand](#by-hand). |
| Jellystat may still start the restore later | It was busy, and Backuparr couldn't take the upload back. Delete the file the error names on Jellystat's **Backups** page, or it restores the backup once it's free. |
| Backuparr can't tell whether the backup was restored | Jellystat stopped or restarted partway. Check its task logs, then restore again if it wasn't: a second restore of the same backup does no harm. |

### Onto a new install

A new install doesn't know the card's key, so make one there for the restore:

1. Install the backup's exact version with a new database, and go through
   Jellystat's setup. **Use a username that isn't in the backup,** such as
   `setup`: Jellystat would end up with two accounts of the same name, and only
   one of them could sign in, so Backuparr refuses.
2. Add the same media server there, with its API key.
3. Make an API key as in [Setting it up](#setting-it-up).
4. On the **Restore** tab, tick **Restore to a different target** and enter that
   key. Leave the URL blank if the new install is at the card's address. The
   key is used for this restore only, and the card keeps its own.
5. After the restore, sign in with an account from the backup, delete the
   `setup` account and run a full sync.
6. Enter the new install's key on the card, then click **Test connection**.

### By hand

For a backup Backuparr won't restore, download it from **History** (it comes
decrypted). On the version that made it, open **Settings** > **Backups** in
Jellystat, click **Upload** and pick the file, then click **Restore** beside it
and type `restore` to confirm. **Settings** > **Background Tasks** shows how it
went.
