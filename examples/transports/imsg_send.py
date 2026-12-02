#!/usr/bin/env python3
"""Example command transport for macOS Messages, built on the ``imsg`` CLI's JSON-RPC mode.

This is an example, not a tested integration: verify the request and reply shapes against
the ``imsg`` version you have installed before relying on it.

Protocol with approved-send: one JSON request on stdin
(``{"channel","service","handle","target","account","body","attempt_id"}``), one verdict
line on stdout (``{"status": "sent"|"not_sent"|"unknown", "reason"?, "provider_ref"?}``).

Verdict mapping (honest by construction):
- ``imsg`` could not be started              -> not_sent (nothing was handed to Messages)
- JSON-RPC ``result``                        -> sent
- JSON-RPC ``error``, no reply, crash, junk  -> unknown (Messages may still have sent it)

Configure with ``IMSG_PATH`` (default: ``imsg`` on PATH, else /usr/local/bin/imsg). The
command transport passes IMSG_PATH through by default (APPROVED_SEND_COMMAND_ENV).
"""
import json
import os
import shutil
import subprocess
import sys

TIMEOUT_S = 90


def verdict(status: str, reason: str | None = None, provider_ref: str | None = None) -> int:
    out = {"status": status}
    if reason:
        out["reason"] = reason
    if provider_ref:
        out["provider_ref"] = provider_ref
    print(json.dumps(out))
    return 0


def main() -> int:
    try:
        request = json.loads(sys.stdin.read())
        handle, body, service = request["handle"], request["body"], request["service"]
    except (ValueError, KeyError, TypeError):
        return verdict("not_sent", "bad_request")
    imsg = os.environ.get("IMSG_PATH") or shutil.which("imsg") or "/usr/local/bin/imsg"
    rpc = {"jsonrpc": "2.0", "id": 1, "method": "send", "params": {"to": handle, "text": body, "service": service}}
    try:
        proc = subprocess.Popen([imsg, "rpc", "--json"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, text=True)
    except OSError:
        return verdict("not_sent", "imsg_unavailable")
    try:
        stdout, _ = proc.communicate(json.dumps(rpc) + "\n", timeout=TIMEOUT_S)
    except subprocess.TimeoutExpired:
        proc.kill()
        return verdict("unknown", "imsg_timeout")
    for line in stdout.splitlines():
        try:
            reply = json.loads(line)
        except ValueError:
            continue
        if isinstance(reply, dict) and reply.get("id") == 1:
            if "result" in reply:
                result = reply["result"]
                ref = result.get("guid") if isinstance(result, dict) else None
                return verdict("sent", None, ref if isinstance(ref, str) else None)
            return verdict("unknown", "imsg_error")
    return verdict("unknown", "imsg_no_reply")


if __name__ == "__main__":
    sys.exit(main())
