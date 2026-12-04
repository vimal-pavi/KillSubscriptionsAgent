"""Telegram interface. Only the configured owner can use it; everyone else is silently ignored."""
from __future__ import annotations

import asyncio
import json
import re
from html import escape
import logging
import os
import tempfile
import time
from pathlib import Path

from telegram import BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatType, ParseMode
from telegram.error import RetryAfter, TelegramError
from telegram.ext import (Application, CallbackQueryHandler, CommandHandler, ContextTypes, MessageHandler,
                          filters)

from .config import Config, ensure_private_dir
from .crypto import SecretBox
from .db import DB
from .extract import ClaudeExtractor
from .oauth_loopback import LoopbackReceiver
from .report import DECISION_LABEL, paginate
from .scan import Scanner, WindowError, parse_window
from .sources.gmail import OAuthFlowError, OAuthManager, revoke
from .sources.sms import SmsImportError, parse_backup

log = logging.getLogger(__name__)
MAX_UPLOAD = 20 * 1024 * 1024  # Telegram Bot API download limit
MAX_CARDS = 40

HELP = """<b>KillSubs</b>: finds what keeps charging you.

/scan [window] - scan Gmail + SMS, e.g. <code>/scan 7d</code>, <code>/scan 3m</code>, <code>/scan 2y</code>
/subs [all] - show the last report again (no new scan)
/stop - stop a running scan
/connect - connect a Gmail account (read-only)
/accounts - list connected accounts
/disconnect email - remove an account and revoke its access
/sms - how to send me your SMS
/status - what I know and when you last scanned
/forget - wipe all stored data and revoke all access"""

SMS_HELP = """<b>Sending your SMS (Android)</b>
1. Install <b>SMS Backup &amp; Restore</b> (by SyncTech) from the Play Store.
2. Back up → choose <b>Messages only</b> (calls aren't needed) → save locally.
3. Share the .xml file to this chat (zip it first if it's over 20 MB).
I keep only bank and merchant money messages, with OTPs and long numbers masked, and delete the file and your upload right away. Personal chats are discarded.
If the file is too big for Telegram, copy it into the <code>data/inbox</code> folder on the computer running me."""

CONNECT_HELP = """<b>Connect a Gmail account (read-only)</b>
<b>Do this on the Mac where KillSubs runs</b> (Telegram for Mac or web.telegram.org), so it finishes by itself.
1. Click: {link}
   Or tap the long link below to copy it, then paste it into Chrome/Safari on the Mac:
<code>{url}</code>
2. Choose the account. If Google says the app isn't verified: <i>Advanced → Go to KillSubs (unsafe)</i>. It's your own app.
3. Allow <b>"Read your email"</b>, the only permission requested. I can't send, delete or change anything.
4. The browser shows <b>"Gmail connected"</b> and I confirm here.
The link works for 10 minutes. Send /connect again for each extra account."""


