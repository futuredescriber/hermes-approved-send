"""End-to-end: tool call -> card -> owner tap -> grant -> executor -> transport -> receipt -> verdict.

A fake Telegram bot on a stand-in gateway loop, the real core, store, authority and executor,
and recording transports. Nothing reaches Telegram, Messages or a mail server.
"""
import json
import re
import sqlite3
import time

import pytest

import approved_send
from approved_send import cards, digests
from fakes import (FROM, HANDLE, HANDLE2, OWNER, OWNER_SESSION, STRANGER, TARGET, TARGET2, FakeApplication, FakeBot,
                   Harness, LoopThread)


def _sent_bodies(h):
    return [r["body"] for r in h.message_transport.requests]


# -- session gate ---------------------------------------------------------------------------
@pytest.mark.parametrize("session,error", [
    ({}, "private Telegram chat"),
    ({"platform": "cli", "chat_id": "", "chat_type": "", "user_id": "", "cron": ""}, "private Telegram chat"),
    ({"platform": "telegram", "chat_id": "-100123", "chat_type": "group", "user_id": OWNER}, "private Telegram chat"),
    ({"platform": "telegram", "chat_id": STRANGER, "chat_type": "dm", "user_id": STRANGER}, "private Telegram chat"),
    ({"platform": "telegram", "chat_id": OWNER, "chat_type": "dm", "user_id": STRANGER}, "private Telegram chat"),
    ({"platform": "discord", "chat_id": OWNER, "chat_type": "dm", "user_id": OWNER}, "private Telegram chat"),
    ({"platform": "telegram", "chat_id": OWNER, "chat_type": "dm", "user_id": OWNER, "cron": "1"}, "scheduled runs"),
])
def test_tools_refuse_outside_owner_private_telegram(h, session, error):
    h.session = session
    for result in (h.message(), h.email(), h.status(draft_id="d" + "0" * 24)):
        assert result["status"] == "refused" and error in result["error"], result
    assert h.bot.sent == []


def test_private_chat_type_is_accepted_too(h):
    h.session["chat_type"] = "private"
    assert h.message()["status"] == "awaiting_owner"


@pytest.mark.parametrize("extra", [{"grant": "0" * 64}, {"accountId": "other"}, {"envelope": {}},
                                   {"approved": True}])
def test_model_cannot_supply_host_fields(h, extra):
    out = h.message(**extra)
    assert out["status"] == "refused" and "host-owned" in out["error"]
    assert h.email(**{"from": "evil@example.test"})["status"] == "refused"
    assert h.bot.sent == []


@pytest.mark.parametrize("target", ["+15550101000", "Ann", "ann@example.com", "imessage:+15550101000 "])
def test_bad_targets_are_refused_before_any_card(h, target):
    assert h.message(target=target)["status"] == "refused"
    assert h.bot.sent == []


def test_telegram_not_connected_drafts_nothing(short_dir):
    from approved_send.config import Config
    from approved_send.core import MessagesCore
    cfg = Config(owner_id=OWNER, home=short_dir / "home", db_path=short_dir / "home" / "db.sqlite",
                 outbox_path=short_dir / "home" / "o.jsonl")
    core = MessagesCore(cfg, session_reader=lambda: {"platform": "telegram", "chat_id": OWNER, "chat_type": "dm",
                                                     "user_id": OWNER})
    out = core.tool_message({"target": TARGET, "message": "x"})
    assert out["status"] == "error" and "nothing was drafted" in out["error"]


