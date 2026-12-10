---
title: Synology DSM
parent: Apps
nav_order: 20
---

# Synology DSM

{: .important }
**This backs up DSM's settings, not your data.** Back up the files in your
shared folders, and your packages, with Hyper Backup or another backup of the
NAS itself.

Backuparr makes the same file as DSM's own **Configuration Backup** (Control
Panel > Update & Restore > Configuration Backup), with the same Web API calls
DSM's Control Panel uses. Synology's guide:
[Configuration Backup (DSM 7)](https://kb.synology.com/en-global/DSM/help/DSM/AdminCenter/system_configbackup?version=7)
([DSM 6](https://kb.synology.com/en-global/DSM/help/DSM/AdminCenter/system_configbackup?version=6)).

- **Works on DSM 7 and DSM 6.2,** and was tested on DSM 7.2.2 and 6.2.4.
- **DSM's own backup of the file** goes only to your Synology Account: one
  copy with no versions, deleted after 180 days without an upload. Backuparr
  keeps dated copies at every destination you use.

## Setting it up

DSM lets only administrators export its configuration, so the card takes the
**username and password of an account in the administrators group**.

1. Make an account just for Backuparr: Control Panel > User & Group >
   Create, then add it to `administrators`.
2. On Backuparr's Synology DSM card, enter DSM's address with its port, for
   example `https://192.168.1.20:5001`, or `http://192.168.1.20:5000` if DSM
   doesn't redirect HTTP to HTTPS.
3. Enter the account, then click **Test connection**. It signs in, reads
   DSM's version and checks the account can export the configuration, without
   making a backup.

Good to know:

- **The password** is encrypted at rest. Backuparr uses it only to sign in,
  make the backup and sign out.
- **Failed sign-ins:** DSM blocks an address after several of them (**Auto
  Block**, in Control Panel > Security). Backuparr signs in once per backup
  and never retries.
- **On DSM 6,** an account that isn't an administrator is refused like a
  wrong password, so check both when Backuparr says DSM refused the sign-in.

## What's in a backup

A `.dss` file holding DSM's settings:

| What | In the backup |
|---|---|
| Users and groups | Yes |
| Shared folder settings and permissions | Yes |
| File services, network, security and notifications | Yes |
| Task Scheduler | Yes |
| The files in your shared folders, and the `homes` folder | No |
| Packages and their data | No |
| Hyper Backup tasks | No |

The file holds your users and their settings, so it's always encrypted.

## 2-factor sign-in

An account with 2-factor authentication works if its second step is a
**verification code (OTP)** - see Synology's
[2-Factor Authentication](https://kb.synology.com/en-global/DSM/help/DSM/SecureSignIn/2factor_authentication?version=7).

1. **Test connection**: Backuparr says DSM asks for a 2FA code and shows a
   **2FA code** field.
2. Enter the current code from the account's authenticator app and **Test
   connection** again.
3. **Save**. DSM now remembers Backuparr as a trusted device, so scheduled
   backups sign in without a code. The code isn't saved; the device token DSM
   gives is, encrypted like the password.

Good to know:

- **A removed trusted device:** if you remove Backuparr from the account's
  trusted devices in DSM (Personal > Security > Account Activity on DSM 7),
  the next backup fails with "Synology asked for a new 2FA code. Run Test
  connection on its card." Do steps 1-3 again.
- **Approve sign-in** and **hardware security keys** work only for web
  sign-ins, so Backuparr can't use them: set up OTP for the account too.
- **Adaptive MFA** (DSM 7.2): DSM may ask an administrator without 2FA for a
  second step when it signs in from a device DSM doesn't know, and Backuparr
  always looks like one.
- **Adaptive MFA only asks an account** with a verified email address, or
  that has signed in to a Synology mobile app (Synology's
  [Account security](https://kb.synology.com/en-global/DSM/help/DSM/AdminCenter/connection_security_account?version=7)
  help). An account made just for Backuparr has neither. If DSM still asks,
  set up OTP for the account as above.

## The certificate

DSM serves HTTPS with a self-signed certificate until you add your own:
trust it on the card, as [Trusting a certificate](../settings.md#trusting-a-certificate) describes. A certificate from a trusted CA
(such as DSM's Let's Encrypt one) needs nothing.

## Restoring

Pick Synology DSM and a backup on Backuparr's **Restore** tab. It shows a
**Download** button (the backup comes back decrypted, as a `.dss`) and these
steps. Restore onto the same DSM major version the backup came from.

**DSM 7:**

1. Download the backup.
2. In DSM, open **Control Panel > Update & Restore > Configuration Backup**.
   Under **Restore DSM Configurations**, click **Restore**.
3. Choose **Restore from a configuration file on your computer**, browse to
   the `.dss` and click **Next**.
4. Tick the settings to restore, and **Overwrite conflicting settings** to
   replace users, groups, shared folders and services that exist now. Click
   **Done**, then **Yes**. DSM stops its services while it restores, about a
   minute.

**DSM 6.2:**

1. Download the backup.
2. In **Control Panel > Update & Restore > Configuration Backup**, click
   **Restore configuration** and browse to the `.dss`.
3. Tick the settings to restore, and **Overwrite conflicting settings** if
   you want. Click **OK**, then **Yes**.

Afterwards, as Synology notes:

- Verify the email recipients in **Control Panel > Notification** again.
- The password of the account you restore with isn't changed, so you stay
  signed in.
- Users or groups whose names DSM now reserves are restored under other names.

{: .warning }
The download holds DSM's users and settings: delete it once DSM is back.
