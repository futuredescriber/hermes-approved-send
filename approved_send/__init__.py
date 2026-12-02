"""approved-send: owner-approved outbound iMessage/SMS and email for Hermes agents.

The model can only draft. Every send needs the owner's Send tap on a Telegram review card
in their private chat with the bot; that tap mints a one-use in-memory grant which the
in-process executor must consume before any transport runs.

Safety property of this module: ``register()`` is side-effect free. It reads environment
variables and registers three tools plus one Telegram platform handler; it creates no
directories, database, sockets or threads, and does not import python-telegram-bot. The
store, transports and sweeper start lazily (first tool call / Telegram connect).
"""
from __future__ import annotations

import json
import logging
from typing import Any, Callable, Mapping, Optional

logger = logging.getLogger(__name__)

TOOLSET = "approved_send"


def _schema(name: str, description: str, properties: dict, required: list[str]) -> dict:
    return {"name": name, "description": description,
            "parameters": {"type": "object", "properties": properties, "required": required,
                           "additionalProperties": False}}


_REVISES = {"type": "string", "description": "Optional earlier draft_id this draft replaces (needed when the "
                                             "recipient changes; same-recipient revisions replace automatically)."}
_SHIELD = {"type": "boolean", "description": "Optional, default false: the card shows the body. Set true only when "
                                             "the owner asks for the body to be hidden on the card (a sensitive "
                                             "draft); it then sits behind a tap-to-reveal spoiler while recipient "
                                             "and service stay visible. The text that is sent is the same either "
                                             "way."}

TOOL_SPECS = [
    ("approved_send_message", "tool_message", _schema(
        "approved_send_message",
        "Draft one exact iMessage or SMS for the owner's review. Posts a Telegram card showing the recipient, "
        "service and exact body with Send / Cancel and returns immediately with status awaiting_owner. Nothing is "
        "sent unless the owner taps Send; the sent / not_sent / unknown verdict is posted to the chat. To revise, "
        "call again with the new exact text (the old card dies). Never resend after unknown. Never use any other "
        "tool to send messages.",
        {"target": {"type": "string", "description": "Exactly imessage:<E.164> or sms:<E.164>, e.g. "
                                                     "imessage:+15550101000. No names, emails, chat ids or groups."},
         "message": {"type": "string", "description": "Exact text, sent unchanged (max 4000 UTF-16 units)."},
         "revises": _REVISES, "shield_body": _SHIELD},
        ["target", "message"])),
    ("approved_send_email", "tool_email", _schema(
        "approved_send_email",
        "Draft one exact plain-text email for the owner's review. Posts a Telegram card showing From (configured "
        "by the host), To, Cc, Bcc, Subject and the exact body with Send / Cancel, and returns immediately with "
        "status awaiting_owner. Nothing is sent unless the owner taps Send; the verdict is posted to the chat. "
        "Never resend after unknown.",
        {"to": {"type": "string", "description": "One line of comma-separated addresses; at least one."},
         "cc": {"type": "string", "description": "Optional, one line of comma-separated addresses."},
         "bcc": {"type": "string", "description": "Optional, one line of comma-separated addresses."},
         "subject": {"type": "string", "description": "One line, max 998 characters."},
         "body": {"type": "string", "description": "Exact plain-text body (max 4000 UTF-16 units)."},
         "revises": _REVISES, "shield_body": _SHIELD},
        ["to", "subject", "body"])),
    ("approved_send_status", "tool_status", _schema(
        "approved_send_status",
        "Read the durable outcome of an earlier draft (by draft_id) or attempt (by attempt_id); give exactly one. "
        "Verdicts: awaiting_owner, sending, sent, not_sent, unknown. Read-only: never sends or retries. unknown "
        "means never retry.",
        {"draft_id": {"type": "string", "description": "draft_id returned by approved_send_message/email."},
         "attempt_id": {"type": "string", "description": "attempt id from a verdict message or a status result."}},
        [])),
]


def read_trusted_session() -> dict:
    """Platform, chat and user come from Hermes' per-message session context, never from tool arguments."""
    try:
        from gateway.session_context import get_session_env
    except Exception:
        return {}
    try:
        return {
            "platform": get_session_env("HERMES_SESSION_PLATFORM"),
            "chat_id": get_session_env("HERMES_SESSION_CHAT_ID"),
            "chat_type": get_session_env("HERMES_SESSION_CHAT_TYPE"),
            "user_id": get_session_env("HERMES_SESSION_USER_ID"),
            "cron": get_session_env("HERMES_CRON_SESSION"),
        }
    except Exception:
        return {}


def _json_handler(method: Callable[[dict], dict]) -> Callable[..., str]:
    def handler(args: Any, **_kwargs: Any) -> str:
        try:
            result = method(args if isinstance(args, dict) else {})
        except Exception as exc:  # type only: exception text could quote a message body
            logger.error("approved-send tool failed: %s", type(exc).__name__)
            result = {"status": "error", "error": "Internal error; nothing was sent."}
        return json.dumps(result, ensure_ascii=False)
    handler.__name__ = getattr(method, "__name__", "handler")
    return handler


def build_core(env: Optional[Mapping[str, str]] = None):
    from .config import Config
    from .core import MessagesCore
    return MessagesCore(Config.from_env(env), session_reader=read_trusted_session)


def register(ctx) -> None:
    core = build_core()
    for name, method, schema in TOOL_SPECS:
        ctx.register_tool(name=name, toolset=TOOLSET, schema=schema, handler=_json_handler(getattr(core, method)),
                          description=schema["description"], emoji="✉️")
    ctx.register_platform_handler("telegram", core.telegram_factory)
