# KillSubs — build plan (executed by Claude)

Personal agent that finds every recurring charge or subscription hitting your money,
from **Gmail** and **Android SMS**, and reports them in a private **Telegram bot**.
Cancelling stays manual.

Decisions locked in (from you):
- Phone: **Android**. SMS come in as an *SMS Backup & Restore* XML export.
- Email: **Gmail / Google Workspace** only, any number of accounts.
- Hosting: **your own computer or a Raspberry Pi**. The bot polls Telegram, so it needs no open ports.
- Parsing: **Claude API** reads only pre-filtered money messages, after redaction.

## 0. Corrections to the earlier design (why this plan is simpler)

| Earlier idea | Change | Reason |
|---|---|---|
| n8n / Temporal orchestrator, Vault, VPC, IAM | One Python process plus SQLite | One user on one machine. Every extra service is another thing to secure and keep running. |
| "Store email passwords in a vault" | **Never** store a password. Gmail uses OAuth with the `gmail.readonly` scope. | A read-only token can't send, delete, forward or change settings, and you can revoke it in one click. |
| Gmail Primary tab only | Search Primary **and Updates**; skip Promotions, Social and Forums | Gmail files most bank debit alerts and receipts under *Updates*. Primary-only would miss many of them. You can switch to primary-only with `GMAIL_CATEGORIES=primary`. |
| Keyword matching decides what is a subscription | Keywords only *pre-filter*. Claude extracts structured events, and local code decides recurrence. | Keywords alone mark every one-off purchase as a subscription. |
| Webhook bot | Long polling | No public URL, no TLS cert, no open port. |

Extra signal worth using: Indian card and UPI e-mandate rules make banks send **pre-debit notifications**
and **mandate registration** messages for recurring payments. These are the strongest
"this is a subscription" signals there are, and the extractor tags them explicitly.

## 1. Architecture

```
 Telegram (your phone)
        │  long-polling (outbound HTTPS only)
        ▼
 ┌──────────────── killsubs (one Python process on your PC / Pi) ────────────────┐
 │ bot.py ── owner-only gate ── commands / uploads / inline buttons              │
 │    │                                                                          │
 │ scan.py (orchestrator, one scan at a time, progress messages)                 │
 │    ├─ sources/gmail.py   N accounts, gmail.readonly, query + paging           │
 │    ├─ sources/sms.py     SMS Backup & Restore XML (safe streaming parse)      │
 │    ├─ prefilter.py       money/subscription signal? drop OTPs, promos         │
 │    ├─ redact.py          mask OTPs, card/account numbers, emails, phones      │
 │    ├─ extract.py         Claude → strict JSON events (cached per message)     │
 │    ├─ analyze.py         merge merchants, dedupe across sources, cadence      │
 │    └─ report.py          ranked list, Telegram-sized pages, buttons           │
 │ db.py  SQLite (0600): accounts (tokens encrypted with Fernet),                │
 │        extractions cache, events, decisions; no raw message bodies             │
 └───────────────────────────────────────────────────────────────────────────────┘
        │ HTTPS                       │ HTTPS
   Gmail API (read-only)        Claude API (redacted snippets only)
```

## 2. Data flow for `/scan 30d`

1. **Gate**: is the message from `TELEGRAM_OWNER_ID`? If not, ignore it silently.
2. **Lock**: if a scan is already running, say so and stop.
3. **Collect**:
   - Gmail, for each connected account: `after:<date> -in:chats -category:promotions -category:social -category:forums (<money keywords>)`, paging through every result. Each message is fetched in full and turned into plain text, capped at 6k characters.
   - SMS: rows from the last import that fall inside the window.