# -- approve once -> sent -------------------------------------------------------------------
def test_approve_once_sends_exactly_once_and_reports(h):
    started = time.time()
    res = h.message()
    assert time.time() - started < 5  # returns while the owner reviews
    assert res["status"] == "awaiting_owner" and re.fullmatch(r"d[0-9a-f]{24}", res["draft_id"])
    assert res["requested_at"].endswith("Z") and res["expires_at"] > res["requested_at"]
    assert res["revision"] == 1 and res["superseded"] == [] and "Never resend" in res["guidance"]
    card = h.bot.card(res["draft_id"])
    assert card["chat_id"] == OWNER and card["parse_mode"] == "HTML"
    assert "<blockquote>Exact body 😀</blockquote>" in card["text"] and HANDLE in card["text"]
    assert "tg-spoiler" not in card["text"] and res["body_shielded"] is False  # visible unless opted in
    assert [b[0] for b in card["buttons"]] == ["Send", "Cancel"]
    assert res["draft_id"] not in card["text"]
    assert h.message_transport.requests == []  # nothing until the owner taps

    q = h.tap(res["draft_id"])
    assert q.answers[0] == {"text": "Sending…", "alert": False}
    [request] = h.message_transport.requests
    assert request["body"] == "Exact body 😀" and request["handle"] == HANDLE and request["service"] == "imessage"
    assert request["account"] == "default" and request["attempt_id"]
    assert h.draft(res["draft_id"])["state"] == "sent"
    edits = [e["text"] for e in h.bot.edits if e["message_id"] == card["message_id"]]
    assert "sending now" in edits[0] and "Sent" in edits[-1]
    assert h.bot.last_edit(card["message_id"])["buttons"] == []
    [verdict] = h.bot.replies_to(card["message_id"])
    assert verdict["text"].startswith("✅ Sent") and request["attempt_id"] in verdict["text"]
    status = h.status(draft_id=res["draft_id"])
    assert status["status"] == "ok" and status["verdict"] == "sent"
    assert status["attempts"][0]["attempt_id"] == request["attempt_id"] and "Exact body" not in json.dumps(status)
    assert h.status(attempt_id=request["attempt_id"])["verdict"] == "sent"


def test_cancel_is_not_sent(h):
    res = h.message()
    q = h.tap(res["draft_id"], action="c")
    assert q.answers[-1]["text"] == "Cancelled. Nothing was sent."
    assert h.draft(res["draft_id"])["state"] == "cancelled" and h.message_transport.requests == []
    assert "Cancelled" in h.bot.last_edit(h.bot.card(res["draft_id"])["message_id"])["text"]
    status = h.status(draft_id=res["draft_id"])
    assert (status["verdict"], status["reason"]) == ("not_sent", "approval_cancelled")


# -- body visibility: visible by default, shielding is opt-in ---------------------------------
def test_body_is_visible_by_default_for_messages_and_email(h):
    for res in (h.message(), h.email()):
        text = h.bot.card(res["draft_id"])["text"]
        assert res["body_shielded"] is False
        assert "<blockquote>Exact" in text and "tg-spoiler" not in text and "SHIELDED" not in text


def test_per_message_shield_hides_the_body_and_sends_the_same_exact_text(h):
    res = h.message(shield_body=True)
    assert res["status"] == "awaiting_owner" and res["body_shielded"] is True
    text = h.bot.card(res["draft_id"])["text"]
    assert "MESSAGE TO SEND — SHIELDED, TAP TO REVEAL" in text
    assert "<tg-spoiler>Exact body 😀</tg-spoiler>" in text and "<blockquote>" not in text
    assert f"To: <code>{HANDLE}</code>" in text and "Service: <code>iMessage</code>" in text
    h.tap(res["draft_id"])
    assert _sent_bodies(h) == ["Exact body 😀"]
    assert h.status(draft_id=res["draft_id"])["verdict"] == "sent"


def test_per_message_shield_on_email_keeps_recipients_and_subject_visible(h):
    res = h.email(shield_body=True)
    assert res["body_shielded"] is True
    text = h.bot.card(res["draft_id"])["text"]
    for needle in (FROM, "Ann Example &lt;ann@example.com&gt;", "Fixture subject",
                   "EMAIL BODY TO SEND — SHIELDED, TAP TO REVEAL", "<tg-spoiler>Exact reviewed body"):
        assert needle in text, needle
    assert "<blockquote>" not in text
    h.tap(res["draft_id"])
    assert [r["body"] for r in h.email_transport.requests] == ["Exact reviewed body\n"]


