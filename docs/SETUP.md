# KillSubs setup (about 15 minutes, done once)

You'll create three credentials, install the bot on your computer or Pi, then connect Gmail from your phone.

## 1. Telegram bot token (2 min)
1. In Telegram, open **@BotFather** and send `/newbot`.
2. Pick any name and a username ending in `bot`, for example `myname_killsubs_bot`.
3. Copy the token it gives you (`123456789:AA…`). Treat it like a password.
4. Optional hardening: in BotFather, use `/setjoingroups` and choose **Disable**, so nobody can add your bot to a group.

## 2. Anthropic API key (2 min)
1. Go to https://console.anthropic.com, then **API Keys**, then **Create key**. Name it `killsubs`.
2. Under **Billing**, add a small credit balance and set a monthly spend limit (for example $10).
   A 7-day scan costs cents. A 2-year sweep over 10 inboxes is roughly $1–10, and re-scans reuse cached results.

## 3. Google OAuth client for Gmail (8 min, once for all your Gmail accounts)
1. Go to https://console.cloud.google.com and create a project called `killsubs`.
2. Open **APIs & Services → Library**, search for **Gmail API**, and click **Enable**.
3. Open **APIs & Services → OAuth consent screen** (it may be called "Google Auth Platform"):
   - User type: **External**. App name: `KillSubs`. Use your own email for the contact fields.
   - Scopes: add `.../auth/gmail.readonly` and nothing else.
   - Audience / test users: add **each** Gmail address you'll connect.
   - Then click **Publish app** so it moves to **In production**.
     *Why:* while the app is in "Testing", Google expires your access every 7 days.
     You don't need to submit it for verification. It's only for you, so you'll just tap past an "unverified app" warning when connecting.
4. Open **Credentials → Create credentials → OAuth client ID** and choose application type **Desktop app**.
5. Download the JSON and save it as `client_secret.json` in the KillSubs folder on your computer or Pi.

> Google Workspace (work) accounts: your admin may block third-party apps. If connecting fails with
> `admin_policy_enforced`, that account can't be used without admin approval.

## 4. Install on your computer or Raspberry Pi
Requires Python 3.11 or newer (Raspberry Pi OS Bookworm ships 3.11).
```bash
git clone https://github.com/vimal-pavi/KillSubscriptionsAgent.git killsubs && cd killsubs
./deploy/install.sh
```
The installer asks for the token, your Telegram user id (leave it empty for now), the Anthropic key and the
path to `client_secret.json`. It writes `.env` with a fresh encryption key (permissions 600) and starts the bot
as a background service that also comes back after a reboot.

**Back up the `KILLSUBS_MASTER_KEY` line** from `.env` into your password manager. Without it, stored Gmail
connections can't be decrypted (you'd just reconnect them).

## 5. Lock the bot to you
1. On your phone, open your new bot and send `/start`. It replies with **your user id**.
2. Put that id in `.env` as `TELEGRAM_OWNER_ID=…`, then restart:
   `systemctl --user restart killsubs` (Linux/Pi) or `launchctl kickstart -k gui/$(id -u)/com.killsubs.bot` (macOS).
3. From now on the bot ignores everyone else.

## 6. Connect Gmail (on your Mac, once per account)
Send `/connect` **from Telegram on the Mac running KillSubs** (Telegram for Mac or web.telegram.org) and click the link. After you approve, the browser says **"Gmail connected"** and the bot confirms. No copying needed. (On a phone, Telegram's built-in browser has no address bar, so do this step on the Mac.)

## 7. Send your SMS (Android)
Send `/sms` for the steps. In short: install **SMS Backup & Restore**, back up **Messages**, and share the `.xml` to the bot.

## 8. Scan
`/scan 7d` for a quick check, `/scan 1y` or `/scan 2y` for the full picture. Tap **Keep**, **Will cancel**,
**Cancelled** or **Not a sub** under each result.

## Troubleshooting
| Symptom | Fix |
|---|---|
| Bot doesn't answer | `killsubs doctor`; logs: `journalctl --user -u killsubs -f` |
| "access expired" for an account | `/connect` again for it. If it happens weekly, the consent screen is still in Testing (step 3). |
| No refresh token | Remove KillSubs at https://myaccount.google.com/permissions, then `/connect` again |
| SMS file > 20 MB | Zip it, or copy it into `data/inbox/` on the machine (it's picked up within a minute) |
| Want to undo everything | `/forget` (revokes Gmail access and deletes all data) |
