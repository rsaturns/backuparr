---
title: Tdarr
parent: Apps
nav_order: 31
---

# Tdarr

## Setting it up

1. On Tdarr's card, enter the URL of Tdarr's **server**, for example
   `http://192.168.1.10:8266`, not its web UI's port.
2. When Tdarr's authentication is on (the default from Tdarr 3), the card
   also needs an API key: create one under **Tools > API Keys**. Tdarr 3 asks
   for an admin account first.
3. Click **Test connection**.

Tdarr 2 and 3 are both supported.

## What's in a backup

Tdarr's database, read over its API:

| What | In the backup |
|---|---|
| Library settings, flows, automations, variables and global settings | Yes |
| Dashboards (Tdarr 3) | Yes |
| Node registrations | Yes |
| Staged, output, statistics and job data | Yes |
| Tdarr's users and API keys | No: Tdarr's API doesn't give them |

Backups are encrypted unless you turn off **Encrypt backup** on the card.

**Tdarr's docs** have no page on backups;
[Volume mapping](https://docs.tdarr.io/docs/installation/docker/volume-mapping)
says where its server data lives, its own backups included.

## Restoring

{: .important }
A restore wipes each of Tdarr's database collections before refilling it, so
you're asked to confirm first.

The backup must come from the same Tdarr version, so a Tdarr 3 backup doesn't
go onto Tdarr 2.

**A [backup without a record](../restoring.md#backups-without-a-record)** can't be
restored by hand either: it's a list of settings read over Tdarr's API, which
Tdarr can't import. Download it from History to look a setting up.