def test_shield_is_chosen_per_draft_and_a_revision_does_not_inherit_it(h):
    hidden = h.message("version one", shield_body=True)
    shown = h.message("version two")  # the revision did not ask for shielding
    assert (hidden["body_shielded"], shown["body_shielded"]) == (True, False)
    assert "<blockquote>version two</blockquote>" in h.bot.card(shown["draft_id"])["text"]
    explicit = h.message("other", target=TARGET2, shield_body=False)
    assert explicit["body_shielded"] is False


def test_config_shield_covers_every_card_and_cannot_be_switched_off_per_draft(short_dir):
    h = Harness(short_dir, shield_body=True)
    try:
        results = [h.message(), h.message("other", target=TARGET2, shield_body=False), h.email()]
        for res in results:
            text = h.bot.card(res["draft_id"])["text"]
            assert res["body_shielded"] is True
            assert "SHIELDED, TAP TO REVEAL" in text and "<tg-spoiler>" in text and "<blockquote>" not in text
        h.tap(results[0]["draft_id"])
        assert _sent_bodies(h) == ["Exact body 😀"]
    finally:
        h.close()


@pytest.mark.parametrize("setting,shielded", [(None, False), ("false", False), ("true", True)])
def test_the_environment_setting_decides_the_default_card_mode(short_dir, setting, shielded):
    """APPROVED_SEND_SHIELD_BODY, read the way register() reads it, reaches the card for both channels."""
    env = {"APPROVED_SEND_HOME": str(short_dir / "home"), "APPROVED_SEND_OWNER_TELEGRAM_ID": OWNER,
           "APPROVED_SEND_EMAIL_FROM": FROM}
    if setting is not None:
        env["APPROVED_SEND_SHIELD_BODY"] = setting
    core = approved_send.build_core(env)
    core.session_reader = lambda: dict(OWNER_SESSION)
    bot, loop = FakeBot(), LoopThread()
    try:
        loop.call(core.telegram_factory, FakeApplication(bot), None)
        for res in (core.tool_message({"target": TARGET, "message": "Exact body"}),
                    core.tool_email({"to": "ann@example.com", "subject": "Plans", "body": "Exact body"})):
            text = bot.card(res["draft_id"])["text"]
            assert res["status"] == "awaiting_owner" and res["body_shielded"] is shielded
            assert ("<blockquote>Exact body</blockquote>" in text) is (not shielded)
            assert ("<tg-spoiler>Exact body</tg-spoiler>" in text) is shielded
            assert (cards.SHIELD_LABEL in text) is shielded
    finally:
        loop.call(core.shutdown)
        loop.stop()


def test_shield_label_counts_toward_the_one_card_limit(h):
    """A body that only just fits a visible card is refused when shielded, never cut short."""
    label = len(f" — {cards.SHIELD_LABEL}")
    empty = {"account": "default", "service": "imessage", "handle": HANDLE, "body": ""}
    room = cards.TELEGRAM_TEXT_LIMIT - cards.visible_length(
        cards.message_card(empty, revision=99, expires_at_ms=600_000, now_ms=0))
    assert h.message("x" * room)["status"] == "awaiting_owner"  # fills a visible card exactly
    refused = h.message("x" * room, target=TARGET2, shield_body=True)
    assert refused["status"] == "refused" and "too long" in refused["error"]
    fits = h.message("x" * (room - label), target=TARGET2, shield_body=True)
    assert fits["status"] == "awaiting_owner" and fits["body_shielded"] is True
    assert f"<tg-spoiler>{'x' * (room - label)}</tg-spoiler>" in h.bot.card(fits["draft_id"])["text"]
    assert len(h.bot.sent) == 2


@pytest.mark.parametrize("value", ["true", "yes", 1, 0, [], {}])
def test_shield_body_must_be_a_boolean(h, value):
    for out in (h.message(shield_body=value), h.email(shield_body=value)):
        assert out["status"] == "refused" and "shield_body" in out["error"]
    assert h.bot.sent == []


