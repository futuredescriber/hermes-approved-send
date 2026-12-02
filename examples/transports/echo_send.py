#!/usr/bin/env python3
"""Trivial command transport for demos and tests.

Reads the JSON request from stdin, echoes it to stderr (approved-send discards a command's
stderr, so run it by hand to see it), and reports a successful hand-off on stdout.
Nothing is actually sent anywhere.
"""
import json
import sys


def main() -> int:
    request = json.loads(sys.stdin.read() or "{}")
    print(json.dumps(request, ensure_ascii=False), file=sys.stderr)
    print(json.dumps({"status": "sent", "provider_ref": "echo"}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