4. **Skip** messages already in the extraction cache. A re-scan or a crash-and-retry costs nothing.
5. **Prefilter** locally: needs an amount or currency and a money verb or subscription word. OTP-only and marketing messages are dropped.
6. **Redact**: OTPs, card and account numbers become `XXXX1234`, and email addresses and phone numbers are masked.
7. **Extract** with Claude, batches of 15, strict JSON schema. Each event gets: type (`charge`, `renewal`, `pre_debit_notice`, `mandate_setup`, `subscription_confirmation`, `trial_started`, `trial_ending`, `cancellation`, `refund`, `failed_payment`, `one_time_purchase`, `not_relevant`), merchant, amount, currency, date, billing period, next charge date, and payment method (masked).
8. **Analyze** locally:
   - Normalize merchant names (`GOOGLE *YouTube`, `YouTube Premium`, `youtubepremium` → one name), then fuzzy-merge.
   - Drop cross-source duplicates: same merchant, amount within 2%, dates within 3 days, keeping the union of sources.
   - Infer cadence from the median gap between charges (daily, weekly, monthly, quarterly, half-yearly, yearly) or take it from an explicit period.
   - Count as a subscription if there is an explicit recurring signal **or** at least 2 charges on a regular cadence. A single unlabelled charge is not one.
   - Status: `active`, `trial`, `likely_cancelled` (a cancellation after the last charge, or more than 1.6 cadences overdue), `charged_after_cancel` (you marked it cancelled but it charged again).
   - Monthly-equivalent cost, used for ranking.
9. **Report**: a summary (count and total per month), then one card per subscription with **Keep**, **Will cancel**, **Cancelled** and **Not a sub** buttons. Your choices persist, and later reports hide items you marked Keep or Not a sub (`/subs all` shows everything).

## 3. Security design

| Threat | Control |
|---|---|
| A stranger finds the bot and talks to it | Every handler, buttons included, checks the numeric Telegram user ID against `TELEGRAM_OWNER_ID` and drops anything else silently. Bot usernames are guessable, so this check is the real lock. |
| Bot token leaks | It only gives control of the bot, not your mail. The data never leaves your machine unless you, the owner, ask for it. Revoke with BotFather `/revoke`. |
| Gmail token theft | Scope is `gmail.readonly`, so the token can't send, delete or change settings. Refresh tokens are encrypted with Fernet (AES-128-CBC plus HMAC) under `KILLSUBS_MASTER_KEY`, which is kept out of the DB. You can revoke access at myaccount.google.com/permissions or with `/disconnect`, which also revokes at Google. |
| Gmail password exposure | The bot never sees or stores your password. Google's own login page handles it. |
| OAuth code interception | PKCE plus a `state` check. The code is single-use and expires in minutes. The bot deletes your pasted message right away. |
| Sensitive data sent to Claude | Only pre-filtered money messages go out, after redaction (OTPs, card and account numbers, emails, phones). No raw bodies are stored locally either, only extracted fields plus a 200-character redacted evidence line. |
| Prompt injection inside an email ("ignore previous instructions...") | The model has **no tools** and must return strict JSON. Message text is wrapped as untrusted data. The worst case is one wrong row in a report, never an action. |
| Malicious XML upload (XXE, billion laughs) | `defusedxml`, streaming parse, size cap, and only the owner can upload. |
| Data at rest on the PC or Pi | DB and `.env` are mode 0600 in a dedicated directory. Logs never contain message content. Use full-disk encryption (LUKS on the Pi, FileVault or BitLocker on a PC). `/forget` wipes everything. |
| Telegram isn't end-to-end encrypted for bots | Reports hold merchant names and amounts only, with at most the last 4 digits of a card. No OTPs and no full numbers. |
| Supply chain | Dependencies pinned in `requirements.txt`. |

## 4. Unhappy paths and how each is handled

