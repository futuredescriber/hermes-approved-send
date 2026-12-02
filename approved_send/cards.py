"""Telegram review cards (HTML parse mode).

Safety properties:
- The card shows exactly what Send transmits: recipient, service or sender, account, subject
  and the exact body. The body is visible by default.
- Shielding is opt-in (per draft or by configuration): a shielded card keeps recipient,
  service, account and subject visible and puts the same exact body behind a tap-to-reveal
  spoiler, under a label that says so. The body is never left off the card, so the owner can
  always read it before deciding.
- Card text never contains draft ids, grants or digests; the only machine data is the
  callback payload on the buttons.
- A draft whose complete card would exceed Telegram's 4096-unit limit is refused upstream
  (``visible_length``), so the owner never approves a truncated message.
"""
from __future__ import annotations

import html
import re
from datetime import datetime
from email.utils import getaddresses
from typing import Mapping, Optional

from .contacts import ContactResolution
from .digests import utf16_length

TELEGRAM_TEXT_LIMIT = 4096
CALLBACK_PREFIX = "apsd"
RULE = "━━━━━━━━━━━━━━"
SHIELD_LABEL = "SHIELDED, TAP TO REVEAL"
SERVICE_LABEL = {"imessage": "iMessage", "sms": "SMS", "email": "Email"}
_REASON_OK = re.compile(r"^[a-z0-9_]{1,64}$")

FINAL_LINES = {
    "sending": "⏳ Approved — sending now. Nothing else to do.",
    "sent": "✅ Sent — the transport confirmed the hand-off.",
    "not_sent": "⛔ Not sent — nothing was transmitted.",
    "unknown": "⚠️ Delivery unknown — do not resend; check status first.",
    "cancelled": "✖️ Cancelled — nothing was sent.",
    "expired": "⌛ Expired — nothing was sent. Ask for a fresh draft to continue.",
    "superseded": "♻️ Replaced by a revised draft — nothing was sent from this card.",
    "pending_unknown": "⚠️ Result unknown so far — do not resend.",
}

REASONS = {
    "approval_cancelled": "cancelled by the owner",
    "approval_expired": "review window expired",
    "superseded_by_revision": "replaced by a revised draft",
    "gateway_restarted": "gateway restarted before approval",
    "gateway_restarted_before_send": "gateway restarted after approval, before sending",
    "interrupted_during_transport": "gateway stopped while the send was in progress",
    "never_claimed": "approved, but the send never started",
    "card_delivery_failed": "the review card could not be delivered",
    "envelope_changed": "draft changed after the card was shown",
    "envelope_mismatch": "stored draft no longer matches what was approved",
    "grant_refused": "approval could not be verified",
    "transport_raised": "the transport failed unexpectedly during the attempt",
    "transport_timeout": "the transport did not answer in time",
    "outbox_unavailable": "the outbox file could not be opened",
    "outbox_unresolved": "writing the outbox file failed part-way",
    "command_unavailable": "the send command could not be started",
    "command_no_verdict": "the send command gave no clear result",
    "smtp_connect_failed": "could not connect to the mail server",
    "smtp_tls_failed": "secure connection to the mail server failed",
    "smtp_auth_failed": "mail server login failed",
    "smtp_refused": "mail server refused the sender or a recipient",
    "smtp_unresolved": "mail server did not confirm the message",
}


def esc(value: object) -> str:
    return html.escape(str(value), quote=False)


def visible_length(markup: str) -> int:
    """Length Telegram counts for an HTML message: tags removed, entities decoded."""
    return utf16_length(html.unescape(re.sub(r"<[^>]+>", "", markup)))


def reason_text(reason: Optional[str]) -> Optional[str]:
    """Human text for a reason code; unknown transport reasons are shown verbatim if well-formed."""
    if not reason:
        return None
    if reason in REASONS:
        return REASONS[reason]
    return reason if _REASON_OK.fullmatch(reason) else None


def _expiry(expires_at_ms: int, now_ms: int) -> str:
    minutes = max(0, round((expires_at_ms - now_ms) / 60000))
    local = datetime.fromtimestamp(expires_at_ms / 1000).strftime("%H:%M")
    return f"Expires in: {minutes} min (at {local})"


def _format_message_recipient(handle: str, contacts: Optional[Mapping[str, ContactResolution]]) -> str:
    code = f"<code>{esc(handle)}</code>"
    if contacts is None:
        return code
    res = contacts.get(handle)
    if res is None or res.status == "unavailable":
        return f"{code} (contact lookup unavailable)"
    if res.status == "matched" and res.label:
        return f"{esc(res.label)} ({code})"
    return f"{code} (not in contacts)"


def message_header(envelope: dict, contacts: Optional[Mapping[str, ContactResolution]] = None) -> str:
    label = SERVICE_LABEL[envelope["service"]]
    return "\n".join([
        f"<b>📨 {label} draft</b>",
        f"To: {_format_message_recipient(envelope['handle'], contacts)}",
        f"Service: <code>{label}</code>",
        f"Account: <code>{esc(envelope['account'])}</code>",
    ])


