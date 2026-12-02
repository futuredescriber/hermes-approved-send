"""Host-owned contact-label resolution, card rendering, end-to-end flow, and owner CLI."""
import json
import os
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

import approved_send
from approved_send import cards, contacts_cli, digests
from approved_send.config import Config
from approved_send.contacts import (MAX_FILE_BYTES, MAX_LABEL_CHARS, OUTPUT_LIMIT, CommandContactResolver,
                                    ContactResolution, ContactResolver, FileContactResolver, sanitize_label)
from fakes import FROM, HANDLE, HANDLE2, OWNER, TARGET, TARGET2, Harness


def _script(dirpath: Path, name: str, body: str) -> Path:
    path = dirpath / name
    path.write_text(f"#!{sys.executable}\nimport json, os, sys, time\n{body}\n")
    path.chmod(0o700)
    return path


def _harness(short_dir: Path, **cfg_overrides) -> Harness:
    return Harness(short_dir, **cfg_overrides)


def test_config_reads_contact_settings_through_env_and_validates_timeout(short_dir):
    cfg = Config.from_env({
        "HOME": str(short_dir),
        "APPROVED_SEND_CONTACTS_FILE": str(short_dir / "contacts.json"),
        "APPROVED_SEND_CONTACT_COMMAND": str(short_dir / "lookup.py"),
        "APPROVED_SEND_CONTACT_TIMEOUT_S": "3.5",
    })
    assert cfg.contacts_file == str(short_dir / "contacts.json")
    assert cfg.contact_command == str(short_dir / "lookup.py")
    assert cfg.contact_timeout_s == 3.5
    with pytest.raises(ValueError):
        Config.from_env({"HOME": str(short_dir), "APPROVED_SEND_CONTACT_TIMEOUT_S": "0"})


# -- sanitization ---------------------------------------------------------------------------
def test_sanitize_label_strips_controls_bidi_and_truncates():
    assert sanitize_label("  Alex\n\r\tRivera\u202e\x00  ") == "Alex Rivera"
    assert sanitize_label("\n\t\u202e") is None
    assert sanitize_label(123) is None
    long_label = sanitize_label("A" * (MAX_LABEL_CHARS + 25))
    assert long_label is not None and len(long_label) == MAX_LABEL_CHARS


# -- file resolver --------------------------------------------------------------------------
def test_file_resolver_matches_phone_email_and_gmail_dots(short_dir):
    gmail = digests.GMAIL_DOMAINS[0]
    path = short_dir / "contacts.json"
    path.write_text(json.dumps({
        "+15550101000": "Alex Rivera",
        "alex@example.com".upper(): "Alex Mail",
        f"a.lex@{gmail}": "Alex Dot",
        "+15550109999": "\n\t\x00",
    }))
    resolver = FileContactResolver(path)
    assert resolver.resolve("message", "+15550101000") == ContactResolution("matched", "Alex Rivera")
    assert resolver.resolve("message", "+15550102000") == ContactResolution("unmatched")
    assert resolver.resolve("message", "+15550109999") == ContactResolution("unmatched")
    assert resolver.resolve("email", "alex@example.com") == ContactResolution("matched", "Alex Mail")
    assert resolver.resolve("email", f"alex@{gmail}") == ContactResolution("matched", "Alex Dot")
    assert resolver.resolve("email", "nobody@example.com") == ContactResolution("unmatched")


