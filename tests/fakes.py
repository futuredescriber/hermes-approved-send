"""Test doubles: a fake python-telegram-bot surface, a stand-in gateway loop, a recording
transport and a harness that wires them to a real MessagesCore and SQLite store."""
from __future__ import annotations

import asyncio
import sys
import threading
import time
import types
from pathlib import Path
from types import SimpleNamespace

OWNER = "424242"
STRANGER = "777"
HANDLE = "+15550101000"
HANDLE2 = "+15550102000"
TARGET = f"imessage:{HANDLE}"
TARGET2 = f"imessage:{HANDLE2}"
FROM = "owner@example.com"
OWNER_SESSION = {"platform": "telegram", "chat_id": OWNER, "chat_type": "dm", "user_id": OWNER, "cron": ""}


def install_fake_telegram() -> None:
    """Minimal PTB names the plugin imports lazily (InlineKeyboard*, CallbackQueryHandler)."""
    telegram = types.ModuleType("telegram")
    ext = types.ModuleType("telegram.ext")

    class InlineKeyboardButton:
        def __init__(self, text, callback_data=None, **_):
            self.text = text
            self.callback_data = callback_data

    class InlineKeyboardMarkup:
        def __init__(self, inline_keyboard):
            self.inline_keyboard = inline_keyboard

    class CallbackQueryHandler:
        def __init__(self, callback, pattern=None, **_):
            self.callback = callback
            self.pattern = pattern

    telegram.InlineKeyboardButton = InlineKeyboardButton
    telegram.InlineKeyboardMarkup = InlineKeyboardMarkup
    ext.CallbackQueryHandler = CallbackQueryHandler
    telegram.ext = ext
    sys.modules["telegram"] = telegram
    sys.modules["telegram.ext"] = ext


class FakeBot:
    def __init__(self):
        self.sent: list[dict] = []
        self.edits: list[dict] = []
        self._next = 1000
        self.fail_send = False

    async def send_message(self, chat_id, text, parse_mode=None, reply_markup=None, **kw):
        if self.fail_send:
            raise RuntimeError("telegram down")
        self._next += 1
        buttons = []
        if reply_markup is not None:
            buttons = [(b.text, b.callback_data) for row in reply_markup.inline_keyboard for b in row]
        self.sent.append({"chat_id": str(chat_id), "text": text, "parse_mode": parse_mode, "buttons": buttons,
                          "message_id": self._next, "reply_to": kw.get("reply_to_message_id")})
        return SimpleNamespace(message_id=self._next, chat=SimpleNamespace(id=chat_id))

    async def edit_message_text(self, text, chat_id=None, message_id=None, parse_mode=None, reply_markup=None, **kw):
        self.edits.append({"chat_id": str(chat_id), "message_id": int(message_id), "text": text,
                           "buttons": [] if reply_markup is None else ["kept"]})
        return True

    def card(self, draft_id: str) -> dict:
        for msg in self.sent:
            if any(draft_id in (cb or "") for _, cb in msg["buttons"]):
                return msg
        raise KeyError(draft_id)

    def last_edit(self, message_id) -> dict | None:
        edits = [e for e in self.edits if e["message_id"] == int(message_id)]
        return edits[-1] if edits else None

    def replies_to(self, message_id) -> list[dict]:
        return [m for m in self.sent if m["reply_to"] == int(message_id)]


class FakeApplication:
    def __init__(self, bot):
        self.bot = bot
        self.handlers = []
        self.running = True

    def add_handler(self, handler, group=0):
        self.handlers.append(handler)


class FakeQuery:
    def __init__(self, data, user_id, chat_id, chat_type, message_id):
        self.data = data
        self.from_user = SimpleNamespace(id=int(user_id))
        self.message = SimpleNamespace(message_id=int(message_id),
                                       chat=SimpleNamespace(id=int(chat_id), type=chat_type))
        self.answers: list[dict] = []

    async def answer(self, text=None, show_alert=False, **_):
        self.answers.append({"text": text, "alert": show_alert})


