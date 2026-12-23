---
title: TrueNAS
parent: Apps
nav_order: 33
---

# TrueNAS

{: .important }
**This backs up TrueNAS's configuration, not your data.** Back up the data in
your pools, and your apps' and VMs' data, with replication or another backup
of the NAS itself.

Backuparr makes the same file as TrueNAS's own **Manage Configuration** >
**Download File** with **Export Password Secret Seed** ticked, over TrueNAS's
API
([Managing the System Configuration](https://www.truenas.com/docs/scale/25.10/scaletutorials/systemsettings/advanced/managesysconfig/)).
TrueNAS makes the file and sends it without keeping a copy, so a run leaves
nothing on the NAS.

- **Works on TrueNAS 25.10 and newer,** Community Edition and Enterprise.
  Community Edition was tested on 25.10.0, 25.10.9 and 27.0.1. TrueNAS 25.04
  and older and TrueNAS CORE aren't supported (Test connection says so), nor
  are Enterprise HA pairs.
- **Backuparr uses one version of TrueNAS's API** (`v25.10.0`), so a TrueNAS
  update can't change how its calls work. A TrueNAS that no longer offers it
  is told to need a newer Backuparr.

## Setting it up

Only an account with the **Full Admin** role can export or restore TrueNAS's
configuration, so the card takes the **username and API key of such an
account**.

1. Make an account just for Backuparr, as TrueNAS advises for API clients:
   open **Credentials** > **Users** and click **Add**. Enter a username such
   as `backuparr`, untick **SMB Access**, tick **TrueNAS Access** and choose
   **Full Admin**, tick **Disable Password** (Backuparr signs in with the key
   only), and click **Save**.
2. Select the account in the list and, under **Access**, click **Add API
   Key**. Give the key a name, click **Save** and copy the key: TrueNAS shows
   it once
   ([Managing API Keys](https://www.truenas.com/docs/scale/25.10/scaletutorials/toptoolbar/managingapikeys/)).
3. On Backuparr's TrueNAS card, enter TrueNAS's `https://` address (for
   example `https://192.168.1.40`), the API key and the account's username.
4. TrueNAS serves HTTPS with a self-signed certificate by default: click
   **Test connection**, check the certificate and click **Trust**
   ([Trusting a certificate](../settings.md#trusting-a-certificate)). The test
   checks TrueNAS's API, signs in and checks the account has Full Admin, and
   changes nothing.

{: .warning }
**Use TrueNAS's `https://` address.** TrueNAS revokes an API key the first
time it's sent over plain HTTP, so Backuparr refuses an `http://` address
before sending anything. A reverse proxy in front of TrueNAS must talk HTTPS
to it too: through one that talks HTTP to TrueNAS, the key is revoked.

Good to know:

- **The API key** is as powerful as its account: Full Admin can change
  anything on the NAS. It's encrypted at rest, and TrueNAS doesn't ask for
  2FA when it signs in. Delete it on the account's API keys (**Credentials** >
  **Users**, **View API Keys**) to stop Backuparr's access.
- **A read-only administrator** can't export the configuration: Test
  connection refuses its key, naming the Full Admin role.
- **A refused or expired key** is never tried again: Backuparr says which,
  and you make a new key. TrueNAS can be set to expire keys.
- **For a second TrueNAS,** use **Add instance** on the card.
- **STIG mode** (Enterprise) allows no API key sign-ins, so Backuparr can't
  back up a TrueNAS in it: Test connection says so.
- **Not covered:** the data in pools and datasets, apps' and VMs' data,
  encryption passphrases, keys held by KMIP, and Enterprise HA pairs.

## What's in a backup

Backuparr's backup is TrueNAS's own configuration file, unchanged: a `.tar`
that **Upload File** takes back as it is.

| What | In the backup |
|---|---|
| TrueNAS's configuration database: accounts, groups, shares, network, services, tasks, apps' settings, certificates and API keys | Yes |
| The secret seed (`pwenc_secret`) that its encrypted fields need | Yes |
| The keys of datasets encrypted with a key, not a passphrase | Yes, in the database |
| The SSH keys of `root`, `admin` and `truenas_admin` | Yes, where they have any |
| Data in pools and datasets, apps' and VMs' data | No: back it up separately |
| Encryption passphrases, and keys held by KMIP | No: TrueNAS doesn't store them in its configuration |

Before upload, Backuparr checks the whole file: every member is one TrueNAS
puts there, the database passes SQLite's quick check, and it's within the
10 MB TrueNAS takes back. The file doesn't record TrueNAS's version, so the
backup's version is the one TrueNAS reports when Backuparr makes it.

It's always encrypted: the file holds the secret seed, password hashes,
dataset keys, SSH keys, certificates' private keys and stored credentials.

## Restoring

{: .important }
A restore replaces TrueNAS's whole configuration and reboots the NAS. Only
backups Backuparr recorded when it made them are restored, and only onto the
TrueNAS version they came from
([The version check](../restoring.md#the-version-check)). For any other, see
[Manual restore](#manual-restore).

1. Pick TrueNAS and the backup on Backuparr's **Restore** tab. Backuparr checks
   TrueNAS runs the backup's version and that the card's account can restore.
2. Tick the box and click **Restore**. Backuparr checks the backup, makes a
   one-time token for the upload (the API key is never sent in an upload) and
   sends the file.
3. TrueNAS checks the file, then reboots with it. Backuparr waits up to an
   hour for it to come back and signs in with the card's key.

Good to know:

- **The API key after a restore:** the restored configuration has the keys it
  was backed up with. If the card's isn't one of them, Backuparr says the
  restore finished and asks for a key of the restored TrueNAS.
- **The certificate:** TrueNAS comes back with the restored configuration's
  certificate. If it isn't the one the card trusts, Backuparr says so: check
  it and trust it on the card.
- **A file TrueNAS refuses** changes nothing, and TrueNAS doesn't reboot:
  Backuparr says so and points to TrueNAS's middleware log
  (`/var/log/middlewared.log`).
- **How long it takes:** 2 to 3 minutes in the lab. TrueNAS checked the file
  (8 to 50 seconds), rebooted, and took sign-ins again about 30 seconds after
  it was back.
- **Onto a reinstalled TrueNAS** (a new boot drive, the same data drives):
  in the lab its pools came back offline after the restore's reboot.
  Restarting TrueNAS once more imported them and unlocked the datasets whose
  keys are in the configuration.

### Restore to a different target

For another TrueNAS, or a new install at the same address, tick **Restore to
a different target** on the Restore tab and enter its address, a key of a Full
Admin account on it, and that account's username. The card's key only goes
to its own address.

If that TrueNAS's certificate isn't the one the card trusts, the check shows
it: check it and click **Trust**. It's trusted for this restore only, and
never saved. The card's own key and the
[service authentication headers](../settings.md#service-authentication-headers)
aren't sent over it, so this restore needs that TrueNAS's key at the card's
address too.

After the restore, that TrueNAS has the backup's configuration and keys, so
the one-off key is gone. At another address Backuparr doesn't sign in again.
At the card's own address it signs in with the card's key, and the card keeps
working.

The restored configuration lists the backed-up TrueNAS's pools: on a TrueNAS
with other drives they show as offline, and that TrueNAS's own pools aren't
in it any more.

### Manual restore

The Restore tab also shows **Manual restore** for TrueNAS, for any backup:

1. Click **Download**: the backup comes decrypted, as TrueNAS made it.
2. Install the TrueNAS version the backup came from, or a newer one: TrueNAS
   refuses a configuration from a newer version.
3. In TrueNAS, open **System** > **Advanced Settings**, click **Manage
   Configuration** and choose **Upload File**.
4. Select the file and click **Upload**: TrueNAS checks it, then reboots with
   the restored configuration.
