-- approved-send store, schema v1.
--
-- drafts: one row per owner-reviewable card. envelope_json is the exact canonical envelope
-- while the draft is live and is scrubbed to '{"scrubbed":true}' once it is terminal.
-- envelope_digest = sha256 hex of the envelope_json bytes as first stored. The other
-- *_digest columns are sha256 base64url digests of single fields (see digests.py).
-- receipts: one row per lifecycle outcome (attempt_id = uuid). Digests only, never bodies.
CREATE TABLE IF NOT EXISTS drafts (
  id TEXT PRIMARY KEY,
  channel TEXT NOT NULL CHECK (channel IN ('imessage', 'sms', 'email')),
  owner_digest TEXT NOT NULL,
  conversation_key TEXT NOT NULL,
  envelope_json TEXT NOT NULL,
  envelope_digest TEXT NOT NULL,
  account_digest TEXT NOT NULL,
  target_digest TEXT NOT NULL,
  body_digest TEXT NOT NULL,
  revision INTEGER NOT NULL DEFAULT 1,
  supersedes TEXT,
  superseded_by TEXT,
  card_chat_id TEXT,
  card_message_id TEXT,
  card_final INTEGER NOT NULL DEFAULT 0,
  state TEXT NOT NULL CHECK (state IN (
    'pending', 'approved', 'sending', 'sent', 'not_sent', 'unknown',
    'cancelled', 'expired', 'superseded')),
  reason TEXT,
  plugin_instance TEXT,
  requested_at_ms INTEGER NOT NULL,
  expires_at_ms INTEGER NOT NULL,
  approved_at_ms INTEGER,
  updated_at_ms INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS drafts_conversation ON drafts (conversation_key, state);
CREATE INDEX IF NOT EXISTS drafts_state ON drafts (state, expires_at_ms);

CREATE TABLE IF NOT EXISTS receipts (
  attempt_id TEXT PRIMARY KEY,
  draft_id TEXT NOT NULL,
  channel TEXT NOT NULL CHECK (channel IN ('imessage', 'sms', 'email')),
  state TEXT NOT NULL CHECK (state IN ('sending', 'sent', 'not_sent', 'unknown')),
  reason TEXT,
  owner_digest TEXT,
  account_digest TEXT,
  target_digest TEXT,
  body_digest TEXT,
  envelope_digest TEXT,
  provider_ref_digest TEXT,
  requested_at_ms INTEGER,
  created_at_ms INTEGER NOT NULL,
  updated_at_ms INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS receipts_draft ON receipts (draft_id);

CREATE TABLE IF NOT EXISTS meta (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
INSERT OR IGNORE INTO meta (key, value) VALUES ('schema_version', '1');
