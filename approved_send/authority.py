"""One-use send grants, held only in process memory.

Safety property: the only code path that mints a grant is the owner's Send tap on a live
card (``core.handle_callback``). A grant is 256 random bits bound to one draft id and one
envelope digest, lives ``ttl_s`` seconds, and is burned on the first ``consume`` attempt
whether or not that attempt matches. Nothing is persisted, so a restart revokes every grant.

The executor runs in-process and calls ``consume`` directly. If the executor is ever moved
into a separate process (for example to hold OS permissions the agent process should not
have), this class is the seam: expose ``consume`` (and only ``consume``) over an owner-only
local socket and keep ``mint`` in the process that receives the Telegram callback.
"""
from __future__ import annotations

import hmac
import re
import secrets
import threading
import time
from typing import Callable

_GRANT_RE = re.compile(r"^[0-9a-f]{64}$")


def _same(a: object, b: object) -> bool:
    return isinstance(a, str) and isinstance(b, str) and hmac.compare_digest(a.encode(), b.encode())


class GrantAuthority:
    def __init__(self, ttl_s: float = 60.0, clock: Callable[[], float] = time.monotonic):
        self._ttl = float(ttl_s)
        self._clock = clock
        self._lock = threading.Lock()
        self._grants: dict[str, dict] = {}

    def mint(self, draft_id: str, digest: str) -> str:
        grant = secrets.token_hex(32)
        with self._lock:
            self._prune()
            self._grants[grant] = {"draft_id": draft_id, "digest": digest, "expires": self._clock() + self._ttl}
        return grant

    def consume(self, grant: object, draft_id: object, digest: object) -> bool:
        """True exactly once for a live grant presented with its own draft id and digest."""
        if not isinstance(grant, str) or not _GRANT_RE.fullmatch(grant):
            return False
        with self._lock:
            entry = self._grants.pop(grant, None)  # burn first: one attempt per grant
            self._prune()
        if entry is None or entry["expires"] <= self._clock():
            return False
        return _same(entry["draft_id"], draft_id) and _same(entry["digest"], digest)

    def revoke(self, grant: str) -> bool:
        """Drop an outstanding grant. True means it was still unconsumed, so nothing ran with it."""
        with self._lock:
            entry = self._grants.pop(grant, None)
        return entry is not None and entry["expires"] > self._clock()

    def clear(self) -> None:
        with self._lock:
            self._grants.clear()

    def _prune(self) -> None:
        now = self._clock()
        for key in [k for k, v in self._grants.items() if v["expires"] <= now]:
            del self._grants[key]
