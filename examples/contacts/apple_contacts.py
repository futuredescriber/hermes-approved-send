#!/usr/bin/env python3
"""Example macOS host-side contact-label resolver using Apple Contacts (via osascript JXA).

This is an optional example, not installed automatically with the plugin. It requires macOS
Contacts permission for the process running the Hermes gateway (System Settings -> Privacy &
Security -> Contacts). Verify it by hand before enabling APPROVED_SEND_CONTACT_COMMAND.

Protocol with approved-send:
- stdin:  {"channel": "message"|"email", "recipient": "<normalized E.164 or lowercase email>"}
- stdout: {"label": "<display name>"} or {"label": null}

Safety properties:
- Read-only: queries Contacts.app and prints one JSON object.
- Recipient is passed as a JXA argv argument, never interpolated into script source.
"""
from __future__ import annotations

import json
import re
import subprocess
import sys

TIMEOUT_S = 1.8

JXA_SCRIPT = r"""
function digits(s) { return String(s || "").replace(/\D+/g, ""); }
function phoneMatches(raw, needleDigits) {
  var trimmed = String(raw || "").trim();
  var pd = digits(trimmed);
  if (!pd || !needleDigits) return false;
  if (trimmed.indexOf("+") === 0 || pd.length > 10) {
    return pd === needleDigits;
  }
  return pd === needleDigits || (
    pd.length === 10 && needleDigits.length === 11 && needleDigits.charAt(0) === "1" && pd === needleDigits.slice(1)
  );
}
function run(argv) {
  var channel = argv[0] || "";
  var needle = argv[1] || "";
  if (!needle) return JSON.stringify({label: null});
  var app = Application("Contacts");
  var people = app.people();
  var needleDigits = digits(needle);
  var needleLower = needle.toLowerCase();
  for (var i = 0; i < people.length; i++) {
    var person = people[i];
    var matched = false;
    if (channel === "email") {
      var emails = person.emails();
      for (var j = 0; j < emails.length; j++) {
        if (String(emails[j].value() || "").trim().toLowerCase() === needleLower) {
          matched = true;
          break;
        }
      }
    } else if (channel === "message" && needleDigits.length >= 7) {
      var phones = person.phones();
      for (var k = 0; k < phones.length; k++) {
        if (phoneMatches(phones[k].value(), needleDigits)) {
          matched = true;
          break;
        }
      }
    }
    if (matched) {
      var name = String(person.name() || "").trim();
      if (name) return JSON.stringify({label: name});
    }
  }
  return JSON.stringify({label: null});
}
"""


def main() -> int:
    try:
        request = json.loads(sys.stdin.read() or "{}")
        channel = request.get("channel")
        recipient = request.get("recipient")
    except (ValueError, AttributeError):
        return 1
    if channel not in ("message", "email") or not isinstance(recipient, str) or not recipient.strip():
        return 1
    recipient = recipient.strip()
    if channel == "message" and not re.fullmatch(r"\+[1-9]\d{6,14}", recipient):
        print(json.dumps({"label": None}))
        return 0
    try:
        proc = subprocess.run(
            ["/usr/bin/osascript", "-l", "JavaScript", "-e", JXA_SCRIPT, channel, recipient],
            capture_output=True, text=True, timeout=TIMEOUT_S, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return 1
    if proc.returncode != 0:
        return 1
    out = proc.stdout.strip()
    try:
        parsed = json.loads(out)
    except ValueError:
        return 1
    if not isinstance(parsed, dict) or "label" not in parsed:
        return 1
    print(json.dumps({"label": parsed["label"]}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