def test_shielding_never_changes_the_approved_envelope(h):
    shown = h.message("same text", target=TARGET)
    digest_shown = h.draft(shown["draft_id"])["envelope_digest"]
    h.tap(shown["draft_id"], action="c")
    hidden = h.message("same text", target=TARGET, shield_body=True)
    assert h.draft(hidden["draft_id"])["envelope_digest"] == digest_shown


# -- revisions ------------------------------------------------------------------------------
def test_a_new_draft_after_a_decided_one_is_not_called_a_revision(h):
    first = h.message("first")
    h.tap(first["draft_id"])
    second = h.message("second, unrelated")
    assert second["revision"] == 1 and second["superseded"] == []
    assert "Revision" not in h.bot.card(second["draft_id"])["text"]


def test_changed_text_supersedes_and_old_card_is_dead(h):
    first = h.message("version one")
    second = h.message("version two")
    assert second["revision"] == 2 and second["superseded"] == [first["draft_id"]]
    h.core.wait_idle()
    old_card = h.bot.card(first["draft_id"])
    assert "Replaced" in h.bot.last_edit(old_card["message_id"])["text"]
    assert "Revision 2" in h.bot.card(second["draft_id"])["text"]
    q = h.tap(first["draft_id"])
    assert q.answers[-1]["alert"] is True and h.message_transport.requests == []
    h.tap(second["draft_id"])
    assert _sent_bodies(h) == ["version two"]
    assert h.status(draft_id=first["draft_id"])["reason"] == "superseded_by_revision"


def test_changed_recipient_with_revises(h):
    first = h.message("hello", target=TARGET)
    second = h.message("hello", target=TARGET2, revises=first["draft_id"])
    assert h.draft(first["draft_id"])["state"] == "superseded" and second["superseded"] == [first["draft_id"]]
    h.tap(first["draft_id"])
    assert h.message_transport.requests == []
    h.tap(second["draft_id"])
    assert [r["handle"] for r in h.message_transport.requests] == [HANDLE2]


def test_revises_must_be_a_draft_id(h):
    assert h.message(revises="last one")["status"] == "refused"


def test_concurrent_drafts_to_different_recipients_are_independent(h):
    a = h.message("to a", target=TARGET)
    b = h.message("to b", target=f"sms:{HANDLE2}")
    assert h.draft(a["draft_id"])["state"] == h.draft(b["draft_id"])["state"] == "pending"
    h.tap(b["draft_id"], action="c")
    h.tap(a["draft_id"])
    assert h.draft(a["draft_id"])["state"] == "sent" and h.draft(b["draft_id"])["state"] == "cancelled"
    assert _sent_bodies(h) == ["to a"]


# -- callback authorization / replay / expiry -----------------------------------------------
def test_unauthorized_callbacks_are_refused(h):
    res = h.message()
    for kwargs in ({"user": STRANGER, "chat": STRANGER}, {"user": OWNER, "chat": "-100555", "chat_type": "group"},
                   {"user": STRANGER, "chat": OWNER}, {"user": OWNER, "chat": OWNER, "chat_type": "group"},
                   {"message_id": 1}):
        q = h.tap(res["draft_id"], **kwargs)
        assert q.answers and q.answers[-1]["alert"] is True, kwargs
        assert h.draft(res["draft_id"])["state"] == "pending"
    assert h.message_transport.requests == []
    h.tap(res["draft_id"])
    assert len(h.message_transport.requests) == 1


def test_malformed_callback_data_is_refused(h):
    from types import SimpleNamespace
    from fakes import FakeQuery
    for data in ("apsd:x:d" + "0" * 24, "apsd:s:nope", "apsd:s:d" + "0" * 24 + "extra"):
        q = FakeQuery(data, OWNER, OWNER, "private", 1)
        h.loop.run(h.handler.callback(SimpleNamespace(callback_query=q), None))
        assert q.answers[-1]["alert"] is True


