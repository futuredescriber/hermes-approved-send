"""Durable draft and receipt store (SQLite, WAL, owner-only files).

Safety properties:
- Every state change that matters for authority is one guarded ``UPDATE ... WHERE state=?``
  inside a ``BEGIN IMMEDIATE`` transaction, so two writers (two taps, a tap and the sweeper,
  the executor and a restart) can never both win the same transition.
- The draft state machine only moves forward:
  pending -> approved -> sending -> sent | not_sent | unknown, or
  pending/approved -> cancelled | expired | superseded | not_sent (nothing attempted).
  ``sending`` is entered only by ``claim`` and left only by ``finish`` or restart closure,
  which records ``unknown`` because the process may have died mid-transport.
- Message bodies live only in ``drafts.envelope_json`` while a draft is live; they are
  scrubbed when it becomes terminal. Receipts hold digests only.
"""
from __future__ import annotations

import os
import secrets
import sqlite3
import stat
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Iterable, Iterator, Optional

from .digests import sha256_hex

SCHEMA_PATH = Path(__file__).with_name("schema.sql")
SCRUBBED = '{"scrubbed":true}'
LIVE_STATES = ("pending", "approved", "sending")
VERDICT_STATES = ("sent", "not_sent", "unknown")
TERMINAL_STATES = ("sent", "not_sent", "unknown", "cancelled", "expired", "superseded")
UNATTEMPTED_TERMINAL = frozenset({"cancelled", "expired", "superseded", "not_sent"})
UNATTEMPTED_FROM = frozenset({"pending", "approved"})


def new_draft_id() -> str:
    return "d" + secrets.token_hex(12)


def ensure_private_dir(path: Path) -> None:
    """Create (or tighten) an owner-only directory; refuse symlinks and foreign owners."""
    if path.is_symlink():
        raise RuntimeError(f"refusing symlinked private directory: {path}")
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    info = os.lstat(path)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        raise RuntimeError(f"private directory is not an owned directory: {path}")
    if stat.S_IMODE(info.st_mode) != 0o700:
        os.chmod(path, 0o700)


