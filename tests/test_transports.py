"""Transport adapters against real files, real child processes and an in-test SMTP server."""
import base64
import json
import os
import smtplib
import socket
import stat
import sys
import threading
import time
from pathlib import Path

import pytest

from approved_send.config import Config
from approved_send.transports import (CommandTransport, OutboxTransport, SmtpTransport, Verdict, build_transports,
                                      normalize_verdict, sanitize_reason)

REPO = Path(__file__).resolve().parents[1]
ECHO = REPO / "examples" / "transports" / "echo_send.py"
MESSAGE_REQ = {"channel": "imessage", "service": "imessage", "handle": "+15550101000",
               "target": "imessage:+15550101000", "account": "default", "body": "hi 😀", "attempt_id": "a-1"}
EMAIL_REQ = {"channel": "email", "from": "owner@example.com", "to": ["Ann Example <ann@example.com>"],
             "cc": ["cc@example.test"], "bcc": ["hidden@example.test"], "subject": "Plans", "body": "Body text\n"}


# -- base -----------------------------------------------------------------------------------
def test_reason_sanitising_and_verdict_normalising():
    assert sanitize_reason("Imsg Error!") == "imsg_error"
    assert sanitize_reason("x" * 100) == "x" * 64
    assert sanitize_reason("???") is None and sanitize_reason(5) is None
    assert normalize_verdict("sent") == Verdict("unknown", "transport_raised")
    assert normalize_verdict(Verdict("maybe")) == Verdict("unknown", "transport_raised")
    assert normalize_verdict(Verdict("sent", None, "r" * 600)) == Verdict("sent", None, None)


# -- outbox ---------------------------------------------------------------------------------
def test_outbox_appends_private_json_lines(short_dir):
    path = short_dir / "box" / "outbox.jsonl"
    box = OutboxTransport(path)
    first = box.send(MESSAGE_REQ, 5)
    second = box.send(EMAIL_REQ, 5)
    assert first.state == second.state == "sent" and len(first.provider_ref) == 64
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    lines = [json.loads(line) for line in path.read_text().splitlines()]
    assert lines[0]["to"] == "+15550101000" and lines[0]["body"] == "hi 😀" and lines[0]["attempt_id"] == "a-1"
    assert lines[1]["subject"] == "Plans" and lines[1]["bcc"] == ["hidden@example.test"]
    assert lines[0]["at"].endswith("Z")


def test_outbox_failure_before_write_is_not_sent(short_dir):
    blocker = short_dir / "file"
    blocker.write_text("not a directory")
    assert OutboxTransport(blocker / "outbox.jsonl").send(MESSAGE_REQ, 5) == Verdict("not_sent", "outbox_unavailable")


def test_outbox_refuses_symlinked_file(short_dir):
    (short_dir / "elsewhere").write_text("")
    (short_dir / "outbox.jsonl").symlink_to(short_dir / "elsewhere")
    assert OutboxTransport(short_dir / "outbox.jsonl").send(MESSAGE_REQ, 5).state == "not_sent"
    assert (short_dir / "elsewhere").read_text() == ""


# -- command --------------------------------------------------------------------------------
def _script(dirpath: Path, name: str, body: str) -> Path:
    path = dirpath / name
    path.write_text(f"#!{sys.executable}\nimport json, os, sys, time\n{body}\n")
    path.chmod(0o700)
    return path


def test_command_echo_example_reports_sent():
    assert CommandTransport(ECHO).send(MESSAGE_REQ, 10) == Verdict("sent", None, "echo")


def test_command_receives_exact_request_on_stdin(short_dir):
    seen = short_dir / "seen.json"
    script = _script(short_dir, "rec.py", f"open({str(seen)!r}, 'w').write(sys.stdin.read())\n"
                                          "print(json.dumps({'status': 'sent', 'provider_ref': 'p1'}))")
    assert CommandTransport(script).send(MESSAGE_REQ, 10) == Verdict("sent", None, "p1")
    assert json.loads(seen.read_text()) == MESSAGE_REQ


