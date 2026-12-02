# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.2.1] - 2026-12-02

### Fixed

- Scope the default data directory (`home`, SQLite store, outbox file, and default contacts path) to the active Hermes profile via `hermes_constants.get_hermes_home() / "approved-send"` when `APPROVED_SEND_HOME` is unset, isolating profiles under multi-profile gateway multiplexing (falling back to `HERMES_HOME` / `~/.hermes` outside Hermes).
- Refuse SMTP authentication when `APPROVED_SEND_SMTP_SECURITY=none` (both in `Config.from_env` and `SmtpTransport`) so credentials are never transmitted in cleartext; unauthenticated local relays on `security=none` remain allowed.

## [0.2.0] - 2026-12-01

### Added

- Optional host-owned contact-label resolution for Telegram approval cards (`approved_send/contacts.py`). Labels are display-only (never supplied by the model, never part of the canonical envelope digest, grant, or transport request).
- `APPROVED_SEND_CONTACTS_FILE`: read-only lookup against an owner-owned JSON file mapping normalized E.164 numbers or lowercase emails to display labels (refuses symlinks, enforces ownership and a 256 KB cap, sanitizes/truncates labels and strips Unicode control and bidi-override characters).
- `APPROVED_SEND_CONTACT_COMMAND`: optional host-side read-only lookup executable (absolute regular executable, no symlinks, no shell, `PATH`/`HOME`/`LANG` only, bounded 64 KB stdout, configurable `APPROVED_SEND_CONTACT_TIMEOUT_S` defaulting to 2.0s with process-group `SIGKILL`).
- Fail-safe card formatting when resolution is active: `<label> (<recipient>)` on match, `<recipient> (not in contacts)` on miss, `<recipient> (contact lookup unavailable)` on resolver error/timeout; 100% unchanged card output when neither resolver is configured. Card length probes account for rendered contact labels.
- Owner-only local CLI (`python -m approved_send.contacts_cli add|remove|list`) to manage `APPROVED_SEND_CONTACTS_FILE` with `0600` atomic writes (never exposed as an LLM tool).
- Example macOS Apple Contacts resolver (`examples/contacts/apple_contacts.py`).

## [0.1.0] - 2026-12-01

### Added

- Hermes plugin `approved-send` (manifest v2) with three tools: `approved_send_message`, `approved_send_email` and `approved_send_status`.
- Session gate: tools work only for the configured owner in their private Telegram chat with the bot, and never in scheduled runs.
- Telegram approval card with Send and Cancel buttons. Message cards show service, recipient handle, account and the exact body. Email cards show From, To, Cc, Bcc, Subject and the exact body. The body is visible by default.
- Opt-in body shielding, per draft (`shield_body: true`) or for every card (`APPROVED_SEND_SHIELD_BODY=true`): recipient, service and subject stay visible and the body sits behind a labelled tap-to-reveal spoiler. Shielding changes the card only, never the approved envelope.
- Exact envelope digest bound to the draft at creation and checked again at the tap and in the executor.
- One-use, in-process grant minted on the Send tap and burned before the transport runs (`GrantAuthority`), with a documented seam for a separate executor process.
- SQLite store (WAL, 0600 files in a 0700 directory) with guarded single-row state transitions and a receipt per transport attempt. Bodies are scrubbed after a terminal verdict; receipts keep digests only.
- Honest verdicts `sent`, `not_sent` and `unknown`, posted as a reply to the card. An `unknown` attempt is never retried.
- Revisions: a new draft to the same conversation supersedes the pending one and kills its card; `revises` covers a recipient change.
- Startup reconciliation and a sweeper for expired cards, unclaimed approvals and cards that still need their final text. A process that died mid-attempt is recorded as `unknown`.
- Transports: `outbox` (local JSONL file, default), `command` (one absolute executable, JSON on stdin, one JSON verdict line on stdout, no shell) and `smtp` (stdlib `smtplib`).
- Example command transports: `examples/transports/echo_send.py` and `examples/transports/imsg_send.py` (macOS Messages via `imsg rpc --json`).
- `scripts/demo.py`, an offline end-to-end run with a fake Telegram bot that prints the transcript used in the README (`--write` refreshes it).
- Offline pytest suite and GitHub Actions CI on Python 3.12 and 3.14, Ubuntu and macOS.

[0.2.1]: https://github.com/futuredescriber/hermes-approved-send/compare/v0.2.0...v0.2.1
[0.2.0]: https://github.com/futuredescriber/hermes-approved-send/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/futuredescriber/hermes-approved-send/releases/tag/v0.1.0
