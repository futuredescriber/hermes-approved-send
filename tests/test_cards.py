import re

import pytest

from approved_send import cards

REASON_CODES = [
    "approval_cancelled", "approval_expired", "superseded_by_revision", "gateway_restarted",
    "gateway_restarted_before_send", "interrupted_during_transport", "never_claimed", "card_delivery_failed",
    "envelope_changed", "envelope_mismatch", "grant_refused", "transport_raised", "transport_timeout",
    "outbox_unavailable", "outbox_unresolved", "command_unavailable", "command_no_verdict", "smtp_connect_failed",
    "smtp_tls_failed", "smtp_auth_failed", "smtp_refused", "smtp_unresolved",
]
MESSAGE = {"v": 1, "channel": "imessage", "account": "default", "target": "imessage:+15550101000",
           "service": "imessage", "handle": "+15550101000", "body": "See you <at> 6 & bring snacks"}
EMAIL = {"v": 1, "channel": "email", "from": "owner@example.com", "to": ["Ann Example <ann@example.com>"],
         "cc": [], "bcc": ["audit@example.test"], "subject": "Plans", "body": "Line one\nLine <two>"}


def test_message_card_shows_body_and_recipient_by_default():
    text = cards.message_card(MESSAGE, revision=1, expires_at_ms=600_000, now_ms=0)
    assert "<b>MESSAGE TO SEND</b>\n<blockquote>See you &lt;at&gt; 6 &amp; bring snacks</blockquote>" in text
    assert "tg-spoiler" not in text and "SHIELDED" not in text and "Send this exact message?" in text
    assert "To: <code>+15550101000</code>" in text and "Service: <code>iMessage</code>" in text
    assert "Account: <code>default</code>" in text and "Expires in: 10 min" in text
    assert "Revision" not in text


def test_shielded_message_card_hides_only_the_body():
    text = cards.message_card(MESSAGE, revision=1, expires_at_ms=600_000, now_ms=0, shielded=True)
    assert "<b>MESSAGE TO SEND — SHIELDED, TAP TO REVEAL</b>" in text
    assert "<tg-spoiler>See you &lt;at&gt; 6 &amp; bring snacks</tg-spoiler>" in text and "<blockquote>" not in text
    assert text.count("snacks") == 1  # the body appears once, inside the spoiler
    assert "To: <code>+15550101000</code>" in text and "Service: <code>iMessage</code>" in text
    assert "Account: <code>default</code>" in text and "Send this exact message?" in text


def test_shielded_email_card_keeps_headers_and_subject_visible():
    text = cards.email_card(EMAIL, revision=1, expires_at_ms=600_000, now_ms=0, shielded=True)
    for needle in ("<b>From:</b> owner@example.com", "<b>To:</b> Ann Example &lt;ann@example.com&gt;",
                   "<b>Bcc:</b> audit@example.test", "<b>Subject:</b> Plans",
                   "<b>EMAIL BODY TO SEND — SHIELDED, TAP TO REVEAL</b>",
                   "<tg-spoiler>Line one\nLine &lt;two&gt;</tg-spoiler>", "Send this exact email?"):
        assert needle in text, needle
    assert "<blockquote>" not in text and text.count("Line one") == 1
    assert text.index("Subject") < text.index("<tg-spoiler>")


def test_render_card_passes_the_shield_choice_through_for_both_channels():
    for envelope in (MESSAGE, EMAIL):
        shown = cards.render_card(envelope, revision=1, expires_at_ms=0, now_ms=0)
        hidden = cards.render_card(envelope, revision=1, expires_at_ms=0, now_ms=0, shielded=True)
        assert "<blockquote>" in shown and "tg-spoiler" not in shown
        assert "<tg-spoiler>" in hidden and "<blockquote>" not in hidden
        # Shielding changes presentation only: the same visible characters apart from the label.
        assert cards.visible_length(hidden) == cards.visible_length(shown) + len(f" — {cards.SHIELD_LABEL}")


