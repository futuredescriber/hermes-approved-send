import json
import re
import subprocess
import sys
import types
from pathlib import Path

import pytest

import approved_send
from approved_send.config import Config
from fakes import FakeApplication, FakeBot, LoopThread

PLUGIN_DIR = Path(approved_send.__file__).resolve().parent
REPO = PLUGIN_DIR.parent


class FakeCtx:
    def __init__(self):
        self.tools = {}
        self.platform = {}

    def register_tool(self, name, toolset, schema, handler, **kw):
        self.tools[name] = (toolset, schema, handler)

    def register_platform_handler(self, platform, factory):
        self.platform.setdefault(platform, []).append(factory)


def _manifest_list(key: str) -> list[str]:
    text = (PLUGIN_DIR / "plugin.yaml").read_text()
    block = re.search(rf"^{key}:\n((?:  - .+\n)+)", text, re.M)
    return [line.strip()[2:] for line in block.group(1).splitlines()]


@pytest.fixture
def ctx(monkeypatch, short_dir):
    monkeypatch.setenv("APPROVED_SEND_HOME", str(short_dir / "home"))
    monkeypatch.setenv("APPROVED_SEND_OWNER_TELEGRAM_ID", "424242")
    ctx = FakeCtx()
    approved_send.register(ctx)
    return ctx


def test_register_is_side_effect_free(ctx, short_dir):
    assert not (short_dir / "home").exists()  # no state dir, DB or outbox at register time
    assert len(ctx.platform["telegram"]) == 1


def test_registered_tools_match_the_manifest(ctx):
    assert set(ctx.tools) == set(_manifest_list("provides_tools")) == {
        "approved_send_message", "approved_send_email", "approved_send_status"}
    assert {t[0] for t in ctx.tools.values()} == {"approved_send"}


def test_manifest_requires_the_owner_id():
    text = (PLUGIN_DIR / "plugin.yaml").read_text()
    assert "- name: APPROVED_SEND_OWNER_TELEGRAM_ID" in text and "manifest_version: 2" in text


def test_schemas_are_closed_and_expose_no_host_fields(ctx):
    for _, schema, _ in ctx.tools.values():
        params = schema["parameters"]
        assert params["additionalProperties"] is False
        assert not {"grant", "envelope", "digest", "from", "account", "owner", "chat_id"} & set(params["properties"])
        assert set(params["required"]) <= set(params["properties"])


def test_shield_body_is_an_optional_boolean_on_both_draft_tools_only(ctx):
    for name in ("approved_send_message", "approved_send_email"):
        params = ctx.tools[name][1]["parameters"]
        assert params["properties"]["shield_body"]["type"] == "boolean"
        assert "shield_body" not in params["required"]
    assert "shield_body" not in ctx.tools["approved_send_status"][1]["parameters"]["properties"]


@pytest.mark.parametrize("name,args", [
    ("approved_send_message", {"target": "imessage:+15550101000", "message": "x"}),
    ("approved_send_email", {"to": "ann@example.com", "subject": "s", "body": "b"}),
    ("approved_send_status", {"draft_id": "d" + "0" * 24}),
])
def test_handlers_refuse_outside_the_owner_chat_and_return_json(ctx, short_dir, name, args):
    out = json.loads(ctx.tools[name][2](args))  # no Hermes gateway session here
    assert out == {"status": "refused", "error": "approved-send tools work only for the owner in their private "
                                                 "Telegram chat."}
    assert not (short_dir / "home").exists()


def test_handlers_never_raise(ctx):
    assert json.loads(ctx.tools["approved_send_message"][2]("not a dict"))["status"] == "refused"

    def boom(args):
        raise RuntimeError("body text must not leak")
    out = json.loads(approved_send._json_handler(boom)({}))
    assert out == {"status": "error", "error": "Internal error; nothing was sent."}


def test_importing_and_registering_does_not_import_telegram():
    code = ("import sys; sys.path.insert(0, sys.argv[1]); import approved_send, approved_send.core\n"
            "class C:\n  def __getattr__(self, n): return lambda *a, **k: None\n"
            "approved_send.register(C()); assert 'telegram' not in sys.modules, 'telegram imported'")
    result = subprocess.run([sys.executable, "-c", code, str(REPO)], capture_output=True, text=True,
                            env={"HOME": "/nonexistent-home", "PATH": "/usr/bin:/bin"})
    assert result.returncode == 0, result.stderr


