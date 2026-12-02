"""Environment-only configuration.

Safety property: ``Config.from_env`` only reads; it creates no directories, files or
connections, so Hermes can load the plugin for validation without touching the disk.
Secrets (the SMTP password) are excluded from ``repr``.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterator, Mapping, Optional

MESSAGE_TRANSPORTS = ("outbox", "command")
EMAIL_TRANSPORTS = ("outbox", "command", "smtp")
SMTP_SECURITY = ("starttls", "ssl", "none")
_ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_TRUE = ("1", "true", "yes", "on")
_FALSE = ("0", "false", "no", "off")


class _SecretScopeEnv(Mapping[str, str]):
    """Read-only env view backed by Hermes' ``agent.secret_scope.get_secret`` when available.

    Honours the active profile under multi-profile gateway multiplexing (catalog rule 11) and
    falls back to ``os.environ`` when running outside Hermes (offline tests, demo, validation).
    """

    @staticmethod
    def _read(key: str) -> Optional[str]:
        try:
            from agent.secret_scope import get_secret
        except Exception:
            return os.environ.get(key)
        return get_secret(key)

    def __getitem__(self, key: str) -> str:
        val = self._read(key)
        if val is None:
            raise KeyError(key)
        return val

    def get(self, key: str, default: Optional[str] = None) -> Optional[str]:  # type: ignore[override]
        val = self._read(key)
        return default if val is None else val

    def __contains__(self, key: object) -> bool:
        return isinstance(key, str) and self._read(key) is not None

    def __iter__(self) -> Iterator[str]:
        return iter(os.environ)

    def __len__(self) -> int:
        return len(os.environ)


def runtime_env() -> Mapping[str, str]:
    """Profile-scoped environment view (``agent.secret_scope.get_secret`` with ``os.environ`` fallback)."""
    return _SecretScopeEnv()


def _number(env: Mapping[str, str], key: str, default: float, minimum: float) -> float:
    raw = (env.get(key) or "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        raise ValueError(f"{key} must be a number") from None
    if value < minimum:
        raise ValueError(f"{key} must be at least {minimum:g}")
    return value


def _choice(env: Mapping[str, str], key: str, default: str, allowed: tuple[str, ...]) -> str:
    value = (env.get(key) or default).strip().lower()
    if value not in allowed:
        raise ValueError(f"{key} must be one of {', '.join(allowed)}")
    return value


def _flag(env: Mapping[str, str], key: str, default: bool = False) -> bool:
    raw = (env.get(key) or "").strip().lower()
    if not raw:
        return default
    if raw in _TRUE:
        return True
    if raw in _FALSE:
        return False
    raise ValueError(f"{key} must be true or false")


def _profile_hermes_home() -> Optional[Path]:
    """Active Hermes profile home via ``hermes_constants.get_hermes_home()`` when running inside Hermes."""
    try:
        from hermes_constants import get_hermes_home
    except Exception:
        return None
    try:
        home = get_hermes_home()
    except Exception:
        return None
    return Path(home).expanduser() if home else None


def default_home(env: Mapping[str, str], *, use_hermes_home: bool = False) -> Path:
    if env.get("APPROVED_SEND_HOME"):
        return Path(env["APPROVED_SEND_HOME"]).expanduser()
    if use_hermes_home:
        profile_home = _profile_hermes_home()
        if profile_home is not None:
            return profile_home / "approved-send"
    if env.get("HERMES_HOME"):
        return Path(env["HERMES_HOME"]).expanduser() / "approved-send"
    return Path(env.get("HOME") or Path.home()).expanduser() / ".hermes" / "approved-send"


@dataclass(frozen=True)
class Config:
    owner_id: str
    home: Path
    db_path: Path
    outbox_path: Path
    card_ttl_s: float = 600.0
    grant_ttl_s: float = 60.0
    max_body_chars: int = 4000
    # Cards show the body by default. True shields every card's body behind a tap-to-reveal spoiler.
    shield_body: bool = False
    message_transport: str = "outbox"
    message_command: str = ""
    message_account: str = "default"
    email_transport: str = "outbox"
    email_command: str = ""
    email_from: str = ""
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: str = field(default="", repr=False)
    smtp_security: str = "starttls"
    transport_timeout_s: float = 120.0
    command_env: tuple[str, ...] = ("IMSG_PATH",)
    command_env_values: tuple[tuple[str, str], ...] = field(default=(), repr=False)
    contacts_file: str = ""
    contact_command: str = ""
    contact_timeout_s: float = 2.0
    sweep_interval_s: float = 15.0
    # Approved drafts that no executor claimed within grant TTL + this grace are closed not_sent.
    approved_grace_s: float = 30.0

    @classmethod
    def from_env(cls, env: Optional[Mapping[str, str]] = None) -> "Config":
        source = runtime_env() if env is None else env
        home = default_home(source, use_hermes_home=(env is None))
        command_env = _names(source.get("APPROVED_SEND_COMMAND_ENV") or "IMSG_PATH")
        command_env_values = tuple((k, v) for k in command_env if (v := source.get(k)) is not None)
        email_transport = _choice(source, "APPROVED_SEND_EMAIL_TRANSPORT", "outbox", EMAIL_TRANSPORTS)
        smtp_user = (source.get("APPROVED_SEND_SMTP_USER") or "").strip()
        smtp_password = source.get("APPROVED_SEND_SMTP_PASSWORD") or ""
        smtp_security = _choice(source, "APPROVED_SEND_SMTP_SECURITY", "starttls", SMTP_SECURITY)
        if email_transport == "smtp" and smtp_security == "none" and (smtp_user or smtp_password):
            raise ValueError("refusing SMTP authentication with APPROVED_SEND_SMTP_SECURITY=none; use starttls or ssl")
        return cls(
            owner_id=(source.get("APPROVED_SEND_OWNER_TELEGRAM_ID") or "").strip(),
            home=home,
            db_path=Path(source.get("APPROVED_SEND_DB") or home / "approved-send.sqlite").expanduser(),
            outbox_path=Path(source.get("APPROVED_SEND_OUTBOX") or home / "outbox.jsonl").expanduser(),
            card_ttl_s=_number(source, "APPROVED_SEND_CARD_TTL_S", 600.0, 30),
            grant_ttl_s=_number(source, "APPROVED_SEND_GRANT_TTL_S", 60.0, 5),
            max_body_chars=int(_number(source, "APPROVED_SEND_MAX_BODY_CHARS", 4000, 1)),
            shield_body=_flag(source, "APPROVED_SEND_SHIELD_BODY"),
            message_transport=_choice(source, "APPROVED_SEND_MESSAGE_TRANSPORT", "outbox", MESSAGE_TRANSPORTS),
            message_command=(source.get("APPROVED_SEND_MESSAGE_COMMAND") or "").strip(),
            message_account=(source.get("APPROVED_SEND_MESSAGE_ACCOUNT") or "default").strip() or "default",
            email_transport=email_transport,
            email_command=(source.get("APPROVED_SEND_EMAIL_COMMAND") or "").strip(),
            email_from=(source.get("APPROVED_SEND_EMAIL_FROM") or "").strip(),
            smtp_host=(source.get("APPROVED_SEND_SMTP_HOST") or "").strip(),
            smtp_port=int(_number(source, "APPROVED_SEND_SMTP_PORT", 587, 1)),
            smtp_user=smtp_user,
            smtp_password=smtp_password,
            smtp_security=smtp_security,
            transport_timeout_s=_number(source, "APPROVED_SEND_TRANSPORT_TIMEOUT_S", 120.0, 1),
            command_env=command_env,
            command_env_values=command_env_values,
            contacts_file=(source.get("APPROVED_SEND_CONTACTS_FILE") or "").strip(),
            contact_command=(source.get("APPROVED_SEND_CONTACT_COMMAND") or "").strip(),
            contact_timeout_s=_number(source, "APPROVED_SEND_CONTACT_TIMEOUT_S", 2.0, 0.1),
        )


def _names(raw: str) -> tuple[str, ...]:
    """Comma-separated environment variable names passed through to command transports."""
    names = tuple(n.strip() for n in raw.split(",") if n.strip())
    bad = [n for n in names if not _ENV_NAME.fullmatch(n)]
    if bad:
        raise ValueError("APPROVED_SEND_COMMAND_ENV must list environment variable names")
    return names
