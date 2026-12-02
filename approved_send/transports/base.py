"""Transport contract.

Safety property: a transport reports exactly one of three outcomes, and each has a strict
meaning the rest of the plugin relies on:

- ``sent``: the transport confirmed the hand-off (file written, command said so, SMTP 250).
- ``not_sent``: provably nothing left the machine (the attempt failed before transmission).
- ``unknown``: anything else. The message may or may not have gone out; it is never retried.

A transport that is unsure must answer ``unknown``, never ``not_sent``.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal, Optional, Protocol

VerdictState = Literal["sent", "not_sent", "unknown"]
STATES = ("sent", "not_sent", "unknown")
_REASON_BAD = re.compile(r"[^a-z0-9_]+")
PROVIDER_REF_MAX = 512


@dataclass(frozen=True)
class Verdict:
    state: VerdictState
    reason: Optional[str] = None
    provider_ref: Optional[str] = None


class Transport(Protocol):
    name: str

    def send(self, request: dict, timeout_s: float) -> Verdict:
        """Attempt one transmission of ``request``; must return within about ``timeout_s``."""
        ...


def sanitize_reason(value: object) -> Optional[str]:
    """Reduce a transport-supplied reason to ``[a-z0-9_]{1,64}`` (or None)."""
    if not isinstance(value, str):
        return None
    clean = _REASON_BAD.sub("_", value.strip().lower()).strip("_")[:64]
    return clean or None


def normalize_verdict(value: object) -> Verdict:
    """Coerce whatever a transport returned into a valid Verdict; anything odd is ``unknown``."""
    if not isinstance(value, Verdict) or value.state not in STATES:
        return Verdict("unknown", "transport_raised")
    ref = value.provider_ref if isinstance(value.provider_ref, str) and value.provider_ref else None
    if ref is not None and len(ref) > PROVIDER_REF_MAX:
        ref = None
    return Verdict(value.state, sanitize_reason(value.reason), ref)
