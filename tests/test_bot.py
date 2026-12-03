from telegram import Chat, Message, MessageEntity, Update, User

from killsubs.bot import KillSubsBot
from killsubs.config import Config
from killsubs.crypto import SecretBox


def _app(tmp_path, owner):
    cfg = Config(data_dir=tmp_path, telegram_token="123456:ABCDEF", owner_id=owner, master_key=SecretBox.new_key())
    app = KillSubsBot(cfg).build()
    app.bot._bot_user = User(1, "kb", True, username="kb_bot")
    return app


def _upd(app, uid, text, command=False):
    ents = [MessageEntity("bot_command", 0, len(text.split()[0]))] if command else []
    m = Message(1, None, Chat(uid, "private"), from_user=User(uid, "x", False), text=text, entities=ents)
    m.set_bot(app.bot)
    return Update(1, message=m)


def test_only_owner_reaches_handlers(tmp_path):
    app = _app(tmp_path, 42)
    hs = app.handlers[0]
    assert any(h.check_update(_upd(app, 42, "/scan 7d", True)) for h in hs)
    stranger = [h for h in hs if h.check_update(_upd(app, 999, "/scan 7d", True))]
    stranger += [h for h in hs if h.check_update(_upd(app, 999, "http://localhost/?code=1&state=2"))]
    assert stranger == []


def test_setup_mode_single_handler(tmp_path):
    assert len(_app(tmp_path, None).handlers[0]) == 1
