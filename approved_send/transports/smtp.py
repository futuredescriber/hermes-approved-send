"""SMTP transport (stdlib ``smtplib``), plain-text email only.

Safety properties:
- Phases are separated so the verdict is honest. Connect, TLS, login, MAIL FROM and every
  RCPT TO happen before any message data is offered; a failure there is ``not_sent``. If any
  recipient is refused, the transaction is reset before DATA, so nobody receives a partial send.
- Once DATA has been entered, any error or timeout is ``unknown``: the server may have
  accepted the message even if the reply was lost.
- ``sent`` means the server answered 250 to the message data (accepted for delivery), not
  that it reached the recipient's inbox. The Message-ID is returned as the provider reference.
- The password and message bodies are never logged.
"""
from __future__ import annotations

import smtplib
import ssl
from email.message import EmailMessage
from email.utils import formatdate, getaddresses, make_msgid

from .base import Verdict

SECURITY_MODES = ("starttls", "ssl", "none")


class SmtpTransport:
    def __init__(self, *, host: str, from_addr: str, port: int = 587, user: str = "", password: str = "",
                 security: str = "starttls", name: str = "smtp"):
        if not host:
            raise ValueError("the SMTP transport needs APPROVED_SEND_SMTP_HOST")
        if not from_addr or "@" not in from_addr:
            raise ValueError("the SMTP transport needs APPROVED_SEND_EMAIL_FROM")
        if security not in SECURITY_MODES:
            raise ValueError(f"APPROVED_SEND_SMTP_SECURITY must be one of {', '.join(SECURITY_MODES)}")
        if security == "none" and (user or password):
            raise ValueError("refusing SMTP authentication with APPROVED_SEND_SMTP_SECURITY=none; use starttls or ssl")
        self.host, self.port, self.user, self.security, self.name = host, int(port), user, security, name
        self.from_addr = from_addr
        self._password = password

    def __repr__(self) -> str:  # never show the password
        return f"SmtpTransport(host={self.host!r}, port={self.port}, security={self.security!r})"

    def _message(self, request: dict) -> tuple[EmailMessage, str, list[str]]:
        sender = getaddresses([request["from"]])[0][1]
        recipients = [a for _, a in getaddresses(request["to"] + request["cc"] + request["bcc"]) if a]
        msg = EmailMessage()
        msg["From"] = request["from"]
        msg["To"] = ", ".join(request["to"])
        if request["cc"]:
            msg["Cc"] = ", ".join(request["cc"])
        msg["Subject"] = request["subject"]
        msg["Date"] = formatdate(localtime=True)
        domain = sender.rpartition("@")[2] or None
        msg["Message-ID"] = make_msgid(domain=domain)
        msg.set_content(request["body"])
        return msg, sender, recipients

    def send(self, request: dict, timeout_s: float) -> Verdict:
        try:
            msg, sender, recipients = self._message(request)
        except (KeyError, TypeError, ValueError, IndexError):
            return Verdict("not_sent", "smtp_refused")
        client = None
        try:
            try:
                if self.security == "ssl":
                    client = smtplib.SMTP_SSL(self.host, self.port, timeout=timeout_s,
                                              context=ssl.create_default_context())
                else:
                    client = smtplib.SMTP(self.host, self.port, timeout=timeout_s)
                client.ehlo()
            except (OSError, smtplib.SMTPException):
                return Verdict("not_sent", "smtp_connect_failed")
            if self.security == "starttls":
                try:
                    client.starttls(context=ssl.create_default_context())
                    client.ehlo()
                except (OSError, smtplib.SMTPException):
                    return Verdict("not_sent", "smtp_tls_failed")
            if self.user:
                try:
                    client.login(self.user, self._password)
                except (OSError, smtplib.SMTPException):
                    return Verdict("not_sent", "smtp_auth_failed")
            try:
                code, _ = client.mail(sender)
                refused = code != 250 or any(client.rcpt(addr)[0] not in (250, 251) for addr in recipients)
            except (OSError, smtplib.SMTPException):
                return Verdict("not_sent", "smtp_refused")
            if refused:
                _quietly(client.rset)
                return Verdict("not_sent", "smtp_refused")
            try:  # from here on the server may hold the message: only 250 is a verdict
                code, _ = client.data(msg.as_bytes())
            except (OSError, smtplib.SMTPException):
                return Verdict("unknown", "smtp_unresolved")
            if code != 250:
                return Verdict("unknown", "smtp_unresolved")
            return Verdict("sent", None, str(msg["Message-ID"]))
        finally:
            if client is not None:
                _quietly(client.quit)
                _quietly(client.close)


def _quietly(fn) -> None:
    try:
        fn()
    except (OSError, smtplib.SMTPException):
        pass
