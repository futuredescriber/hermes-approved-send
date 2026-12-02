# Demo transcript

Output of `python scripts/demo.py` (offline: a fake Telegram bot, a temporary directory, the outbox
transport and two scripted transports that stand in for a failing sender). Draft ids, attempt ids and
clock times differ on every run; clock times are shown in UTC. Refresh this file with
`python scripts/demo.py --write`.

```text
=== 1. Draft, review, Send: sent (body visible by default) ===
agent  → approved_send_message({"target": "imessage:+15550101000", "message": "Running 10 minutes late, start without me."})
plugin → {"status": "awaiting_owner", "draft_id": "dccaea81ef25b08d14912c1ec", "revision": 1, "body_shielded": false}
  ┌ Telegram card in the owner's private chat
  │ 📨 iMessage draft
  │ To: +15550101000
  │ Service: iMessage
  │ Account: default
  │
  │ MESSAGE TO SEND
  │ ▎ Running 10 minutes late, start without me.
  │
  │ Send this exact message?
  │ Expires in: 10 min (at 00:56)
  │
  │ [ Send ]   [ Cancel ]
  └
owner  → taps Send
toast  : Sending…
  ┌ the card after the tap
  │ 📨 iMessage draft
  │ To: +15550101000
  │ Service: iMessage
  │ Account: default
  │
  │ ✅ Sent — the transport confirmed the hand-off.
  └
  ┌ reply to the card
  │ ✅ Sent — iMessage handed off and confirmed by the transport.
  │ Attempt: 38d745c8-a7cb-4d78-ad25-bcbad2f0ede3
  └
outbox : {"at": "2026-11-22T00:46:13.311Z", "attempt_id": "38d745c8-a7cb-4d78-ad25-bcbad2f0ede3", "channel": "imessage", "to": "+15550101000", "service": "imessage", "account": "default", "body": "Running 10 minutes late, start without me."}
agent  → approved_send_status({"draft_id": "dccaea81ef25b08d14912c1ec"})
plugin → {"status": "ok", "verdict": "sent", "guidance": "Delivery was verified by the transport; do not resend."}

=== 2. Shielded draft (opt-in for this one message), then Cancel: not_sent ===
agent  → approved_send_message({"target": "imessage:+15550102000", "shield_body": true, "message": "The surprise dinner is booked for Friday at 7. Keep it quiet."})
plugin → {"status": "awaiting_owner", "draft_id": "d4422e2c79415d3abbd3d3e2c", "revision": 1, "body_shielded": true}
  ┌ Telegram card in the owner's private chat
  │ 📨 iMessage draft
  │ To: +15550102000
  │ Service: iMessage
  │ Account: default
  │
  │ MESSAGE TO SEND — SHIELDED, TAP TO REVEAL
  │ ▒▒▒▒▒▒▒▒▒▒▒▒ (hidden until tapped)
  │
  │ Send this exact message?
  │ Expires in: 10 min (at 00:56)
  │
  │ [ Send ]   [ Cancel ]
  └
owner  → taps Cancel
toast  : Cancelled. Nothing was sent.
  ┌ the card after the tap
  │ 📨 iMessage draft
  │ To: +15550102000
  │ Service: iMessage
  │ Account: default
  │
  │ ✖️ Cancelled — nothing was sent.
  └
agent  → approved_send_status({"draft_id": "d4422e2c79415d3abbd3d3e2c"})
plugin → {"status": "ok", "verdict": "not_sent", "reason": "approval_cancelled", "guidance": "Nothing was transmitted; a new draft needs fresh owner approval."}

=== 3. Email whose transport fails before anything is transmitted: not_sent ===
agent  → approved_send_email({"to": "Pat Example <pat@example.com>", "subject": "Thursday works", "body": "Hi Pat,\n\nThursday at 2 works for me.\n\nThanks"})
plugin → {"status": "awaiting_owner", "draft_id": "d416247e3524e5fa0c497e36c", "revision": 1, "body_shielded": false}
  ┌ Telegram card in the owner's private chat
  │ 📨 Email draft
  │ From: owner@example.com
  │ To: Pat Example <pat@example.com>
  │ Cc: (none)
  │ Bcc: (none)
  │ Subject: Thursday works
  │
  │ ━━━━━━━━━━━━━━
  │ EMAIL BODY TO SEND
  │ ▎ Hi Pat,
  │ ▎
  │ ▎ Thursday at 2 works for me.
  │ ▎
  │ ▎ Thanks
  │ ━━━━━━━━━━━━━━
  │
  │ Send this exact email?
  │ Expires in: 10 min (at 00:56)
  │
  │ [ Send ]   [ Cancel ]
  └
owner  → taps Send
toast  : Sending…
  ┌ the card after the tap
  │ 📨 Email draft
  │ From: owner@example.com
  │ To: Pat Example <pat@example.com>
  │ Cc: (none)
  │ Bcc: (none)
  │ Subject: Thursday works
  │
  │ ⛔ Not sent — nothing was transmitted.
  │ Reason: could not connect to the mail server
  └
  ┌ reply to the card
  │ ⛔ Not sent — Email: nothing was transmitted.
  │ Reason: could not connect to the mail server
  │ Attempt: 848c70f1-ff17-4056-9bbb-65c191199009
  └
agent  → approved_send_status({"draft_id": "d416247e3524e5fa0c497e36c"})
plugin → {"status": "ok", "verdict": "not_sent", "reason": "smtp_connect_failed", "guidance": "Nothing was transmitted; a new draft needs fresh owner approval."}

=== 4. Transport cannot confirm delivery: unknown, and never retried ===
agent  → approved_send_message({"target": "imessage:+15550102000", "message": "Can you send me the invoice today?"})
plugin → {"status": "awaiting_owner", "draft_id": "dbe80d63f81f13e422f933fff", "revision": 1, "body_shielded": false}
  ┌ Telegram card in the owner's private chat
  │ 📨 iMessage draft
  │ To: +15550102000
  │ Service: iMessage
  │ Account: default
  │
  │ MESSAGE TO SEND
  │ ▎ Can you send me the invoice today?
  │
  │ Send this exact message?
  │ Expires in: 10 min (at 00:56)
  │
  │ [ Send ]   [ Cancel ]
  └
owner  → taps Send
toast  : Sending…
  ┌ the card after the tap
  │ 📨 iMessage draft
  │ To: +15550102000
  │ Service: iMessage
  │ Account: default
  │
  │ ⚠️ Delivery unknown — do not resend; check status first.
  │ Reason: the send command gave no clear result
  └
  ┌ reply to the card
  │ ⚠️ Unknown — iMessage delivery could not be confirmed. Do not resend; check its status first.
  │ Reason: the send command gave no clear result
  │ Attempt: 8cde15ae-966b-4c5c-99e8-7b90c76b8a21
  └
owner  → taps Send
toast  : Already handled (unknown). Nothing more will be sent from this card.
transport calls for this draft: 1
agent  → approved_send_status({"draft_id": "dbe80d63f81f13e422f933fff"})
plugin → {"status": "ok", "verdict": "unknown", "reason": "command_no_verdict", "guidance": "The attempt is unresolved; never retry."}

=== 5. What the model and other people cannot do ===
agent  → approved_send_message({"target": "imessage:+15550101000", "message": "hi", "approved": true})
plugin → {"status": "refused", "error": "Unsupported parameter(s) approved; approvals and grants are host-owned."}
agent  → approved_send_message({"target": "imessage:+15550101000", "message": "hi from a group chat"})
plugin → {"status": "refused", "error": "approved-send tools work only for the owner in their private Telegram chat."}
agent  → approved_send_message({"target": "imessage:+15550101000", "message": "Lunch tomorrow?"})
plugin → {"status": "awaiting_owner", "draft_id": "dbbeb338bebcee877b19433c7", "revision": 1, "body_shielded": false}
  ┌ Telegram card in the owner's private chat
  │ 📨 iMessage draft
  │ To: +15550101000
  │ Service: iMessage
  │ Account: default
  │
  │ MESSAGE TO SEND
  │ ▎ Lunch tomorrow?
  │
  │ Send this exact message?
  │ Expires in: 10 min (at 00:56)
  │
  │ [ Send ]   [ Cancel ]
  └
other  → taps Send
toast  : Not authorized. Nothing was sent.
owner  → taps Cancel
toast  : Cancelled. Nothing was sent.
  ┌ the card after the tap
  │ 📨 iMessage draft
  │ To: +15550101000
  │ Service: iMessage
  │ Account: default
  │
  │ ✖️ Cancelled — nothing was sent.
  └
```
