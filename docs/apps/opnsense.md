---
title: OPNsense
parent: Apps
nav_order: 10
---

# OPNsense

OPNsense 24.7 or newer is backed up over its API: Backuparr downloads the
firewall's current `config.xml`, the file that holds its whole setup.

## Setting it up

Give Backuparr a user of its own with just two privileges:

1. In OPNsense, open **System > Access > Users** and click **+** to add a user
   (for example `backuparr`). Set a long random password; nobody signs in with
   it.
2. Under **Privileges**, pick **Diagnostics: Configuration History** (the
   configuration download) and **Lobby: Dashboard** (read-only system
   information, for the firmware version recorded with each backup). Save.
3. On that user's row, click **Create and download API key**. OPNsense
   downloads a file with a `key=` and a `secret=` line, shown only once.
4. On Backuparr's OPNsense card, enter the URL (for example
   `https://192.168.1.1`), the key and the secret, then **Test connection**.

OPNsense's guides: [Users and groups](https://docs.opnsense.org/manual/users.html)
and [API keys](https://docs.opnsense.org/development/how-tos/api.html#creating-keys).

Good to know:

- **Neither privilege** can change settings or update the firmware.
- **OPNsense must keep a configuration history** (**System > Configuration >
  Backups**, Backup Count above 0, the default). The download is its newest
  entry, which is the configuration in use.

## What's in a backup

| What | In the backup |
|---|---|
| `config.xml`: rules, interfaces, VLANs, DHCP, VPNs, users and their keys | Yes |

`config.xml` holds private keys and password hashes, so OPNsense's backups are
always encrypted.

## The certificate

OPNsense's web UI uses a self-signed certificate: trust it on the card, as
[Trusting a certificate](../settings.md#trusting-a-certificate) describes. OPNsense prints its fingerprint on its console
(`HTTPS: SHA256 ...`) and shows it under **System > Trust > Certificates**.

## Restoring

OPNsense's API can only roll back to the firewall's own history, not take a
file, so a restore is done in OPNsense. Pick OPNsense and a backup on
Backuparr's **Restore** tab. It shows a **Download** button (the backup comes
back decrypted, as an `.xml` file) and these steps.

**Firewall still running** ([OPNsense's guide](https://docs.opnsense.org/manual/backups.html)):

1. Download the backup.
2. In OPNsense, open **System > Configuration > Backups**.
3. Under **Restore**, leave **Restore areas** at **All (recommended)** and
   **Reboot after a successful restore** ticked. Leave **Configuration file
   is encrypted** unticked: the download is already decrypted.
4. Choose the downloaded file and click **Restore configuration**. The
   firewall reboots.
5. If the firewall's interfaces have other names than in the backup, OPNsense
   asks you to assign them again.

**New install** ([OPNsense's importer](https://docs.opnsense.org/manual/install.html#opnsense-importer)):

1. Download the backup and rename it `config.xml`.
2. On a second USB stick formatted FAT or FAT32, make a folder named `conf`
   and put `config.xml` in it (`/conf/config.xml`). Format it the usual way,
   with a partition: OPNsense reads a stick formatted without one as a CD and
   finds nothing.
3. Boot the OPNsense installer with both sticks plugged in.
4. At "Press any key to start the configuration importer", press a key and
   enter the second stick's device name (for example `da1`).
5. Log in as `installer` with the **root password from the backup** and
   install.

{: .warning }
The download is decrypted: delete it once the firewall is back.
