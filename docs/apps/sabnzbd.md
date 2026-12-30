---
title: SABnzbd
parent: Apps
nav_order: 25
---

# SABnzbd

## Setting it up

1. On SABnzbd's card, enter its URL, for example `http://sabnzbd:8080`.
2. Enter its **API Key**, from SABnzbd's **Config > General > Security**. Not
   the NZB Key, which can only add downloads.
3. Click **Test connection**.

SABnzbd's guide to these settings:
[General](https://sabnzbd.org/wiki/configuration/5.1/general).

**External internet access:** Backuparr reads and writes SABnzbd's settings
over its API. If Backuparr reaches SABnzbd from outside SABnzbd's local
network, **External internet access** on the same page must allow the full
API.

## What's in a backup

Every setting SABnzbd's API gives (`get_config`):

| What | In the backup |
|---|---|
| Folders and Usenet servers | Yes |
| Categories, RSS feeds and sorters | Yes |
| Schedules and notifications | Yes |
| The Usenet servers' passwords | No: SABnzbd hides every password in it as `**********` |
| The queue and history | No |

Backups are encrypted unless you turn off **Encrypt backup** on the card.

## Restoring

A restore writes the settings back over the API.

- **Usenet server passwords:** it asks for each one. Leave one blank to set
  it in SABnzbd later.
- **Not restored:** categories, RSS feeds and sorters. Set them up again in
  SABnzbd.
- **SABnzbd's API key and NZB key** stay as they are.

**A [backup without a record](../restoring.md#backups-without-a-record)** can't be
restored by hand either: it's a list of settings read over SABnzbd's API, which
SABnzbd can't import. Download it from History to look a setting up.