def test_command_env_is_reduced_to_an_allowlist(short_dir, monkeypatch):
    monkeypatch.setenv("APPROVED_SEND_SMTP_PASSWORD", "hunter2")
    monkeypatch.setenv("IMSG_PATH", "/opt/example/imsg")
    out = short_dir / "env.json"
    script = _script(short_dir, "env.py", f"open({str(out)!r}, 'w').write(json.dumps(sorted(os.environ)))\n"
                                          "print(json.dumps({'status': 'sent'}))")
    CommandTransport(script, extra_env=("IMSG_PATH",)).send(MESSAGE_REQ, 10)
    names = set(json.loads(out.read_text()))
    assert "APPROVED_SEND_SMTP_PASSWORD" not in names and "IMSG_PATH" in names
    assert names <= {"PATH", "HOME", "LANG", "IMSG_PATH", "__CF_USER_TEXT_ENCODING", "LC_CTYPE"}


@pytest.mark.parametrize("body,expected", [
    ("print(json.dumps({'status': 'not_sent', 'reason': 'Rate Limited'})); sys.exit(3)",
     Verdict("not_sent", "Rate Limited")),
    ("print(json.dumps({'status': 'unknown', 'reason': 'imsg_error'})); sys.exit(1)", Verdict("unknown", "imsg_error")),
    ("sys.exit(2)", Verdict("unknown", "command_no_verdict")),
    ("print('{not json'); sys.exit(0)", Verdict("unknown", "command_no_verdict")),
    ("print(json.dumps({'status': 'delivered'}))", Verdict("unknown", "command_no_verdict")),
    ("print(json.dumps({'status': 'sent'})); print('trailing noise')", Verdict("unknown", "command_no_verdict")),
    ("print('progress'); print(json.dumps({'status': 'sent'}))", Verdict("sent")),
    ("sys.stdout.write('x' * (300 * 1024)); print(json.dumps({'status': 'sent'}))",
     Verdict("unknown", "command_no_verdict")),
])
def test_command_verdict_mapping(short_dir, body, expected):
    assert CommandTransport(_script(short_dir, "cmd.py", body)).send(MESSAGE_REQ, 10) == expected


def test_command_timeout_kills_the_process_group_and_is_unknown(short_dir):
    marker = short_dir / "child-alive"
    child = _script(short_dir, "child.py", f"time.sleep(3)\nopen({str(marker)!r}, 'w').write('x')")
    script = _script(short_dir, "hang.py", f"import subprocess\nsubprocess.Popen([{str(child)!r}])\ntime.sleep(30)")
    started = time.time()
    assert CommandTransport(script).send(MESSAGE_REQ, 0.5) == Verdict("unknown", "transport_timeout")
    assert time.time() - started < 10
    time.sleep(3.5)
    assert not marker.exists()  # the grandchild died with the group


def test_command_that_cannot_start_is_not_sent(short_dir):
    plain = short_dir / "not-executable.py"
    plain.write_text("print('hi')")
    plain.chmod(0o600)
    for command in (short_dir / "missing", plain, short_dir):
        assert CommandTransport(command).send(MESSAGE_REQ, 5) == Verdict("not_sent", "command_unavailable")


def test_command_path_must_be_absolute():
    with pytest.raises(ValueError):
        CommandTransport("echo_send.py")
    with pytest.raises(ValueError):
        CommandTransport("")