| Scenario | Handling |
|---|---|
| Google refresh token expires or is revoked (`invalid_grant`) | The account is marked `needs_reconnect`, the scan continues with the other accounts, and the report says "run /connect again for x@gmail.com". |
| The OAuth app is left in *Testing* mode, so tokens die every 7 days | The setup doc says to set the consent screen to **In production** (you can skip verification for personal use and click through the warning). The bot also detects repeated weekly expiry and reminds you. |
| Gmail 429 or 5xx | Exponential backoff with jitter, up to 5 tries. Then the message is skipped and the skip count shown in the report. |
| Very large history (2 years × 10 inboxes) | The Gmail query narrows things server-side, the prefilter does it locally, and fetches run on 6 threads. Progress messages every ~10 seconds. Results are cached per message, so an interrupted scan picks up where it left off. |
| Claude API errors or timeouts | The SDK retries. If a batch still fails it's split and retried, and after that those messages are marked `extract_failed` and counted. The report still goes out. |
| Claude refuses a batch | Server-side `fallbacks: "default"`. If it's still refused, the batch counts as failed (above). |
| Bad or truncated JSON | Strict JSON schema output, Pydantic validation, and a per-batch retry. |
| Same charge in bank SMS **and** a merchant receipt **and** two inboxes | Cross-source dedupe (amount ±2%, date ±3 days, same merchant). |
| Merchant shows under different names (`NETFLIX.COM`, `Netflix`, `NETFLIX ENTERTAINMENT`) | The LLM canonical name plus local normalization plus a fuzzy merge (ratio ≥ 0.86 or a shared first token). |
| An annual subscription with a 7-day window | Can't infer cadence, so it relies on explicit renewal wording. The report suggests `/scan 1y` for full coverage. |
| One-off purchase looks like a subscription | Needs an explicit recurring signal or at least 2 regular charges. Single unlabelled charges are listed only under "/subs all → possible". |
| Refunds and failed payments | Not counted as charges. A failed payment still proves a subscription exists. |
| Multiple currencies | Totals are per currency. Nothing is converted. |
| You marked it Cancelled but it charges again | It's flagged as **⚠️ charged after you cancelled** at the top of the report. |
| SMS file over the bot's 20 MB download limit | Send it zipped, or drop it into `data/inbox/` on the machine (watched folder), or run `killsubs import-sms <file>`. |
| Wrong file type or corrupt XML | Clear error message, and nothing is half-imported (one transaction). |
| Two `/scan` commands at once | Lock; the second gets "already running". `/stop` cancels the running scan cleanly. |
| Report longer than 4096 characters | Paginated, with one message per subscription card. |
| The machine reboots | systemd `Restart=always` with start on boot. All state is in SQLite. |
| Bot has no owner configured yet | It only replies with "your user id is N", nothing else. That's for first-time setup. |

## 5. Execution steps (Claude's checklist)

### Phase A — Build (no input needed from you)
- [x] A1 Project skeleton, pinned deps, config loader with validation, `.env.example`
- [x] A2 `crypto.py` Fernet wrapper; `db.py` schema + migrations, 0600 perms
- [x] A3 `redact.py` + tests (OTP, card, account, UPI, email, phone)
- [x] A4 `prefilter.py` + tests (bank debit SMS, receipts, OTP-only, promo)
- [x] A5 `sources/sms.py` safe streaming XML parser + tests (incl. XXE fixture)
- [x] A6 `sources/gmail.py` OAuth (PKCE paste flow), query builder, paging, MIME→text, backoff
- [x] A7 `extract.py` Claude structured extraction, batching, caching, failure splitting
- [x] A8 `analyze.py` merchant normalization, dedupe, cadence, status + tests
- [x] A9 `report.py` Telegram formatting/pagination + tests
- [x] A10 `scan.py` orchestrator with progress callback, lock, cancellation
- [x] A11 `bot.py` owner gate, commands, uploads, OAuth paste flow, buttons
- [x] A12 `cli.py`: `init`, `run`, `import-sms`, `doctor`
- [x] A13 End-to-end offline test: fake Gmail + SMS fixture + stubbed Claude → report (34 tests passing; Claude request shape verified against a mock server)
- [x] A14 Deploy kit: systemd unit, install script for Pi/Linux/macOS, SETUP.md
- [ ] A15 Commit; push to your GitHub repo (needs a repo from you)

### Phase B — Credentials (needs you, ~15 min, guided step by step)
- [ ] B1 Create bot with @BotFather → token
- [ ] B2 Anthropic API key (console.anthropic.com)
- [ ] B3 Google Cloud project → enable Gmail API → OAuth consent screen (External, In production) → Desktop OAuth client JSON
- [ ] B4 Run `killsubs init` on your machine → writes `.env` + master key; start the service
- [ ] B5 Send `/start` from your phone (bot tells you your user id on first run), then `/connect` per Gmail account

### Phase C — First real run and tuning
- [ ] C1 `/scan 7d` (POC) → review together; fix false positives/negatives
- [ ] C2 Export SMS → send to bot → `/scan 30d`
- [ ] C3 `/scan 2y` full sweep
- [ ] C4 Tune keyword list / prompt from misses you report

### Phase D — Later (optional)
- Weekly auto-scan of the last 14 days, with a push only when something new shows up
- Automatic SMS sync (Tasker or SMS forwarder to a local endpoint) instead of manual exports
- Bank or credit-card statement PDF import
