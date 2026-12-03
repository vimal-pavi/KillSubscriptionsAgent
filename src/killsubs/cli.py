"""Command line: killsubs init | run | import-sms FILE | doctor"""
from __future__ import annotations

import argparse
import getpass
import logging
import os
import stat
import sys
from pathlib import Path

from .config import ConfigError, ensure_private_dir, load_config
from .crypto import SecretBox


def _setup_logging(verbose: bool) -> None:
    logging.basicConfig(level=logging.DEBUG if verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    # httpx logs full request URLs, and Telegram URLs contain the bot token: keep them quiet.
    for noisy in ("httpx", "httpx2", "httpcore", "telegram.ext.Updater", "googleapiclient.discovery", "urllib3"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def cmd_init(args) -> int:
    env = Path(args.env)
    if env.exists() and not args.force:
        print(f"{env} already exists. Use --force to overwrite (this would replace your master key "
              "and make stored Gmail tokens unreadable).")
        return 1
    print("KillSubs setup. Secrets are written to", env.resolve(), "with permissions 600.\n")
    token = getpass.getpass("Telegram bot token from @BotFather (input hidden): ").strip()
    owner = input("Your Telegram numeric user id (leave empty if unknown; the bot will tell you): ").strip()
    akey = getpass.getpass("Anthropic API key (input hidden; empty to skip): ").strip()
    gfile = input("Path to Google OAuth client JSON (Desktop app) [./client_secret.json]: ").strip() or "./client_secret.json"
    data = input("Data directory [./data]: ").strip() or "./data"
    lines = [
        "# KillSubs secrets: keep private (chmod 600). Never commit this file.",
        f"TELEGRAM_BOT_TOKEN={token}",
        f"TELEGRAM_OWNER_ID={owner}",
        f"ANTHROPIC_API_KEY={akey}",
        f"GOOGLE_CLIENT_SECRET_FILE={gfile}",
        f"KILLSUBS_DATA_DIR={data}",
        "# Losing this key = reconnecting Gmail accounts. Back it up somewhere safe (password manager).",
        f"KILLSUBS_MASTER_KEY={SecretBox.new_key()}",
        "KILLSUBS_MODEL=claude-opus-5-5",
        "KILLSUBS_EFFORT=low",
        "GMAIL_CATEGORIES=primary,updates",
        "KILLSUBS_DEFAULT_WINDOW=7d",
    ]
    fd = os.open(env, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write("\n".join(lines) + "\n")
    os.chmod(env, 0o600)
    ensure_private_dir(Path(data).expanduser())
    print(f"\nWrote {env}. Next: `killsubs doctor`, then `killsubs run`.")
    return 0


def cmd_run(args) -> int:
    from .bot import run_bot

    cfg = load_config(args.env)
    run_bot(cfg)
    return 0


def cmd_import_sms(args) -> int:
    from .db import DB
    from .sources.sms import SmsImportError, parse_backup

    cfg = load_config(args.env)
    ensure_private_dir(cfg.data_dir)
    try:
        rows, st = parse_backup(Path(args.file))
    except SmsImportError as e:
        print("Error:", e)
        return 1
    new = DB(cfg.db_path).insert_sms(rows)
    print(f"Read {st.total} SMS, kept {st.kept} money-related ({new} new). You can now delete {args.file}.")
    return 0


def cmd_doctor(args) -> int:
    ok = True

    def check(label, cond, hint=""):
        nonlocal ok
        ok &= bool(cond)
        print(("✅ " if cond else "❌ ") + label + ("" if cond or not hint else f"  → {hint}"))

    env = Path(args.env)
    check(".env exists", env.exists(), "run `killsubs init`")
    if env.exists():
        mode = stat.S_IMODE(env.stat().st_mode)
        check(".env permissions are 600", mode & 0o077 == 0, f"chmod 600 {env}")
    try:
        cfg = load_config(args.env)
    except ConfigError as e:
        check("config valid", False, str(e))
        return 1
    check("TELEGRAM_BOT_TOKEN set", cfg.telegram_token)
    check("TELEGRAM_OWNER_ID set", cfg.owner_id, "start the bot and message it; it replies with your id")
    check("KILLSUBS_MASTER_KEY valid", _valid_key(cfg.master_key), "run `killsubs init`")
    check("ANTHROPIC_API_KEY set", os.environ.get("ANTHROPIC_API_KEY"), "needed to analyse messages")
    check("Google OAuth client file present", cfg.google_client_file and cfg.google_client_file.is_file(),
          "see docs/SETUP.md step 3")
    if cfg.telegram_token:
        try:
            import requests

            r = requests.get(f"https://api.telegram.org/bot{cfg.telegram_token}/getMe", timeout=15)
            check("Telegram token works" + (f" (@{r.json()['result']['username']})" if r.ok else ""), r.ok,
                  "token wrong or revoked")
        except Exception as e:  # noqa: BLE001
            check("Telegram reachable", False, type(e).__name__)
    if os.environ.get("ANTHROPIC_API_KEY"):
        try:
            import anthropic

            anthropic.Anthropic().models.retrieve(cfg.anthropic_model)
            check(f"Claude API works ({cfg.anthropic_model})", True)
        except Exception as e:  # noqa: BLE001
            check("Claude API works", False, type(e).__name__)
    return 0 if ok else 1


def _valid_key(k):
    try:
        SecretBox(k or "")
        return True
    except ValueError:
        return False


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="killsubs", description="Find recurring charges in Gmail + Android SMS.")
    p.add_argument("--env", default=".env", help="path to .env file (default ./.env)")
    p.add_argument("-v", "--verbose", action="store_true")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("init", help="create .env with a fresh master key")
    s.add_argument("--force", action="store_true")
    sub.add_parser("run", help="run the Telegram bot")
    s = sub.add_parser("import-sms", help="import an SMS Backup & Restore file")
    s.add_argument("file")
    sub.add_parser("doctor", help="check configuration and connectivity")
    args = p.parse_args(argv)
    _setup_logging(args.verbose)
    os.umask(0o077)  # every file we create is private
    try:
        return {"init": cmd_init, "run": cmd_run, "import-sms": cmd_import_sms, "doctor": cmd_doctor}[args.cmd](args)
    except ConfigError as e:
        print("Config error:", e)
        return 2


if __name__ == "__main__":
    sys.exit(main())
