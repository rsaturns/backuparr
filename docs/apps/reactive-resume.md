---
title: Reactive Resume
parent: Apps
nav_order: 18
---

# Reactive Resume

This is a self-hosted Reactive Resume, version 6.1.0 or newer. Each card
backs up one account over Reactive Resume's API: the same zip as the
account's own **Export everything**, with its resumes, cover letters, saved
versions, job applications, Career data and uploaded files. Add more
accounts as extra instances.

## Setting it up

1. Sign in to Reactive Resume as the account to back up, and open
   **Settings > Developer**.
2. Under **API keys**, select **New key** and make one, as Reactive
   Resume's [Using the API](https://docs.rxresu.me/guides/using-the-api#create-an-api-key)
   shows:

   | Field | Value |
   |---|---|
   | **What's it for?** | Something like `Backuparr` |
   | **Access** | **Read only**: Backuparr only reads. |
   | **Expires** | **Never**, or 30 or 90 days: see [The API key](#the-api-key). |

3. Reactive Resume shows the key once: copy it.
4. On Reactive Resume's card, enter the URL you open it at, for example
   `http://reactive-resume:3000`, and the key.
5. Click **Test connection**. It names Reactive Resume's version and the
   account, and when the key expires.

If Reactive Resume is behind HTTPS with a self-signed certificate, trust it
on the card, as [Trusting a certificate](../settings.md#trusting-a-certificate)
describes.

### The API key

- **Read only is all Backuparr needs.** A key with **Read, write and
  delete** works too, but Test connection says it has more access than
  Backuparr needs: make a Read only one instead. So does a key made before
  Reactive Resume 6, which has full access.
- **When a key expires,** Reactive Resume removes it, and backups fail until
  you save a new key on the card. In the key's last 7 days, each run's log
  warns with the date.
- **The key reads the whole account,** so anyone who has it can read your
  resumes. Backuparr keeps it encrypted, and never follows a redirect that
  would send it to another host.

### More accounts

Each account is its own instance. Click **Add another** under the card and
give it that account's key: see
[More than one instance](../settings.md#more-than-one-instance).

## What's in a backup

| What | In the backup |
|---|---|
| The account: name, email, username, photo address and timezone | Yes, `account.json` |
| Resumes, those in the trash too, with their sharing settings | Yes, one file each in `resumes/` |
| Cover letters | Yes, one file each in `letters/` |
| Saved versions of resumes and letters | Yes, in `versions/` and `document-versions.json` |
| Job applications, with their stages, contacts, notes and follow-ups | Yes, `applications.json` and `application-stages.json` |
| Career data, the application profile, feedback links and comments, and reported AI replies | Yes |
| Uploaded photos and attachments the records use | Yes, in `uploads/`: up to 500 files, 8 MiB each and 16 MiB in all |
| Images on other websites | No: they stay as addresses |
| The password, passkeys, two-step codes, API keys and AI provider keys | No: Reactive Resume never exports them |
| Other accounts | Only on their own cards |
| The server itself: its database, uploads folder and `.env` | No: see **Not covered** below |

Backups are always encrypted with your encryption key: resumes, job
applications and their contacts are personal data.

## Good to know

- **The same limits as Export everything.** An account larger than 64 MiB
  before compression, or 50,000 files, isn't backed up: the run fails and
  says so, as Reactive Resume's own export does. Back up the server itself
  instead, as **Not covered** below says.
- **Files left out:** a file over the limits, or missing from Reactive
  Resume's storage, isn't in the backup, and the run log warns with how many
  and why. Images on another website stay as addresses, which the log only
  notes. The backup's `upload-manifest.json` names each file left out.
- **When Reactive Resume's storage isn't working,** a run whose export
  couldn't read uploaded files fails, rather than keeping a backup without
  them. Reactive Resume's health check says which part isn't working.
- **Each run asks for a new export.** Reactive Resume keeps no copy of it,
  so there's nothing for Backuparr to delete there.
- **The version** recorded with each backup is Reactive Resume's when the
  export was made.
- **Not covered:** the server as a whole (its PostgreSQL database, uploads
  folder and `.env` with `AUTH_SECRET` and `ENCRYPTION_SECRET`), which
  Reactive Resume's [Docker guide](https://docs.rxresu.me/self-hosting/docker#back-up-your-data)
  backs up with `pg_dump`, and accounts without a card.

## Restoring

Reactive Resume has no account import, so restores are by hand, as its
[Exporting your data](https://docs.rxresu.me/guides/exporting-your-data)
guide says. The Restore tab gives you the download (decrypted), names the
Reactive Resume version the backup is from, and lists these steps.

1. **Download** the backup and unzip it. Anyone with access to that computer
   can read it, so delete it when you're done.
2. Sign in to Reactive Resume as the account to restore into: the same one,
   or a new one.
3. On **Documents**, select **Import** (**Choose a file** in an account
   with no documents yet) and pick a JSON file from the backup's `resumes`
   folder, as
   [Importing a resume](https://docs.rxresu.me/guides/importing-resumes)
   shows. It comes back as a new resume, design included, named after the
   person in it. Repeat for each one you want.
4. Import cover letters the same way, from the `letters` folder: each comes
   back as a letter.
5. Add photos and attachments again by hand. They're in the `uploads`
   folder, and `upload-manifest.json` says which is which.

{: .note }
Job applications, Career data, saved versions and account and sharing
settings can't be imported: Reactive Resume doesn't take them back. They
stay in the backup as records to copy from, such as `applications.json` and
`career.json`.

The same backup can also be downloaded from **History**.
