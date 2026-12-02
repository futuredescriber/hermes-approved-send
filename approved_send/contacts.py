"""Host-owned contact-label resolution for Telegram review cards.

Safety properties:
- The model never supplies contact labels. Labels come only from owner-configured host
  sources (a local JSON file and/or a local read-only lookup executable) right before the
  card is rendered.
- Labels are display-only: they never enter the canonical envelope, its digest, the grant,
  or the transport request.
- If neither source is configured, resolution is inactive and cards render identically to
  v0.1.0.
- When active, failures never crash drafting and never leak exception details or secrets:
  matched -> ``<label> (<recipient>)``, unmatched -> ``<recipient> (not in contacts)``,
  error/timeout -> ``<recipient> (contact lookup unavailable)``.
"""
from __future__ import annotations

import json
import os
import re
import signal
import stat
import subprocess
import threading
import time
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Mapping, Optional

from .digests import addresses_of, normalize_address

MAX_FILE_BYTES = 256 * 1024
MAX_LABEL_CHARS = 80
OUTPUT_LIMIT = 64 * 1024
DEFAULT_TIMEOUT_S = 2.0
MAX_COMMAND_LOOKUPS_PER_ENVELOPE = 20
ENVELOPE_COMMAND_BUDGET_S = 5.0
ENV_KEYS = ("PATH", "HOME", "LANG")
E164_RE = re.compile(r"^\+[1-9]\d{6,14}$")
_WS_RE = re.compile(r"\s+")

ResolutionStatus = Literal["matched", "unmatched", "unavailable"]


@dataclass(frozen=True)
class ContactResolution:
    status: ResolutionStatus
    label: Optional[str] = None


def sanitize_label(value: object) -> Optional[str]:
    """Strip control/format characters (incl. newlines & bidi overrides), collapse spaces, cap length."""
    if not isinstance(value, str):
        return None
    normalized = value.replace("\r", " ").replace("\n", " ").replace("\t", " ")
    cleaned = "".join(ch for ch in normalized if unicodedata.category(ch)[0] != "C")
    cleaned = _WS_RE.sub(" ", cleaned).strip()
    if len(cleaned) > MAX_LABEL_CHARS:
        cleaned = cleaned[:MAX_LABEL_CHARS].rstrip()
    return cleaned or None


def normalize_contact_key(value: str) -> str:
    """Validate and normalize a contact key: exact E.164 phone or bare lowercase email."""
    if not isinstance(value, str) or "\n" in value or "\r" in value:
        raise ValueError("recipient must be an E.164 phone number or an email address.")
    raw = value.strip()
    if E164_RE.fullmatch(raw):
        return raw
    if "@" in raw and not any(ch.isspace() for ch in raw):
        local, _, domain = raw.partition("@")
        if local and domain and "@" not in domain:
            return raw.lower()
    raise ValueError("recipient must be an E.164 phone number (e.g. +15550101000) or an email address.")


class FileContactResolver:
    """Read-only lookup against an owner-owned JSON file mapping recipient -> display label."""

    def __init__(self, path: os.PathLike | str):
        self.path = Path(path).expanduser()

    def _load(self) -> Optional[dict[str, str]]:
        try:
            if self.path.is_symlink():
                return None
            fd = os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW)
        except OSError:
            return None
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_size > MAX_FILE_BYTES:
                return None
            chunks: list[bytes] = []
            total = 0
            while total <= MAX_FILE_BYTES:
                chunk = os.read(fd, 65536)
                if not chunk:
                    break
                chunks.append(chunk)
                total += len(chunk)
            if total > MAX_FILE_BYTES:
                return None
            raw = json.loads(b"".join(chunks).decode("utf-8"))
        except (OSError, UnicodeDecodeError, ValueError):
            return None
        finally:
            os.close(fd)
        if not isinstance(raw, dict):
            return None
        table: dict[str, str] = {}
        for key, value in raw.items():
            if not isinstance(key, str):
                continue
            label = sanitize_label(value)
            if not label:
                continue
            trimmed = key.strip()
            if E164_RE.fullmatch(trimmed):
                table[trimmed] = label
            elif "@" in trimmed and not any(ch.isspace() for ch in trimmed):
                lowered = trimmed.lower()
                table[lowered] = label
                table.setdefault(normalize_address(lowered), label)
        return table

    @staticmethod
    def resolve_with_table(table: Optional[dict[str, str]], channel: Literal["message", "email"],
                           recipient: str) -> ContactResolution:
        if table is None:
            return ContactResolution("unavailable")
        key = recipient.strip() if channel == "message" else recipient.strip().lower()
        label = table.get(key)
        if label is None and channel == "email":
            label = table.get(normalize_address(key))
        if label:
            return ContactResolution("matched", label)
        return ContactResolution("unmatched")

    def resolve(self, channel: Literal["message", "email"], recipient: str) -> ContactResolution:
        return self.resolve_with_table(self._load(), channel, recipient)