def test_file_resolver_rejects_symlinks_oversized_and_malformed(short_dir):
    target = short_dir / "real.json"
    target.write_text(json.dumps({"+15550101000": "Alex Rivera"}))
    link = short_dir / "link.json"
    link.symlink_to(target)
    assert FileContactResolver(link).resolve("message", "+15550101000") == ContactResolution("unavailable")

    huge = short_dir / "huge.json"
    huge.write_text('{"+15550101000": "' + ("x" * (MAX_FILE_BYTES + 100)) + '"}')
    assert FileContactResolver(huge).resolve("message", "+15550101000") == ContactResolution("unavailable")

    bad_json = short_dir / "bad.json"
    bad_json.write_text("{not json")
    assert FileContactResolver(bad_json).resolve("message", "+15550101000") == ContactResolution("unavailable")

    not_dict = short_dir / "list.json"
    not_dict.write_text('["Alex"]')
    assert FileContactResolver(not_dict).resolve("message", "+15550101000") == ContactResolution("unavailable")

    assert FileContactResolver(short_dir / "missing.json").resolve("message", "+15550101000") == ContactResolution(
        "unavailable")


# -- command resolver -----------------------------------------------------------------------
def test_command_resolver_protocol_and_reduced_env(short_dir, monkeypatch):
    monkeypatch.setenv("APPROVED_SEND_SMTP_PASSWORD", "hunter2")
    monkeypatch.setenv("IMSG_PATH", "/opt/example/imsg")
    seen_req = short_dir / "req.json"
    seen_env = short_dir / "env.json"
    script = _script(
        short_dir, "lookup.py",
        f"req = json.loads(sys.stdin.read())\n"
        f"open({str(seen_req)!r}, 'w').write(json.dumps(req))\n"
        f"open({str(seen_env)!r}, 'w').write(json.dumps(sorted(os.environ)))\n"
        "label = 'Alex Rivera' if req['recipient'] == '+15550101000' else None\n"
        "print(json.dumps({'label': label}))",
    )
    resolver = CommandContactResolver(script, timeout_s=5.0)
    assert resolver.resolve("message", "+15550101000") == ContactResolution("matched", "Alex Rivera")
    assert json.loads(seen_req.read_text()) == {"channel": "message", "recipient": "+15550101000"}
    env_names = set(json.loads(seen_env.read_text()))
    assert "APPROVED_SEND_SMTP_PASSWORD" not in env_names and "IMSG_PATH" not in env_names
    assert env_names <= {"PATH", "HOME", "LANG", "__CF_USER_TEXT_ENCODING", "LC_CTYPE"}

    assert resolver.resolve("email", "unknown@example.com".upper()) == ContactResolution("unmatched")
    assert json.loads(seen_req.read_text()) == {"channel": "email", "recipient": "unknown@example.com"}


@pytest.mark.parametrize("body,expected", [
    ("print(json.dumps({'label': None}))", ContactResolution("unmatched")),
    ("print(json.dumps({'label': ''}))", ContactResolution("unmatched")),
    ("print(json.dumps({'label': '  \\n\\t  '}))", ContactResolution("unmatched")),
    ("print('{not json')", ContactResolution("unavailable")),
    ("print(json.dumps({'name': 'wrong key'}))", ContactResolution("unavailable")),
    ("print(json.dumps({'label': 42}))", ContactResolution("unavailable")),
    ("print(json.dumps({'label': 'Alex'})); sys.exit(1)", ContactResolution("unavailable")),
    (f"sys.stdout.write('x' * ({OUTPUT_LIMIT} + 1024)); print(json.dumps({{'label': 'Alex'}}))",
     ContactResolution("unavailable")),
])
def test_command_resolver_output_and_error_handling(short_dir, body, expected):
    script = _script(short_dir, "cmd.py", body)
    assert CommandContactResolver(script, timeout_s=5.0).resolve("message", "+15550101000") == expected


def test_command_resolver_timeout_kills_process_group(short_dir):
    marker = short_dir / "grandchild-alive"
    child = _script(short_dir, "child.py", f"time.sleep(2.5)\nopen({str(marker)!r}, 'w').write('x')")
    script = _script(short_dir, "hang.py", f"import subprocess\nsubprocess.Popen([{str(child)!r}])\ntime.sleep(30)")
    started = time.time()
    res = CommandContactResolver(script, timeout_s=0.4).resolve("message", "+15550101000")
    assert res == ContactResolution("unavailable") and time.time() - started < 5
    time.sleep(3.0)
    assert not marker.exists()