def test_missing_owner_disables_tools(monkeypatch, short_dir):
    monkeypatch.setenv("APPROVED_SEND_HOME", str(short_dir / "home"))
    monkeypatch.delenv("APPROVED_SEND_OWNER_TELEGRAM_ID", raising=False)
    core = approved_send.build_core()
    core.session_reader = lambda: {"platform": "telegram", "chat_id": "1", "chat_type": "dm", "user_id": "1"}
    out = core.tool_message({"target": "imessage:+15550101000", "message": "x"})
    assert out["status"] == "refused" and "APPROVED_SEND_OWNER_TELEGRAM_ID" in out["error"]


def test_telegram_factory_wires_each_application_exactly_once(short_dir):
    core = approved_send.build_core({"APPROVED_SEND_HOME": str(short_dir / "home"),
                                     "APPROVED_SEND_OWNER_TELEGRAM_ID": "424242"})
    bot = FakeBot()
    app = FakeApplication(bot)
    loop = LoopThread()
    try:
        loop.call(core.telegram_factory, app, None)
        loop.call(core.telegram_factory, app, None)  # reconnect re-runs the factory on the same Application
        assert [h.pattern for h in app.handlers] == [r"^apsd:"]
        rebuilt = FakeApplication(bot)
        loop.call(core.telegram_factory, rebuilt, None)
        assert [h.pattern for h in rebuilt.handlers] == [r"^apsd:"]
    finally:
        loop.call(core.shutdown)
        loop.stop()


def test_config_defaults_and_overrides(short_dir):
    cfg = Config.from_env({"HERMES_HOME": str(short_dir), "APPROVED_SEND_OWNER_TELEGRAM_ID": " 424242 "})
    assert cfg.owner_id == "424242" and cfg.home == short_dir / "approved-send"
    assert cfg.db_path == short_dir / "approved-send" / "approved-send.sqlite"
    assert (cfg.card_ttl_s, cfg.grant_ttl_s, cfg.max_body_chars, cfg.transport_timeout_s) == (600, 60, 4000, 120)
    assert (cfg.message_transport, cfg.email_transport, cfg.smtp_security) == ("outbox", "outbox", "starttls")
    assert cfg.command_env == ("IMSG_PATH",)
    assert cfg.shield_body is False  # cards show the body unless shielding is switched on
    cfg = Config.from_env({"HOME": str(short_dir), "APPROVED_SEND_SMTP_PASSWORD": "hunter2",
                           "APPROVED_SEND_COMMAND_ENV": "IMSG_PATH, MY_VAR", "APPROVED_SEND_GRANT_TTL_S": "30"})
    assert cfg.home == short_dir / ".hermes" / "approved-send" and cfg.grant_ttl_s == 30
    assert cfg.command_env == ("IMSG_PATH", "MY_VAR") and "hunter2" not in repr(cfg)


@pytest.mark.parametrize("raw,expected", [("1", True), ("true", True), (" Yes ", True), ("ON", True),
                                          ("0", False), ("false", False), ("no", False), ("off", False),
                                          ("", False)])
def test_shield_body_flag_is_read_from_the_environment(raw, expected):
    cfg = Config.from_env({"HOME": "/tmp", "APPROVED_SEND_SHIELD_BODY": raw})
    assert cfg.shield_body is expected


@pytest.mark.parametrize("env", [{"APPROVED_SEND_MESSAGE_TRANSPORT": "carrier-pigeon"},
                                 {"APPROVED_SEND_CARD_TTL_S": "soon"}, {"APPROVED_SEND_GRANT_TTL_S": "0"},
                                 {"APPROVED_SEND_SMTP_SECURITY": "maybe"}, {"APPROVED_SEND_COMMAND_ENV": "A-B"},
                                 {"APPROVED_SEND_SHIELD_BODY": "sometimes"}])
def test_config_rejects_bad_values(env):
    with pytest.raises(ValueError):
        Config.from_env({"HOME": "/tmp", **env})


