import os
import sqlite3
import stat

import pytest

from approved_send import digests
from approved_send.store import SCRUBBED, TERMINAL_STATES, Store


def _draft(store, key="k1", body="hello", now=1_000, ttl=600_000, instance="inst-a", **kw):
    env = digests.canonical_json({"v": 1, "channel": "imessage", "body": body})
    return store.create_draft(
        channel="imessage", owner_digest=digests.hash_text("owner"), conversation_key=key,
        envelope_json=env, account_digest=digests.hash_text("default"),
        target_digest=digests.hash_text("imessage:+15550101000"), body_digest=digests.hash_text(body),
        requested_at_ms=now, expires_at_ms=now + ttl, plugin_instance=instance, **kw)


def _approved(store, **kw):
    draft, _ = _draft(store, **kw)
    store.set_card(draft["id"], "424242", "7")
    assert store.approve(draft["id"], "7", now_ms=1_500)
    return draft


def test_private_paths_and_wal(short_dir):
    path = short_dir / "state" / "approved-send.sqlite"
    Store(path)
    assert stat.S_IMODE(os.stat(path.parent).st_mode) == 0o700
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    con = sqlite3.connect(path)
    assert con.execute("pragma journal_mode").fetchone()[0] == "wal"


def test_refuses_symlinked_state_dir(short_dir):
    real = short_dir / "real"
    real.mkdir()
    (short_dir / "link").symlink_to(real)
    with pytest.raises(RuntimeError):
        Store(short_dir / "link" / "approved-send.sqlite")


def test_create_records_exact_envelope_and_digest(short_dir):
    store = Store(short_dir / "m.sqlite")
    draft, superseded = _draft(store)
    assert superseded == []
    assert draft["state"] == "pending" and draft["revision"] == 1
    assert draft["id"].startswith("d") and len(draft["id"]) == 25
    assert draft["envelope_digest"] == digests.sha256_hex(draft["envelope_json"])
    assert store.get_draft(draft["id"])["envelope_json"] == draft["envelope_json"]


def test_revision_supersedes_pending_draft_for_same_conversation(short_dir):
    store = Store(short_dir / "m.sqlite")
    first, _ = _draft(store, body="v1")
    other, _ = _draft(store, key="other-recipient", body="x")
    second, superseded = _draft(store, body="v2", now=2_000)
    assert [d["id"] for d in superseded] == [first["id"]]
    assert second["revision"] == 2 and second["supersedes"] == first["id"]
    old = store.get_draft(first["id"])
    assert old["state"] == "superseded" and old["superseded_by"] == second["id"]
    assert old["envelope_json"] == SCRUBBED
    assert store.get_draft(other["id"])["state"] == "pending"
    [receipt] = store.receipts_for_draft(first["id"])
    assert receipt["state"] == "not_sent" and receipt["reason"] == "superseded_by_revision"


def test_explicit_revises_supersedes_other_recipient(short_dir):
    store = Store(short_dir / "m.sqlite")
    first, _ = _draft(store, key="recipient-a")
    _, superseded = _draft(store, key="recipient-b", supersedes=first["id"])
    assert [d["id"] for d in superseded] == [first["id"]]
    assert store.get_draft(first["id"])["state"] == "superseded"


def test_approve_is_single_guarded_transition(short_dir):
    store = Store(short_dir / "m.sqlite")
    draft, _ = _draft(store)
    store.set_card(draft["id"], "424242", "7")
    assert not store.approve(draft["id"], card_message_id="8", now_ms=1_500)  # another card
    assert not store.approve(draft["id"], card_message_id="7", now_ms=601_000)  # expired
    assert store.approve(draft["id"], card_message_id="7", now_ms=1_500)
    assert not store.approve(draft["id"], card_message_id="7", now_ms=1_600)  # second tap
    assert store.get_draft(draft["id"])["state"] == "approved"