def test_duplicate_send_tap_is_refused(h):
    res = h.message()
    h.tap(res["draft_id"])
    q = h.tap(res["draft_id"])
    assert q.answers[-1]["alert"] is True and "Already handled" in q.answers[-1]["text"]
    assert len(h.message_transport.requests) == 1


def test_expired_tap_is_refused_and_due_cards_are_swept(h):
    res = h.message()
    h.clock.offset = 601_000
    q = h.tap(res["draft_id"])
    assert q.answers[-1]["alert"] is True and "xpired" in q.answers[-1]["text"]
    assert h.draft(res["draft_id"])["state"] == "expired" and h.message_transport.requests == []
    other = h.message("second", target=TARGET2)
    h.clock.offset += 601_000
    assert h.wait_for(lambda: h.draft(other["draft_id"])["state"] == "expired")
    card_id = h.bot.card(other["draft_id"])["message_id"]
    assert h.wait_for(lambda: "xpired" in (h.bot.last_edit(card_id) or {}).get("text", ""))


# -- transport outcomes ---------------------------------------------------------------------
def test_transport_failure_before_send_is_not_sent(h):
    h.message_transport.mode = "fail_before"
    res = h.message()
    h.tap(res["draft_id"])
    draft = h.draft(res["draft_id"])
    assert (draft["state"], draft["reason"]) == ("not_sent", "command_unavailable")
    [verdict] = h.bot.replies_to(h.bot.card(res["draft_id"])["message_id"])
    assert verdict["text"].startswith("⛔ Not sent")
    assert h.status(draft_id=res["draft_id"])["verdict"] == "not_sent"


def test_transport_unresolved_after_send_is_unknown_and_never_retried(h):
    h.message_transport.mode = "fail_after"
    res = h.message()
    h.tap(res["draft_id"])
    assert h.draft(res["draft_id"])["state"] == "unknown"
    h.tap(res["draft_id"])  # tapping again cannot cause a second attempt
    time.sleep(0.6)  # several sweeps
    assert len(h.message_transport.requests) == 1
    status = h.status(draft_id=res["draft_id"])
    assert status["verdict"] == "unknown" and status["guidance"] == "The attempt is unresolved; never retry."


def test_hanging_transport_times_out_unknown_with_exactly_one_attempt(short_dir):
    h = Harness(short_dir, transport_timeout_s=0.2)
    try:
        h.message_transport.mode = "hang"
        res = h.message()
        h.tap(res["draft_id"])
        draft = h.draft(res["draft_id"])
        assert (draft["state"], draft["reason"]) == ("unknown", "transport_timeout")
        h.message_transport.release.set()  # the abandoned attempt now "succeeds" late
        time.sleep(0.3)
        assert h.draft(res["draft_id"])["state"] == "unknown"  # a late result never rewrites the verdict
        assert len(h.message_transport.requests) == 1
    finally:
        h.close()


def test_raising_transport_is_unknown(h):
    h.message_transport.mode = "raise"
    res = h.message()
    h.tap(res["draft_id"])
    draft = h.draft(res["draft_id"])
    assert (draft["state"], draft["reason"]) == ("unknown", "transport_raised")
    assert "body text" not in h.bot.replies_to(h.bot.card(res["draft_id"])["message_id"])[0]["text"]


# -- grants and tampering -------------------------------------------------------------------
def test_forged_grant_is_refused_by_the_executor(h):
    res = h.message()
    draft = h.draft(res["draft_id"])
    assert h.core.store.approve(res["draft_id"], draft["card_message_id"], h.clock())
    out = h.core.executor.run(res["draft_id"], "ab" * 32)
    assert (out["state"], out["reason"]) == ("not_sent", "grant_refused")
    assert h.message_transport.requests == []


