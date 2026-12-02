# Command transport protocol

The `command` transport lets you plug any sender into approved-send without changing the plugin.
The plugin runs one executable you configure, hands it the approved request, and reads one verdict
back. This page is the contract an adapter must follow.

Configure it with an absolute path:

```sh
APPROVED_SEND_MESSAGE_TRANSPORT=command
APPROVED_SEND_MESSAGE_COMMAND=/opt/approved-send/imsg_send.py

APPROVED_SEND_EMAIL_TRANSPORT=command
APPROVED_SEND_EMAIL_COMMAND=/opt/approved-send/my_mail_send.py
```

## When the command runs

The command runs at most once per approved draft. By the time it starts, the owner has tapped Send,
the one-use grant has been consumed and a receipt in state `sending` exists with a fresh
`attempt_id`. Whatever happens next, the plugin never runs the command a second time for that draft.

## How it is started

| Property | Value |
|---|---|
| argv | `[command]` only. No arguments. |
| Shell | None. The path is executed directly. |
| Path | Must be absolute and point to a regular executable file. Use a shebang for scripts. |
| Environment | `PATH`, `HOME`, `LANG` and the variables named in `APPROVED_SEND_COMMAND_ENV` (comma-separated, default `IMSG_PATH`). Other variables, including Hermes secrets, are not passed. |
| Session | `start_new_session=True`, so a timeout can kill the whole process group. |
| stdin | The request as one JSON object (UTF-8), then end of file. |
| stdout | Read up to 256 KB. The last non-empty line must be the JSON verdict. |
| stderr | Free for diagnostics. Do not print message bodies there if logs are collected. |
| Timeout | `APPROVED_SEND_TRANSPORT_TIMEOUT_S` (default 120 s). |

Because the environment is reduced, an adapter that needs its own settings should read them from a
file it owns, use built-in defaults, or name its variables in `APPROVED_SEND_COMMAND_ENV`.

## Request (stdin)

Message channel:

```json
{"channel": "imessage", "service": "imessage", "handle": "+15550101000", "target": "imessage:+15550101000", "account": "default", "body": "Running 10 minutes late."}
```

`channel` is `imessage` or `sms`. `target` is the exact string the owner approved on the card.
`handle` is the E.164 number from that target.

Email channel:

```json
{"channel": "email", "from": "assistant@example.com", "to": ["pat@example.com"], "cc": [], "bcc": [], "subject": "Notes from today", "body": "Plain text body."}
```

Send exactly these values. Do not add recipients, rewrite the body or change the sender: the owner
approved this envelope and nothing else.

## Verdict (stdout)

Print one line of JSON:

```json
{"status": "sent", "provider_ref": "msg-8f2c"}
{"status": "not_sent", "reason": "recipient_not_reachable"}
{"status": "unknown", "reason": "cli_error_after_submit"}
```

| Field | Required | Meaning |
|---|---|---|
| `status` | yes | `sent`, `not_sent` or `unknown` |
| `reason` | no | Short code. Sanitised to `[a-z0-9_]{1,64}` and shown verbatim on the card and in status. |
| `provider_ref` | no | Your system's id for the message. Stored only as a sha256 digest. |

Choose the status by what you know, not by what you hope:

- `sent`: your sender confirmed it accepted the message.
- `not_sent`: you are certain nothing left the machine (for example, the sender binary was missing or
  rejected the request before submitting it).
- `unknown`: anything else. A crash, a timeout or an error after the request may have been submitted
  is `unknown`. The owner can check by hand; the plugin will not retry.

## How the plugin maps the outcome

| What happened | Recorded verdict | Reason |
|---|---|---|
| Command could not start (`FileNotFoundError`, `PermissionError`) | `not_sent` | `command_unavailable` |
| Exit 0 with a valid verdict line | the reported status | the reported reason |
| Non-zero exit with a valid verdict line | the reported status | the reported reason |
| Exit 0 or non-zero without a valid verdict line | `unknown` | `command_no_verdict` |
| Still running at the timeout | `unknown` (process group killed) | `transport_timeout` |
| Unexpected exception in the plugin after the attempt was claimed | `unknown` | `transport_raised` |

A missing verdict is `unknown`, never `not_sent`, because the command may have delivered the
message before it failed to report.

## Example adapter

A minimal adapter around a hypothetical sender CLI. It separates "could not start" (safe to call
`not_sent`) from "started but failed" (must be `unknown`).

```python
#!/usr/bin/env python3
"""approved-send command transport around a sender CLI."""
import json
import subprocess
import sys

SENDER = "/usr/local/bin/example-sender"  # or read it from a variable listed in APPROVED_SEND_COMMAND_ENV


def verdict(status, reason=None, provider_ref=None):
    out = {"status": status}
    if reason:
        out["reason"] = reason
    if provider_ref:
        out["provider_ref"] = provider_ref
    print(json.dumps(out), flush=True)


def main():
    try:
        request = json.load(sys.stdin)
    except ValueError:
        verdict("not_sent", "bad_request")
        return 0
    argv = [SENDER, "--to", request["handle"], "--service", request["service"]]
    try:
        proc = subprocess.run(argv, input=request["body"], capture_output=True, text=True, timeout=90)
    except (FileNotFoundError, PermissionError):
        verdict("not_sent", "sender_missing")  # nothing was started, nothing was sent
        return 0
    except subprocess.TimeoutExpired:
        verdict("unknown", "sender_timeout")  # it may have sent
        return 0
    if proc.returncode == 0:
        verdict("sent", provider_ref=proc.stdout.strip()[:128] or None)
    else:
        print(proc.stderr[-500:], file=sys.stderr)
        verdict("unknown", "sender_failed")  # a failure after start is not proof of no delivery
    return 0


if __name__ == "__main__":
    sys.exit(main())
```

The repository ships two working adapters: `examples/transports/echo_send.py` (logs the request to
stderr and reports `sent`, for trying the flow) and `examples/transports/imsg_send.py` (macOS
Messages through `imsg rpc --json`; a JSON-RPC `result` is `sent`, an `error` is `unknown`, a spawn
failure is `not_sent`). Verify the `imsg` example against the version you have installed.

## Testing an adapter by hand

```sh
echo '{"channel":"sms","service":"sms","handle":"+15550101000","target":"sms:+15550101000","account":"default","body":"test"}' \
  | env -i PATH=/usr/bin:/bin HOME="$HOME" LANG=en_US.UTF-8 /opt/approved-send/my_adapter.py
```

Running it under `env -i` with the same three variables (plus any you listed in `APPROVED_SEND_COMMAND_ENV`) reproduces what the plugin gives it.
