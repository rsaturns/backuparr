---
title: Technitium DNS Server
parent: Apps
nav_order: 32
---

# Technitium DNS Server

Technitium DNS Server 15.0 or newer is backed up over its API: Backuparr asks
Technitium for its own backup zip, which it makes and sends without keeping
a copy, so a run leaves nothing on the server. The backup holds its settings,
zones, DHCP scopes, block lists, DNS apps and users
([Technitium's API](https://github.com/TechnitiumSoftware/DnsServer/blob/0dd592aad21e/APIDOCS.md#backup-settings)).

## Setting it up

1. In Technitium's web console, open **Administration** > **Users** and click
   **Add User**. Add a user such as `backuparr` with a long password, and leave
   it out of every group.
2. Open **Administration** > **Permissions**, click **Settings**, pick the
   user under **Add User** and tick only **Delete**, then click **Save**. The
   backup needs nothing else.
3. Open **Administration** > **Sessions**, click **Create Token**, pick the
   user, name the token and copy it
   ([Technitium's API docs](https://github.com/TechnitiumSoftware/DnsServer/blob/0dd592aad21e/APIDOCS.md#create-api-token-1)).
   Tokens don't expire.
4. On Backuparr's Technitium DNS Server card, enter Technitium's own address
   (for example `http://technitium:5380`) and the token, then click **Test
   connection**. The test checks the version and the Settings: Delete
   permission, and changes nothing.

{: .warning }
Settings: Delete can lead to admin access: Technitium's 15.3 changelog says
backup and restore "can be misused" to change the Administration options
([Technitium's changelog](https://github.com/TechnitiumSoftware/DnsServer/blob/0dd592aad21e/CHANGELOG.md#L78)).
Keep the token as safe as an admin password, and give that permission to no
one else.

Good to know:

- **Use 15.6 or newer:** older versions let any signed-in user recover other
  users' session tokens
  ([Technitium's changelog](https://github.com/TechnitiumSoftware/DnsServer/blob/0dd592aad21e/CHANGELOG.md#L27)).
- **HTTPS:** Technitium serves HTTP on port 5380 by default, which sends the
  token unencrypted. Turn on its HTTPS web service (port 53443) under
  **Settings** > **Web Service**, use its `https://` address on the card, and
  on a self-signed certificate click **Trust** after **Test connection**
  ([Trusting a certificate](../settings.md#trusting-a-certificate)). Compare its
  fingerprint with the output of
  `openssl pkcs12 -in /etc/dns/self-signed-cert.pfx -nokeys -passin pass: | openssl x509 -noout -fingerprint -sha256`,
  run in Technitium's container.
- **Clusters:** each card backs up the node its URL points at. A token made on
  the primary node works on every node. Version 15.0's own clusters don't
  sync; 15.0.1 fixed it.
- **For a second server or node,** use **Add another Technitium DNS
  Server** on the card.
- **Version numbers:** Technitium leaves off a final `.0`, so version 15.0 is
  Docker tag `15.0.0`.
- **Not covered:** the server's log files unless **Include log files** is on,
  certificate files outside its config folder, its automatic self-signed
  certificate, and query logs kept outside the apps' own folders (in MySQL,
  PostgreSQL or SQL Server).

## What's in a backup

Backuparr's backup is Technitium's own zip, unchanged, with every item but
the log files:

| What | In the backup |
|---|---|
| Users, groups, permissions and API tokens | Yes |
| DNS and web service settings, with their certificates if they're in the config folder | Yes |
| Zones, with their DNSSEC keys, and the allowed and blocked zones | Yes |
| Block lists: their URLs, update interval and downloaded copies | Yes |
| DNS apps, with their settings and the files they keep in their folders | Yes |
| DHCP scopes and leases, dashboard stats and the cluster settings | Yes |
| The server's own log files | Only with **Include log files** on the card |
| The automatic self-signed certificate | No: each server makes its own |

The Query Logs (Sqlite) app keeps its database in its folder, so it's in the
backup and can make it much larger: `maxLogDays` and `maxLogRecords` in its
settings (**Apps**, then **Config** beside it) limit its size
([the app's settings](https://github.com/TechnitiumSoftware/DnsServer/blob/0dd592aad21e/Apps/QueryLogsSqliteApp/dnsApp.config)). Technitium copies it while it's in use, so
on a busy server the copy can be damaged: a restored query log may not open.

A backup over 2 GiB can't be restored over the API: Technitium refuses an
upload that size, in its own web console too. The run's log says so when it
happens. Its files can still go back by hand: with Technitium stopped, unzip
it into the config folder (`/etc/dns`) of a new install of the same version.

Before upload, Backuparr reads every file in the zip back and checks it holds
`auth.config`, `dns.config` and `webservice.config`. The version recorded is
the one Technitium reports during the backup, as the zip holds none.

It's always encrypted: the backup holds the API tokens, password hashes, TOTP
secrets, TSIG keys, certificates and their passwords, DNSSEC private keys
and the DNS apps' settings, which can hold database logins.

## Restoring

{: .important }
A restore needs an administrator's token made for it, never the card's.
Only backups Backuparr recorded when it made them are restored, and only
onto the Technitium version they came from
([The version check](../restoring.md#the-version-check)). Restore any other
in Technitium's own **Settings** > **Restore Settings**, on the version that
made it.

Restoring the users makes the user running the restore an administrator
([Technitium's source](https://github.com/TechnitiumSoftware/DnsServer/blob/0dd592aad21e/DnsServerCore/Auth/AuthManager.cs#L434-L470)),
so the card's token never restores:

1. In Technitium, open **Administration** > **Sessions**, click **Create
   Token**, pick a user in **Administrators** and copy the token.
2. On Backuparr's **Restore** tab, pick Technitium and the backup. **Restore to
   a different target** is always on: leave the URL blank for the card's own
   server, and enter the token. It's used for this restore only, and never
   saved.
3. Backuparr checks the version, and that the token is an administrator's.
   Tick the box and click **Restore**.

Backuparr sends the items the backup holds, and Technitium replaces each one,
deleting what it had. It then waits up to 5 minutes for Technitium at the
same address, checks the card's token, and logs out the one-off token, which
deletes it (in a cluster, on the primary node too). Check Technitium's log afterwards: it logs some files it couldn't
restore without failing the restore.

Good to know:

- **The administrator** keeps the password it has on this server, not the
  backup's, and is added to the restored users if it isn't in the backup.
- **The card's token** works afterwards if it's in the backup. If not,
  Backuparr says so: make a new one and run **Test connection**.
- **Log files** go back only when the backup has them, so the server keeps
  its own otherwise.
- **Ports and certificates:** restoring the web service settings can change
  Technitium's ports and certificate. If it doesn't answer at the same address
  within 5 minutes, or comes back with another certificate, the restore still
  counts as done: Backuparr says to update the card and delete the one-off
  token in Technitium.
- **If a restore fails,** Technitium may be only partly restored, as it
  applies each item in turn with no undo. Check its log, and delete the one-off
  token under **Administration** > **Sessions**.

### Restore to a different target

For another server, or a new install, enter its URL with an administrator's
token made on that server. The card's token only goes to its own URL, so it
isn't checked after the restore.

A self-signed certificate there is shown by the check: check it and click
**Trust**, for this restore only. The
[service authentication headers](../settings.md#service-authentication-headers)
aren't sent over it. For a new install at the card's own URL, trust its
certificate on the card afterwards: until then Backuparr doesn't send the
card's token.

### Clusters

When the backup holds the cluster settings, or the server is in a cluster,
the Restore tab explains the risks and needs **Confirm the cluster restore**
ticked. Without it, nothing is restored:

- A restore on the primary node reaches the other nodes, which sync from it
  ([Technitium's clustering guide](https://blog.technitium.com/2025/11/understanding-clustering-and-how-to.html)).
- A secondary node's restored data can be overwritten by the primary.
- Restoring a node's backup onto another server gives two servers the same
  cluster identity, and both contact the other nodes.

Make the one-off token on the primary node. Backuparr deletes it there after
the restore; the other nodes stop taking it at their next sync, within 15
minutes by default. If the primary is down, Backuparr says to delete it there
once it's back.