def test_config_honors_hermes_secret_scope_over_os_environ(monkeypatch, short_dir):
    monkeypatch.setenv("APPROVED_SEND_OWNER_TELEGRAM_ID", "999999")
    monkeypatch.setenv("APPROVED_SEND_SMTP_PASSWORD", "wrong-env-pw")
    scoped = {
        "APPROVED_SEND_HOME": str(short_dir / "scoped"),
        "APPROVED_SEND_OWNER_TELEGRAM_ID": "424242",
        "APPROVED_SEND_SMTP_PASSWORD": "profile-scoped-secret",
        "APPROVED_SEND_COMMAND_ENV": "IMSG_PATH, CUSTOM_TOKEN",
        "CUSTOM_TOKEN": "scoped-token-value",
    }
    agent_pkg = types.ModuleType("agent")
    secret_mod = types.ModuleType("agent.secret_scope")
    secret_mod.get_secret = lambda name, default=None: scoped.get(name, default)
    agent_pkg.secret_scope = secret_mod
    monkeypatch.setitem(sys.modules, "agent", agent_pkg)
    monkeypatch.setitem(sys.modules, "agent.secret_scope", secret_mod)

    cfg = Config.from_env()
    assert cfg.owner_id == "424242"
    assert cfg.home == short_dir / "scoped"
    assert cfg.smtp_password == "profile-scoped-secret"
    assert dict(cfg.command_env_values) == {"CUSTOM_TOKEN": "scoped-token-value"}
    assert "profile-scoped-secret" not in repr(cfg) and "scoped-token-value" not in repr(cfg)


def test_read_trusted_session_uses_public_get_session_env_seam(monkeypatch):
    values = {
        "HERMES_SESSION_PLATFORM": "telegram",
        "HERMES_SESSION_CHAT_ID": "424242",
        "HERMES_SESSION_CHAT_TYPE": "private",
        "HERMES_SESSION_USER_ID": "424242",
        "HERMES_CRON_SESSION": "",
    }
    gw_pkg = types.ModuleType("gateway")
    sc_mod = types.ModuleType("gateway.session_context")
    sc_mod.get_session_env = lambda name, default="": values.get(name, default)
    gw_pkg.session_context = sc_mod
    monkeypatch.setitem(sys.modules, "gateway", gw_pkg)
    monkeypatch.setitem(sys.modules, "gateway.session_context", sc_mod)

    assert approved_send.read_trusted_session() == {
        "platform": "telegram", "chat_id": "424242", "chat_type": "private", "user_id": "424242", "cron": "",
    }

    def boom(_name, _default=""):
        raise RuntimeError("context error")
    sc_mod.get_session_env = boom
    assert approved_send.read_trusted_session() == {}


def test_manifest_and_catalog_requires_hermes_match():
    manifest = (PLUGIN_DIR / "plugin.yaml").read_text()
    catalog = (REPO / "docs" / "catalog-entry.yaml").read_text()
    m_ver = re.search(r'^requires_hermes:\s*"([^"]+)"', manifest, re.M)
    c_ver = re.search(r'^requires_hermes:\s*"([^"]+)"', catalog, re.M)
    assert m_ver and c_ver and m_ver.group(1) == c_ver.group(1)


def test_default_home_uses_profile_hermes_home_over_process_env(monkeypatch, short_dir):
    process_home = short_dir / "process-hermes"
    profile_home = short_dir / "profile-b"
    monkeypatch.delenv("APPROVED_SEND_HOME", raising=False)
    monkeypatch.delenv("APPROVED_SEND_DB", raising=False)
    monkeypatch.delenv("APPROVED_SEND_OUTBOX", raising=False)
    monkeypatch.setenv("HERMES_HOME", str(process_home))
    hc_mod = types.ModuleType("hermes_constants")
    hc_mod.get_hermes_home = lambda: profile_home
    monkeypatch.setitem(sys.modules, "hermes_constants", hc_mod)

    core = approved_send.build_core()
    expected = profile_home / "approved-send"
    assert core.cfg.home == expected
    assert core.cfg.db_path == expected / "approved-send.sqlite"
    assert core.cfg.outbox_path == expected / "outbox.jsonl"

    explicit = short_dir / "custom-home"
    monkeypatch.setenv("APPROVED_SEND_HOME", str(explicit))
    assert Config.from_env().home == explicit
