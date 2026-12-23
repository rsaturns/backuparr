---
title: Notifications
nav_order: 10
---

# Notifications

Set **Notify URL** on the Settings tab to get a summary after every run: one
✅/❌ line per app, what failed first. A run that can't start or go on, such as
with a full disk, sends one too.

Backuparr recognises the services below from the URL and formats the message
for them. One longer than the service takes ends with how many lines are
missing.

| Service | **Notify URL** |
|---|---|
| Discord | The channel's webhook URL: **Edit Channel > Integrations > Webhooks > New Webhook > Copy Webhook URL** |
| Slack | An [incoming webhook](https://api.slack.com/messaging/webhooks)'s `https://hooks.slack.com/services/...` URL |
| Telegram | `https://api.telegram.org/bot<TOKEN>/sendMessage?chat_id=<CHAT_ID>` - see [Telegram](#telegram) |
| Gotify | `https://<your-gotify-host>/message?token=<APP_TOKEN>`, from an application you create in Gotify |
| ntfy.sh, Healthchecks.io, or anything else | Any other URL - see [below](#ntfysh-healthchecksio-or-anything-else) |

## Telegram

1. Create a bot with [@BotFather](https://t.me/BotFather) and copy its token.
2. Message the bot once, then open
   `https://api.telegram.org/bot<TOKEN>/getUpdates` and read `chat.id` (for a
   group, add the bot first and use the group's negative ID).
3. Set **Notify URL** to
   `https://api.telegram.org/bot<TOKEN>/sendMessage?chat_id=<CHAT_ID>`.

## ntfy.sh, Healthchecks.io, or anything else

Any other URL gets the message as a plain-text `POST`, which is
[ntfy.sh](https://ntfy.sh)'s format (e.g. `https://ntfy.sh/your-topic`). It's
at most 4,096 bytes long: ntfy makes a file of a longer one. This also works for
[healthchecks.io](https://healthchecks.io) ping URLs, Uptime Kuma push URLs,
and other webhooks that accept raw text.