def test_command_resolver_rejects_symlinks_relative_and_non_exec(short_dir):
    real = _script(short_dir, "real.py", "print(json.dumps({'label': 'Alex'}))")
    link = short_dir / "link.py"
    link.symlink_to(real)
    plain = short_dir / "plain.py"
    plain.write_text("print('{}')")
    plain.chmod(0o600)
    for bad in ("relative.py", str(short_dir / "missing.py"), str(plain), str(link), str(short_dir)):
        assert CommandContactResolver(bad).resolve("message", "+15550101000") == ContactResolution("unavailable")


# -- composite precedence -------------------------------------------------------------------
def test_composite_precedence_file_then_command_and_fail_safe(short_dir):
    calls = short_dir / "calls"
    contacts_file = short_dir / "contacts.json"
    contacts_file.write_text(json.dumps({"+15550101000": "From File"}))
    cmd = _script(
        short_dir, "fb.py",
        f"open({str(calls)!r}, 'a').write('x')\n"
        "req = json.loads(sys.stdin.read())\n"
        "print(json.dumps({'label': 'From Cmd' if req['recipient'] == '+15550102000' else None}))",
    )
    resolver = ContactResolver(str(contacts_file), str(cmd), timeout_s=5.0)
    assert resolver.active is True
    assert resolver.resolve("message", "+15550101000") == ContactResolution("matched", "From File")
    assert not calls.exists()  # file hit did not invoke command
    assert resolver.resolve("message", "+15550102000") == ContactResolution("matched", "From Cmd")
    assert resolver.resolve("message", "+15550103000") == ContactResolution("unmatched")

    # Broken file + command miss -> unavailable (never silently claims "not in contacts")
    broken = ContactResolver(str(short_dir / "missing.json"), str(cmd), timeout_s=5.0)
    assert broken.resolve("message", "+15550102000") == ContactResolution("matched", "From Cmd")
    assert broken.resolve("message", "+15550103000") == ContactResolution("unavailable")


# -- card rendering & HTML escaping ---------------------------------------------------------
def test_card_rendering_unchanged_when_unconfigured_and_escapes_labels():
    msg_env = {"v": 1, "channel": "imessage", "account": "default", "target": TARGET, "service": "imessage",
               "handle": HANDLE, "body": "Hi"}
    baseline = cards.render_card(msg_env, revision=1, expires_at_ms=600_000, now_ms=0)
    assert cards.render_card(msg_env, revision=1, expires_at_ms=600_000, now_ms=0, contacts=None) == baseline
    assert "not in contacts" not in baseline and "contact lookup unavailable" not in baseline

    matched = cards.render_card(msg_env, revision=1, expires_at_ms=600_000, now_ms=0,
                                contacts={HANDLE: ContactResolution("matched", "<b>Alex & Co</b>")})
    assert f"To: &lt;b&gt;Alex &amp; Co&lt;/b&gt; (<code>{HANDLE}</code>)" in matched

    unmatched = cards.render_card(msg_env, revision=1, expires_at_ms=600_000, now_ms=0,
                                  contacts={HANDLE: ContactResolution("unmatched")})
    assert f"To: <code>{HANDLE}</code> (not in contacts)" in unmatched

    unavailable = cards.render_card(msg_env, revision=1, expires_at_ms=600_000, now_ms=0,
                                    contacts={HANDLE: ContactResolution("unavailable")})
    assert f"To: <code>{HANDLE}</code> (contact lookup unavailable)" in unavailable


# -- end-to-end flow ------------------------------------------------------------------------
def test_model_cannot_supply_recipient_name_or_contact_label(h):
    for extra in ({"recipient_name": "Mom"}, {"contact_label": "Alex"}):
        assert h.message(**extra)["status"] == "refused"
        assert h.email(**extra)["status"] == "refused"
    assert h.bot.sent == []