# -- SMTP -----------------------------------------------------------------------------------
class MiniSMTP:
    """Just enough ESMTP on 127.0.0.1 to exercise each verdict path."""

    def __init__(self, mode="ok", refuse=(), password="pw"):
        self.mode, self.refuse, self.password = mode, set(refuse), password
        self.messages: list[dict] = []
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(4)
        self.port = self.sock.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn):
        reader = conn.makefile("rb")

        def say(line):
            conn.sendall(line.encode() + b"\r\n")
        say("220 mini ESMTP")
        mail = {"rcpt": []}
        try:
            while line := reader.readline():
                cmd = line.decode().strip()
                up = cmd.upper()
                if up.startswith("EHLO"):
                    conn.sendall(b"250-mini\r\n250 AUTH PLAIN\r\n")
                elif up.startswith("AUTH PLAIN"):
                    secret = base64.b64decode(cmd.split()[2]).split(b"\0")[-1].decode()
                    say("235 ok" if secret == self.password else "535 no")
                elif up.startswith("MAIL FROM"):
                    mail = {"from": cmd[10:], "rcpt": []}
                    say("250 ok")
                elif up.startswith("RCPT TO"):
                    addr = cmd[8:].strip("<>")
                    if addr in self.refuse:
                        say("550 no such user")
                    else:
                        mail["rcpt"].append(addr)
                        say("250 ok")
                elif up == "DATA":
                    say("354 go ahead")
                    data = b""
                    while (chunk := reader.readline()) not in (b".\r\n", b""):
                        data += chunk
                    if self.mode == "close_after_data":
                        conn.close()
                        return
                    self.messages.append({**mail, "data": data.decode()})
                    say("250 queued")
                elif up == "RSET":
                    say("250 reset")
                elif up == "QUIT":
                    say("221 bye")
                    return
                else:
                    say("502 unsupported")
        except OSError:
            return
        finally:
            conn.close()

    def close(self):
        self.sock.close()


@pytest.fixture
def smtp_server():
    servers = []

    def make(**kw):
        servers.append(MiniSMTP(**kw))
        return servers[-1]
    yield make
    for server in servers:
        server.close()


def _smtp(port, **kw):
    args = dict(host="127.0.0.1", port=port, security="none", from_addr="owner@example.com")
    args.update(kw)
    return SmtpTransport(**args)


def test_smtp_sent_with_message_id_and_hidden_bcc(smtp_server):
    server = smtp_server()
    verdict = _smtp(server.port).send(EMAIL_REQ, 5)
    assert verdict.state == "sent" and verdict.provider_ref.startswith("<") and "@example.com>" in verdict.provider_ref
    [msg] = server.messages
    assert msg["rcpt"] == ["ann@example.com", "cc@example.test", "hidden@example.test"]
    assert "Subject: Plans" in msg["data"] and "Body text" in msg["data"]
    assert "hidden@example.test" not in msg["data"]  # Bcc is envelope-only


def test_smtp_display_name_from_produces_clean_message_id(smtp_server):
    server = smtp_server()
    display_from = "Assistant <owner@example.com>"
    req = {**EMAIL_REQ, "from": display_from}
    verdict = _smtp(server.port, from_addr=display_from).send(req, 5)
    assert verdict.state == "sent"
    assert verdict.provider_ref.endswith("@example.com>") and not verdict.provider_ref.endswith(">>")
    [msg] = server.messages
    assert msg["from"].strip("<>") == "owner@example.com"


def test_command_transport_uses_snapshotted_scoped_env_values(short_dir, monkeypatch):
    monkeypatch.delenv("CUSTOM_SCOPED_VAR", raising=False)
    out = short_dir / "env.json"
    script = _script(short_dir, "scoped.py",
                     f"open({str(out)!r}, 'w').write(json.dumps(os.environ.get('CUSTOM_SCOPED_VAR')))\n"
                     "print(json.dumps({'status': 'sent'}))")
    cfg = Config.from_env({
        "HOME": str(short_dir),
        "APPROVED_SEND_MESSAGE_TRANSPORT": "command",
        "APPROVED_SEND_MESSAGE_COMMAND": str(script),
        "APPROVED_SEND_COMMAND_ENV": "CUSTOM_SCOPED_VAR",
        "CUSTOM_SCOPED_VAR": "from-profile-scope",
    })
    assert build_transports(cfg)["message"].send(MESSAGE_REQ, 10).state == "sent"
    assert json.loads(out.read_text()) == "from-profile-scope"