def test_grant_for_another_draft_is_refused(h):
    a = h.message("a", target=TARGET)
    b = h.message("b", target=TARGET2)
    for d in (a, b):
        assert h.core.store.approve(d["draft_id"], h.draft(d["draft_id"])["card_message_id"], h.clock())
    grant_a = h.core.authority.mint(a["draft_id"], h.draft(a["draft_id"])["envelope_digest"])
    assert h.core.executor.run(b["draft_id"], grant_a)["reason"] == "grant_refused"
    assert h.core.executor.run(a["draft_id"], grant_a)["reason"] == "grant_refused"  # burned by the misuse
    assert h.message_transport.requests == []


def test_db_tampering_after_the_card_is_refused(h):
    res = h.message("original text")
    con = sqlite3.connect(h.core.cfg.db_path)
    con.execute("update drafts set envelope_json=replace(envelope_json,'original','evil'), envelope_digest=? "
                "where id=?", ("0" * 64, res["draft_id"]))
    con.commit()
    con.close()
    q = h.tap(res["draft_id"])
    assert q.answers[-1]["alert"] is True and "changed" in q.answers[-1]["text"]
    draft = h.draft(res["draft_id"])
    assert (draft["state"], draft["reason"]) == ("not_sent", "envelope_changed")
    assert h.message_transport.requests == []


def test_tampering_after_approval_is_caught_by_the_executor(h):
    res = h.message("original text")
    draft = h.draft(res["draft_id"])
    assert h.core.store.approve(res["draft_id"], draft["card_message_id"], h.clock())
    grant = h.core.authority.mint(res["draft_id"], draft["envelope_digest"])
    con = sqlite3.connect(h.core.cfg.db_path)
    con.execute("update drafts set envelope_json=replace(envelope_json,'original','evil') where id=?",
                (res["draft_id"],))
    con.commit()
    con.close()
    out = h.core.executor.run(res["draft_id"], grant)
    assert (out["state"], out["reason"]) == ("not_sent", "envelope_mismatch")
    assert h.message_transport.requests == []


# -- restart --------------------------------------------------------------------------------
def test_restart_expires_pending_and_old_cards_stay_dead(h):
    sent = h.message("sent before restart")
    h.tap(sent["draft_id"])
    pending = h.message("pending at restart", target=TARGET2)
    h.new_core()  # new instance, same DB, empty in-memory authority
    assert (h.draft(pending["draft_id"])["state"], h.draft(pending["draft_id"])["reason"]) == \
        ("expired", "gateway_restarted")
    card_id = h.bot.card(pending["draft_id"])["message_id"]
    assert h.wait_for(lambda: "xpired" in (h.bot.last_edit(card_id) or {}).get("text", ""))
    q = h.tap(pending["draft_id"])
    assert q.answers[-1]["alert"] is True
    assert h.status(draft_id=sent["draft_id"])["verdict"] == "sent"
    assert _sent_bodies(h) == ["sent before restart"]


def test_restart_after_approval_is_not_sent(h):
    res = h.message()
    assert h.core.store.approve(res["draft_id"], h.draft(res["draft_id"])["card_message_id"], h.clock())
    h.new_core()
    draft = h.draft(res["draft_id"])
    assert (draft["state"], draft["reason"]) == ("not_sent", "gateway_restarted_before_send")
    assert h.message_transport.requests == []


def test_restart_during_transport_is_unknown(h):
    res = h.message()
    assert h.core.store.approve(res["draft_id"], h.draft(res["draft_id"])["card_message_id"], h.clock())
    attempt = h.core.store.claim(res["draft_id"], h.clock())  # the process "dies" here
    h.new_core()
    draft = h.draft(res["draft_id"])
    assert (draft["state"], draft["reason"]) == ("unknown", "interrupted_during_transport")
    assert h.status(attempt_id=attempt)["verdict"] == "unknown"
    card_id = h.bot.card(res["draft_id"])["message_id"]
    assert h.wait_for(lambda: any("Unknown" in m["text"] for m in h.bot.replies_to(card_id)))
    assert h.message_transport.requests == []