class Store:
    def __init__(self, path: os.PathLike | str):
        self.path = Path(path).expanduser()
        ensure_private_dir(self.path.parent)
        if self.path.is_symlink():
            raise RuntimeError("refusing symlinked database path")
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        os.close(fd)
        os.chmod(self.path, 0o600)
        with self._connect() as con:
            con.executescript(SCHEMA_PATH.read_text())
        for suffix in ("-wal", "-shm"):
            side = Path(str(self.path) + suffix)
            if side.exists() and not side.is_symlink():
                os.chmod(side, 0o600)

    # -- plumbing ----------------------------------------------------------------------------
    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        con = sqlite3.connect(self.path, timeout=15, isolation_level=None)
        con.row_factory = sqlite3.Row
        try:
            con.execute("pragma journal_mode=wal")
            con.execute("pragma busy_timeout=15000")
            con.execute("pragma synchronous=full")
            yield con
        finally:
            con.close()

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        with self._connect() as con:
            con.execute("begin immediate")
            try:
                yield con
            except BaseException:
                con.execute("rollback")
                raise
            con.execute("commit")

    @staticmethod
    def _row(row) -> Optional[dict]:
        return dict(row) if row is not None else None

    def _insert_receipt(self, con, draft: dict, state: str, reason: Optional[str], now_ms: int) -> str:
        attempt_id = str(uuid.uuid4())
        con.execute(
            "insert into receipts (attempt_id, draft_id, channel, state, reason, owner_digest, account_digest, "
            "target_digest, body_digest, envelope_digest, requested_at_ms, created_at_ms, updated_at_ms) "
            "values (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (attempt_id, draft["id"], draft["channel"], state, reason, draft["owner_digest"],
             draft["account_digest"], draft["target_digest"], draft["body_digest"], draft["envelope_digest"],
             draft["requested_at_ms"], now_ms, now_ms))
        return attempt_id

    # -- drafts ------------------------------------------------------------------------------
    def create_draft(self, *, channel: str, owner_digest: str, conversation_key: str, envelope_json: str,
                     account_digest: str, target_digest: str, body_digest: str, requested_at_ms: int,
                     expires_at_ms: int, plugin_instance: str,
                     supersedes: Optional[str] = None) -> tuple[dict, list[dict]]:
        """Insert a pending draft; supersede pending drafts of the same conversation (and ``supersedes``)."""
        draft_id = new_draft_id()
        with self._tx() as con:
            rows = con.execute(
                "select * from drafts where state='pending' and owner_digest=? and "
                "(conversation_key=? or id=?) order by requested_at_ms",
                (owner_digest, conversation_key, supersedes or "")).fetchall()
            superseded = [dict(r) for r in rows]
            # A revision replaces a draft that is still pending. A new draft to a recipient whose earlier
            # drafts are all decided is revision 1 again, so the card never claims to replace anything.
            revision = max([int(old["revision"]) for old in superseded], default=0) + 1
            con.execute(
                "insert into drafts (id, channel, owner_digest, conversation_key, envelope_json, envelope_digest, "
                "account_digest, target_digest, body_digest, revision, supersedes, state, plugin_instance, "
                "requested_at_ms, expires_at_ms, updated_at_ms) values (?,?,?,?,?,?,?,?,?,?,?, 'pending', ?,?,?,?)",
                (draft_id, channel, owner_digest, conversation_key, envelope_json, sha256_hex(envelope_json),
                 account_digest, target_digest, body_digest, revision,
                 superseded[-1]["id"] if superseded else None, plugin_instance, requested_at_ms, expires_at_ms,
                 requested_at_ms))
            for old in superseded:
                self._close_in_tx(con, old["id"], ("pending",), "superseded", "superseded_by_revision",
                                  requested_at_ms, superseded_by=draft_id)
            draft = self._row(con.execute("select * from drafts where id=?", (draft_id,)).fetchone())
        return draft, [self.get_draft(old["id"]) for old in superseded]

    def get_draft(self, draft_id: str) -> Optional[dict]:
        with self._connect() as con:
            return self._row(con.execute("select * from drafts where id=?", (draft_id,)).fetchone())

    def live_drafts(self) -> list[dict]:
        with self._connect() as con:
            return [dict(r) for r in con.execute(
                "select * from drafts where state in ('pending','approved','sending')")]

    def set_card(self, draft_id: str, chat_id: str, message_id: str) -> None:
        with self._tx() as con:
            con.execute("update drafts set card_chat_id=?, card_message_id=? where id=?",
                        (str(chat_id), str(message_id), draft_id))

    def approve(self, draft_id: str, card_message_id: str, now_ms: int) -> bool:
        """pending -> approved, only for the live card message and before expiry."""
        with self._tx() as con:
            cur = con.execute(
                "update drafts set state='approved', approved_at_ms=?, updated_at_ms=? "
                "where id=? and state='pending' and expires_at_ms>? and card_message_id=?",
                (now_ms, now_ms, draft_id, now_ms, str(card_message_id)))
            return cur.rowcount == 1

    def claim(self, draft_id: str, now_ms: int) -> Optional[str]:
        """approved -> sending plus a durable ``sending`` receipt. Returns the attempt id or None."""
        with self._tx() as con:
            cur = con.execute("update drafts set state='sending', updated_at_ms=? where id=? and state='approved'",
                              (now_ms, draft_id))
            if cur.rowcount != 1:
                return None
            draft = dict(con.execute("select * from drafts where id=?", (draft_id,)).fetchone())
            return self._insert_receipt(con, draft, "sending", None, now_ms)

    def finish(self, attempt_id: str, state: str, reason: Optional[str], provider_ref: Optional[str],
               now_ms: int) -> bool:
        """sending -> verdict for the receipt and its draft; scrubs the envelope."""
        if state not in VERDICT_STATES:
            raise ValueError("finish records only sent, not_sent or unknown")
        ref_digest = sha256_hex(provider_ref) if provider_ref else None
        with self._tx() as con:
            row = con.execute("select draft_id from receipts where attempt_id=? and state='sending'",
                              (attempt_id,)).fetchone()
            if row is None:
                return False
            con.execute("update receipts set state=?, reason=?, provider_ref_digest=?, updated_at_ms=? "
                        "where attempt_id=? and state='sending'", (state, reason, ref_digest, now_ms, attempt_id))
            con.execute("update drafts set state=?, reason=?, envelope_json=?, updated_at_ms=? "
                        "where id=? and state='sending'", (state, reason, SCRUBBED, now_ms, row["draft_id"]))
            return True

    def close_unattempted(self, draft_id: str, from_states: Iterable[str], to_state: str, reason: str,
                          now_ms: int) -> bool:
        """Terminal transition for a draft whose transport was never attempted (writes a not_sent receipt)."""
        with self._tx() as con:
            return self._close_in_tx(con, draft_id, tuple(from_states), to_state, reason, now_ms)

    def _close_in_tx(self, con, draft_id: str, from_states: tuple, to_state: str, reason: str, now_ms: int,
                     superseded_by: Optional[str] = None) -> bool:
        if to_state not in UNATTEMPTED_TERMINAL or not set(from_states) <= UNATTEMPTED_FROM:
            raise ValueError("close_unattempted only records outcomes where nothing was attempted")
        marks = ",".join("?" for _ in from_states)
        cur = con.execute(
            f"update drafts set state=?, reason=?, envelope_json=?, updated_at_ms=?, "
            f"superseded_by=coalesce(?, superseded_by) where id=? and state in ({marks})",
            (to_state, reason, SCRUBBED, now_ms, superseded_by, draft_id, *from_states))
        if cur.rowcount != 1:
            return False
        draft = dict(con.execute("select * from drafts where id=?", (draft_id,)).fetchone())
        self._insert_receipt(con, draft, "not_sent", reason, now_ms)
        return True

    def expire_due(self, now_ms: int) -> list[dict]:
        with self._connect() as con:
            due = [r["id"] for r in con.execute(
                "select id from drafts where state='pending' and expires_at_ms<=?", (now_ms,))]
        return [self.get_draft(d) for d in due
                if self.close_unattempted(d, ("pending",), "expired", "approval_expired", now_ms)]

    def close_stale(self, instance_id: str, now_ms: int) -> list[dict]:
        """A new process cannot honour cards or grants of an earlier one, nor resume its attempts."""
        with self._connect() as con:
            rows = [dict(r) for r in con.execute(
                "select id, state from drafts where state in ('pending','approved','sending') and "
                "coalesce(plugin_instance,'') != ?", (instance_id,))]
        closed = []
        for row in rows:
            if row["state"] == "pending":
                ok = self.close_unattempted(row["id"], ("pending",), "expired", "gateway_restarted", now_ms)
            elif row["state"] == "approved":
                ok = self.close_unattempted(row["id"], ("approved",), "not_sent", "gateway_restarted_before_send",
                                            now_ms)
            else:
                ok = self._interrupt(row["id"], now_ms)
            if ok:
                closed.append(self.get_draft(row["id"]))
        return closed

    def _interrupt(self, draft_id: str, now_ms: int) -> bool:
        """sending -> unknown: the transport may or may not have run. Never retried."""
        reason = "interrupted_during_transport"
        with self._tx() as con:
            cur = con.execute("update drafts set state='unknown', reason=?, envelope_json=?, updated_at_ms=? "
                              "where id=? and state='sending'", (reason, SCRUBBED, now_ms, draft_id))
            if cur.rowcount != 1:
                return False
            con.execute("update receipts set state='unknown', reason=?, updated_at_ms=? "
                        "where draft_id=? and state='sending'", (reason, now_ms, draft_id))
            return True

    def cards_needing_final(self) -> list[dict]:
        marks = ",".join("?" for _ in TERMINAL_STATES)
        with self._connect() as con:
            return [dict(r) for r in con.execute(
                f"select * from drafts where card_final=0 and card_message_id is not null "
                f"and state in ({marks})", TERMINAL_STATES)]

    def mark_card_final(self, draft_id: str) -> None:
        with self._tx() as con:
            con.execute("update drafts set card_final=1 where id=?", (draft_id,))

    # -- receipts ----------------------------------------------------------------------------
    def receipts_for_draft(self, draft_id: str) -> list[dict]:
        with self._connect() as con:
            return [dict(r) for r in con.execute(
                "select * from receipts where draft_id=? order by created_at_ms, rowid", (draft_id,))]

    def receipt(self, attempt_id: str) -> Optional[dict]:
        with self._connect() as con:
            return self._row(con.execute("select * from receipts where attempt_id=?", (attempt_id,)).fetchone())

    def latest_receipt_for_draft(self, draft_id: str) -> Optional[dict]:
        receipts = self.receipts_for_draft(draft_id)
        return receipts[-1] if receipts else None
