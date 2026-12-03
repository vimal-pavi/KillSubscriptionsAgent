# KillSubs

A personal agent that finds everything that keeps charging you, using your **Gmail** inboxes and
**Android SMS**. You drive it from a private **Telegram bot**. Cancelling stays manual: the bot tells you
what to kill, and warns you if something you cancelled charges again.

- **Setup:** [docs/SETUP.md](docs/SETUP.md)
- **Design, security model, unhappy paths, build checklist:** [PLAN.md](PLAN.md)

## How it decides something is a subscription
1. **Collect.** Gmail (Primary and Updates tabs, money keywords only) and imported bank or merchant SMS.
2. **Prefilter locally.** Only messages with an amount plus a money verb, or explicit subscription wording, pass. OTPs, promos and salary credits are dropped.
3. **Redact.** OTPs, card, account and phone numbers, personal emails and link tokens are masked before anything leaves the machine.
4. **Extract with Claude.** Strict JSON per message: event type, merchant, amount, period and so on. Results are cached, so re-scans are nearly free.
5. **Analyze locally.** Merchant names are merged, the same charge seen in SMS and email is counted once, and cadence comes from the dates. It counts as a subscription if there's an explicit recurring signal (renewal, autopay or e-mandate, pre-debit notice, trial) **or** at least 2 regular, similar charges.

## Commands
`/scan 30d` · `/subs [all]` · `/connect` · `/accounts` · `/disconnect email` · `/sms` · `/status` · `/stop` · `/forget`

## Development
```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt && .venv/bin/pip install -e . --no-deps
.venv/bin/pytest -q
```