class LoopThread:
    """Stands in for the gateway's event loop: tools call in from other threads."""

    def __init__(self):
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.thread.start()

    def run(self, coro, timeout=60):
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout)

    def call(self, fn, *args):
        async def wrapper():
            return fn(*args)
        return self.run(wrapper())

    def stop(self):
        async def drain():
            tasks = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        try:
            self.run(drain(), timeout=10)
        except Exception:
            pass
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(timeout=5)


class RecordingTransport:
    """Records every request; answers according to ``mode``.

    ok -> sent; fail_before -> not_sent; fail_after -> unknown; hang -> blocks until released
    (past any test timeout), then claims sent; raise -> raises.
    """

    def __init__(self, mode: str = "ok", name: str = "recording"):
        self.mode = mode
        self.name = name
        self.requests: list[dict] = []
        self.release = threading.Event()

    def send(self, request: dict, timeout_s: float):
        from approved_send.transports.base import Verdict
        self.requests.append(dict(request))
        if self.mode == "ok":
            return Verdict("sent", None, f"ref-{len(self.requests)}")
        if self.mode == "fail_before":
            return Verdict("not_sent", "command_unavailable")
        if self.mode == "fail_after":
            return Verdict("unknown", "command_no_verdict")
        if self.mode == "hang":
            self.release.wait(30)
            return Verdict("sent", None, "too-late")
        raise RuntimeError("transport exploded with body text")


class Clock:
    def __init__(self):
        self.offset = 0

    def __call__(self) -> int:
        return int(time.time() * 1000) + self.offset


class Harness:
    """A real MessagesCore + store on a temp dir, a fake bot on a loop thread, recording transports."""

    def __init__(self, root: Path, **config_over):
        from approved_send.config import Config
        self.root = root
        self.session = dict(OWNER_SESSION)
        self.clock = Clock()
        self.loop = LoopThread()
        self.bot = FakeBot()
        self.message_transport = RecordingTransport()
        self.email_transport = RecordingTransport(name="recording-email")
        values = dict(owner_id=OWNER, home=root / "home", db_path=root / "home" / "approved-send.sqlite",
                      outbox_path=root / "home" / "outbox.jsonl", email_from=FROM, sweep_interval_s=0.2,
                      transport_timeout_s=5.0)
        values.update(config_over)
        self.config_class = Config
        self.values = values
        self.core = None
        self.app = None
        self.new_core()

    def new_core(self, **over):
        from approved_send.core import MessagesCore
        if self.core:
            self.loop.call(self.core.shutdown)
        self.values.update(over)
        cfg = self.config_class(**self.values)
        self.core = MessagesCore(cfg, session_reader=lambda: dict(self.session), clock_ms=self.clock,
                                 transports={"message": self.message_transport, "email": self.email_transport})
        self.core.executor.grace_s = 0.3
        self.app = FakeApplication(self.bot)
        self.loop.call(self.core.telegram_factory, self.app, None)
        return self.core

    @property
    def handler(self):
        [h] = [h for h in self.app.handlers if h.pattern == r"^apsd:"]
        return h

    def tap(self, draft_id, action="s", user=OWNER, chat=OWNER, chat_type="private", message_id=None):
        card = self.bot.card(draft_id)
        q = FakeQuery(f"apsd:{action}:{draft_id}", user, chat, chat_type, message_id or card["message_id"])
        update = SimpleNamespace(callback_query=q)
        self.loop.run(self.handler.callback(update, SimpleNamespace()))
        self.core.wait_idle(timeout=60)
        return q

    def draft(self, draft_id):
        return self.core.store.get_draft(draft_id)

    def message(self, message="Exact body 😀", target=TARGET, **kw):
        return self.core.tool_message({"target": target, "message": message, **kw})

    def email(self, **kw):
        args = {"to": "Ann Example <ann@example.com>", "subject": "Fixture subject", "body": "Exact reviewed body\n"}
        args.update(kw)
        return self.core.tool_email(args)

    def status(self, **kw):
        return self.core.tool_status(kw)

    def wait_for(self, predicate, timeout=5.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if predicate():
                return True
            time.sleep(0.05)
        return predicate()

    def close(self):
        self.message_transport.release.set()
        self.email_transport.release.set()
        try:
            self.loop.call(self.core.shutdown)
        finally:
            self.loop.stop()