def test_e2e_contact_labels_are_display_only_and_preserve_envelope_digest(short_dir):
    contacts_file = short_dir / "contacts.json"
    contacts_file.write_text(json.dumps({HANDLE: "Alex Rivera", "pat@example.com": "Pat Rivera"}))

    plain_h = _harness(short_dir / "plain")
    labeled_h = _harness(short_dir / "labeled", contacts_file=str(contacts_file))
    try:
        r_plain = plain_h.message(target=TARGET, message="See you at 6")
        r_labeled = labeled_h.message(target=TARGET, message="See you at 6")
        assert plain_h.draft(r_plain["draft_id"])["envelope_digest"] == labeled_h.draft(
            r_labeled["draft_id"])["envelope_digest"]

        card = labeled_h.bot.card(r_labeled["draft_id"])
        assert f"To: Alex Rivera (<code>{HANDLE}</code>)" in card["text"]

        labeled_h.tap(r_labeled["draft_id"])
        [req] = labeled_h.message_transport.requests
        assert "Alex Rivera" not in json.dumps(req) and req["handle"] == HANDLE
        assert f"To: Alex Rivera (<code>{HANDLE}</code>)" in labeled_h.bot.last_edit(card["message_id"])["text"]

        # Unmatched recipient flagged clearly
        r_unknown = labeled_h.message(target=TARGET2, message="Hello")
        assert f"To: <code>{HANDLE2}</code> (not in contacts)" in labeled_h.bot.card(r_unknown["draft_id"])["text"]

        # Email with matched To and unmatched Cc
        r_email = labeled_h.email(to="pat@example.com", cc="stranger@example.test", subject="Hi", body="Body")
        email_text = labeled_h.bot.card(r_email["draft_id"])["text"]
        assert "<b>To:</b> Pat Rivera (pat@example.com)" in email_text
        assert "<b>Cc:</b> stranger@example.test (not in contacts)" in email_text
    finally:
        plain_h.close()
        labeled_h.close()


def test_e2e_resolver_failure_fails_safe_without_blocking_draft(short_dir):
    broken_cmd = _script(short_dir, "boom.py", "print('secret traceback info', file=sys.stderr); sys.exit(2)")
    h = _harness(short_dir, contact_command=str(broken_cmd), contact_timeout_s=2.0)
    try:
        res = h.message(target=TARGET, message="Still works")
        assert res["status"] == "awaiting_owner"
        card_text = h.bot.card(res["draft_id"])["text"]
        assert f"To: <code>{HANDLE}</code> (contact lookup unavailable)" in card_text
        assert "secret traceback" not in card_text
        h.tap(res["draft_id"])
        assert h.draft(res["draft_id"])["state"] == "sent"
    finally:
        h.close()


def test_card_length_probe_includes_rendered_contact_label(short_dir):
    long_label = "L" * MAX_LABEL_CHARS
    contacts_file = short_dir / "contacts.json"
    contacts_file.write_text(json.dumps({HANDLE: long_label}))

    plain_h = _harness(short_dir / "plain", max_body_chars=5000)
    labeled_h = _harness(short_dir / "labeled", max_body_chars=5000, contacts_file=str(contacts_file))
    try:
        # Pick a body that fits cleanly without a contact label, but exceeds 4096 once the 80-char label is added.
        probe_env = {"v": 1, "channel": "imessage", "account": "default", "target": TARGET,
                     "service": "imessage", "handle": HANDLE, "body": "x"}
        overhead = cards.visible_length(cards.render_card(probe_env, revision=99, expires_at_ms=600_000, now_ms=0)) - 1
        body = "x" * (cards.TELEGRAM_TEXT_LIMIT - overhead - 10)
        assert plain_h.message(target=TARGET, message=body)["status"] == "awaiting_owner"
        refused = labeled_h.message(target=TARGET, message=body)
        assert refused["status"] == "refused" and "too long" in refused["error"]
    finally:
        plain_h.close()
        labeled_h.close()


