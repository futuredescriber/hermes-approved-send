"""Core flow: owner-only draft tools, Telegram review cards, callback-driven sends.

A tool call (Hermes worker thread) checks the trusted session, validates and stores the
exact envelope, posts a Send / Cancel card to the owner's private chat and returns
``awaiting_owner`` at once. The owner's Send tap (gateway event loop) moves the draft
pending -> approved with a guarded update, mints a one-use grant bound to the draft id and
envelope digest, and starts the executor in a tracked background task so Telegram keeps
processing updates. The card is then edited to its final state and the verdict is posted
as a reply.

Safety properties enforced here:
- Tools work only in the owner's private Telegram chat, judged from Hermes' per-message
  session context, never from tool arguments; cron runs are refused.
- Unknown tool parameters are refused: approvals and grants are host-owned.
- A tap is honoured only from the owner, in the private chat, on the live card message of
  a pending, unexpired draft whose stored envelope still matches the digest that was shown.
- Restart closes everything the previous process left open (see ``Store.close_stale``).

Threading: tool handlers run in worker threads and reach the gateway loop only through
``_run_on_loop`` (blocking, with a timeout) or ``_submit`` (fire and forget). Callback code
runs on the loop and pushes blocking SQLite and transport work to threads.
"""
from __future__ import annotations

import asyncio
import logging
import re
import threading
import time
import uuid
from typing import Callable, Optional

from . import cards
from .authority import GrantAuthority
from .config import Config
from .contacts import ContactResolver
from .digests import (binding_digests, canonical_json, canonicalize_target, conversation_key, hash_text,
                      parse_address_field, sha256_hex, validate_exact_body, validate_subject)
from .executor import Executor
from .status import DRAFT_ID_RE, iso, lookup
from .store import TERMINAL_STATES, VERDICT_STATES, Store
from .transports import Transport, build_transports

logger = logging.getLogger(__name__)

CALLBACK_RE = re.compile(rf"^{cards.CALLBACK_PREFIX}:([sc]):(d[0-9a-f]{{24}})$")
REFUSE_CHAT = "approved-send tools work only for the owner in their private Telegram chat."
REFUSE_CRON = "approved-send tools are unavailable in scheduled runs."
GUIDANCE_DRAFT = ("The owner reviews this exact draft on the Telegram card; the verdict is posted to the chat. "
                  "Never resend. Use approved_send_status(draft_id) later.")


class TelegramUnavailable(Exception):
    pass


def _refuse(message: str) -> dict:
    return {"status": "refused", "error": message}


def _error(message: str) -> dict:
    return {"status": "error", "error": message}


