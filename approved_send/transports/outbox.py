"""Outbox transport: append each approved send to a local JSON Lines file.

Useful for demos, dry runs and for wiring a separate delivery process that tails the file.
Safety property: the file is owner-only (0600) and opened with O_APPEND and O_NOFOLLOW; a
failure before any byte is written is ``not_sent``, a failure after writing began is
``unknown`` (a partial or complete line may be on disk).
"""
from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path

from .base import Verdict


class OutboxTransport:
    def __init__(self, path: os.PathLike | str, name: str = "outbox"):
        self.path = Path(path).expanduser()
        self.name = name

    @staticmethod
    def _line(request: dict) -> bytes:
        record = {"at": datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")}
        if request.get("attempt_id"):
            record["attempt_id"] = request["attempt_id"]
        record["channel"] = request["channel"]
        if request["channel"] == "email":
            record.update({"from": request["from"], "to": request["to"], "cc": request["cc"],
                           "bcc": request["bcc"], "subject": request["subject"]})
        else:
            record.update({"to": request["handle"], "service": request["service"], "account": request["account"]})
        record["body"] = request["body"]
        return (json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8")

    def send(self, request: dict, timeout_s: float) -> Verdict:
        try:
            line = self._line(request)
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        except (OSError, KeyError, TypeError, ValueError):
            return Verdict("not_sent", "outbox_unavailable")
        try:
            os.fchmod(fd, 0o600)
            view = memoryview(line)
            while view:
                view = view[os.write(fd, view):]
            os.fsync(fd)
        except OSError:
            return Verdict("unknown", "outbox_unresolved")
        finally:
            os.close(fd)
        return Verdict("sent", None, hashlib.sha256(line).hexdigest())