def test_register_does_not_touch_contact_sources(monkeypatch, short_dir):
    marker = short_dir / "ran"
    cmd = _script(short_dir, "should_not_run.py", f"open({str(marker)!r}, 'w').write('x'); print('{{\"label\":null}}')")
    monkeypatch.setenv("APPROVED_SEND_HOME", str(short_dir / "home"))
    monkeypatch.setenv("APPROVED_SEND_OWNER_TELEGRAM_ID", OWNER)
    monkeypatch.setenv("APPROVED_SEND_CONTACTS_FILE", str(short_dir / "missing.json"))
    monkeypatch.setenv("APPROVED_SEND_CONTACT_COMMAND", str(cmd))

    class Ctx:
        tools = []
        def register_tool(self, name, *a, **k): self.tools.append(name)
        def register_platform_handler(self, *a, **k): pass

    ctx = Ctx()
    approved_send.register(ctx)
    assert not marker.exists() and not (short_dir / "home").exists()
    assert set(ctx.tools) == {"approved_send_message", "approved_send_email", "approved_send_status"}


# -- owner CLI ------------------------------------------------------------------------------
def test_contacts_cli_add_list_remove_and_hardening(short_dir, capsys):
    path = short_dir / "priv" / "contacts.json"
    assert contacts_cli.main(["--file", str(path), "add", "+15550101000", "  Alex\nRivera  "]) == 0
    assert contacts_cli.main(["--file", str(path), "add", "alex@example.com".upper(), "Alex Mail"]) == 0
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(path.parent).st_mode) == 0o700
    assert json.loads(path.read_text()) == {"+15550101000": "Alex Rivera", "alex@example.com": "Alex Mail"}

    capsys.readouterr()
    assert contacts_cli.main(["--file", str(path), "list"]) == 0
    out = capsys.readouterr().out
    assert "+15550101000\tAlex Rivera" in out and "alex@example.com\tAlex Mail" in out

    assert contacts_cli.main(["--file", str(path), "remove", "+15550101000"]) == 0
    assert contacts_cli.main(["--file", str(path), "remove", "+15550101000"]) == 1  # already gone
    assert json.loads(path.read_text()) == {"alex@example.com": "Alex Mail"}

    # Invalid inputs and symlinks refused
    assert contacts_cli.main(["--file", str(path), "add", "not-a-phone", "Bad"]) == 1
    assert contacts_cli.main(["--file", str(path), "add", "+15550101000", "\n\t"]) == 1
    link = short_dir / "link.json"
    link.symlink_to(path)
    assert contacts_cli.main(["--file", str(link), "add", "+15550101000", "Alex"]) == 1


# -- regression tests: single file load, command cap/budget, foreign-country phone matching -
def test_resolve_envelope_loads_contacts_file_once_for_multi_recipient_email(short_dir, monkeypatch):
    path = short_dir / "contacts.json"
    path.write_text(json.dumps({
        "a@example.com": "Person A",
        "b@example.com": "Person B",
        "c@example.com": "Person C",
    }))
    resolver = ContactResolver(contacts_file=str(path))
    loads = 0
    orig_load = resolver._file._load

    def counted_load():
        nonlocal loads
        loads += 1
        return orig_load()

    monkeypatch.setattr(resolver._file, "_load", counted_load)
    envelope = {
        "channel": "email",
        "to": ["a@example.com", "b@example.com"],
        "cc": ["c@example.com", "a@example.com"],
        "bcc": ["d@example.com"],
    }
    res = resolver.resolve_envelope(envelope)
    assert loads == 1
    assert res["a@example.com"] == ContactResolution("matched", "Person A")
    assert res["b@example.com"] == ContactResolution("matched", "Person B")
    assert res["c@example.com"] == ContactResolution("matched", "Person C")
    assert res["d@example.com"] == ContactResolution("unmatched")


