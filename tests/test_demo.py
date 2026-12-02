"""The offline demo is part of the documentation, so the suite runs it."""
import importlib.util
import os
import re
import time
from datetime import datetime, timedelta
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
VISIBLE_BODY = "Running 10 minutes late, start without me."
SHIELDED_BODY = "Keep it quiet."


def _load_demo():
    spec = importlib.util.spec_from_file_location("approved_send_demo", REPO / "scripts" / "demo.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_demo_runs_offline_and_shows_every_outcome(capsys):
    demo = _load_demo()
    assert demo.main([]) == 0
    out = capsys.readouterr().out
    for needle in ("=== 1.", "=== 5.", "[ Send ]   [ Cancel ]",
                   "MESSAGE TO SEND — SHIELDED, TAP TO REVEAL", "(hidden until tapped)",
                   "Sent — iMessage handed off and confirmed by the transport.",
                   "Cancelled — nothing was sent.",
                   "Not sent — Email: nothing was transmitted.", "could not connect to the mail server",
                   "Unknown — iMessage delivery could not be confirmed.", "Already handled (unknown)",
                   "transport calls for this draft: 1", "The attempt is unresolved; never retry.",
                   "host-owned", "Not authorized. Nothing was sent."):
        assert needle in out, needle
    framed = [line for line in out.splitlines() if line.startswith("  ") and not line.startswith("  ┌")]
    assert any(line.endswith(VISIBLE_BODY) for line in framed)  # the body is on the card by default
    assert not any(SHIELDED_BODY in line for line in framed)  # the shielded body is covered on its card
    assert out.count(SHIELDED_BODY) == 1  # it appears only in the agent's own call line


@pytest.mark.skipif(not hasattr(time, "tzset"), reason="the demo can pin its clock only where tzset exists")
def test_demo_shows_card_times_in_utc_and_restores_the_timezone(monkeypatch, capsys):
    """A saved transcript must not record the timezone of the machine that produced it."""
    monkeypatch.setenv("TZ", "Pacific/Auckland")  # twelve or thirteen hours from UTC
    time.tzset()
    try:
        assert _load_demo().main([]) == 0
        assert os.environ["TZ"] == "Pacific/Auckland"
    finally:
        monkeypatch.undo()
        time.tzset()
    out = capsys.readouterr().out
    sent_at = datetime.fromisoformat(re.search(r'"at": "([^"]+)Z"', out).group(1))
    shown = re.search(r"Expires in: 10 min \(at (\d\d:\d\d)\)", out).group(1)
    assert shown in {(sent_at + timedelta(minutes=m)).strftime("%H:%M") for m in (9, 10, 11)}


def test_demo_card_rendering_covers_spoilers_and_bars_quotes():
    plain = _load_demo().plain
    covered = plain("<b>A</b>\n<tg-spoiler>secret &amp; more</tg-spoiler>")
    assert covered.startswith("A\n") and covered.endswith("(hidden until tapped)") and "secret" not in covered
    quoted = plain("<blockquote>one\ntwo &lt;x&gt;</blockquote>").split("\n")
    assert [line[1:] for line in quoted] == [" one", " two <x>"] and quoted[0][0] == quoted[1][0] != " "


def test_demo_write_refreshes_the_transcript_file_and_the_readme_block(tmp_path, monkeypatch):
    demo = _load_demo()
    doc, readme = tmp_path / "demo-transcript.md", tmp_path / "README.md"
    readme.write_text(f"before\n{demo.START}\nstale\n{demo.END}\nafter\n", encoding="utf-8")
    monkeypatch.setattr(demo, "DOC", doc)
    monkeypatch.setattr(demo, "README", readme)
    demo.write("line one\nline two\n")
    assert doc.read_text(encoding="utf-8").endswith("```text\nline one\nline two\n```\n")
    assert readme.read_text(encoding="utf-8") == (
        f"before\n{demo.START}\n```text\nline one\nline two\n```\n{demo.END}\nafter\n")