class KillSubsBot:
    def __init__(self, cfg: Config):
        cfg.require("telegram_token", "master_key")
        self.cfg = cfg
        ensure_private_dir(cfg.data_dir)
        ensure_private_dir(cfg.inbox_dir)
        self.db = DB(cfg.db_path)
        self.box = SecretBox(cfg.master_key)
        extractor = None
        if os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN"):
            extractor = ClaudeExtractor(cfg.anthropic_model, cfg.anthropic_effort)
        self.scanner = Scanner(self.db, self.box, extractor, cfg.gmail_categories, cfg.extract_batch_size,
                               model=cfg.anthropic_model)
        self.oauth: OAuthManager | None = None
        try:
            self.oauth = OAuthManager(cfg.google_client_file) if cfg.google_client_file else None
        except OAuthFlowError as e:
            log.warning("Gmail connect disabled: %s", e)
        self.scan_task: asyncio.Task | None = None
        self.loopback: LoopbackReceiver | None = None

    # ------------------------------------------------------------ plumbing
    def build(self) -> Application:
        app = Application.builder().token(self.cfg.telegram_token).post_init(self._post_init).build()
        if self.cfg.owner_id is None:
            app.add_handler(MessageHandler(filters.ALL, self.setup_mode))
            return app
        owner = filters.User(user_id=self.cfg.owner_id) & filters.ChatType.PRIVATE
        cmds = {
            "start": self.cmd_help, "help": self.cmd_help, "scan": self.cmd_scan, "stop": self.cmd_stop,
            "subs": self.cmd_subs, "connect": self.cmd_connect, "accounts": self.cmd_accounts,
            "disconnect": self.cmd_disconnect, "sms": self.cmd_sms, "status": self.cmd_status, "forget": self.cmd_forget,
        }
        for name, fn in cmds.items():
            app.add_handler(CommandHandler(name, fn, filters=owner))
        app.add_handler(MessageHandler(owner & filters.Document.ALL, self.on_document))
        app.add_handler(MessageHandler(owner & filters.TEXT & filters.Regex(r"localhost|127\.0\.0\.1"), self.on_oauth_paste))
        app.add_handler(MessageHandler(owner & filters.TEXT & ~filters.COMMAND, self.on_other_text))
        app.add_handler(CallbackQueryHandler(self.on_button))
        app.add_error_handler(self.on_error)
        return app

    async def _post_init(self, app: Application) -> None:
        await app.bot.set_my_commands([
            BotCommand("scan", "Scan for subscriptions, e.g. /scan 30d"),
            BotCommand("subs", "Show last report"), BotCommand("connect", "Connect a Gmail account"),
            BotCommand("sms", "How to send SMS"), BotCommand("accounts", "Connected accounts"),
            BotCommand("status", "Status"), BotCommand("stop", "Stop running scan"),
            BotCommand("forget", "Wipe all data"), BotCommand("help", "Help"),
        ])
        if self.cfg.owner_id is not None:
            app.create_task(self._watch_inbox(app))

    async def setup_mode(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if update.effective_chat and update.effective_chat.type == ChatType.PRIVATE and update.effective_user:
            await update.effective_chat.send_message(
                f"Setup mode. Your Telegram user id is <code>{update.effective_user.id}</code>.\n"
                "Put it in TELEGRAM_OWNER_ID and restart me. After that I'll answer only you.",
                parse_mode=ParseMode.HTML)

    async def on_error(self, update: object, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        log.error("handler error: %s", type(ctx.error).__name__, exc_info=ctx.error)
        if isinstance(update, Update) and update.effective_chat and self._is_owner(update):
            await update.effective_chat.send_message(f"Something went wrong ({type(ctx.error).__name__}). Details are in the log.")

    def _is_owner(self, update: Update) -> bool:
        return bool(update.effective_user and update.effective_user.id == self.cfg.owner_id)

    async def _send(self, chat, text: str, **kw):
        for _ in range(3):
            try:
                return await chat.send_message(text, parse_mode=ParseMode.HTML, disable_web_page_preview=True, **kw)
            except RetryAfter as e:
                await asyncio.sleep(float(getattr(e.retry_after, "total_seconds", lambda: e.retry_after)()) + 1)
        return None

    # ------------------------------------------------------------ commands
    async def cmd_help(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        await self._send(update.effective_chat, HELP)

    async def cmd_sms(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        await self._send(update.effective_chat, SMS_HELP)

    async def cmd_scan(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        chat = update.effective_chat
        window = ctx.args[0] if ctx.args else self.cfg.default_window
        try:
            label, _ = parse_window(window)
        except WindowError as e:
            await self._send(chat, str(e))
            return
        if self.scanner.running:
            await self._send(chat, "A scan is already running. /stop it first, or wait.")
            return
        status = await self._send(chat, f"⏳ Scanning the last {label}…")
        self.scan_task = asyncio.create_task(self._do_scan(chat, status, label))

    async def _do_scan(self, chat, status_msg, label: str) -> None:
        loop = asyncio.get_running_loop()
        last_text = [""]

        async def edit(text: str):
            if status_msg and text != last_text[0]:
                last_text[0] = text
                try:
                    await status_msg.edit_text(f"⏳ {text}")
                except TelegramError:
                    pass

        def progress(text: str):
            asyncio.run_coroutine_threadsafe(edit(text), loop)

        try:
            result = await asyncio.to_thread(self.scanner.run, label, progress)
        except RuntimeError as e:
            await self._send(chat, str(e))
            return
        except Exception as e:  # noqa: BLE001
            log.exception("scan failed")
            name = type(e).__name__
            hint = " Check ANTHROPIC_API_KEY." if "Authentication" in name else ""
            await self._send(chat, f"❌ Scan failed ({name}).{hint} Anything already analysed is saved, so the next scan resumes.")
            return
        if status_msg:
            try:
                await status_msg.edit_text("✅ Scan finished." if not result.cancelled else "⏹ Scan stopped.")
            except TelegramError:
                pass
        await self._send_report(chat, result.report)

    async def _send_report(self, chat, rep) -> None:
        for page in paginate([rep.summary]):
            await self._send(chat, page)
        for i, (sid, _key, text) in enumerate(rep.cards[:MAX_CARDS]):
            await self._send(chat, text, reply_markup=self._keyboard(sid))
            await asyncio.sleep(0.35)  # stay well under Telegram flood limits
        if len(rep.cards) > MAX_CARDS:
            rest = [t for _, _, t in rep.cards[MAX_CARDS:]]
            for page in paginate([f"…and {len(rest)} more (no buttons):"] + rest):
                await self._send(chat, page)
        for page in rep.extra:
            await self._send(chat, page)

    @staticmethod
    def _keyboard(sid: str) -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup([
            [InlineKeyboardButton(DECISION_LABEL["keep"], callback_data=f"d:keep:{sid}"),
             InlineKeyboardButton(DECISION_LABEL["will_cancel"], callback_data=f"d:will_cancel:{sid}")],
            [InlineKeyboardButton(DECISION_LABEL["cancelled"], callback_data=f"d:cancelled:{sid}"),
             InlineKeyboardButton(DECISION_LABEL["not_sub"], callback_data=f"d:not_sub:{sid}")],
        ])

    async def cmd_stop(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if self.scanner.running:
            self.scanner.cancel.set()
            await self._send(update.effective_chat, "Stopping… I'll send what I have so far.")
        else:
            await self._send(update.effective_chat, "No scan is running.")

    async def cmd_subs(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        label = self.db.get_meta("last_window")
        if not label:
            await self._send(update.effective_chat, "No scan yet. Try /scan 30d.")
            return
        warnings = json.loads(self.db.get_meta("last_warnings") or "[]")
        show_all = bool(ctx.args and ctx.args[0].lower() == "all")
        rep = await asyncio.to_thread(self.scanner.current_report, label, warnings, None, False, show_all)
        await self._send_report(update.effective_chat, rep)

    async def cmd_connect(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if not self.oauth:
            await self._send(update.effective_chat, "Gmail isn't set up yet: GOOGLE_CLIENT_SECRET_FILE is missing (see docs/SETUP.md).")
            return
        chat = update.effective_chat
        if self.loopback:
            await self.loopback.close()

        async def on_redirect(full_url: str) -> tuple[bool, str]:
            ok, text = await self._complete_oauth(full_url)
            await self._send(chat, text)
            return ok, ("Connected." if ok else re.sub(r"<[^>]+>", "", text))

        self.loopback = LoopbackReceiver(on_redirect, timeout=600)
        port = await self.loopback.start()
        url = self.oauth.start(port)
        await self._send(chat, CONNECT_HELP.format(link=f'<a href="{url}">Sign in with Google</a>', url=escape(url)))

    async def _complete_oauth(self, url: str) -> tuple[bool, str]:
        try:
            email, token_json = await asyncio.to_thread(self.oauth.finish, url)
        except OAuthFlowError as e:
            return False, f"❌ {escape(str(e))}"
        self.db.upsert_account(email, self.box.encrypt(token_json))
        n = len(self.db.list_accounts())
        return True, (f"✅ Connected <b>{escape(email)}</b> (read-only). {n} account(s) connected.\n"
                      "Add another with /connect, or run /scan 7d.")

    async def on_oauth_paste(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        msg = update.effective_message
        text = msg.text or ""
        try:
            await msg.delete()  # the code is single-use, but don't leave it in chat history
        except TelegramError:
            pass
        if not self.oauth or "code=" not in text:
            await self._send(update.effective_chat, "That doesn't look like the Google redirect address. Run /connect first.")
            return
        _, reply = await self._complete_oauth(text)
        await self._send(update.effective_chat, reply)

    async def on_other_text(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        await self._send(update.effective_chat, "I only understand commands. Try /help.")

    async def cmd_accounts(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        rows = self.db.list_accounts()
        if not rows:
            await self._send(update.effective_chat, "No Gmail accounts connected. Use /connect.")
            return
        lines = ["<b>Connected Gmail accounts</b>"]
        for r in rows:
            flag = "✅" if r["status"] == "ok" else "⚠️ needs /connect"
            lines.append(f"{flag} {r['email']}")
        await self._send(update.effective_chat, "\n".join(lines))

    async def cmd_disconnect(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if not ctx.args:
            await self._send(update.effective_chat, "Usage: /disconnect you@gmail.com")
            return
        email = ctx.args[0].lower()
        row = next((r for r in self.db.list_accounts() if r["email"] == email), None)
        if not row:
            await self._send(update.effective_chat, "That account isn't connected.")
            return
        ok = False
        try:
            ok = await asyncio.to_thread(revoke, self.box.decrypt(row["token_enc"]))
        except ValueError:
            pass
        self.db.delete_account(email)
        await self._send(update.effective_chat, f"Removed {email}." + (" Access revoked at Google." if ok else
                         " Also check myaccount.google.com/permissions to be sure access is revoked."))

    async def cmd_status(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        accs = self.db.list_accounts()
        n, a, b = self.db.sms_stats()
        last = self.db.last_scan()
        fmt = lambda ts: time.strftime("%d %b %Y", time.gmtime(ts))  # noqa: E731
        lines = [
            "<b>Status</b>",
            f"Gmail: {len(accs)} account(s), {sum(1 for x in accs if x['status'] != 'ok')} needing reconnect",
            f"SMS: {n} money messages stored" + (f" ({fmt(a)} → {fmt(b)})" if n else ""),
            f"Claude: {'configured, model ' + self.cfg.anthropic_model if self.scanner.extractor else 'NOT configured'}",
            f"Last scan: {fmt(last['finished_at']) + ' (' + last['window'] + ')' if last else 'never'}",
            f"Scan running: {'yes' if self.scanner.running else 'no'}",
        ]
        await self._send(update.effective_chat, "\n".join(lines))

    async def cmd_forget(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("🗑 Yes, wipe everything", callback_data="wipe:yes"),
                                    InlineKeyboardButton("Cancel", callback_data="wipe:no")]])
        await self._send(update.effective_chat,
                         "This revokes every Gmail connection and deletes all stored SMS, results and choices. Are you sure?",
                         reply_markup=kb)

    # ------------------------------------------------------------ buttons
    async def on_button(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        q = update.callback_query
        if not q or not self._is_owner(update):
            return  # strangers can't press buttons on your messages, but never trust that
        data = q.data or ""
        if data.startswith("wipe:"):
            if data == "wipe:yes":
                if self.scanner.running:
                    await q.answer("Stop the running scan first (/stop).", show_alert=True)
                    return
                for r in self.db.list_accounts():
                    try:
                        await asyncio.to_thread(revoke, self.box.decrypt(r["token_enc"]))
                    except ValueError:
                        pass
                self.db.wipe_all()
                await q.edit_message_text("🗑 Everything wiped and Gmail access revoked.")
            else:
                await q.edit_message_text("Nothing was deleted.")
            await q.answer()
            return
        parts = data.split(":")
        if len(parts) != 3 or parts[0] != "d" or parts[1] not in DECISION_LABEL:
            await q.answer()
            return
        id_map = json.loads(self.db.get_meta("id_map") or "{}")
        entry = id_map.get(parts[2])
        if not entry:
            await q.answer("That report is too old. Send /subs to get a fresh one.", show_alert=True)
            return
        key, merchant = entry
        self.db.set_decision(key, merchant, parts[1])
        await q.answer(f"{merchant}: {DECISION_LABEL[parts[1]]}")
        try:
            base = (q.message.text_html or "").split("\nYour choice:")[0]
            await q.edit_message_text(f"{base}\nYour choice: {DECISION_LABEL[parts[1]]}", parse_mode=ParseMode.HTML,
                                      reply_markup=q.message.reply_markup)
        except TelegramError:
            pass

    # ------------------------------------------------------------ SMS uploads
    async def on_document(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        doc = update.effective_message.document
        chat = update.effective_chat
        name = (doc.file_name or "").lower()
        if not name.endswith((".xml", ".zip", ".gz")):
            await self._send(chat, "Send the .xml (or .zip) file from SMS Backup & Restore. /sms explains how.")
            return
        if doc.file_size and doc.file_size > MAX_UPLOAD:
            await self._send(chat, "That's over Telegram's 20 MB bot limit. Zip it, or copy it into data/inbox on the computer running me.")
            return
        note = await self._send(chat, "📥 Importing SMS…")
        fd, tmp = tempfile.mkstemp(dir=self.cfg.inbox_dir, prefix=".upload-", suffix=Path(name).suffix)
        os.close(fd)
        try:
            f = await doc.get_file()
            await f.download_to_drive(tmp)
            msg = await self._import_file(Path(tmp))
        finally:
            Path(tmp).unlink(missing_ok=True)
        try:
            await update.effective_message.delete()
        except TelegramError:
            pass
        if note:
            await note.edit_text(msg, parse_mode=ParseMode.HTML)

    async def _import_file(self, path: Path) -> str:
        try:
            rows, st = await asyncio.to_thread(parse_backup, path)
        except SmsImportError as e:
            return f"❌ {e}"
        new = await asyncio.to_thread(self.db.insert_sms, rows)
        span = ""
        if st.oldest_ms and st.newest_ms:
            span = f" covering {time.strftime('%d %b %Y', time.gmtime(st.oldest_ms / 1000))} → " \
                   f"{time.strftime('%d %b %Y', time.gmtime(st.newest_ms / 1000))}"
        return (f"✅ Read {st.total:,} SMS{span}. Kept {st.kept:,} money-related ones ({new:,} new); "
                f"the rest were discarded. The file has been deleted.\nNow run /scan 30d (or /scan 1y).")

    async def _watch_inbox(self, app: Application) -> None:
        while True:
            await asyncio.sleep(60)
            try:
                for p in sorted(self.cfg.inbox_dir.iterdir()):
                    if p.name.startswith(".") or p.suffix.lower() not in (".xml", ".zip", ".gz"):
                        continue
                    if time.time() - p.stat().st_mtime < 30:
                        continue  # still being copied
                    try:
                        msg = await self._import_file(p)
                    finally:
                        p.unlink(missing_ok=True)
                    await app.bot.send_message(self.cfg.owner_id, f"From data/inbox/{p.name}: {msg}", parse_mode=ParseMode.HTML)
            except Exception:  # noqa: BLE001
                log.exception("inbox watcher")


def run_bot(cfg: Config) -> None:
    bot = KillSubsBot(cfg)
    app = bot.build()
    if cfg.owner_id is None:
        log.warning("TELEGRAM_OWNER_ID not set: running in setup mode (replies with the sender's user id only)")
    log.info("KillSubs bot started (long polling)")
    app.run_polling(allowed_updates=["message", "callback_query"], drop_pending_updates=True)