def test_resolve_envelope_enforces_command_lookup_cap_and_total_budget(short_dir):
    counter = short_dir / "calls"
    fast_cmd = _script(
        short_dir, "fast.py",
        f"open({str(counter)!r}, 'a').write('x')\n"
        "req = json.loads(sys.stdin.read())\n"
        "print(json.dumps({'label': 'Label ' + req['recipient'].split('@')[0]}))",
    )
    envelope = {
        "channel": "email",
        "to": ["r1@example.com", "r2@example.com", "r3@example.com", "r4@example.com"],
        "cc": [],
        "bcc": [],
    }
    capped = ContactResolver(contact_command=str(fast_cmd), max_command_lookups=2, envelope_budget_s=5.0)
    res = capped.resolve_envelope(envelope)
    assert len(counter.read_text()) == 2
    assert res["r1@example.com"] == ContactResolution("matched", "Label r1")
    assert res["r2@example.com"] == ContactResolution("matched", "Label r2")
    assert res["r3@example.com"] == ContactResolution("unavailable")
    assert res["r4@example.com"] == ContactResolution("unavailable")

    slow_counter = short_dir / "slow_calls"
    slow_cmd = _script(
        short_dir, "slow.py",
        f"with open({str(slow_counter)!r}, 'a') as f: f.write('x'); f.flush()\n"
        "req = json.loads(sys.stdin.read())\n"
        "time.sleep(0.6)\n"
        "print(json.dumps({'label': 'Slow ' + req['recipient'].split('@')[0]}))",
    )
    budgeted = ContactResolver(contact_command=str(slow_cmd), timeout_s=2.0, max_command_lookups=10,
                               envelope_budget_s=0.8)
    started = time.monotonic()
    res_budget = budgeted.resolve_envelope(envelope)
    elapsed = time.monotonic() - started
    assert elapsed < 2.5
    slow_runs = len(slow_counter.read_text()) if slow_counter.exists() else 0
    assert slow_runs <= 2
    assert res_budget["r4@example.com"] == ContactResolution("unavailable")


def test_apple_contacts_phone_matching_blocks_foreign_country_spoofing():
    repo = Path(__file__).resolve().parents[1]
    script_src = (repo / "examples" / "contacts" / "apple_contacts.py").read_text(encoding="utf-8")
    ns: dict = {}
    exec(compile(script_src, "apple_contacts.py", "exec"), ns)
    jxa = ns["JXA_SCRIPT"]
    helpers = jxa.split("function run(argv)")[0]

    cases = [
        ("+1 (555) 123-4567", "445551234567", False),  # foreign-country spoof must NOT match
        ("1 (555) 123-4567", "445551234567", False),   # 11-digit NANP must NOT match +44
        ("+44 555 123 4567", "15551234567", False),    # +44 must NOT match +1
        ("(555) 123-4567", "445551234567", False),     # local 10-digit must NOT match non-NANP +44
        ("+1 (555) 123-4567", "15551234567", True),    # exact E.164 NANP match
        ("+44 555 123 4567", "445551234567", True),    # exact E.164 international match
        ("(555) 123-4567", "15551234567", True),       # local NANP without country code matches +1
    ]
    js_runner = (
        helpers
        + f"\nvar cases = {json.dumps(cases)};\n"
        + "var out = cases.map(function(c) { return phoneMatches(c[0], c[1]) === c[2]; });\n"
    )

    if Path("/usr/bin/osascript").exists():
        proc = subprocess.run(
            ["/usr/bin/osascript", "-l", "JavaScript", "-e", js_runner + "JSON.stringify(out);"],
            capture_output=True, text=True, timeout=5, check=True,
        )
        results = json.loads(proc.stdout.strip())
    elif shutil.which("node"):
        proc = subprocess.run(
            ["node", "-e", js_runner + "console.log(JSON.stringify(out));"],
            capture_output=True, text=True, timeout=5, check=True,
        )
        results = json.loads(proc.stdout.strip())
    else:
        pytest.skip("neither osascript nor node available to execute JS phoneMatches")
    assert results == [True] * len(cases)
