#!/usr/bin/env python3
"""Offline end-to-end demo of approved-send.

Runs the real core, store, grant authority and executor against a fake Telegram bot (the
test doubles in tests/fakes.py) inside a temporary directory. Nothing reaches Telegram,
Messages or a mail server. The transcript shows what the agent calls, what the owner sees
and taps, and what the plugin records.

    python scripts/demo.py            # print the transcript
    python scripts/demo.py --write    # also refresh docs/demo-transcript.md and the README block

Draft ids, attempt ids and clock times differ on every run. Clock times are shown in UTC.
"""
from __future__ import annotations

import argparse
import html
import io
import json
import os
import re
import shutil
import sys
import tempfile
import time
from contextlib import contextmanager, redirect_stdout
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
for _path in (REPO, REPO / "tests"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from fakes import STRANGER, TARGET, TARGET2, Harness, install_fake_telegram  # noqa: E402

from approved_send.transports import OutboxTransport, Verdict  # noqa: E402

DOC = REPO / "docs" / "demo-transcript.md"
README = REPO / "README.md"
START, END = "<!-- demo:start -->", "<!-- demo:end -->"
DOC_HEADER = ("# Demo transcript\n\n"
              "Output of `python scripts/demo.py` (offline: a fake Telegram bot, a temporary directory, the outbox\n"
              "transport and two scripted transports that stand in for a failing sender). Draft ids, attempt ids and\n"
              "clock times differ on every run; clock times are shown in UTC. Refresh this file with\n"
              "`python scripts/demo.py --write`.\n\n")
DRAFT_KEYS = ("status", "error", "draft_id", "revision", "body_shielded")
STATUS_KEYS = ("status", "verdict", "reason", "guidance")


class ScriptedTransport:
    """Always answers with one prepared verdict; stands in for a sender that fails."""

    def __init__(self, verdict: Verdict, name: str = "scripted"):
        self.verdict = verdict
        self.name = name
        self.calls = 0

    def send(self, request: dict, timeout_s: float) -> Verdict:
        self.calls += 1
        return self.verdict


def plain(markup: str) -> str:
    """Roughly what Telegram shows for a card: spoilers covered, quotes barred, tags dropped."""
    text = re.sub(r"<tg-spoiler>.*?</tg-spoiler>", "▒▒▒▒▒▒▒▒▒▒▒▒ (hidden until tapped)", markup, flags=re.S)
    text = re.sub(r"<blockquote>(.*?)</blockquote>",
                  lambda match: "\n".join(f"▎ {line}" for line in match.group(1).split("\n")), text, flags=re.S)
    return html.unescape(re.sub(r"<[^>]+>", "", text))


def frame(title: str, text: str) -> None:
    print(f"  ┌ {title}")
    for line in text.split("\n"):
        print(f"  │ {line}".rstrip())
    print("  └")


def scene(number: int, title: str) -> None:
    print(f"\n=== {number}. {title} ===")


def call(h: Harness, tool: str, **args) -> dict:
    """One tool call by the agent, printed with the part of the result that matters here."""
    result = getattr(h.core, f"tool_{tool}")(args)
    keys = STATUS_KEYS if tool == "status" else DRAFT_KEYS
    print(f"agent  → approved_send_{tool}({json.dumps(args, ensure_ascii=False)})")
    print(f"plugin → {json.dumps({k: result[k] for k in keys if k in result}, ensure_ascii=False)}")
    return result


def show_card(h: Harness, draft_id: str) -> dict:
    card = h.bot.card(draft_id)
    buttons = "   ".join(f"[ {label} ]" for label, _ in card["buttons"])
    frame("Telegram card in the owner's private chat", f"{plain(card['text'])}\n\n{buttons}")
    return card


def tap(h: Harness, card: dict, draft_id: str, label: str, who: str = "owner", show: bool = True, **kwargs) -> None:
    query = h.tap(draft_id, action="c" if label == "Cancel" else "s", **kwargs)
    print(f"{who:<6} → taps {label}")
    print(f"toast  : {query.answers[-1]['text']}")
    if not show:
        return
    edit = h.bot.last_edit(card["message_id"])
    if edit:
        frame("the card after the tap", plain(edit["text"]))
    for reply in h.bot.replies_to(card["message_id"]):
        frame("reply to the card", plain(reply["text"]))


def run() -> None:
    install_fake_telegram()
    root = Path(tempfile.mkdtemp(prefix="apsd-demo"))
    os.chmod(root, 0o700)
    h = Harness(root)
    try:
        transports = h.core.transports()  # the mapping the executor reads on every send

        scene(1, "Draft, review, Send: sent (body visible by default)")
        transports["message"] = OutboxTransport(h.core.cfg.outbox_path)
        res = call(h, "message", target=TARGET, message="Running 10 minutes late, start without me.")
        card = show_card(h, res["draft_id"])
        tap(h, card, res["draft_id"], "Send")
        print(f"outbox : {h.core.cfg.outbox_path.read_text(encoding='utf-8').strip()}")
        call(h, "status", draft_id=res["draft_id"])

        scene(2, "Shielded draft (opt-in for this one message), then Cancel: not_sent")
        res = call(h, "message", target=TARGET2, shield_body=True,
                   message="The surprise dinner is booked for Friday at 7. Keep it quiet.")
        card = show_card(h, res["draft_id"])
        tap(h, card, res["draft_id"], "Cancel")
        call(h, "status", draft_id=res["draft_id"])

        scene(3, "Email whose transport fails before anything is transmitted: not_sent")
        transports["email"] = ScriptedTransport(Verdict("not_sent", "smtp_connect_failed"))
        res = call(h, "email", to="Pat Example <pat@example.com>", subject="Thursday works",
                   body="Hi Pat,\n\nThursday at 2 works for me.\n\nThanks")
        card = show_card(h, res["draft_id"])
        tap(h, card, res["draft_id"], "Send")
        call(h, "status", draft_id=res["draft_id"])

        scene(4, "Transport cannot confirm delivery: unknown, and never retried")
        unsure = ScriptedTransport(Verdict("unknown", "command_no_verdict"))
        transports["message"] = unsure
        res = call(h, "message", target=TARGET2, message="Can you send me the invoice today?")
        card = show_card(h, res["draft_id"])
        tap(h, card, res["draft_id"], "Send")
        tap(h, card, res["draft_id"], "Send", show=False)  # a second tap on the decided card
        print(f"transport calls for this draft: {unsure.calls}")
        call(h, "status", draft_id=res["draft_id"])

        scene(5, "What the model and other people cannot do")
        call(h, "message", target=TARGET, message="hi", approved=True)
        h.session.update(chat_type="group", chat_id="-100123")
        call(h, "message", target=TARGET, message="hi from a group chat")
        h.session.update(chat_type="dm", chat_id=h.core.cfg.owner_id)
        res = call(h, "message", target=TARGET, message="Lunch tomorrow?")
        card = show_card(h, res["draft_id"])
        tap(h, card, res["draft_id"], "Send", who="other", show=False, user=STRANGER, chat=STRANGER)
        tap(h, card, res["draft_id"], "Cancel")
    finally:
        h.close()
        shutil.rmtree(root, ignore_errors=True)


@contextmanager
def utc_clock():
    """Cards print local clock times. The demo shows them in UTC, so a saved transcript does not
    record the timezone of the machine that produced it. The previous setting is restored."""
    tzset = getattr(time, "tzset", lambda: None)  # not available on Windows: times stay local there
    previous = os.environ.get("TZ")
    os.environ["TZ"] = "UTC"
    tzset()
    try:
        yield
    finally:
        if previous is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = previous
        tzset()


def transcript() -> str:
    buffer = io.StringIO()
    with utc_clock(), redirect_stdout(buffer):
        run()
    return buffer.getvalue().strip("\n") + "\n"


def write(text: str) -> None:
    """Refresh docs/demo-transcript.md and the marked block in README.md from a real run."""
    block = f"```text\n{text.rstrip()}\n```"
    DOC.write_text(f"{DOC_HEADER}{block}\n", encoding="utf-8")
    source = README.read_text(encoding="utf-8")
    if START not in source or END not in source:
        raise SystemExit("README.md has no demo markers; docs/demo-transcript.md was refreshed")
    head, _, rest = source.partition(START)
    tail = rest.partition(END)[2]
    README.write_text(f"{head}{START}\n{block}\n{END}{tail}", encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Offline end-to-end demo of approved-send.")
    parser.add_argument("--write", action="store_true",
                        help="also refresh docs/demo-transcript.md and the demo block in README.md")
    options = parser.parse_args(argv)
    text = transcript()
    sys.stdout.write(text)
    if options.write:
        write(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
