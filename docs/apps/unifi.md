---
title: UniFi
parent: Apps
nav_order: 22
---

# UniFi

Backuparr backs up UniFi wherever it runs:

- **UniFi OS:** UniFi OS Server, and consoles such as a Dream Machine, Cloud
  Gateway or Cloud Key.
- **UniFi Network Server:** the older standalone install.

**Test connection** finds which kind of install it is, and the card then
shows the options it has. Ubiquiti's guide: [Backups and Migration in
UniFi](https://help.ui.com/hc/en-us/articles/360008976393).

## Setting it up

Backuparr signs in as a **local admin**, not a UI.com account, which signs in
with two-factor authentication. Give it an admin of its own, with the role the
backup needs:

| Install and backup | The admin's role |
|---|---|
| UniFi OS, **Everything** | A **Super Admin**. UniFi OS lets no lesser role download its backup, not even one with Network and UniFi OS user management. Ubiquiti counts a Super Admin as equal to the Owner, so keep its password long and Backuparr's alone. |
| UniFi OS, **Network only** | An admin with only **Network: Full Management**. It has no rights over UniFi OS or its other apps. |
| UniFi Network Server | The admin its setup made. Only a Super Admin may make a backup, and its **Admins** page adds only site admins (Site Administrator, Hotspot Manager, View Only), which can't. |

To add the admin on UniFi OS:

1. In UniFi Network, open **People** (the people icon in the sidebar) and
   click **Create New > Create New User**.
2. Tick **Admin**, and enter a username (for example `backuparr`) and a long
   random password.
3. Either pick the **Super Admin** role, or untick **Use a Predefined Role**
   and set the first role (Network) to **Full Management** and the second
   one to **None**.
4. Click **Create**. The admin is local only: it signs in without a UI.com
   account.

Ubiquiti's guides: [UniFi Roles
Explained](https://help.ui.com/hc/en-us/articles/1500011491541) and [Adding
Admins in UniFi](https://help.ui.com/hc/en-us/articles/28692158912279).

Then, on Backuparr's UniFi card:

1. Enter the URL: UniFi's own address with its port.

   | Install | URL |
   |---|---|
   | A console | `https://<console>` |
   | UniFi OS Server | port `11443` |
   | UniFi Network Server | port `8443` |

2. Enter the username and the password, then click **Test connection**. It
   checks the admin may make the backup chosen.

Good to know:

- **The password** is encrypted at rest.
- **Sign-ins are counted:** after many in a few minutes, UniFi OS refuses even
  the right password for about a minute. Backuparr signs in once per backup
  and never retries, and says so when it's refused.

## What's in a backup

The card's **Backup** option, on UniFi OS:

| Backup | The file | What it holds |
|---|---|---|
| **Everything** (the default) | UniFi OS's own backup, the `.unifi` file from **Settings > Control Plane > Backups > Download** | UniFi OS, its admins and every app's settings (Network, Protect, Access and the rest), but not UniFi Network's statistics history |
| **Network only** | UniFi Network's own backup, a `.unf` file | UniFi Network, with as much statistics history as **History** says |

UniFi Network Server makes UniFi Network's `.unf` backup, with **History**.
For UniFi OS's statistics too, add a second UniFi instance for the same
install, with **Network only**.

**History** picks how much of UniFi Network's statistics goes into a `.unf`:
**Settings only** (the default: small and quick), the last **7**, **30**,
**90** or **365 days**, or **Everything**.

- **Settings only restores the whole setup.** The statistics only bring back
  past graphs and reports.
- **The statistics are most of the file.** On one small network: 76 KB for
  settings only, 5.5 MB with 7 days, 7.2 MB with a year.

The backups hold Wi-Fi passwords, VPN keys and admin logins, so they're always
encrypted.

## The certificate

UniFi uses a self-signed certificate unless you've given it your own: trust
it on the card, as [Trusting a certificate](../settings.md#trusting-a-certificate) describes. A certificate from a trusted CA needs
nothing.

## Restoring

Pick UniFi and a backup on Backuparr's **Restore** tab. It shows a
**Download** button (the backup comes back decrypted, as a `.unifi` or
`.unf` file) and these steps.

{: .important }
A backup restores into the same versions or newer ones, so update a new
install first.

**UniFi OS** (both files):

1. Download the backup.
2. On a new install, finish the setup first (**Proceed Without a UI
   Account** works) and update it.
3. Open **Settings > Control Plane > Backups** and click **Upload &
   Restore**.
4. Choose the downloaded file. For a `.unifi` file, leave **Restore All
   Applications and Settings** ticked.
5. Click **Restore**. UniFi restarts with the backup's settings; a `.unifi`
   brings back its admins too.

UniFi OS's setup also offers **Restore From Backup**, but that one needs a
UI.com account.

**UniFi Network Server:**

1. Download the backup.
2. On a new install, click **Restore Server from a Backup** on the setup's
   first page, choose the downloaded file and click **Confirm**.
3. Otherwise, open **Settings > System > Backups**, click **Restore**,
   choose the file and click **Restore**.

Good to know:

- **`not authorized on unifi_restore`:** UniFi Network Server keeps its
  settings in MongoDB, and a restore goes through a `<database>_restore`
  database. If a restore fails and UniFi's `server.log` says this, its
  MongoDB user lacks that database. The linuxserver.io image added it to its
  [MongoDB
  setup](https://github.com/linuxserver/docker-unifi-network-application#setting-up-your-external-database)
  in 2025, for new installs.
- **Devices not back online** on a new install: see Ubiquiti's
  [migration guide](https://help.ui.com/hc/en-us/articles/360008976393).

{: .warning }
The download is decrypted: delete it once UniFi is back.
