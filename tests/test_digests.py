import base64
import hashlib

import pytest

from approved_send import digests


def test_hash_text_is_unpadded_base64url_sha256():
    expected = base64.urlsafe_b64encode(hashlib.sha256("café".encode()).digest()).rstrip(b"=").decode()
    assert digests.hash_text("café") == expected
    assert "=" not in digests.hash_text("x")


@pytest.mark.parametrize("target", [
    "+15550101000", "Ann Example", "ann@example.com", "auto:+15550101000", "chat_id:42",
    "imessage:ann@example.com", "imessage:+01234567890", "sms:+15550101000 ", " imessage:+15550101000",
    "imessage:+15550101000\n", "imessage:+1555", "IMESSAGE:+15550101000", "imessage:15550101000", None, 5,
])
def test_rejects_noncanonical_targets(target):
    with pytest.raises(ValueError, match="imessage:<E.164> or sms:<E.164>"):
        digests.canonicalize_target(target)


def test_canonical_target_fields():
    assert digests.canonicalize_target("sms:+15550101000") == {
        "canonical": "sms:+15550101000", "handle": "+15550101000", "service": "sms"}


def test_exact_body_rules_count_utf16_units():
    assert digests.validate_exact_body(" exact \n", 20) == " exact \n"
    for bad in ["   ", "", None, "x" * 21, "\ud800", 42]:
        with pytest.raises(ValueError):
            digests.validate_exact_body(bad, 20)
    assert digests.validate_exact_body("😀" * 10, 20)  # an astral emoji is 2 UTF-16 units
    with pytest.raises(ValueError):
        digests.validate_exact_body("😀" * 11, 20)


def test_canonical_json_is_stable_and_unicode_preserving():
    a = digests.canonical_json({"b": 1, "a": "é\n😀"})
    assert a == '{"a":"é\\n😀","b":1}'
    assert digests.sha256_hex(a) == hashlib.sha256(a.encode()).hexdigest()


def test_address_normalisation():
    n = digests.normalize_address
    # The Gmail rule needs Gmail's domains. They come from the module, so no address at a real
    # mail provider is spelled out in this repository.
    gmail, alias = digests.GMAIL_DOMAINS
    assert n(f"J.Doe@{alias.title()}") == n(f"jdoe@{gmail}") == f"jdoe@{gmail}"
    assert n("A.B@example.com".upper()) == "a.b@example.com"  # other domains keep their dots


def test_parse_address_field_keeps_display_names():
    parsed = digests.parse_address_field("Ann Example <ann@example.com>, bob@example.test", "to", required=True)
    assert parsed == ["Ann Example <ann@example.com>", "bob@example.test"]
    assert digests.addresses_of(parsed) == ["ann@example.com", "bob@example.test"]
    assert digests.parse_address_field(None, "cc", required=False) == []
    assert digests.parse_address_field("", "cc", required=False) == []


@pytest.mark.parametrize("value", ["", "   ", "not an address", "a@example.com\nBcc: x@example.com",
                                   "a@example.com\r", 7, None, "x" * 2001 + "@example.com"])
def test_parse_address_field_refuses_bad_to(value):
    with pytest.raises(ValueError):
        digests.parse_address_field(value, "to", required=True)


@pytest.mark.parametrize("subject,ok", [("Hello", True), ("", False), ("two\nlines", False), ("x" * 998, True),
                                        ("x" * 999, False), (None, False)])
def test_subject_rules(subject, ok):
    if ok:
        assert digests.validate_subject(subject) == subject
    else:
        with pytest.raises(ValueError):
            digests.validate_subject(subject)


def test_email_conversation_key_ignores_order_case_and_display_names():
    shouted = "ann@example.com".upper()
    a = {"channel": "email", "to": [f"Ann <{shouted}>"], "cc": ["bob@example.test"], "bcc": []}
    b = {"channel": "email", "to": ["bob@example.test"], "cc": [], "bcc": ["ann@example.com"]}
    assert digests.conversation_key(a, "424242") == digests.conversation_key(b, "424242")
    assert digests.conversation_key(a, "424242") != digests.conversation_key(a, "777")


def test_binding_digests_cover_account_target_and_body():
    env = {"channel": "imessage", "account": "default", "target": "imessage:+15550101000",
           "handle": "+15550101000", "body": "hi"}
    d = digests.binding_digests(env)
    assert d == {"account_digest": digests.hash_text("default"),
                 "target_digest": digests.hash_text("imessage:+15550101000"), "body_digest": digests.hash_text("hi")}
    assert digests.binding_digests({**env, "body": "hi!"})["body_digest"] != d["body_digest"]