def test_smtp_auth_failure_is_not_sent(smtp_server, monkeypatch):
    server = smtp_server(password="other")
    monkeypatch.setattr(smtplib.SMTP, "starttls", lambda self, context=None: (220, b"ok"))
    assert _smtp(server.port, security="starttls", user="owner", password="pw").send(EMAIL_REQ, 5) == Verdict(
        "not_sent", "smtp_auth_failed")
    assert server.messages == []


def test_smtp_refuses_cleartext_login_with_security_none(smtp_server):
    with pytest.raises(ValueError, match="security|SECURITY"):
        SmtpTransport(host="mail.example.com", from_addr="owner@example.com", security="none", user="owner")
    with pytest.raises(ValueError, match="security|SECURITY"):
        SmtpTransport(host="mail.example.com", from_addr="owner@example.com", security="none", password="pw")
    for cred in ({"APPROVED_SEND_SMTP_USER": "owner"}, {"APPROVED_SEND_SMTP_PASSWORD": "pw"}):
        with pytest.raises(ValueError, match="security|SECURITY"):
            Config.from_env({"HOME": "/tmp", "APPROVED_SEND_EMAIL_TRANSPORT": "smtp",
                             "APPROVED_SEND_SMTP_SECURITY": "none", **cred})
    # Unauthenticated local relay on security=none remains allowed
    server = smtp_server()
    assert _smtp(server.port, security="none").send(EMAIL_REQ, 5).state == "sent"


def test_smtp_any_refused_recipient_aborts_before_data(smtp_server):
    server = smtp_server(refuse={"cc@example.test"})
    assert _smtp(server.port).send(EMAIL_REQ, 5) == Verdict("not_sent", "smtp_refused")
    assert server.messages == []


def test_smtp_connection_lost_after_data_is_unknown(smtp_server):
    server = smtp_server(mode="close_after_data")
    assert _smtp(server.port).send(EMAIL_REQ, 5) == Verdict("unknown", "smtp_unresolved")


def test_smtp_connect_failure_is_not_sent():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]  # closed again: nothing listens here
    assert _smtp(port).send(EMAIL_REQ, 2) == Verdict("not_sent", "smtp_connect_failed")


def test_smtp_starttls_unsupported_is_not_sent(smtp_server):
    server = smtp_server()
    assert _smtp(server.port, security="starttls").send(EMAIL_REQ, 5) == Verdict("not_sent", "smtp_tls_failed")


def test_smtp_config_is_validated_and_password_never_shown():
    with pytest.raises(ValueError):
        SmtpTransport(host="", from_addr="owner@example.com")
    with pytest.raises(ValueError):
        SmtpTransport(host="mail.example.com", from_addr="")
    with pytest.raises(ValueError):
        SmtpTransport(host="mail.example.com", from_addr="owner@example.com", security="tls1.0")
    assert "hunter2" not in repr(SmtpTransport(host="mail.example.com", from_addr="owner@example.com",
                                               password="hunter2"))


# -- factory --------------------------------------------------------------------------------
def test_build_transports_from_config(short_dir):
    base = dict(owner_id="424242", home=short_dir, db_path=short_dir / "db", outbox_path=short_dir / "o.jsonl")
    default = build_transports(Config(**base))
    assert isinstance(default["message"], OutboxTransport) and isinstance(default["email"], OutboxTransport)
    custom = build_transports(Config(**base, message_transport="command", message_command=str(ECHO),
                                     email_transport="smtp", smtp_host="mail.example.com",
                                     email_from="owner@example.com"))
    assert isinstance(custom["message"], CommandTransport) and isinstance(custom["email"], SmtpTransport)
    with pytest.raises(ValueError):
        build_transports(Config(**base, email_transport="smtp"))