def test_revision_line_and_sms_label():
    text = cards.message_card({**MESSAGE, "service": "sms", "channel": "sms"}, revision=3, expires_at_ms=0, now_ms=0)
    assert "Revision 3 — replaces the earlier draft" in text and "<b>📨 SMS draft</b>" in text


def test_email_card_shows_every_field_above_a_visible_body_and_no_attachments():
    text = cards.email_card(EMAIL, revision=1, expires_at_ms=600_000, now_ms=0)
    for needle in ("<b>From:</b> owner@example.com", "<b>To:</b> Ann Example &lt;ann@example.com&gt;",
                   "<b>Cc:</b> (none)", "<b>Bcc:</b> audit@example.test", "<b>Subject:</b> Plans",
                   "<b>EMAIL BODY TO SEND</b>\n<blockquote>Line one\nLine &lt;two&gt;</blockquote>",
                   "Send this exact email?"):
        assert needle in text, needle
    assert "tg-spoiler" not in text and "SHIELDED" not in text and "ttachment" not in text
    assert text.index("Subject") < text.index(cards.RULE) < text.index("<blockquote>")


def test_cards_never_contain_ids_or_hashes():
    for text in (cards.message_card(MESSAGE, revision=2, expires_at_ms=0, now_ms=0),
                 cards.message_card(MESSAGE, revision=2, expires_at_ms=0, now_ms=0, shielded=True),
                 cards.email_card(EMAIL, revision=2, expires_at_ms=0, now_ms=0),
                 cards.email_card(EMAIL, revision=2, expires_at_ms=0, now_ms=0, shielded=True)):
        assert not re.search(r"\bd[0-9a-f]{24}\b", text)
        assert not re.search(r"[0-9a-f]{32,}", text)


def test_visible_length_counts_text_not_markup():
    assert cards.visible_length("<b>a&amp;b</b><tg-spoiler>😀</tg-spoiler>") == 5


@pytest.mark.parametrize("state", ["sending", "sent", "not_sent", "unknown", "cancelled", "expired", "superseded",
                                   "pending_unknown"])
def test_final_card_has_a_line_for_every_state_and_drops_body(state):
    header = cards.header_for(MESSAGE)
    text = cards.final_card(header, state, "transport_timeout")
    assert text.startswith(header) and cards.FINAL_LINES[state] in text
    assert "snacks" not in text and "tg-spoiler" not in text


@pytest.mark.parametrize("reason", REASON_CODES)
def test_every_reason_code_has_owner_facing_text(reason):
    assert cards.REASONS.get(reason)
    assert f"Reason: {cards.esc(cards.REASONS[reason])}" in cards.final_card(None, "not_sent", reason)


def test_transport_reasons_are_shown_verbatim_only_when_well_formed():
    assert "Reason: imsg_error" in cards.final_card(None, "unknown", "imsg_error")
    assert "Reason" not in cards.final_card(None, "unknown", "<b>bad</b>")
    assert "Reason" not in cards.final_card(None, "sent", "approval_cancelled")


def test_verdict_messages():
    sent = cards.verdict_message("imessage", "sent", None, "a-1")
    assert sent.startswith("✅ Sent") and "<code>a-1</code>" in sent
    assert cards.verdict_message("email", "not_sent", "smtp_refused", None).startswith("⛔ Not sent — Email")
    unknown = cards.verdict_message("sms", "unknown", "transport_timeout", None)
    assert "Do not resend" in unknown and "did not answer in time" in unknown


def test_buttons_carry_bounded_callback_data():
    markup = cards.buttons("d" + "a" * 24)
    [[send, cancel]] = markup.inline_keyboard
    assert (send.text, cancel.text) == ("Send", "Cancel")
    assert send.callback_data == "apsd:s:d" + "a" * 24 and cancel.callback_data.startswith("apsd:c:")
    assert all(len(b.callback_data.encode()) <= 64 for b in (send, cancel))
    with pytest.raises(ValueError):
        cards.callback_data("s", "x" * 64)
