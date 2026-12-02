import pytest

from approved_send import digests, status
from approved_send.store import Store


def _draft(store, key="k"):
    env = digests.canonical_json({"v": 1, "channel": "sms", "body": "secret body"})
    draft, _ = store.create_draft(
        channel="sms", owner_digest="o", conversation_key=key, envelope_json=env, account_digest="a",
        target_digest="t", body_digest="b", requested_at_ms=1_000, expires_at_ms=601_000, plugin_instance="i")
    store.set_card(draft["id"], "424242", "9")
    return draft


@pytest.fixture
def store(short_dir):
    return Store(short_dir / "s.sqlite")


def test_pending_is_awaiting_owner(store):
    draft = _draft(store)
    out = status.lookup(store, {"draft_id": draft["id"]})
    assert out["verdict"] == "awaiting_owner" and out["attempts"] == []


def test_approved_and_sending_report_sending(store):
    draft = _draft(store)
    store.approve(draft["id"], "9", 2_000)
    assert status.lookup(store, {"draft_id": draft["id"]})["verdict"] == "sending"
    attempt = store.claim(draft["id"], 2_100)
    assert status.lookup(store, {"draft_id": draft["id"]})["verdict"] == "sending"
    assert status.lookup(store, {"attempt_id": attempt})["verdict"] == "sending"


@pytest.mark.parametrize("state,reason", [("cancelled", "approval_cancelled"), ("expired", "approval_expired"),
                                          ("superseded", "superseded_by_revision")])
def test_unattempted_drafts_are_not_sent_with_their_reason(store, state, reason):
    draft = _draft(store)
    store.close_unattempted(draft["id"], ("pending",), state, reason, 2_000)
    out = status.lookup(store, {"draft_id": draft["id"]})
    assert (out["verdict"], out["reason"]) == ("not_sent", reason)
    assert out["guidance"] == "Nothing was transmitted; a new draft needs fresh owner approval."


@pytest.mark.parametrize("verdict,guidance", [
    ("sent", "Delivery was verified by the transport; do not resend."),
    ("unknown", "The attempt is unresolved; never retry.")])
def test_terminal_verdicts_and_guidance(store, verdict, guidance):
    draft = _draft(store)
    store.approve(draft["id"], "9", 2_000)
    attempt = store.claim(draft["id"], 2_100)
    store.finish(attempt, verdict, None if verdict == "sent" else "transport_timeout", None, 2_200)
    by_draft = status.lookup(store, {"draft_id": draft["id"]})
    by_attempt = status.lookup(store, {"attempt_id": attempt})
    assert by_draft["verdict"] == by_attempt["verdict"] == verdict
    assert by_draft["guidance"] == guidance
    assert by_draft["attempts"][0]["attempt_id"] == attempt and by_draft["attempts"][0]["recorded_at"].endswith("Z")
    assert "secret body" not in repr(by_draft)


def test_unknown_ids_are_unknown_no_matching_draft(store):
    assert status.lookup(store, {"draft_id": "d" + "0" * 24})["reason"] == "no_matching_draft"
    out = status.lookup(store, {"attempt_id": "00000000-0000-4000-8000-000000000000"})
    assert (out["verdict"], out["reason"]) == ("unknown", "no_matching_draft")


@pytest.mark.parametrize("args", [{}, {"draft_id": "d" + "0" * 24, "attempt_id": "x"}, {"draft_id": "nope"},
                                  {"attempt_id": "nope"}, {"draft_id": 5}])
def test_bad_lookups_are_refused(store, args):
    with pytest.raises(ValueError):
        status.lookup(store, args)
