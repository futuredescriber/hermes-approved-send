"""The in-process executor: the only code that calls a transport.

Safety properties, checked in this order for every approved draft:
1. The draft must be ``approved`` (a Send tap happened and was recorded).
2. The stored envelope must still hash to the approved digest, and its per-field digests
   (account/sender, recipient, body) must match the ones recorded at draft time.
3. The one-use grant is consumed (burned) before anything else can happen; a refused
   grant closes the draft ``not_sent``.
4. ``claim`` moves approved -> sending and writes a durable ``sending`` receipt *before*
   the transport runs, so a crash mid-send is later recorded as ``unknown``, never retried.
5. The transport is called exactly once, in a worker thread with a deadline. A timeout or
   an exception after the claim is ``unknown``; a late result from a timed-out attempt is
   ignored (``finish`` is guarded on the ``sending`` state).
"""
from __future__ import annotations

import json
import logging
import threading
from typing import Callable, Optional

from .authority import GrantAuthority
from .digests import binding_digests, canonicalize_target, sha256_hex
from .store import Store
from .transports.base import Transport, Verdict, normalize_verdict

logger = logging.getLogger(__name__)
CHANNEL_TRANSPORT = {"imessage": "message", "sms": "message", "email": "email"}


def build_request(envelope: dict) -> dict:
    """Transport request from a verified envelope (raises on anything malformed)."""
    if envelope.get("v") != 1:
        raise ValueError("unsupported envelope version")
    if envelope["channel"] == "email":
        return {"channel": "email", "from": envelope["from"], "to": list(envelope["to"]),
                "cc": list(envelope["cc"]), "bcc": list(envelope["bcc"]), "subject": envelope["subject"],
                "body": envelope["body"]}
    target = canonicalize_target(envelope["target"])
    if not (envelope["channel"] == envelope["service"] == target["service"] and envelope["handle"] == target["handle"]):
        raise ValueError("envelope target fields disagree")
    return {"channel": envelope["channel"], "service": target["service"], "handle": target["handle"],
            "target": target["canonical"], "account": envelope["account"], "body": envelope["body"]}


class Executor:
    def __init__(self, store: Store, authority: GrantAuthority, transports: Callable[[], dict[str, Transport]],
                 timeout_s: float, clock_ms: Callable[[], int], grace_s: float = 1.0):
        self.store = store
        self.authority = authority
        self._transports = transports
        self.timeout_s = timeout_s
        self.grace_s = grace_s
        self.clock_ms = clock_ms

    def run(self, draft_id: str, grant: str) -> dict:
        """Execute one approved draft. Returns ``{"state", "reason", "attempt_id"}``."""
        draft = self.store.get_draft(draft_id)
        if draft is None or draft["state"] != "approved":
            self.authority.revoke(grant)
            return {"state": draft["state"] if draft else "unknown", "reason": "not_approved", "attempt_id": None}
        try:
            if sha256_hex(draft["envelope_json"]) != draft["envelope_digest"]:
                raise ValueError("envelope digest mismatch")
            envelope = json.loads(draft["envelope_json"])
            if binding_digests(envelope) != {k: draft[k] for k in ("account_digest", "target_digest", "body_digest")}:
                raise ValueError("field digest mismatch")
            request = build_request(envelope)
            if request["channel"] != draft["channel"]:
                raise ValueError("channel mismatch")
        except (ValueError, KeyError, TypeError):
            self.authority.revoke(grant)
            return self._close(draft_id, "envelope_mismatch")
        # Built (and validated) when the draft was created, so this is a cached lookup.
        transport = self._transports()[CHANNEL_TRANSPORT[draft["channel"]]]
        if not self.authority.consume(grant, draft_id, draft["envelope_digest"]):
            return self._close(draft_id, "grant_refused")
        attempt_id = self.store.claim(draft_id, self.clock_ms())
        if attempt_id is None:
            current = self.store.get_draft(draft_id)
            return {"state": current["state"], "reason": current["reason"], "attempt_id": None}
        verdict = self._attempt(transport, {**request, "attempt_id": attempt_id})
        self.store.finish(attempt_id, verdict.state, verdict.reason, verdict.provider_ref, self.clock_ms())
        current = self.store.get_draft(draft_id)
        return {"state": current["state"], "reason": current["reason"], "attempt_id": attempt_id}

    def _close(self, draft_id: str, reason: str) -> dict:
        self.store.close_unattempted(draft_id, ("approved",), "not_sent", reason, self.clock_ms())
        current = self.store.get_draft(draft_id)
        return {"state": current["state"], "reason": current["reason"], "attempt_id": None}

    def _attempt(self, transport: Transport, request: dict) -> Verdict:
        """One transport call with a deadline; the thread is abandoned (never re-run) on timeout."""
        box: dict[str, Optional[Verdict]] = {"verdict": None}

        def call() -> None:
            try:
                box["verdict"] = normalize_verdict(transport.send(request, self.timeout_s))
            except Exception:
                # No traceback: exception text from a transport may quote the request body.
                logger.warning("approved-send transport %s raised during an attempt", getattr(transport, "name", "?"))
                box["verdict"] = Verdict("unknown", "transport_raised")

        worker = threading.Thread(target=call, name="approved-send-transport", daemon=True)
        worker.start()
        worker.join(self.timeout_s + self.grace_s)
        if worker.is_alive() or box["verdict"] is None:
            return Verdict("unknown", "transport_timeout")
        return box["verdict"]
