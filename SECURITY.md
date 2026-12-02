# Security Policy

## Trust model

`hermes-approved-send` enforces a **model-vs-host boundary** for outbound messaging:

- **What the model cannot do (even under prompt injection):** forge or pass an approval or grant, swap a recipient or body after a card is posted, pick the email `From` address, run tools from a group chat / foreign user / cron session, invoke a shell through the command transport, or retry an `unknown` send.
- **How the host enforces it:** every tool call checks Hermes' per-message session context; every Send tap verifies the owner, private chat, live card message id, expiry, and exact SHA-256 envelope digest before minting a one-use 256-bit in-memory grant; the executor re-validates digests and burns the grant before calling a transport; every SQLite state transition is a single-row guarded `UPDATE` inside `BEGIN IMMEDIATE`; terminal drafts scrub their bodies to `{"scrubbed":true}`.
- **Credentials & profile isolation:** declared env settings and secrets (such as `APPROVED_SEND_SMTP_PASSWORD`) are read via Hermes' `agent.secret_scope.get_secret` when running inside Hermes, never from raw files, and are excluded from logs, cards, and `repr()`.

## Known boundaries (out of scope)

- **In-process authority:** `GrantAuthority` runs inside the Hermes gateway process. It keeps grants unreachable from the model and tool results, but does not isolate against arbitrary code already executing inside the same Python process. Deployments that need OS-process isolation can move the executor and `GrantAuthority` into a separate process behind the `mint` / `consume` seam.
- **Telegram transport & shielding:** review card text passes through Telegram's Bot API. Opt-in spoiler shielding (`shield_body: true` / `APPROVED_SEND_SHIELD_BODY=true`) is on-screen concealment, not encryption.

## Reporting a vulnerability

Please **do not** open a public GitHub issue for security vulnerabilities. Report them privately via [GitHub Private Vulnerability Reporting](https://github.com/futuredescriber/hermes-approved-send/security/advisories/new) with reproduction steps and impact. You can expect an initial response within 7 days.