class MessagesCore:
    def __init__(self, config: Config, session_reader: Callable[[], dict],
                 clock_ms: Optional[Callable[[], int]] = None, transports: Optional[dict[str, Transport]] = None):
        self.cfg = config
        self.session_reader = session_reader
        self.clock_ms = clock_ms or (lambda: int(time.time() * 1000))
        self.authority = GrantAuthority(ttl_s=config.grant_ttl_s)
        self.contact_resolver = ContactResolver(config.contacts_file, config.contact_command,
                                                timeout_s=config.contact_timeout_s)
        self.instance_id = uuid.uuid4().hex
        self._transports = transports
        self._store: Optional[Store] = None
        self._executor: Optional[Executor] = None
        self._lock = threading.Lock()
        self._issued: dict[str, str] = {}
        self._headers: dict[str, str] = {}
        self._busy: set[str] = set()
        self._executing: set[str] = set()
        self._tasks: set[asyncio.Task] = set()
        self._futures: set = set()
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._bot = None
        self._sweeper: Optional[asyncio.Task] = None
        self._started = False
        self._wired_apps: set[int] = set()

    # -- lazily created state (never at register time) --------------------------------------
    @property
    def store(self) -> Store:
        with self._lock:
            if self._store is None:
                self._store = Store(self.cfg.db_path)
            return self._store

    def transports(self) -> dict[str, Transport]:
        with self._lock:
            if self._transports is None:
                self._transports = build_transports(self.cfg)
            return self._transports

    @property
    def executor(self) -> Executor:
        if self._executor is None:
            self._executor = Executor(self.store, self.authority, self.transports, self.cfg.transport_timeout_s,
                                      self.clock_ms)
        return self._executor

    # -- Telegram wiring ---------------------------------------------------------------------
    def telegram_factory(self, application, adapter=None) -> None:
        """Hermes ``register_platform_handler('telegram', ...)`` factory; runs on the gateway loop."""
        try:
            from telegram.ext import CallbackQueryHandler
        except Exception:
            logger.error("approved-send: python-telegram-bot is unavailable; Send buttons are disabled")
            return
        self._loop = asyncio.get_running_loop()
        self._bot = application.bot
        if id(application) not in self._wired_apps:  # a reconnect may re-run the factory
            self._wired_apps.add(id(application))
            application.add_handler(CallbackQueryHandler(self.handle_callback, pattern=rf"^{cards.CALLBACK_PREFIX}:"))
        if not self._started:
            try:
                closed = self.store.close_stale(self.instance_id, self.clock_ms())
            except Exception:
                logger.exception("approved-send could not open its store; Send buttons are disabled")
                return
            if closed:
                logger.info("approved-send closed %d draft(s) left by an earlier process", len(closed))
            self._started = True
            self._sweeper = self._loop.create_task(self._sweep_loop())

    def shutdown(self) -> None:
        self._started = False
        if self._sweeper:
            self._sweeper.cancel()
        for task in list(self._tasks):
            task.cancel()
        self.authority.clear()
        self._issued.clear()

    def _track(self, coro) -> asyncio.Task:
        task = self._loop.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    def _run_on_loop(self, coro, timeout: float = 30.0):
        loop = self._loop
        if loop is None or loop.is_closed() or not loop.is_running():
            coro.close()
            raise TelegramUnavailable()
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop:
            coro.close()
            raise RuntimeError("approved-send tools must not block the gateway event loop")
        return asyncio.run_coroutine_threadsafe(coro, loop).result(timeout)

    def _submit(self, coro) -> None:
        if self._loop is None or not self._loop.is_running():
            coro.close()
            return
        future = asyncio.run_coroutine_threadsafe(self._tracked(coro), self._loop)
        self._futures.add(future)
        future.add_done_callback(self._futures.discard)

    async def _tracked(self, coro):
        return await self._track(coro)

    def wait_idle(self, timeout: float = 30.0) -> None:
        """Test/demo helper: wait until background sends and card edits have settled."""
        deadline = time.time() + timeout
        while time.time() < deadline:
            for future in list(self._futures):
                future.result(max(0.01, deadline - time.time()))
            if self._loop is None:
                return

            async def pending():
                return [t for t in self._tasks if not t.done()]
            if not asyncio.run_coroutine_threadsafe(pending(), self._loop).result(5) and not self._futures:
                return
            time.sleep(0.02)
        raise TimeoutError("approved-send background work did not settle")

    # -- trusted context ---------------------------------------------------------------------
    def _gate(self) -> Optional[dict]:
        owner = self.cfg.owner_id
        if not owner:
            return _refuse("APPROVED_SEND_OWNER_TELEGRAM_ID is not configured; approved-send tools are disabled.")
        try:
            session = self.session_reader() or {}
        except Exception:
            session = {}
        if str(session.get("cron") or "") == "1":
            return _refuse(REFUSE_CRON)
        if (session.get("platform") != "telegram" or session.get("chat_type") not in ("dm", "private")
                or str(session.get("user_id") or "") != owner or str(session.get("chat_id") or "") != owner):
            return _refuse(REFUSE_CHAT)
        return None

    @staticmethod
    def _unexpected(args: dict, allowed: set[str]) -> Optional[dict]:
        extra = sorted(set(args) - allowed)
        if extra:
            return _refuse(f"Unsupported parameter(s) {', '.join(extra)}; approvals and grants are host-owned.")
        return None

    def _owner_chat(self) -> int | str:
        owner = self.cfg.owner_id
        return int(owner) if owner.lstrip("-").isdigit() else owner

    # -- tools (worker threads) --------------------------------------------------------------
    def tool_message(self, args: dict) -> dict:
        allowed = {"target", "message", "revises", "shield_body"}
        if (refusal := self._gate()) or (refusal := self._unexpected(args, allowed)):
            return refusal
        try:
            target = canonicalize_target(args.get("target"))
            body = validate_exact_body(args.get("message"), self.cfg.max_body_chars)
            shielded = self._shielded(args)
        except ValueError as exc:
            return _refuse(str(exc))
        envelope = {"v": 1, "channel": target["service"], "account": self.cfg.message_account,
                    "target": target["canonical"], "service": target["service"], "handle": target["handle"],
                    "body": body}
        return self._create_and_present(envelope, args.get("revises"), shielded)

    def tool_email(self, args: dict) -> dict:
        allowed = {"to", "subject", "body", "cc", "bcc", "revises", "shield_body"}
        if (refusal := self._gate()) or (refusal := self._unexpected(args, allowed)):
            return refusal
        if not self.cfg.email_from:
            return _refuse("APPROVED_SEND_EMAIL_FROM is not configured; email drafts are disabled.")
        try:
            shielded = self._shielded(args)
            envelope = {"v": 1, "channel": "email", "from": self.cfg.email_from,
                        "to": parse_address_field(args.get("to"), "to", required=True),
                        "cc": parse_address_field(args.get("cc"), "cc", required=False),
                        "bcc": parse_address_field(args.get("bcc"), "bcc", required=False),
                        "subject": validate_subject(args.get("subject")),
                        "body": validate_exact_body(args.get("body"), self.cfg.max_body_chars, name="body")}
        except ValueError as exc:
            return _refuse(str(exc))
        return self._create_and_present(envelope, args.get("revises"), shielded)

    def _shielded(self, args: dict) -> bool:
        """Whether this draft's card hides the body behind a spoiler.

        Presentation only: the envelope, its digest and what Send transmits are the same either
        way. Shielding is opt-in. ``APPROVED_SEND_SHIELD_BODY`` turns it on for every card;
        ``shield_body: true`` turns it on for one draft. A per-draft ``false`` cannot switch off
        shielding the owner configured.
        """
        value = args.get("shield_body")
        if value is None:
            return self.cfg.shield_body
        if not isinstance(value, bool):
            raise ValueError("shield_body must be true or false.")
        return value or self.cfg.shield_body

    def tool_status(self, args: dict) -> dict:
        if (refusal := self._gate()) or (refusal := self._unexpected(args, {"draft_id", "attempt_id"})):
            return refusal
        try:
            return {"status": "ok", **lookup(self.store, args)}
        except ValueError as exc:
            return _refuse(str(exc))

    def _create_and_present(self, envelope: dict, revises: object, shielded: bool = False) -> dict:
        if revises is not None and (not isinstance(revises, str) or not DRAFT_ID_RE.fullmatch(revises)):
            return _refuse("revises must be an earlier draft_id.")
        now = self.clock_ms()
        expires = now + int(self.cfg.card_ttl_s * 1000)
        contacts = self.contact_resolver.resolve_envelope(envelope)
        probe = cards.render_card(envelope, revision=99, expires_at_ms=expires, now_ms=now, shielded=shielded,
                                  contacts=contacts)
        if cards.visible_length(probe) > cards.TELEGRAM_TEXT_LIMIT:
            return _refuse("This draft is too long for one complete review card; shorten it.")
        if self._bot is None or self._loop is None or not self._loop.is_running():
            return _error("Telegram review cards are unavailable right now; nothing was drafted or sent.")
        try:
            self.transports()
        except ValueError as exc:
            return _error(f"The send transport is misconfigured ({exc}); nothing was drafted or sent.")
        draft, superseded = self.store.create_draft(
            channel=envelope["channel"], owner_digest=hash_text(self.cfg.owner_id),
            conversation_key=conversation_key(envelope, self.cfg.owner_id), envelope_json=canonical_json(envelope),
            requested_at_ms=now, expires_at_ms=expires, plugin_instance=self.instance_id, supersedes=revises,
            **binding_digests(envelope))
        self._issued[draft["id"]] = draft["envelope_digest"]
        self._headers[draft["id"]] = cards.header_for(envelope, contacts=contacts)
        for old in superseded:
            self._issued.pop(old["id"], None)
            self._submit(self._finalize_card(old, post=False))
        text = cards.render_card(envelope, revision=draft["revision"], expires_at_ms=expires, now_ms=now,
                                 shielded=shielded, contacts=contacts)
        try:
            message = self._run_on_loop(self._bot.send_message(
                chat_id=self._owner_chat(), text=text, parse_mode="HTML", reply_markup=cards.buttons(draft["id"]),
                disable_web_page_preview=True), timeout=30)
        except Exception:
            self._issued.pop(draft["id"], None)
            self.store.close_unattempted(draft["id"], ("pending",), "not_sent", "card_delivery_failed", self.clock_ms())
            logger.warning("approved-send could not deliver a review card")
            return _error("The review card could not be delivered; nothing was sent. Try again.")
        self.store.set_card(draft["id"], str(self.cfg.owner_id), str(message.message_id))
        return {"status": "awaiting_owner", "draft_id": draft["id"], "requested_at": iso(now),
                "expires_at": iso(expires), "revision": draft["revision"], "body_shielded": shielded,
                "superseded": [d["id"] for d in superseded], "guidance": GUIDANCE_DRAFT}

    # -- Telegram callbacks (gateway loop) ---------------------------------------------------
    async def handle_callback(self, update, context=None) -> None:
        query = getattr(update, "callback_query", None)
        if query is None:
            return
        match = CALLBACK_RE.fullmatch(getattr(query, "data", "") or "")
        if not match:
            await self._answer(query, "This button is not recognised.", alert=True)
            return
        action, draft_id = match.groups()
        owner = self.cfg.owner_id
        message = getattr(query, "message", None)
        chat = getattr(message, "chat", None)
        if (not owner or str(getattr(getattr(query, "from_user", None), "id", "")) != owner or chat is None
                or str(getattr(chat, "id", "")) != owner or getattr(chat, "type", "") != "private"):
            await self._answer(query, "Not authorized. Nothing was sent.", alert=True)
            return
        if draft_id in self._busy:
            await self._answer(query, "This card is already being handled.", alert=True)
            return
        self._busy.add(draft_id)
        try:
            await self._handle_owner_tap(query, action, draft_id, str(getattr(message, "message_id", "")))
        finally:
            self._busy.discard(draft_id)

    async def _close_and_answer(self, query, draft_id: str, to_state: str, reason: str, text: str,
                                alert: bool = True) -> None:
        await asyncio.to_thread(self.store.close_unattempted, draft_id, ("pending",), to_state, reason,
                                self.clock_ms())
        self._issued.pop(draft_id, None)
        await self._finalize_card(await asyncio.to_thread(self.store.get_draft, draft_id), post=False)
        await self._answer(query, text, alert=alert)

    async def _handle_owner_tap(self, query, action: str, draft_id: str, message_id: str) -> None:
        store = self.store
        draft = await asyncio.to_thread(store.get_draft, draft_id)
        if draft is not None and draft["card_message_id"] is None and draft["state"] == "pending":
            await asyncio.sleep(0.5)  # a tap can arrive before the card's message id is recorded
            draft = await asyncio.to_thread(store.get_draft, draft_id)
        if draft is None or draft["card_chat_id"] != self.cfg.owner_id or draft["card_message_id"] != message_id:
            await self._answer(query, "This card is no longer active. Nothing was sent.", alert=True)
            return
        if draft["state"] != "pending":
            await self._answer(query, f"Already handled ({draft['state'].replace('_', ' ')}). Nothing more will be "
                                      "sent from this card.", alert=True)
            if draft["state"] in TERMINAL_STATES and not draft["card_final"] and draft_id not in self._executing:
                await self._finalize_card(draft, post=False)
            return
        now = self.clock_ms()
        if now >= draft["expires_at_ms"]:
            await self._close_and_answer(query, draft_id, "expired", "approval_expired",
                                         "Expired — nothing was sent. Ask for a fresh draft.")
            return
        issued = self._issued.get(draft_id)
        if issued is None or issued != draft["envelope_digest"] or sha256_hex(draft["envelope_json"]) != issued:
            await self._close_and_answer(query, draft_id, "not_sent", "envelope_changed",
                                         "This draft changed after review. Nothing was sent.")
            return
        if action == "c":
            await self._close_and_answer(query, draft_id, "cancelled", "approval_cancelled",
                                         "Cancelled. Nothing was sent.", alert=False)
            return
        if not await asyncio.to_thread(store.approve, draft_id, message_id, now):
            await self._answer(query, "This draft is no longer pending. Nothing was sent.", alert=True)
            return
        self._issued.pop(draft_id, None)  # a card approves at most once
        grant = self.authority.mint(draft_id, issued)
        self._executing.add(draft_id)
        await self._answer(query, "Sending…")
        await self._edit_card(draft, cards.final_card(self._headers.get(draft_id), "sending"))
        self._track(self._execute(draft_id, grant))

    async def _execute(self, draft_id: str, grant: str) -> None:
        attempt_id = None
        try:
            try:
                result = await asyncio.to_thread(self.executor.run, draft_id, grant)
                attempt_id = result.get("attempt_id")
            except Exception:
                self.authority.revoke(grant)  # unconsumed grants die; the sweeper closes the draft
                logger.exception("approved-send executor failed before recording a verdict")
            current = await asyncio.to_thread(self.store.get_draft, draft_id)
            if current["state"] in TERMINAL_STATES:
                await self._finalize_card(current, post=current["state"] in VERDICT_STATES, attempt_id=attempt_id)
            else:
                await self._edit_card(current, cards.final_card(self._headers.get(draft_id), "pending_unknown"))
        except Exception:
            logger.exception("approved-send could not report a send outcome")
        finally:
            self._executing.discard(draft_id)

    async def _answer(self, query, text: str, alert: bool = False) -> None:
        try:
            await query.answer(text=text, show_alert=alert)
        except Exception:
            logger.debug("callback answer failed", exc_info=True)

    async def _edit_card(self, draft: Optional[dict], text: str) -> None:
        if not draft or not draft.get("card_message_id") or self._bot is None:
            return
        try:
            await self._bot.edit_message_text(text=text, chat_id=self._owner_chat(),
                                              message_id=int(draft["card_message_id"]), parse_mode="HTML",
                                              reply_markup=None)
        except Exception:
            logger.debug("card edit failed", exc_info=True)

    async def _finalize_card(self, draft: Optional[dict], post: bool, attempt_id: Optional[str] = None) -> None:
        if not draft or not draft.get("card_message_id"):
            return
        await self._edit_card(draft, cards.final_card(self._headers.get(draft["id"]), draft["state"],
                                                      draft.get("reason")))
        if post and self._bot is not None:
            if attempt_id is None:
                latest = await asyncio.to_thread(self.store.latest_receipt_for_draft, draft["id"])
                attempt_id = latest["attempt_id"] if latest else None
            try:
                await self._bot.send_message(
                    chat_id=self._owner_chat(), parse_mode="HTML", reply_to_message_id=int(draft["card_message_id"]),
                    text=cards.verdict_message(draft["channel"], draft["state"], draft.get("reason"), attempt_id))
            except Exception:
                logger.warning("approved-send verdict message could not be posted")
        await asyncio.to_thread(self.store.mark_card_final, draft["id"])
        self._headers.pop(draft["id"], None)
        self._issued.pop(draft["id"], None)  # a decided card can never approve; drop its digest

    # -- sweeping ----------------------------------------------------------------------------
    async def _sweep_loop(self) -> None:
        while True:
            await asyncio.sleep(self.cfg.sweep_interval_s)
            try:
                await self.sweep_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning("approved-send sweep failed", exc_info=True)

    async def sweep_once(self) -> None:
        """Expire due cards, close approvals nobody executed, and finish cards left undecided."""
        store = self.store
        now = self.clock_ms()
        await asyncio.to_thread(store.expire_due, now)
        grace_ms = int((self.cfg.grant_ttl_s + self.cfg.approved_grace_s) * 1000)
        for row in await asyncio.to_thread(store.live_drafts):
            if (row["state"] == "approved" and row["id"] not in self._executing
                    and now - (row["approved_at_ms"] or now) > grace_ms):
                await asyncio.to_thread(store.close_unattempted, row["id"], ("approved",), "not_sent",
                                        "never_claimed", now)
        for row in await asyncio.to_thread(store.cards_needing_final):
            if row["id"] in self._executing or row["id"] in self._busy:
                continue
            await self._finalize_card(row, post=row["state"] in VERDICT_STATES)
