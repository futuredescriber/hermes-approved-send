"""Read-only status lookups.

Safety property: this module never sends, retries, mints or changes state. It reports the
durable record, maps every draft state onto one verdict the agent can act on, and tells the
agent what it may do next. Bodies are never returned (they are scrubbed once terminal).
"""
from __future__ import annotations

import re
from datetime import datetime, timezone

from .store import Store

DRAFT_ID_RE = re.compile(r"^d[0-9a-f]{24}$")
ATTEMPT_ID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")

GUIDANCE = {
    "awaiting_owner": "A review card is live; nothing has been sent. Wait for the owner's decision.",
    "sending": "The owner approved and the attempt is in progress; do not resend. Check again shortly.",
    "sent": "Delivery was verified by the transport; do not resend.",
    "not_sent": "Nothing was transmitted; a new draft needs fresh owner approval.",
    "unknown": "The attempt is unresolved; never retry.",
}
# Draft state -> verdict. Cancelled, expired and superseded drafts never reached a transport.
DRAFT_VERDICT = {"pending": "awaiting_owner", "approved": "sending", "sending": "sending", "sent": "sent",
                 "not_sent": "not_sent", "unknown": "unknown", "cancelled": "not_sent", "expired": "not_sent",
                 "superseded": "not_sent"}
RECEIPT_VERDICT = {"sending": "sending", "sent": "sent", "not_sent": "not_sent", "unknown": "unknown"}


def iso(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _attempts(store: Store, draft_id: str) -> list[dict]:
    return [{"attempt_id": r["attempt_id"], "state": r["state"], "reason": r["reason"],
             "recorded_at": iso(r["updated_at_ms"])} for r in store.receipts_for_draft(draft_id)]


def _no_match() -> dict:
    return {"verdict": "unknown", "reason": "no_matching_draft",
            "guidance": "No record matches; do not assume anything was or was not sent."}


def draft_status(store: Store, draft_id: str) -> dict:
    if not DRAFT_ID_RE.fullmatch(draft_id):
        raise ValueError("draft_id must be a draft_id returned by approved_send_message or approved_send_email.")
    draft = store.get_draft(draft_id)
    if draft is None:
        return _no_match()
    verdict = DRAFT_VERDICT[draft["state"]]
    out = {"draft_id": draft_id, "verdict": verdict, "attempts": _attempts(store, draft_id),
           "guidance": GUIDANCE[verdict]}
    if draft["reason"]:
        out["reason"] = draft["reason"]
    return out


def attempt_status(store: Store, attempt_id: str) -> dict:
    if not ATTEMPT_ID_RE.fullmatch(attempt_id):
        raise ValueError("attempt_id must be an attempt id from a verdict message or a status result.")
    receipt = store.receipt(attempt_id)
    if receipt is None:
        return _no_match()
    verdict = RECEIPT_VERDICT[receipt["state"]]
    out = {"draft_id": receipt["draft_id"], "verdict": verdict,
           "attempts": [{"attempt_id": attempt_id, "state": receipt["state"], "reason": receipt["reason"],
                         "recorded_at": iso(receipt["updated_at_ms"])}],
           "guidance": GUIDANCE[verdict]}
    if receipt["reason"]:
        out["reason"] = receipt["reason"]
    return out


def lookup(store: Store, args: dict) -> dict:
    """Exactly one of draft_id / attempt_id."""
    draft_id, attempt_id = args.get("draft_id"), args.get("attempt_id")
    if (draft_id is None) == (attempt_id is None):
        raise ValueError("Provide exactly one of draft_id or attempt_id.")
    if draft_id is not None:
        if not isinstance(draft_id, str):
            raise ValueError("draft_id must be a string.")
        return draft_status(store, draft_id)
    if not isinstance(attempt_id, str):
        raise ValueError("attempt_id must be a string.")
    return attempt_status(store, attempt_id)