def test_approved_but_never_executed_is_swept_not_sent(h):
    res = h.message()
    assert h.core.store.approve(res["draft_id"], h.draft(res["draft_id"])["card_message_id"], h.clock())
    h.clock.offset = 200_000  # past grant TTL + grace
    assert h.wait_for(lambda: h.draft(res["draft_id"])["state"] == "not_sent")
    assert h.draft(res["draft_id"])["reason"] == "never_claimed"


# -- card delivery --------------------------------------------------------------------------
def test_card_delivery_failure_leaves_nothing_sendable(h):
    h.bot.fail_send = True
    res = h.message()
    assert res["status"] == "error" and "nothing was sent" in res["error"]
    h.bot.fail_send = False
    rows = sqlite3.connect(h.core.cfg.db_path).execute("select state, reason from drafts").fetchall()
    assert rows == [("not_sent", "card_delivery_failed")]


def test_too_long_card_is_refused(h):
    assert h.message("x" * 3800)["status"] == "awaiting_owner"
    # Within the 4000-unit body limit, but body + header would not fit one 4096-unit card.
    out = h.message("x" * 4000, target=TARGET2)
    assert out["status"] == "refused" and "too long" in out["error"]
    out = h.email(body="x" * 3900, subject="y" * 200)
    assert out["status"] == "refused" and "too long" in out["error"]
    assert len(h.bot.sent) == 1


# -- email ----------------------------------------------------------------------------------
def test_email_draft_card_send_and_status(h):
    res = h.email(cc="cc@example.test", bcc="Audit <audit@example.test>")
    assert res["status"] == "awaiting_owner"
    text = h.bot.card(res["draft_id"])["text"]
    for needle in (FROM, "Ann Example &lt;ann@example.com&gt;", "cc@example.test", "Audit &lt;audit@example.test&gt;",
                   "Fixture subject", "<blockquote>Exact reviewed body"):
        assert needle in text, needle
    assert "tg-spoiler" not in text and res["draft_id"] not in text
    assert not re.search(r"[0-9a-f]{32,}", text)
    h.tap(res["draft_id"])
    [request] = h.email_transport.requests
    assert request["from"] == FROM and request["to"] == ["Ann Example <ann@example.com>"]
    assert request["bcc"] == ["Audit <audit@example.test>"] and request["body"] == "Exact reviewed body\n"
    assert h.message_transport.requests == []
    assert h.status(draft_id=res["draft_id"])["verdict"] == "sent"


def test_email_recipients_are_normalised_for_revisions(h):
    gmail = digests.GMAIL_DOMAINS[0]  # taken from the module: no real-provider address is spelled out here
    first = h.email(to=f"Ann.Example@{gmail.upper()}", body="first version")
    second = h.email(to=f"annexample@{gmail}", body="second version")
    assert second["superseded"] == [first["draft_id"]]
    third = h.email(to="other@example.test", body="independent")
    assert third["superseded"] == []


def test_email_revision_supersedes_previous_card(h):
    a = h.email(body="first version")
    b = h.email(body="second version")
    assert b["superseded"] == [a["draft_id"]] and b["revision"] == 2
    h.tap(a["draft_id"])
    assert h.email_transport.requests == []
    h.tap(b["draft_id"])
    assert [r["body"] for r in h.email_transport.requests] == ["second version"]


@pytest.mark.parametrize("args", [{"to": ""}, {"to": "nobody"}, {"to": "a@example.com\nBcc: b@example.com"},
                                  {"subject": "two\nlines"}, {"body": "   "}, {"cc": 5}])
def test_email_input_is_validated(h, args):
    assert h.email(**args)["status"] == "refused"
    assert h.bot.sent == []


def test_email_requires_a_configured_sender(short_dir):
    h = Harness(short_dir, email_from="")
    try:
        out = h.email()
        assert out["status"] == "refused" and "APPROVED_SEND_EMAIL_FROM" in out["error"]
    finally:
        h.close()
