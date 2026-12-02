"""Canonical forms, digests and input validation.

Safety property: the owner approves an exact envelope. Everything that binds an approval
(the stored envelope digest, the per-field digests on receipts, the conversation key) is
derived here from one canonical JSON encoding, so the card, the grant and the transport
request can never drift apart without a digest mismatch.
"""
from __future__ import annotations

import base64
import hashlib
import json
import re
from email.utils import formataddr, getaddresses
from typing import Any

_TARGET_RE = re.compile(r"^(imessage|sms):(\+[1-9]\d{6,14})$")
_TARGET_ERROR = "target must be exactly imessage:<E.164> or sms:<E.164>, e.g. imessage:+15550101000."
SUBJECT_MAX = 998
ADDRESS_FIELD_MAX = 2000
# Gmail delivers to the same mailbox whatever dots the local part has; the first name is canonical.
GMAIL_DOMAINS = ("gmail.com", "googlemail.com")


def hash_text(value: str) -> str:
    """sha256 of the UTF-8 bytes as unpadded base64url (compact digest for receipts)."""
    return base64.urlsafe_b64encode(hashlib.sha256(value.encode("utf-8")).digest()).rstrip(b"=").decode("ascii")


def sha256_hex(value: str | bytes) -> str:
    data = value.encode("utf-8") if isinstance(value, str) else value
    return hashlib.sha256(data).hexdigest()


def canonical_json(value: Any) -> str:
    """Stable JSON: sorted keys, compact separators, Unicode kept as-is."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def utf16_length(value: str) -> int:
    """Length in UTF-16 code units, the unit Telegram uses for its 4096-character limit."""
    return len(value.encode("utf-16-le", "surrogatepass")) // 2


def canonicalize_target(value: Any) -> dict:
    """Accept only ``imessage:+E164`` / ``sms:+E164`` exactly; no trimming, no guessing."""
    if not isinstance(value, str):
        raise ValueError(_TARGET_ERROR)
    match = _TARGET_RE.fullmatch(value)
    if not match:
        raise ValueError(_TARGET_ERROR)
    return {"canonical": value, "handle": match.group(2), "service": match.group(1)}


def validate_exact_body(value: Any, max_chars: int = 4000, name: str = "message") -> str:
    """Return the body unchanged if it is non-empty, well-formed Unicode within the limit."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be one non-empty exact text value.")
    if any(0xD800 <= ord(ch) <= 0xDFFF for ch in value):
        raise ValueError(f"{name} must contain well-formed Unicode text.")
    if utf16_length(value) > max_chars:
        raise ValueError(f"{name} exceeds the {max_chars} character limit.")
    return value


def normalize_address(value: str) -> str:
    """Lower-case an address; Gmail ignores dots in the local part, so drop them there."""
    local, sep, domain = value.strip().lower().partition("@")
    if not sep:
        return value.strip().lower()
    if domain in GMAIL_DOMAINS:
        local = local.replace(".", "")
        domain = GMAIL_DOMAINS[0]
    return f"{local}@{domain}"


def parse_address_field(value: Any, name: str, *, required: bool) -> list[str]:
    """Parse one single-line address header into formatted addresses (``Name <a@b>``)."""
    if value is None and not required:
        return []
    if not isinstance(value, str) or len(value) > ADDRESS_FIELD_MAX or "\n" in value or "\r" in value:
        raise ValueError(f"{name} must be a single-line string of addresses.")
    if not value.strip():
        if required:
            raise ValueError(f"{name} needs at least one address.")
        return []
    pairs = getaddresses([value])
    out = []
    for display, address in pairs:
        if not address or "@" not in address or any(ch.isspace() for ch in address):
            raise ValueError(f"{name} contains something that is not an email address.")
        out.append(formataddr((display, address)) if display else address)
    if required and not out:
        raise ValueError(f"{name} needs at least one address.")
    return out


def addresses_of(formatted: list[str]) -> list[str]:
    """Bare addresses of a list produced by ``parse_address_field``."""
    return [address for _, address in getaddresses(formatted) if address]


def validate_subject(value: Any) -> str:
    if not isinstance(value, str) or not value.strip() or "\n" in value or "\r" in value:
        raise ValueError("subject must be a non-empty single line.")
    if len(value) > SUBJECT_MAX:
        raise ValueError(f"subject must be at most {SUBJECT_MAX} characters.")
    if any(0xD800 <= ord(ch) <= 0xDFFF for ch in value):
        raise ValueError("subject must contain well-formed Unicode text.")
    return value


def email_recipients(envelope: dict) -> list[str]:
    """Sorted, normalised To+Cc+Bcc addresses: the recipient identity of an email draft."""
    every = envelope.get("to", []) + envelope.get("cc", []) + envelope.get("bcc", [])
    return sorted({normalize_address(a) for a in addresses_of(every)})


def binding_digests(envelope: dict) -> dict:
    """Per-field digests stored on drafts and receipts (no plaintext ever lands on a receipt)."""
    if envelope.get("channel") == "email":
        return {"account_digest": hash_text(envelope["from"]),
                "target_digest": hash_text(",".join(email_recipients(envelope))),
                "body_digest": hash_text(envelope["body"])}
    return {"account_digest": hash_text(envelope["account"]),
            "target_digest": hash_text(envelope["target"]),
            "body_digest": hash_text(envelope["body"])}


def conversation_key(envelope: dict, owner_id: str) -> str:
    """Drafts with the same key replace each other: same handle, or same recipient set."""
    if envelope.get("channel") == "email":
        return hash_text(canonical_json(["email", owner_id, email_recipients(envelope)]))
    return hash_text(canonical_json(["message", owner_id, envelope["handle"]]))
