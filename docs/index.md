---
title: Home
nav_order: 1
description: Scheduled, encrypted backups of the apps you host, to local storage and the cloud.
permalink: /
preload_screenshot: overview
---

# Backuparr

**Everything you host, backed up.**

Scheduled backups of the apps you host - media management, downloaders,
media servers, network, security, home automation, productivity and server
apps - sent to every destination you enable: Local Storage, Google Drive, OneDrive, Dropbox,
Proton Drive and S3-compatible Cloud Storage.

- **Encrypted** with your own key by default.
- **Most apps restore from the web UI.**
- **Set up in the web UI, not env vars:** everything, from apps,
  destinations, schedule and retention to restores.
- **Through each app's own API or web UI,** for most apps. Some also need
  their folder mounted into Backuparr. See the
  [full list of apps](apps/index.md).
- **PostgreSQL databases** of the apps that can use one: see
  [PostgreSQL databases](postgresql.md).

How safe are your backups and credentials? [Security principles](security-principles.md)
explains what Backuparr protects, how, and what it leaves to you.

[Get started](getting-started.md){: .btn .btn-primary }
[View on GitHub](https://github.com/rsaturns/backuparr){: .btn }

{% include screenshot.html name="overview" alt="Overview tab: enabled services, destinations, schedule, retention, what each run uploads and the storage each destination needs beside what's used and free, a line saying all 39 backups succeeded, and each app's last backup" %}

## Where to find things

| Page | What's in it |
|---|---|
| [Features](features.md) | Everything Backuparr does, in one list. |
| [Getting started](getting-started.md) | Install with [Docker](getting-started/docker.md), on [Unraid](getting-started/unraid.md) or [from source](getting-started/build-from-source.md), the [first run](getting-started/first-run.md) and [updating](getting-started/updating.md). |
| [Apps](apps/index.md) | How each app is backed up and restored, with notes for the apps that need extra setup. |
| [Destinations](destinations.md) | Local Storage, Google Drive, OneDrive, Dropbox, Proton Drive and S3-compatible Cloud Storage. |
| [Backups and history](backups.md) | The schedule, retention, the check before upload, run logs and the History tab. |
| [Restoring](restoring.md) | Restoring an app, the version check, and restoring Backuparr itself. |
| [Settings](settings.md) | Prowlarr discovery, more than one instance of an app, and authentication headers for apps behind a reverse proxy. |
| [Security principles](security-principles.md) | How Backuparr protects your backups and credentials, and what it leaves to you. |
| [Login and security](security.md) | The admin login, password recovery, your encryption key and Backuparr's own backup. |
| [Notifications](notifications.md) | Discord, Slack, Telegram, Gotify, ntfy and more. |
| [Environment variables](environment-variables.md) and the [Configuration reference](configuration.md) | The settings that live outside the web UI. |

See the [changelog](https://github.com/rsaturns/backuparr/blob/{{ site.gh_edit_branch }}/CHANGELOG.md)
for release history.

> **AI disclosure:** This project was built with substantial assistance
> from Claude (Anthropic) - code, documentation, and commit history
> included. Reviewed and maintained by a human.