def body_block(title: str, body: str, shielded: bool) -> list[str]:
    """The exact body: a visible quote by default, a labelled tap-to-reveal spoiler when shielded."""
    if shielded:
        return [f"<b>{title} — {SHIELD_LABEL}</b>", f"<tg-spoiler>{esc(body)}</tg-spoiler>"]
    return [f"<b>{title}</b>", f"<blockquote>{esc(body)}</blockquote>"]


def message_card(envelope: dict, *, revision: int, expires_at_ms: int, now_ms: int, shielded: bool = False,
                 contacts: Optional[Mapping[str, ContactResolution]] = None) -> str:
    lines = [message_header(envelope, contacts=contacts)]
    if revision > 1:
        lines.append(f"Revision {revision} — replaces the earlier draft")
    lines += ["", *body_block("MESSAGE TO SEND", envelope["body"], shielded), "",
              "Send this exact message?", _expiry(expires_at_ms, now_ms)]
    return "\n".join(lines)


def _format_email_entry(entry: str, contacts: Optional[Mapping[str, ContactResolution]]) -> str:
    if contacts is None:
        return esc(entry)
    pairs = getaddresses([entry])
    addr = pairs[0][1].strip().lower() if pairs and pairs[0][1] else entry.strip().lower()
    res = contacts.get(addr)
    if res is None or res.status == "unavailable":
        return f"{esc(entry)} (contact lookup unavailable)"
    if res.status == "matched" and res.label:
        return f"{esc(res.label)} ({esc(entry)})"
    return f"{esc(entry)} (not in contacts)"


def _addr_line(label: str, values: list[str], contacts: Optional[Mapping[str, ContactResolution]] = None) -> str:
    if not values:
        return f"<b>{label}:</b> (none)"
    rendered = ", ".join(_format_email_entry(v, contacts) for v in values)
    return f"<b>{label}:</b> {rendered}"


def email_header(envelope: dict, contacts: Optional[Mapping[str, ContactResolution]] = None) -> str:
    return "\n".join([
        "<b>📨 Email draft</b>",
        f"<b>From:</b> {esc(envelope['from'])}",
        _addr_line("To", envelope["to"], contacts),
        _addr_line("Cc", envelope["cc"], contacts),
        _addr_line("Bcc", envelope["bcc"], contacts),
        f"<b>Subject:</b> {esc(envelope['subject'])}",
    ])


def email_card(envelope: dict, *, revision: int, expires_at_ms: int, now_ms: int, shielded: bool = False,
               contacts: Optional[Mapping[str, ContactResolution]] = None) -> str:
    lines = [email_header(envelope, contacts=contacts)]
    if revision > 1:
        lines.append(f"Revision {revision} — replaces the earlier draft")
    lines += ["", RULE, *body_block("EMAIL BODY TO SEND", envelope["body"], shielded), RULE, "",
              "Send this exact email?", _expiry(expires_at_ms, now_ms)]
    return "\n".join(lines)


def render_card(envelope: dict, *, revision: int, expires_at_ms: int, now_ms: int, shielded: bool = False,
                contacts: Optional[Mapping[str, ContactResolution]] = None) -> str:
    render = email_card if envelope.get("channel") == "email" else message_card
    return render(envelope, revision=revision, expires_at_ms=expires_at_ms, now_ms=now_ms, shielded=shielded,
                  contacts=contacts)


def header_for(envelope: dict, contacts: Optional[Mapping[str, ContactResolution]] = None) -> str:
    return (email_header(envelope, contacts=contacts) if envelope.get("channel") == "email"
            else message_header(envelope, contacts=contacts))


def final_card(header: Optional[str], state: str, reason: Optional[str] = None) -> str:
    """The card after it is decided: header kept, body and buttons removed, outcome line added."""
    line = FINAL_LINES.get(state, FINAL_LINES["unknown"])
    text = reason_text(reason) if state in {"not_sent", "unknown", "expired"} else None
    if text:
        line += f"\nReason: {esc(text)}"
    return f"{header or '<b>📨 Message draft</b>'}\n\n{line}"


def verdict_message(channel: str, verdict: str, reason: Optional[str], attempt_id: Optional[str]) -> str:
    """Posted as a reply to the card once the attempt is decided."""
    label = SERVICE_LABEL.get(channel, "Message")
    if verdict == "sent":
        text = f"✅ Sent — {label} handed off and confirmed by the transport."
    elif verdict == "not_sent":
        text = f"⛔ Not sent — {label}: nothing was transmitted."
    else:
        text = f"⚠️ Unknown — {label} delivery could not be confirmed. Do not resend; check its status first."
    if reason_text(reason):
        text += f"\nReason: {esc(reason_text(reason))}"
    if attempt_id:
        text += f"\nAttempt: <code>{esc(attempt_id)}</code>"
    return text


def callback_data(action: str, draft_id: str) -> str:
    data = f"{CALLBACK_PREFIX}:{action}:{draft_id}"
    if len(data.encode()) > 64:
        raise ValueError("Telegram callback data is limited to 64 bytes")
    return data


def buttons(draft_id: str):
    """Send / Cancel inline keyboard. python-telegram-bot is imported only here, lazily."""
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup
    return InlineKeyboardMarkup([[InlineKeyboardButton("Send", callback_data=callback_data("s", draft_id)),
                                  InlineKeyboardButton("Cancel", callback_data=callback_data("c", draft_id))]])