class CommandContactResolver:
    """Read-only lookup via one absolute, regular, owner-configured executable (no shell)."""

    def __init__(self, command: os.PathLike | str, timeout_s: float = DEFAULT_TIMEOUT_S):
        self.raw_command = str(command)
        self.command = Path(command)
        self.timeout_s = float(timeout_s)

    def _runnable(self) -> bool:
        if not self.raw_command or not self.command.is_absolute():
            return False
        try:
            info = os.lstat(self.command)
        except OSError:
            return False
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
            return False
        return os.access(self.command, os.X_OK)

    def resolve(self, channel: Literal["message", "email"], recipient: str,
                timeout_s: Optional[float] = None) -> ContactResolution:
        effective_timeout = self.timeout_s if timeout_s is None else min(self.timeout_s, float(timeout_s))
        if effective_timeout <= 0 or not self._runnable():
            return ContactResolution("unavailable")
        normalized = recipient.strip() if channel == "message" else recipient.strip().lower()
        payload = (json.dumps({"channel": channel, "recipient": normalized}, ensure_ascii=False) + "\n").encode("utf-8")
        env = {k: os.environ[k] for k in ENV_KEYS if k in os.environ}
        try:
            proc = subprocess.Popen([str(self.command)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                    stderr=subprocess.DEVNULL, env=env, start_new_session=True, close_fds=True)
        except OSError:
            return ContactResolution("unavailable")
        output = bytearray()
        reader = threading.Thread(target=_read_bounded, args=(proc.stdout, output), daemon=True)
        reader.start()
        try:
            try:
                proc.stdin.write(payload)
                proc.stdin.close()
            except (BrokenPipeError, OSError):
                pass
            try:
                proc.wait(timeout=effective_timeout)
            except subprocess.TimeoutExpired:
                _kill_group(proc)
                return ContactResolution("unavailable")
            reader.join(timeout=2)
            if proc.returncode != 0:
                return ContactResolution("unavailable")
            return _parse_command_output(bytes(output))
        finally:
            for stream in (proc.stdin, proc.stdout):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass
            reader.join(timeout=2)


def _read_bounded(stream, sink: bytearray) -> None:
    try:
        while chunk := stream.read(65536):
            if len(sink) <= OUTPUT_LIMIT:
                sink.extend(chunk[: OUTPUT_LIMIT + 1 - len(sink)])
    except (OSError, ValueError):
        pass


def _kill_group(proc: subprocess.Popen) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
    try:
        proc.wait(timeout=2)
    except subprocess.TimeoutExpired:
        pass


def _parse_command_output(output: bytes) -> ContactResolution:
    if len(output) > OUTPUT_LIMIT:
        return ContactResolution("unavailable")
    lines = [line for line in output.decode("utf-8", "replace").splitlines() if line.strip()]
    if not lines:
        return ContactResolution("unavailable")
    try:
        reply = json.loads(lines[-1])
    except ValueError:
        return ContactResolution("unavailable")
    if not isinstance(reply, dict) or "label" not in reply:
        return ContactResolution("unavailable")
    raw_label = reply["label"]
    if raw_label is None or raw_label == "":
        return ContactResolution("unmatched")
    if not isinstance(raw_label, str):
        return ContactResolution("unavailable")
    label = sanitize_label(raw_label)
    if not label:
        return ContactResolution("unmatched")
    return ContactResolution("matched", label)


class ContactResolver:
    """Composite host-side contact resolver: file first, then optional command fallback."""

    def __init__(self, contacts_file: str = "", contact_command: str = "", timeout_s: float = DEFAULT_TIMEOUT_S,
                 max_command_lookups: int = MAX_COMMAND_LOOKUPS_PER_ENVELOPE,
                 envelope_budget_s: float = ENVELOPE_COMMAND_BUDGET_S):
        self._file = FileContactResolver(contacts_file) if contacts_file else None
        self._command = CommandContactResolver(contact_command, timeout_s=timeout_s) if contact_command else None
        self._max_command_lookups = max(1, int(max_command_lookups))
        self._envelope_budget_s = max(0.1, float(envelope_budget_s))

    @property
    def active(self) -> bool:
        return self._file is not None or self._command is not None

    def resolve(self, channel: Literal["message", "email"], recipient: str) -> Optional[ContactResolution]:
        if not self.active:
            return None
        file_table = self._file._load() if self._file is not None else None
        return self._resolve_one(channel, recipient, file_table=file_table, command_timeout_s=None, allow_command=True)

    def _resolve_one(self, channel: Literal["message", "email"], recipient: str, *,
                     file_table: Optional[dict[str, str]], command_timeout_s: Optional[float],
                     allow_command: bool) -> ContactResolution:
        file_unavailable = False
        if self._file is not None:
            res = self._file.resolve_with_table(file_table, channel, recipient)
            if res.status == "matched":
                return res
            if res.status == "unavailable":
                file_unavailable = True
        if self._command is not None:
            if not allow_command:
                return ContactResolution("unavailable")
            res = self._command.resolve(channel, recipient, timeout_s=command_timeout_s)
            if res.status == "matched":
                return res
            if res.status == "unavailable" or file_unavailable:
                return ContactResolution("unavailable")
            return ContactResolution("unmatched")
        return ContactResolution("unavailable") if file_unavailable else ContactResolution("unmatched")

    def resolve_envelope(self, envelope: Mapping) -> Optional[dict[str, ContactResolution]]:
        """Resolve all recipients in an envelope, loading any file once and bounding command work."""
        if not self.active:
            return None
        file_table = self._file._load() if self._file is not None else None
        if envelope.get("channel") == "email":
            every = list(envelope.get("to", [])) + list(envelope.get("cc", [])) + list(envelope.get("bcc", []))
            out: dict[str, ContactResolution] = {}
            command_calls = 0
            deadline = time.monotonic() + self._envelope_budget_s
            for addr in addresses_of(every):
                key = addr.strip().lower()
                if key in out:
                    continue
                if self._file is not None:
                    file_res = self._file.resolve_with_table(file_table, "email", key)
                    if file_res.status == "matched":
                        out[key] = file_res
                        continue
                if self._command is not None:
                    remaining = deadline - time.monotonic()
                    if command_calls >= self._max_command_lookups or remaining <= 0:
                        out[key] = ContactResolution("unavailable")
                        continue
                    command_calls += 1
                    out[key] = self._resolve_one("email", key, file_table=file_table,
                                                 command_timeout_s=remaining, allow_command=True)
                else:
                    out[key] = self._resolve_one("email", key, file_table=file_table,
                                                 command_timeout_s=None, allow_command=False)
            return out
        handle = str(envelope["handle"])
        res = self._resolve_one("message", handle, file_table=file_table,
                                command_timeout_s=self._envelope_budget_s, allow_command=True)
        return {handle: res}