def test_claim_is_guarded_and_writes_sending_receipt(short_dir):
    store = Store(short_dir / "m.sqlite")
    pending, _ = _draft(store, key="p")
    assert store.claim(pending["id"], 2_000) is None  # not approved
    draft = _approved(store)
    attempt = store.claim(draft["id"], 2_000)
    assert attempt and store.claim(draft["id"], 2_001) is None  # at most one attempt
    assert store.get_draft(draft["id"])["state"] == "sending"
    assert store.receipt(attempt)["state"] == "sending"


def test_finish_records_verdict_and_scrubs_envelope(short_dir):
    store = Store(short_dir / "m.sqlite")
    draft = _approved(store)
    attempt = store.claim(draft["id"], 2_000)
    assert store.finish(attempt, "sent", None, "provider-123", 3_000)
    assert not store.finish(attempt, "unknown", "late", None, 4_000)  # a late result cannot overwrite
    row = store.get_draft(draft["id"])
    assert row["state"] == "sent" and row["envelope_json"] == SCRUBBED
    receipt = store.receipt(attempt)
    assert receipt["state"] == "sent" and receipt["provider_ref_digest"] == digests.sha256_hex("provider-123")
    assert "provider-123" not in repr(receipt) and "hello" not in repr(receipt)
    with pytest.raises(ValueError):
        store.finish(attempt, "cancelled", None, None, 5_000)


def test_close_unattempted_writes_one_not_sent_receipt(short_dir):
    store = Store(short_dir / "m.sqlite")
    draft, _ = _draft(store)
    assert store.close_unattempted(draft["id"], ("pending",), "cancelled", "approval_cancelled", 1_200)
    assert not store.close_unattempted(draft["id"], ("pending",), "cancelled", "approval_cancelled", 1_300)
    receipts = store.receipts_for_draft(draft["id"])
    assert len(receipts) == 1 and receipts[0]["state"] == "not_sent"
    assert receipts[0]["body_digest"] == digests.hash_text("hello") and "hello" not in repr(receipts)
    assert "cancelled" in TERMINAL_STATES


def test_close_unattempted_cannot_touch_sending_or_record_sent(short_dir):
    store = Store(short_dir / "m.sqlite")
    draft = _approved(store)
    store.claim(draft["id"], 2_000)
    with pytest.raises(ValueError):
        store.close_unattempted(draft["id"], ("sending",), "not_sent", "x", 3_000)
    with pytest.raises(ValueError):
        store.close_unattempted(draft["id"], ("approved",), "sent", "x", 3_000)
    assert store.get_draft(draft["id"])["state"] == "sending"


def test_expire_due(short_dir):
    store = Store(short_dir / "m.sqlite")
    stale, _ = _draft(store, key="a", now=0, ttl=10)
    live, _ = _draft(store, key="b", now=0, ttl=10_000)
    assert [d["id"] for d in store.expire_due(now_ms=100)] == [stale["id"]]
    assert store.get_draft(stale["id"])["reason"] == "approval_expired"
    assert store.get_draft(live["id"])["state"] == "pending"


def test_close_stale_closes_every_open_state_of_older_instances(short_dir):
    store = Store(short_dir / "m.sqlite")
    pending, _ = _draft(store, key="a")
    approved = _approved(store, key="b")
    sending = _approved(store, key="c")
    attempt = store.claim(sending["id"], 2_000)
    mine, _ = _draft(store, key="d", instance="inst-b")
    closed = {d["id"]: (d["state"], d["reason"]) for d in store.close_stale("inst-b", now_ms=3_000)}
    assert closed == {pending["id"]: ("expired", "gateway_restarted"),
                      approved["id"]: ("not_sent", "gateway_restarted_before_send"),
                      sending["id"]: ("unknown", "interrupted_during_transport")}
    assert store.receipt(attempt)["state"] == "unknown"
    assert store.get_draft(mine["id"])["state"] == "pending"


def test_cards_needing_final(short_dir):
    store = Store(short_dir / "m.sqlite")
    draft, _ = _draft(store)
    store.set_card(draft["id"], "424242", "7")
    store.close_unattempted(draft["id"], ("pending",), "expired", "approval_expired", 2_000)
    assert [d["id"] for d in store.cards_needing_final()] == [draft["id"]]
    store.mark_card_final(draft["id"])
    assert store.cards_needing_final() == []
