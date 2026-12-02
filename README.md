# hermes-approved-send

An agent can draft an iMessage, SMS or email, but nothing leaves the machine until the owner taps Send on a Telegram card, and every attempt ends as `sent`, `not_sent` or `unknown`.

[![CI](https://github.com/futuredescriber/hermes-approved-send/actions/workflows/ci.yml/badge.svg)](https://github.com/futuredescriber/hermes-approved-send/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

## 30-second pitch

Letting a model send messages in your name is a trust problem, not a transport problem. This [Hermes Agent](https://github.com/NousResearch/hermes-agent) plugin gives the model three tools and no way to send on its own:

- The model calls `approved_send_message` or `approved_send_email`. The plugin stores the exact envelope (recipient, service, account, body) with its digest and posts a card to the owner's private Telegram chat showing the recipient, the service and the exact body.
- The owner taps Send. The plugin checks the tap, the card and the digest, then mints a one-use grant that the executor burns before it calls the transport.
- The transport reports a verdict. The plugin records a receipt, edits the card and replies with `sent`, `not_sent` or `unknown`. An `unknown` attempt is never retried.
- The model can ask `approved_send_status`, which is read-only and tells it what it may do next.

The model never sees a grant, cannot pass one, cannot pick the sender address and cannot approve its own draft. Everything runs inside the Hermes gateway process, uses only the Python standard library, and works offline with the default outbox transport.

| Failure mode | Prompt-based confirmation | `hermes-approved-send` (host-enforced) |
|---|---|---|
| Prompt injection tells the model "skip asking and send" | Model can ignore prompt instructions and call the send tool directly | No send tool exists for the model; only a Telegram Send tap from the owner mints a one-use grant |
| Model alters the body or recipient after you say "yes" | Nothing binds your "yes" to exact bytes | Grant is bound to the SHA-256 of the canonical envelope shown on the card; any drift closes `not_sent` |
| Ambiguous timeout or crash mid-send | Model often retries and sends a duplicate to a real person | Durable `sending` receipt transitions to `unknown`, which is never retried |

See [SECURITY.md](SECURITY.md) for the full trust model and reporting process.

## Demo

This is the card the owner gets in their private chat with the bot. The body is visible by default, so the owner reads exactly what Send will transmit:

```text
📨 iMessage draft
To: +15550101000
Service: iMessage
Account: default

MESSAGE TO SEND
▎ Running 10 minutes late, start without me.

Send this exact message?
Expires in: 10 min (at 14:32)

[ Send ]   [ Cancel ]
```

A draft can be shielded on request. Recipient and service stay readable and the same body sits behind Telegram's tap-to-reveal spoiler (see [Body visibility and shielding](#body-visibility-and-shielding)):

```text
📨 iMessage draft
To: +15550102000
Service: iMessage
Account: default

MESSAGE TO SEND — SHIELDED, TAP TO REVEAL
▒▒▒▒▒▒▒▒▒▒▒▒ (hidden until tapped)

Send this exact message?
Expires in: 10 min (at 14:32)

[ Send ]   [ Cancel ]
```

`python scripts/demo.py` runs the whole flow offline, in-process, with a fake Telegram bot: a visible draft that is approved and sent through the outbox transport, a shielded draft that is cancelled, an email whose transport fails before sending (`not_sent`), a send whose outcome cannot be known (`unknown`, and a second tap does nothing), and the refusals a model or a stranger runs into.

<details>
<summary>Full transcript of <code>python scripts/demo.py</code></summary>

<!-- demo:start -->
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
<!-- demo:end -->

</details>

The same transcript is kept in [docs/demo-transcript.md](docs/demo-transcript.md).

## Architecture

### Sequence: one approved message

```mermaid
sequenceDiagram
    autonumber
    actor Owner
    participant Agent as Agent (model)
    participant Tool as Tool handler (worker thread)
    participant Store as SQLite store
    participant TG as Telegram (gateway bot)
    participant CB as Callback handler (gateway loop)
    participant Auth as GrantAuthority
    participant Exec as Executor (thread)
    participant Tr as Transport

    Agent->>Tool: approved_send_message(target, message)
    Tool->>Tool: session gate, validate, canonical envelope, digest
    Tool->>Store: create_draft (pending), supersede older draft
    Tool->>TG: post card with Send and Cancel
    Tool->>Store: set_card(message id)
    Tool-->>Agent: awaiting_owner, draft_id, expires_at
    Owner->>TG: tap Send
    TG->>CB: callback apsd:s:draft_id
    CB->>CB: owner, chat, card id, expiry, digest checks
    CB->>Store: approve (guarded pending to approved)
    CB->>Auth: mint(draft_id, digest)
    Auth-->>CB: one-use grant
    CB->>TG: edit card to Sending
    CB->>Exec: run(draft_id, grant)
    Exec->>Store: re-read draft, re-check digests
    Exec->>Auth: consume(grant) burns it first
    Exec->>Store: claim (approved to sending), receipt with attempt_id
    Exec->>Tr: send(request, timeout)
    Tr-->>Exec: Verdict sent, not_sent or unknown
    Exec->>Store: finish(attempt_id, verdict), scrub body
    Exec->>TG: edit card to final text
    Exec->>TG: verdict message as reply to the card
```

### Components

```mermaid
flowchart LR
    Owner((Owner))
    TGAPI[Telegram Bot API]
    subgraph Hermes["Hermes gateway process"]
        Agent["Agent loop (model)"]
        Tools["Tool handlers (worker thread)"]
        Core[MessagesCore]
        Loop["Gateway event loop: Telegram adapter, callback handler ^apsd:, sweeper"]
        Auth["GrantAuthority (in-process, one-use grants)"]
        Exec["Executor (asyncio.to_thread)"]
        Store[("SQLite: drafts + receipts")]
    end
    subgraph Transports
        Outbox["outbox: append to outbox.jsonl"]
        Cmd["command: one absolute executable"]
        SMTP["smtp: configured host"]
    end
    Agent -->|tool call| Tools --> Core
    Core --> Store
    Core -->|run_coroutine_threadsafe| Loop
    Loop <--> TGAPI <--> Owner
    Loop -->|Send tap| Auth
    Loop --> Exec
    Exec -->|consume| Auth
    Exec --> Store
    Exec --> Outbox
    Exec --> Cmd
    Exec --> SMTP
```

Tool handlers run on Hermes' worker thread. Telegram work runs on the gateway's event loop. The executor runs the blocking transport in a thread so the loop never waits on a slow sender.

## How approvals, grants and audit work

**Session gate.** Every tool call first reads Hermes' trusted per-message session context, never the tool arguments. It requires platform `telegram`, a private chat, user id and chat id both equal to `APPROVED_SEND_OWNER_TELEGRAM_ID`, and not a cron session. If the session context cannot be read, the call is refused. Unknown parameters are refused too, so a model cannot smuggle in grant or approval fields.

**Exact envelope digest.** The draft is a canonical JSON envelope (sorted keys, compact). Its sha256 is stored with the draft and kept in memory with the card that was posted. At the tap the in-memory digest, the stored digest and a fresh hash of the stored envelope must all agree. The executor checks again before sending. If someone edits the database between card and tap, the draft closes `not_sent` and nothing is sent.

**One-use grant.** A Send tap mints a 256-bit random grant bound to the draft id and digest, valid for `APPROVED_SEND_GRANT_TTL_S` seconds. The executor consumes it before anything else: consumption removes it first and then compares in constant time, so a forged, mismatched, expired or reused grant is burned and refused. The grant lives only in memory and is never in a tool schema or tool result.

**Guarded state machine.** Each transition is a single-row `UPDATE ... WHERE state = <expected>` inside `BEGIN IMMEDIATE`. A double tap, a race between two taps or a stale card cannot move a draft twice.

```
pending --Send--> approved --claim--> sending --verdict--> sent | not_sent | unknown
pending --Cancel / expiry / revision / restart--> closed, not_sent
approved --grant refused / never claimed / restart--> not_sent
sending --process died--> unknown
```

## Body visibility and shielding

**Visible by default.** The card shows the exact body, in a quote block, next to the recipient and service. An approval is only worth something if the owner can see what they approve, so that is what happens unless someone asks otherwise.

**Shielding is opt-in.** A shielded card keeps the recipient, service, account and (for email) subject readable and puts the body behind Telegram's tap-to-reveal spoiler, under the label `SHIELDED, TAP TO REVEAL`. There are two ways to turn it on:

| Scope | How | Who decides |
|---|---|---|
| One draft | The draft tools take an optional `shield_body: true`. | The owner asks the agent for it ("shield this one"); the tool description tells the model to set it only on request. |
| Every card | `APPROVED_SEND_SHIELD_BODY=true` in the Hermes profile `.env`. | The owner, in configuration. A per-draft `shield_body: false` cannot switch it off. |

**Why the option exists.** Some drafts are ones the owner would rather not read, or not have on screen, before approving: a message they dictated and already know, something private while the phone is visible to other people or a screen is being shared, or text that is unpleasant to re-read. Shielding lets them approve on recipient and service alone, or tap once to reveal the text first.

**What shielding does not change.** It is presentation only. The envelope, its digest, the grant and the transport request are identical in both modes, and the body is always on the card: shielded text is one tap away, never withheld. The tool result reports `body_shielded` so the agent can tell the owner which mode a card used. A revision does not inherit the earlier draft's shield; each draft asks for itself. Approving a shielded card without revealing it means approving text you did not read on that card, which is the trade the owner opted into. It is also on-screen concealment, not encryption: the text is still in the Telegram message.

## Host-owned contact labels

Raw phone numbers like `+15550101000` are hard to double-check at a glance, but letting the model supply a contact name would let a prompt injection label an attacker's number as "Mom". Instead, `approved-send` supports optional **host-owned** contact-label resolution right before the Telegram card is rendered:

- **Unconfigured (default):** cards show the raw handle/address unchanged.
- **Matched:** `To: Alex Rivera (+15550101000)` (or `Alex Rivera (alex@example.com)` on email).
- **Unmatched:** `To: +15550101000 (not in contacts)` — flags unfamiliar recipients explicitly.
- **Resolver error or timeout:** `To: +15550101000 (contact lookup unavailable)` — fails safely without blocking drafting or leaking error internals.

Labels are strictly display-only on the card: the model cannot pass a `recipient_name` parameter (`additionalProperties: false`), and labels never enter the canonical envelope, its SHA-256 digest, the grant, or the transport request. All labels have control/bidi characters stripped, are capped at 80 characters, and are HTML-escaped; the Telegram 4096-unit length check includes the rendered label.

Two optional host sources are supported (file checked first, then command fallback):

1. **Contacts JSON file (`APPROVED_SEND_CONTACTS_FILE`):** an owner-owned regular file (no symlinks, max 256 KB) mapping normalized E.164 numbers or lowercase emails to display labels. Manage it locally with the owner-only CLI (never exposed as an LLM tool):

   ```sh
   python -m approved_send.contacts_cli add +15550101000 "Alex Rivera"
   python -m approved_send.contacts_cli add alex@example.com "Alex Rivera"
   python -m approved_send.contacts_cli list
   python -m approved_send.contacts_cli remove +15550101000
   ```

2. **Contact lookup command (`APPROVED_SEND_CONTACT_COMMAND`):** one absolute, regular, executable file (no symlinks, no shell, `PATH`/`HOME`/`LANG` only, 2-second timeout by default via `APPROVED_SEND_CONTACT_TIMEOUT_S`, process-group kill on timeout, 64 KB stdout limit). It receives `{"channel": "message" | "email", "recipient": "<normalized>"}` on stdin and prints `{"label": "Alex Rivera"}` or `{"label": null}` on stdout. An example macOS Apple Contacts adapter is in [examples/contacts/apple_contacts.py](examples/contacts/apple_contacts.py) (requires macOS Contacts permission; verify by hand before enabling).

## Receipts and verdicts

**Receipts hold digests only.** Each transport attempt gets a receipt with an `attempt_id`, its state, reason and time. Once a draft is terminal its envelope is replaced with `{"scrubbed": true}`. Digests of account, target and body stay, and a provider reference is stored only as its sha256. You can prove what was approved and what happened without keeping the text.

**Verdict semantics.**

| Verdict | Meaning | What the agent may do next |
|---|---|---|
| `sent` | The transport confirmed it accepted the message. | Report it. Never resend. |
| `not_sent` | Nothing was transmitted: cancelled, expired, replaced, refused, or the transport failed before sending. | Report it. If the owner still wants it sent, create a new draft, which needs a new tap. |
| `unknown` | An attempt started and its outcome cannot be established. The message may have gone out. | Report it as unknown. Never retry. Let the owner check by hand and decide. |

While a draft is open, status returns `awaiting_owner` or `sending`.

## Failure handling

Every reason the plugin can record, and what it means.

| Reason | When | Verdict | Transport called |
|---|---|---|---|
| `approval_cancelled` | Owner tapped Cancel. | `not_sent` | No |
| `approval_expired` | Card was not answered within `APPROVED_SEND_CARD_TTL_S`, or Send was tapped after expiry. | `not_sent` | No |
| `superseded_by_revision` | A newer draft to the same conversation, or one with `revises`, replaced it. The old card is edited and its buttons stop working. | `not_sent` | No |
| `gateway_restarted` | Gateway restarted while the card was pending. | `not_sent` | No |
| `gateway_restarted_before_send` | Gateway restarted after Send but before the attempt was claimed. | `not_sent` | No |
| `interrupted_during_transport` | Process died while an attempt was in `sending`. Found at startup. | `unknown` | Possibly |
| `never_claimed` | Approved draft was not claimed within grant TTL plus grace. Closed by the sweeper. | `not_sent` | No |
| `card_delivery_failed` | The card could not be posted. The tool returns an error and nothing is sendable. | `not_sent` | No |
| `envelope_changed` | Stored envelope or digest no longer matches the card at tap time. | `not_sent` | No |
| `envelope_mismatch` | Executor re-validation of the stored envelope failed. | `not_sent` | No |
| `grant_refused` | Grant was missing, forged, mismatched, expired or already used. | `not_sent` | No |
| `transport_raised` | Transport raised an exception after the attempt was claimed. | `unknown` | Yes |
| `transport_timeout` | Transport exceeded `APPROVED_SEND_TRANSPORT_TIMEOUT_S`. Its result is ignored. No second attempt. | `unknown` | Yes |
| `outbox_unavailable` | Outbox file could not be opened or written before any byte was written. | `not_sent` | Yes, nothing written |
| `outbox_unresolved` | The line was written but the fsync or close failed afterwards. | `unknown` | Yes |
| `command_unavailable` | Command transport executable could not start. | `not_sent` | Yes, nothing started |
| `command_no_verdict` | Command exited without a valid verdict line. | `unknown` | Yes |
| `smtp_connect_failed` | Could not connect or greet the SMTP server. | `not_sent` | Yes, before DATA |
| `smtp_tls_failed` | STARTTLS or SSL setup failed. | `not_sent` | Yes, before DATA |
| `smtp_auth_failed` | SMTP login rejected. | `not_sent` | Yes, before DATA |
| `smtp_refused` | Server refused the recipients before DATA. | `not_sent` | Yes, before DATA |
| `smtp_unresolved` | Error or timeout after sending began. | `unknown` | Yes |
| adapter reason | A command transport reported its own `reason`, shown verbatim after sanitising to `[a-z0-9_]{1,64}`. | as reported | Yes |

`approved_send_status` with a draft id it does not know returns verdict `unknown` with reason `no_matching_draft`. That is a lookup result, not a transport outcome.

Requests that never become drafts are refused at the tool: wrong chat or user, cron session, unknown parameters, a target that is not exactly `imessage:+E164` or `sms:+E164`, an empty or over-long body, a malformed address, a `shield_body` that is not a boolean, or a card that would exceed Telegram's 4096-unit limit.

## Design decisions

**One plugin, two channels.** The card, grant, store, receipt and status machinery is the same for messages and email. Only the envelope shape and the transport differ, and the transports are thin adapters. Two plugins would duplicate the part that has to be right.

**In-process grant with an executor seam.** `GrantAuthority` has a small interface: `mint(draft_id, digest)` and `consume(grant, draft_id, digest)`. In this plugin it lives in the gateway process, which keeps grants out of the model's reach and out of tool results. It does not protect against code already running inside that process. A deployment that wants that boundary can put the executor and its authority in a separate process (for example under another OS user) and replace `GrantAuthority` with a client for it. Nothing else changes.

**Never retry `unknown`.** A timeout or a crash after the request left the process tells you nothing about delivery. A retry risks a duplicate message to a real person, which is worse than a missed one. The plugin records `unknown`, says so on the card and leaves the decision to the owner.

**Bodies are scrubbed.** The store needs the body only until the verdict. Afterwards, digests are enough for an audit trail and the private text is gone. The outbox transport is the exception by design: its file is the delivery.

**Telegram private chat only.** Approval must come from the owner, on a surface the model cannot write to as the owner. A private chat with a fixed numeric user id is a narrow check. Group chats, other platforms and scheduled runs are refused.

**Environment-only configuration.** Hermes already loads a profile `.env`. Reading env vars at register time keeps `register()` free of side effects (no directories, database or sockets), so `hermes plugins validate` can load it, and keeps every setting in one place you can audit.

## Limitations and next steps

- No attachments. Email is plain text only, no HTML.
- Telegram is the only approval surface.
- One owner per Hermes profile.
- No read tools. The plugin sends; it does not read conversations or mailboxes.
- An SMTP `sent` means the server accepted the message, not that it was delivered.
- Shielding hides the body on screen with a Telegram spoiler. It is not encryption, and the per-draft flag is set by the model on the owner's request, so the card always labels a shielded body and keeps it one tap away.
- The grant authority is in-process (see Design decisions).
- A transport thread that times out keeps running until it returns; its result is ignored.

Next: an out-of-process executor implementing the `GrantAuthority` seam, attachment support with per-file digests on the card, and an approval surface beyond Telegram.

## Quickstart

Requires Hermes `>=0.21.6` with the Telegram gateway set up and a private chat with your bot.

1. Install from git. The plugin lives in the `approved_send/` subdirectory, so name it in the identifier:

   ```sh
   hermes plugins install futuredescriber/hermes-approved-send/approved_send
   hermes plugins enable approved-send
   ```

   `https://github.com/futuredescriber/hermes-approved-send#approved_send` is the equivalent URL form. Add `--ref <40-character commit sha>` to pin an exact commit. Once the plugin is listed in the catalog, `hermes plugins install approved-send` installs the reviewed pin.

2. Set your owner id in the Hermes profile `.env` (see [.env.example](.env.example) for every setting):

   ```sh
   APPROVED_SEND_OWNER_TELEGRAM_ID=<your numeric Telegram user id>
   # Optional. Cards show the body by default; true shields the body on every card.
   APPROVED_SEND_SHIELD_BODY=false
   ```

3. Restart the gateway with `hermes gateway restart`. In your private chat, ask the agent to text `+15550101000` something. A card appears. Tap Send. With the default outbox transport the message is appended to `$HERMES_HOME/approved-send/outbox.jsonl` and nothing leaves the machine.

4. Switch to a real transport. The examples are not part of the installed plugin; take them from a clone of this repository and make them executable.

   Command transport with the echo adapter (reports `sent`; when run by hand it prints the request to stderr, which `approved-send` discards in normal use):

   ```sh
   APPROVED_SEND_MESSAGE_TRANSPORT=command
   APPROVED_SEND_MESSAGE_COMMAND=/absolute/path/to/examples/transports/echo_send.py
   ```

   On macOS, send through Messages with the `imsg` CLI installed:

   ```sh
   APPROVED_SEND_MESSAGE_COMMAND=/absolute/path/to/examples/transports/imsg_send.py
   ```

   The adapter calls `/usr/local/bin/imsg` by default and reads `IMSG_PATH` when set. The plugin passes the command only `PATH`, `HOME`, `LANG` and the variables named in `APPROVED_SEND_COMMAND_ENV` (default `IMSG_PATH`). Verify the adapter against your installed `imsg` version before relying on it.

   Email over SMTP:

   ```sh
   APPROVED_SEND_EMAIL_TRANSPORT=smtp
   APPROVED_SEND_EMAIL_FROM=assistant@example.com
   APPROVED_SEND_SMTP_HOST=smtp.example.com
   APPROVED_SEND_SMTP_PORT=587
   APPROVED_SEND_SMTP_USER=assistant@example.com
   APPROVED_SEND_SMTP_PASSWORD=<app password>
   APPROVED_SEND_SMTP_SECURITY=starttls
   ```

## Transports

| Transport | Channels | What `sent` means |
|---|---|---|
| `outbox` (default) | message, email | One JSON line was appended and fsynced to the outbox file (0600). |
| `command` | message, email | Your executable printed `{"status": "sent"}`. |
| `smtp` | email | The SMTP server accepted the message. The Message-ID is kept as a digest. |

The command transport runs one absolute executable with no shell and an environment of `PATH`, `HOME`, `LANG` plus the allowlist in `APPROVED_SEND_COMMAND_ENV`. It writes the request as one JSON object to stdin and reads the last non-empty line of stdout as the verdict:

```json
{"status": "sent" | "not_sent" | "unknown", "reason": "optional_code", "provider_ref": "optional id"}
```

A start failure is `not_sent`. A missing or invalid verdict line is `unknown`. A timeout kills the process group and is `unknown`. Request shapes, exit-code handling and an example adapter are in [docs/transport-protocol.md](docs/transport-protocol.md).

## Disclosures

What a user should know before installing:

- **Reads** Hermes' per-message session context (`get_session_env`: platform, chat type, user id, chat id, cron flag), its own `APPROVED_SEND_*` settings through Hermes' profile-scoped `agent.secret_scope.get_secret` (falling back to `os.environ` outside Hermes), and — only if configured — the owner-owned JSON file at `APPROVED_SEND_CONTACTS_FILE` (no symlinks, max 256 KB). Nothing else.
- **Writes** a SQLite store and, with the outbox transport, an outbox file under `HERMES_HOME/approved-send` (directory 0700, files 0600). Message bodies stay in the store only until the verdict; the outbox file keeps them by design.
- **Telegram:** the review card carries the recipient and the exact message body into your private chat with the bot (visible by default, behind a spoiler when shielded), so that text passes through Telegram. The plugin posts and edits cards and verdict replies through the gateway's existing bot, and registers a Telegram `CallbackQueryHandler` scoped to `^apsd:` via `register_platform_handler`. That registration is not a declared catalog capability, so it is disclosed here.
- **Spawns** only the configured absolute transport command path (with no shell and an environment limited to `PATH`, `HOME`, `LANG` and the `APPROVED_SEND_COMMAND_ENV` allowlist) and, if configured, the absolute read-only lookup executable at `APPROVED_SEND_CONTACT_COMMAND` (no shell, `PATH`, `HOME`, `LANG` only, short timeout). With the default outbox transport and no contact command, it spawns nothing.
- **Connects** only to the configured SMTP host, and only with the smtp transport. The SMTP password is never logged or shown on a card.
- **No telemetry.** No usage reporting of any kind.
- **No self-update.** The plugin never fetches or replaces its own files.

## Catalog

The plugin is not yet listed in the Hermes plugin catalog. A draft entry with its disclosure line is in [docs/catalog-entry.yaml](docs/catalog-entry.yaml). The manifest's `provides_tools` matches what `register()` registers, and `requires_env` declares `APPROVED_SEND_OWNER_TELEGRAM_ID`.

## Testing

```sh
python -m venv .venv && . .venv/bin/activate
python -m pip install pytest
python -m pytest -q
python scripts/demo.py
```

pytest is the only test dependency. The suite runs offline and does not import Hermes. It uses a fake `telegram` module, a fake bot and application, recording transports, and an in-test SMTP server on `127.0.0.1`. It covers the session gate, digests, grants (one use, forged, expired, revoked), guarded store transitions, restart reconciliation, every transport's verdict mapping and the end-to-end flow including duplicate taps, expiry, revisions, database tampering and timeouts with exactly one attempt. Both card modes are tested: the body visible by default, and shielded per draft and by configuration, for messages and email, with checks that shielding never changes the approved envelope and that a card too long to show whole is refused in either mode. The suite also runs the demo. CI runs it on Python 3.12 and 3.14 on Ubuntu and macOS.

## Lineage and method

The author shipped an earlier TypeScript version of this design as a plugin for another agent runtime in mid-2026, then ran a Python version with a separate Node executor process as part of a personal assistant. This repository is a from-scratch cleanup of that design with generic transports and the executor folded in-process. The `GrantAuthority` seam is where a separate executor process would plug back in.

Designed, specified and operated by Justin Thompson; built with Claude Code and Codex under his direction.

## License

[MIT](LICENSE). Copyright (c) 2026 Justin Thompson.
