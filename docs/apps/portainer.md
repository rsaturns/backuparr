---
title: Portainer
parent: Apps
nav_order: 21
---

# Portainer

Portainer Community Edition 2.21.0 or newer is backed up over its API:
Backuparr asks Portainer for a backup of its settings, which Portainer makes
and sends without keeping a copy, so a run leaves nothing in Portainer. The
backup holds Portainer's database, its certificates and keys, and the stack
files it deployed, not the containers it manages.

## Setting it up

1. In Portainer, under **Administration** in the menu, expand **User-related**
   and select **Users**. Add a user such as `backuparr` with **Administrator**
   on and click **Create user**
   ([Portainer's guide](https://docs.portainer.io/admin/user/add)). Its backups
   are for admins only, so there's no narrower access.
2. Sign in as that user, click its name in the top right and select **My
   account**. Under **Access tokens**, click **Add access token**, give it a
   description, enter the password and copy the token
   ([Portainer's API guide](https://docs.portainer.io/api/access#creating-an-access-token)).
3. On Backuparr's Portainer card, enter Portainer's own address (for example
   `https://portainer:9443`) and the token. Portainer serves HTTPS with a
   self-signed certificate by default: click **Test connection**, check the
   certificate and click **Trust**
   ([Trusting a certificate](../settings.md#trusting-a-certificate)). The test
   checks the version, the edition and that the token is an admin's, and
   changes nothing.
4. Optionally, enter a **Backup password**: Portainer then encrypts its backup
   with it too, as its own **Password protect** does
   ([Portainer's backups](https://docs.portainer.io/admin/settings/general#back-up-portainer)).
   A restore needs it, so keep it somewhere safe as well.

Good to know:

- **The token** can do everything its admin can, including running containers
  on every environment. Remove it under **My account** > **Access tokens** to
  stop Backuparr's access.
- **Business Edition** isn't supported: Test connection says so.
- **For a second Portainer,** use **Add instance** on the card.
- **Not covered:** Business Edition (including its FIPS mode), what Portainer
  manages (containers, images and volumes), and the agents and Edge agents.

## What's in a backup

Backuparr's backup is Portainer's own backup file, unchanged: a `tar.gz`, or
with a backup password the `tar.gz.encrypted` its own download gives
([What Portainer's backup includes](https://docs.portainer.io/faqs/getting-started/what-does-portainers-backup-include)):

| What | In the backup |
|---|---|
| Users, teams, roles and access tokens | Yes |
| Environments and groups, registries and their logins, Git credentials and settings (LDAP and OAuth too) | Yes |
| Stack files deployed from Portainer, custom templates, Edge jobs and Edge stacks | Yes |
| Portainer's HTTPS certificate and key, `portainer.key`, the Edge tunnel's key and the environments' TLS files | Yes |
| A plain JSON copy of the database (`export-<number>.json`) | Yes, even when Portainer encrypts its database |
| Containers, images, volumes and their data | No: the backup is Portainer's own settings |
| Agents and Edge agents | No: they run on each environment |

Before upload, Backuparr checks the whole file: it opens it (with the backup
password, if there is one), reads every file in it, and checks that its
database is a whole Portainer database. The backup's Portainer version comes
from its JSON copy.

It's always encrypted: the backup holds registry and Git logins, password
hashes, Portainer's private keys and its HTTPS key, and the environments' TLS
keys.

## Restoring

{: .important }
Portainer restores only onto a new install, within 5 minutes of its start.
Only backups Backuparr recorded when it made them are restored, and only onto
the Portainer version they came from
([The version check](../restoring.md#the-version-check)). For any other, see
[Manual restore](#manual-restore).

1. Start a new Portainer of the backup's version with an empty data volume,
   and the same database secret if the old one used one
   ([Encrypting the Portainer database](https://docs.portainer.io/advanced/db-encryption)).
2. Within 5 minutes, pick Portainer and the backup on Backuparr's **Restore**
   tab. Backuparr checks the version, and that Portainer isn't set up yet.
3. If the new Portainer's certificate isn't the one the card trusts, the
   check shows it: check it and click **Trust**. It's trusted for this restore
   only, and never saved. The
   [service authentication headers](../settings.md#service-authentication-headers)
   aren't sent over it.
4. Enter the **Setup token** from the `setup_token=...` line in Portainer's log
   (`docker logs <container>`)
   ([Portainer's setup token](https://docs.portainer.io/faqs/installing/setup-token)).
   Leave it blank before 2.39.4 and 2.43.0, or with `--no-setup-token`.
5. Tick the box and click **Restore**. Backuparr checks the backup opens with
   the backup password, sends it, and waits up to 30 minutes for Portainer to
   come back, then checks the card's token.

Good to know:

- **Portainer restarts itself** with the restored data straight after the
  restore, with no container restart.
- **After 5 minutes** a new Portainer stops answering until it's restarted
  ([Portainer's guide](https://docs.portainer.io/faqs/installing/your-portainer-instance-has-timed-out-for-security-purposes-error-fix)):
  Backuparr says so. Restart it, then restore again.
- **The certificate:** Portainer comes back with the backed-up certificate,
  which the card trusts, so backups carry on. Started with its own
  certificate (`--sslcert` and `--sslkey`), it keeps that one: Backuparr says
  so, and you trust it on the card. Until then the card's token isn't sent.
- **The backup password:** Backuparr uses the card's. A backup made with an
  earlier one needs that password under **Restore to a different target**.
- **An encrypted database:** the Restore tab says when the backup's database
  is encrypted. Start the new Portainer with the same secret before
  restoring: without it, Portainer can't open the restored database and stops
  each time it starts, and Backuparr says it needs the secret.
- **Access tokens:** the restored data has the tokens it was backed up with.
  If the card's isn't one of them, Backuparr says so: make a token for an
  admin of the restored Portainer and enter it on the card.

### Restore to a different target

For a new Portainer at another URL, tick **Restore to a different target** on
the Restore tab and enter its URL. It needs no token, as a new install has
none: a token from the backup, entered there, is checked once Portainer is
back. The card's token and backup password only go to its own URL, so enter
the backup password there too if the backup has one.

### Manual restore

The Restore tab also shows **Manual restore** for Portainer, for any backup:

1. Click **Download**: the backup comes decrypted, as Portainer made it.
2. Start a new Portainer of the backup's version, with the same database
   secret if the old one used one.
3. Within 5 minutes of its start, expand **Restore Portainer from backup** on
   its setup screen and select the file
   ([Portainer's guide](https://docs.portainer.io/admin/settings/general#restoring-from-a-local-file)).
4. Enter the backup password if one was set, and the setup token from the
   `setup_token=...` line in Portainer's log, then click **Restore Portainer**.
