"""Command transport: hand the approved request to a local executable.

Protocol: the executable receives one JSON request on stdin and prints one JSON line
``{"status": "sent"|"not_sent"|"unknown", "reason"?: str, "provider_ref"?: str}``.

Safety properties:
- No shell. The command is one absolute path to a regular executable file; arguments are
  never built from model input. The environment is reduced to PATH, HOME and LANG plus
  the variables named in APPROVED_SEND_COMMAND_ENV (default IMSG_PATH).
- The process runs in its own session; on timeout the whole process group is killed and
  the outcome is ``unknown`` (it may have sent before it was killed).
- ``not_sent`` is reported only when the command could not be started at all, or when the
  command itself says so. A crash, a missing verdict line or oversized output is ``unknown``.
"""
from __future__ import annotations

import json
import os
import signal
import stat
import subprocess
import threading
from pathlib import Path
from typing import Mapping, Optional

from ..config import runtime_env
from .base import STATES, Verdict

OUTPUT_LIMIT = 256 * 1024
ENV_KEYS = ("PATH", "HOME", "LANG")


class CommandTransport:
    def __init__(self, command: os.PathLike | str, name: str = "command", extra_env: tuple[str, ...] = (),
                 extra_env_values: Optional[Mapping[str, str]] = None):
        path = Path(command)
        if not str(command) or not path.is_absolute():
            raise ValueError("the command transport needs an absolute executable path")
        self.command = path
        self.name = name
        self.extra_env = tuple(k for k in extra_env if k and k not in ENV_KEYS)
        self.env_keys = ENV_KEYS + self.extra_env
        self._extra_env_values = dict(extra_env_values) if extra_env_values is not None else None

    def _runnable(self) -> bool:
        try:
            info = os.stat(self.command)
        except OSError:
            return False
        return stat.S_ISREG(info.st_mode) and os.access(self.command, os.X_OK)

    def _child_env(self) -> dict[str, str]:
        env = {k: os.environ[k] for k in ENV_KEYS if k in os.environ}
        source = self._extra_env_values if self._extra_env_values is not None else runtime_env()
        for key in self.extra_env:
            if (val := source.get(key)) is not None:
                env[key] = val
        return env

    def send(self, request: dict, timeout_s: float) -> Verdict:
        if not self._runnable():
            return Verdict("not_sent", "command_unavailable")
        payload = (json.dumps(request, ensure_ascii=False) + "\n").encode("utf-8")
        env = self._child_env()
        try:
            proc = subprocess.Popen([str(self.command)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                    stderr=subprocess.DEVNULL, env=env, start_new_session=True, close_fds=True)
        except (FileNotFoundError, PermissionError, OSError):
            return Verdict("not_sent", "command_unavailable")
        output = bytearray()
        reader = threading.Thread(target=_read_bounded, args=(proc.stdout, output), daemon=True)
        reader.start()
        try:
            proc.stdin.write(payload)
            proc.stdin.close()
        except (BrokenPipeError, OSError):
            pass  # the command exited without reading; its verdict (if any) still decides
        try:
            proc.wait(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            _kill_group(proc)
            return Verdict("unknown", "transport_timeout")
        reader.join(timeout=5)
        # A parseable verdict line decides whatever the exit code; without one the outcome is unknown.
        return _parse(bytes(output)) or Verdict("unknown", "command_no_verdict")


def _read_bounded(stream, sink: bytearray) -> None:
    """Keep at most OUTPUT_LIMIT + 1 bytes; drain the rest so the child never blocks on a full pipe."""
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
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass


def _parse(output: bytes) -> Verdict | None:
    """The last non-empty stdout line must be a verdict object; anything else is no verdict."""
    if len(output) > OUTPUT_LIMIT:
        return None
    lines = [line for line in output.decode("utf-8", "replace").splitlines() if line.strip()]
    if not lines:
        return None
    try:
        reply = json.loads(lines[-1])
    except ValueError:
        return None
    if not isinstance(reply, dict) or reply.get("status") not in STATES:
        return None
    reason = reply.get("reason") if isinstance(reply.get("reason"), str) else None
    ref = reply.get("provider_ref") if isinstance(reply.get("provider_ref"), str) else None
    return Verdict(reply["status"], reason, ref)
