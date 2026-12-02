"""Transports: thin adapters that perform one approved send and report an honest verdict.

``build_transports(config)`` turns the environment configuration into the
``{"message": Transport, "email": Transport}`` mapping the core uses. It is called lazily
(on the first approved send), never at plugin registration.
"""
from __future__ import annotations

from typing import TYPE_CHECKING

from .base import Transport, Verdict, normalize_verdict, sanitize_reason
from .command import CommandTransport
from .outbox import OutboxTransport
from .smtp import SmtpTransport

if TYPE_CHECKING:
    from ..config import Config

__all__ = ["Transport", "Verdict", "CommandTransport", "OutboxTransport", "SmtpTransport", "build_transports",
           "normalize_verdict", "sanitize_reason"]


def build_transports(config: "Config") -> dict[str, Transport]:
    extra_values = dict(config.command_env_values)
    message: Transport
    if config.message_transport == "command":
        message = CommandTransport(config.message_command, extra_env=config.command_env,
                                   extra_env_values=extra_values)
    else:
        message = OutboxTransport(config.outbox_path)
    email: Transport
    if config.email_transport == "smtp":
        email = SmtpTransport(host=config.smtp_host, port=config.smtp_port, user=config.smtp_user,
                              password=config.smtp_password, security=config.smtp_security,
                              from_addr=config.email_from)
    elif config.email_transport == "command":
        email = CommandTransport(config.email_command, extra_env=config.command_env,
                                 extra_env_values=extra_values)
    else:
        email = OutboxTransport(config.outbox_path)
    return {"message": message, "email": email}
