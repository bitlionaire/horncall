"""Remote control (0.9.0): a task-end hook waits for the next instruction from the phone and hands it to the AI."""

import importlib.util
import io
import json
import subprocess
import time
from pathlib import Path

import pytest

from approver import agents, crypto, entry, hook, install, protocol
from approver.config import Config, State
from approver.link import Link
from test_hook import device_key

ROOT = Path(__file__).resolve().parent.parent
REMOTE_AGENTS = ["claude", "codex", "codebuddy", "copilot", "gemini", "opencode"]
TEXT = "please refactor the zebra module"


class Relay:
    """In-memory relay: records statuses, lets a fake phone react to them, replays topic-res to subscribers."""

    def __init__(self, on_status=None, during_wait=None):
        self.topics: dict[str, list[str]] = {}
        self.on_status = on_status
        self.during_wait = during_wait
        self.statuses: list[dict] = []
        self.key = None

    def publish(self, topic, body, timeout=15, priority=4):
        self.topics.setdefault(topic, []).append(body)
        message = crypto.open_envelope(self.key, topic, body)
        if message.get("type") == "status":
            self.statuses.append(message)
            if self.on_status:
                self.on_status(message, self)

    def push_response(self, message: dict) -> None:
        topic = crypto.derive_topic(self.key, "res")
        self.topics.setdefault(topic, []).append(crypto.seal(self.key, topic, message))

    def subscribe(self, topic, since, deadline, on_open=None, stop=None, stop_check_s=None):
        for body in list(self.topics.get(topic, [])):
            yield body
        if self.during_wait:
            callback, self.during_wait = self.during_wait, None
            callback()
        while time.time() < deadline:  # a quiet relay: only the stop check and the deadline end it
            if stop is not None and stop():
                return
            time.sleep(0.01)


def factory(relay):
    def make(key, server):
        relay.key = key
        return Link(key, server, transport=relay)
    return make


def sign(message: dict, phone) -> dict:
    message["pub"], message["sig"] = phone[0], phone[1](protocol.signed_prompt_payload(message))
    return message


def configure(phone=None, **config):
    config.setdefault("signed_only", True)
    Config(key=crypto.new_key(), device_name="PC", phones=[{"pub": phone[0], "added": 1}] if phone else [],
           **config).save()
    State(mode="on").save()


def idle(agent, relay, monkeypatch, wait_s=None, session="s1", stdout=None):
    monkeypatch.setenv("HORNCALL_EVENT_T", repr(time.time()))
    if wait_s is not None:
        monkeypatch.setattr(hook, "_wait_seconds", lambda config: wait_s)
    out = stdout or io.StringIO()
    payload = json.dumps({"session_id": session, "cwd": "/repo"})
    assert hook.run_event(io.StringIO(payload), agent, "idle", factory(relay), stdout=out) == 0
    return out.getvalue()


def phone_prompts(phone, text=TEXT, **change):
    """A phone that answers the idle status with a signed prompt (fields can be changed to make it invalid)."""
    def on_status(status, relay):
        if "listen_id" not in status:
            return
        message = protocol.make_prompt(change.pop("id", status["listen_id"]), text)
        message.update(change)
        relay.push_response(sign(message, phone) if phone else message)
    return on_status


@pytest.mark.parametrize("agent", REMOTE_AGENTS)
def test_a_trusted_prompt_continues_the_session(approver_home, monkeypatch, agent):
    phone = device_key()
    configure(phone)
    relay = Relay(phone_prompts(phone))
    out = idle(agent, relay, monkeypatch)
    expected = json.dumps(agents.get(agent).continue_output(agents.get(agent).phone_instruction(TEXT)))
    # Copilot prints a progress line first; the answer is the last line.
    assert out.splitlines()[-1] == expected
    if agent != "copilot":
        assert out == expected
    [status] = relay.statuses
    assert status["state"] == "idle" and status["listen_id"] and status["listen_until"] > time.time()


def test_prompt_end_ends_silently(approver_home, monkeypatch):
    phone = device_key()
    configure(phone)

    def on_status(status, relay):
        relay.push_response(sign(protocol.make_prompt_end(status["listen_id"]), phone))
    assert idle("claude", Relay(on_status), monkeypatch) == ""
    assert '"listen-ended"' in (approver_home / "hook.log").read_text(encoding="utf-8")


def test_timeout_is_silent(approver_home, monkeypatch):
    configure(device_key())
    assert idle("claude", Relay(), monkeypatch, wait_s=1) == ""
    assert '"listen-timeout"' in (approver_home / "hook.log").read_text(encoding="utf-8")


def test_untrusted_unsigned_wrong_id_and_stale_prompts_are_ignored(approver_home, monkeypatch):
    phone = device_key()
    configure(phone)
    stranger = device_key()
    cases = {
        "untrusted": lambda: Relay(phone_prompts(stranger)),
        "unsigned": lambda: Relay(phone_prompts(None)),
        "wrong id": lambda: Relay(phone_prompts(phone, id="not-the-listen-id")),
        "stale": lambda: Relay(phone_prompts(phone, ts=int(time.time()) - 3600)),
    }
    for name, make_relay in cases.items():
        assert idle("claude", make_relay(), monkeypatch, wait_s=1) == "", name
    log = (approver_home / "hook.log").read_text(encoding="utf-8")
    assert '"reason": "unknown-phone"' in log and '"reason": "unsigned"' in log


def test_an_unsigned_prompt_never_passes_even_in_a_pairing_from_before_signatures(approver_home, monkeypatch):
    # No trusted phone yet and signed_only False: phones.judge lets unsigned ANSWERS through (grace period of old
    # pairings). An instruction becomes the agent's next order, so unsigned must still be ignored.
    configure(None, signed_only=False)
    out = idle("claude", Relay(phone_prompts(None)), monkeypatch, wait_s=1)
    assert out == ""
    assert '"reason": "unsigned"' in (approver_home / "hook.log").read_text(encoding="utf-8")


def test_remote_control_sends_the_answer_even_with_replies_off(approver_home, monkeypatch):
    monkeypatch.setattr(hook.reply, "read", lambda agent, raw: "ANSWER START")
    configure(device_key(), send_replies=False)
    relay = Relay()
    idle("claude", relay, monkeypatch, wait_s=1)
    assert relay.statuses[0]["reply"] == "ANSWER START"


def test_without_remote_control_replies_stay_opt_in(approver_home, monkeypatch):
    monkeypatch.setattr(hook.reply, "read", lambda agent, raw: "ANSWER START")
    configure(device_key(), send_replies=False, remote=False)
    relay = Relay()
    idle("claude", relay, monkeypatch)
    assert "reply" not in relay.statuses[0]


def test_a_tampered_text_fails_the_signature(approver_home, monkeypatch):
    phone = device_key()
    configure(phone)

    def on_status(status, relay):
        message = sign(protocol.make_prompt(status["listen_id"], "harmless"), phone)
        message["text"] = "rm -rf everything"
        relay.push_response(message)
    assert idle("claude", Relay(on_status), monkeypatch, wait_s=1) == ""
    assert '"reason": "bad-signature"' in (approver_home / "hook.log").read_text(encoding="utf-8")


def test_typing_at_the_pc_ends_the_wait_quickly(approver_home, monkeypatch):
    configure(device_key())

    def user_types():
        later = time.time() + 5
        monkeypatch.setenv("HORNCALL_EVENT_T", repr(later))
        payload = json.dumps({"session_id": "s1", "cwd": "/repo"})
        hook.run_event(io.StringIO(payload), "claude", "working", factory(relay))

    relay = Relay(during_wait=user_types)
    started = time.time()
    assert idle("claude", relay, monkeypatch, wait_s=600) == ""
    assert time.time() - started < 10
    assert '"reason": "newer-start"' in (approver_home / "hook.log").read_text(encoding="utf-8")


def test_horncall_switched_off_ends_the_wait(approver_home, monkeypatch):
    configure(device_key())
    relay = Relay(during_wait=lambda: State(mode="off").save())
    started = time.time()
    assert idle("claude", relay, monkeypatch, wait_s=600) == ""
    assert time.time() - started < 10
    assert '"reason": "off"' in (approver_home / "hook.log").read_text(encoding="utf-8")


def test_remote_off_or_horncall_off_does_not_wait(approver_home, monkeypatch):
    phone = device_key()
    configure(phone, remote=False)
    relay = Relay(phone_prompts(phone))
    assert idle("claude", relay, monkeypatch) == ""
    [status] = relay.statuses
    assert "listen_id" not in status and "listen_until" not in status
    configure(phone)
    State(mode="off").save()
    relay = Relay(phone_prompts(phone))
    assert idle("claude", relay, monkeypatch) == "" and relay.statuses == []


def test_the_prompt_text_never_reaches_the_log(approver_home, monkeypatch):
    phone = device_key()
    configure(phone)
    assert idle("claude", Relay(phone_prompts(phone)), monkeypatch)
    log = (approver_home / "hook.log").read_text(encoding="utf-8")
    assert '"prompt-received"' in log and f'"chars": {len(TEXT)}' in log
    assert TEXT not in log and "zebra" not in log


def test_working_events_never_listen(approver_home, monkeypatch):
    configure(device_key())
    relay = Relay()
    out = io.StringIO()
    hook.run_event(io.StringIO('{"session_id": "s1"}'), "claude", "working", factory(relay), stdout=out)
    assert out.getvalue() == "" and "listen_id" not in relay.statuses[0]


# --- trust and timing fixes (R1-T10) -----------------------------------------------------------------------

def _after_judge(monkeypatch, action):
    """Run `action` right after the trust check said "ok": the state changes between the check and the output."""
    from approver import phones
    original = phones.judge

    def judge(*args, **kwargs):
        verdict = original(*args, **kwargs)
        if verdict == "ok":
            action()
        return verdict
    monkeypatch.setattr(hook.phones, "judge", judge)


def _stopped_for(approver_home, reason):
    lines = (approver_home / "hook.log").read_text(encoding="utf-8").splitlines()
    return any('"listen-stopped"' in line and f'"reason": "{reason}"' in line for line in lines)


def test_a_prompt_never_enrols_a_phone(approver_home, monkeypatch):
    configure(None)  # no trusted phone at all: an approval answer would enrol the first signing phone
    stranger = device_key()
    assert idle("claude", Relay(phone_prompts(stranger)), monkeypatch, wait_s=1) == ""
    assert Config.load().phones == []
    log = (approver_home / "hook.log").read_text(encoding="utf-8")
    assert '"reason": "unknown-phone"' in log and "phone-joined" not in log
    # An open pairing window does not change that either.
    configure(None, pairing_until=time.time() + 300)
    assert idle("claude", Relay(phone_prompts(stranger)), monkeypatch, wait_s=1) == ""
    assert Config.load().phones == []


def test_a_forgotten_phone_gets_no_continuation(approver_home, monkeypatch):
    phone = device_key()
    configure(phone)

    def forget():
        config = Config.load()
        config.phones = []
        config.save()
    _after_judge(monkeypatch, forget)
    assert idle("claude", Relay(phone_prompts(phone)), monkeypatch) == ""
    assert _stopped_for(approver_home, "forgotten")


def test_remote_turned_off_while_waiting_gets_no_continuation(approver_home, monkeypatch):
    phone = device_key()
    configure(phone)

    def remote_off():
        config = Config.load()
        config.remote = False
        config.save()
    _after_judge(monkeypatch, remote_off)
    assert idle("claude", Relay(phone_prompts(phone)), monkeypatch) == ""
    assert _stopped_for(approver_home, "remote-off")


def test_mode_off_after_the_prompt_arrived_gets_no_continuation(approver_home, monkeypatch):
    phone = device_key()
    configure(phone)
    _after_judge(monkeypatch, lambda: State(mode="off").save())
    assert idle("claude", Relay(phone_prompts(phone)), monkeypatch) == ""
    assert _stopped_for(approver_home, "mode-off")


def test_a_newer_start_after_the_prompt_arrived_gets_no_continuation(approver_home, monkeypatch):
    phone = device_key()
    configure(phone)

    def user_types():
        monkeypatch.setenv("HORNCALL_EVENT_T", repr(time.time() + 5))
        hook.run_event(io.StringIO(json.dumps({"session_id": "s1", "cwd": "/repo"})), "claude", "working",
                       factory(relay))
    relay = Relay(phone_prompts(phone))
    _after_judge(monkeypatch, user_types)
    assert idle("claude", relay, monkeypatch) == ""
    assert _stopped_for(approver_home, "newer-start")


def test_an_expired_listen_gets_no_continuation(approver_home, monkeypatch):
    phone = device_key()
    configure(phone)
    _after_judge(monkeypatch, lambda: time.sleep(1.6))
    assert idle("claude", Relay(phone_prompts(phone)), monkeypatch, wait_s=1) == ""
    assert _stopped_for(approver_home, "expired")


def test_an_invalid_message_with_the_same_id_does_not_consume_the_real_one(approver_home, monkeypatch):
    phone = device_key()
    configure(phone)
    stranger = device_key()

    def on_status(status, relay):
        bad = sign(protocol.make_prompt(status["listen_id"], "evil"), stranger)
        bad["id"] = status["listen_id"]
        relay.push_response(bad)
        relay.push_response(sign(protocol.make_prompt(status["listen_id"], TEXT), phone))
    out = idle("claude", Relay(on_status), monkeypatch)
    assert out == json.dumps(agents.get("claude").continue_output(agents.get("claude").phone_instruction(TEXT)))


class _Clock:
    """A fake `time` module for the transport: every blocking call advances it."""

    def __init__(self):
        self.now = 1000.0

    def time(self):
        return self.now

    monotonic = time

    def sleep(self, seconds):
        self.now += seconds

    def strftime(self, *args):
        return ""


def test_a_trickling_stream_cannot_overrun_the_deadline(monkeypatch):
    from approver import transport
    clock = _Clock()
    monkeypatch.setattr(transport, "time", clock)
    message = json.dumps({"event": "message", "id": "1", "message": "late"}).encode()

    class Resp:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def readline(self, limit=-1):
            clock.now += 1  # every read is slow (a trickle)
            return message + b"\n"

    def urlopen(req, timeout=None):
        clock.now += 1  # slow headers
        return Resp()
    monkeypatch.setattr(transport.urllib.request, "urlopen", urlopen)
    deadline = clock.now + 10.5
    got = list(transport.Ntfy("http://x").subscribe("t", 0, deadline))
    assert clock.now - deadline <= 2  # bounded by the deadline plus at most one slow read
    assert len(got) == 9  # the reads at +2..+10 count; the one at +11 came back past the deadline and is dropped


# --- the foreground / background decision --------------------------------------------------------------------

def _launcher():
    spec = importlib.util.spec_from_file_location("launcher_remote", ROOT / "plugin" / "hooks" / "approver_launcher.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_entry_and_launcher_decide_the_same_way(approver_home):
    launcher = _launcher()
    assert entry.REMOTE_AGENTS == launcher.REMOTE_AGENTS
    for name in entry.REMOTE_AGENTS:
        assert agents.get(name).continue_output("x") is not None
    configure(device_key())
    for module in (entry, launcher):
        assert module.remote_foreground(["event", "claude", "idle"])
        assert not module.remote_foreground(["event", "claude", "working"])
        assert not module.remote_foreground(["event", "nope", "idle"])
        assert not module.remote_foreground(["hook", "claude"])
    (approver_home / "config.json").write_text(json.dumps({"remote": False}), encoding="utf-8")
    for module in (entry, launcher):
        assert not module.remote_foreground(["event", "claude", "idle"])
        # `codebuddy -p` kills a detached sender: its idle goes out in the foreground even with remote off.
        assert module.remote_foreground(["event", "codebuddy", "idle"])
        assert not module.remote_foreground(["event", "codebuddy", "working"])
    assert entry.KILLS_BACKGROUND == launcher.KILLS_BACKGROUND


def test_launcher_keeps_idle_in_the_foreground_only_when_remote_is_on(approver_home, monkeypatch, tmp_path):
    configure(device_key())
    launcher = _launcher()
    ran, spawned = [], []
    monkeypatch.setattr(launcher, "venv_python", lambda: tmp_path)
    monkeypatch.setattr(launcher, "run_in_venv", lambda args, **kw: ran.append(args) or 0)
    monkeypatch.setattr(launcher, "maybe_auto_update", lambda: None)
    monkeypatch.setattr(launcher.subprocess, "Popen", lambda cmd, **kw: spawned.append(cmd))
    monkeypatch.setattr(launcher.sys, "argv", ["approver_launcher.py", "event", "claude", "idle"])
    assert launcher.main() == 0
    assert ran == [["event", "claude", "idle"]] and spawned == []
    path = approver_home / "config.json"  # written directly: Config.save runs icacls through the patched subprocess
    path.write_text(json.dumps({**json.loads(path.read_text(encoding="utf-8")), "remote": False}), encoding="utf-8")
    ran.clear()
    monkeypatch.setattr(launcher.sys, "stdin", type("S", (), {"buffer": io.BytesIO(b"{}")})())
    assert launcher.main() == 0
    assert ran == [] and len(spawned) == 1


def test_entry_keeps_idle_in_the_foreground_only_when_remote_is_on(approver_home, monkeypatch):
    configure(device_key())
    spawned = []
    monkeypatch.setattr(subprocess, "Popen", lambda cmd, **kw: spawned.append(cmd))
    cli_args = []
    import approver.cli as cli
    monkeypatch.setattr(cli, "main", lambda args, prog=None: cli_args.append(args))
    monkeypatch.setattr(entry.sys, "argv", ["horncall", "event", "claude", "idle"])
    assert entry.main() == 0
    assert cli_args == [["event", "claude", "idle"]] and spawned == []


# --- install tables ------------------------------------------------------------------------------------------

def test_idle_hooks_are_installed_with_the_long_timeout(tmp_path, monkeypatch):
    t = install.REMOTE_HOOK_TIMEOUT_S
    assert t == 120 * 60 + 60
    assert install.CLAUDE_HOOKS["Stop"][2] == t and "Stop" not in install.CLAUDE_ASYNC
    assert install.CODEX_HOOKS["Stop"][2] == t
    assert install.CODEBUDDY_HOOKS["Stop"][2] == t
    assert install.GEMINI_HOOKS["AfterAgent"][2] == t * 1000
    monkeypatch.setenv("COPILOT_HOME", str(tmp_path))
    assert install.copilot_file_content()["hooks"]["agentStop"][0]["timeoutSec"] == t
    assert install.copilot_file_content()["hooks"]["userPromptSubmitted"][0]["timeoutSec"] == 15
    assert install.CLAUDE_HOOKS["UserPromptSubmit"][2] == 15 and "UserPromptSubmit" in install.CLAUDE_ASYNC
    stop = install.claude_definitions()["Stop"]["hooks"][0]
    assert stop["timeout"] == t and "async" not in stop
    exec_stop = install.plugin_exec_hooks(Path("python"), Path("launcher.py"))["hooks"]["Stop"][0]["hooks"][0]
    assert exec_stop["timeout"] == t and "async" not in exec_stop
    shipped = json.loads((ROOT / "plugin" / "hooks" / "hooks.json").read_text(encoding="utf-8"))["hooks"]
    shipped_stop = shipped["Stop"][0]["hooks"][0]
    assert shipped_stop["timeout"] == t and "async" not in shipped_stop
    assert shipped["UserPromptSubmit"][0]["hooks"][0]["async"] is True
    message = install.CLAUDE_STATUS_MESSAGE["Stop"]
    assert stop["statusMessage"] == exec_stop["statusMessage"] == shipped_stop["statusMessage"] == message


# --- a headless job of `serve` never waits (R2-T19) ----------------------------------------------------------

def test_a_serve_job_never_waits_but_reports_and_records_as_usual(approver_home, monkeypatch):
    monkeypatch.setenv("HORNCALL_JOB", "1")
    monkeypatch.setattr(hook.reply, "read", lambda agent, raw: "ANSWER START")
    recorded = []
    monkeypatch.setattr(hook.sessions, "record", lambda *a: recorded.append(a))
    phone = device_key()
    configure(phone)
    for stdout in (io.StringIO(), None):  # foreground and the background sender
        relay = Relay(phone_prompts(phone))
        if stdout is None:
            monkeypatch.setenv("HORNCALL_EVENT_T", repr(time.time()))
            hook.run_event(io.StringIO('{"session_id": "s1", "cwd": "/repo"}'), "claude", "idle", factory(relay))
        else:
            assert idle("claude", relay, monkeypatch, stdout=stdout) == ""
        [status] = relay.statuses
        assert "listen_id" not in status and status["reply"] == "ANSWER START"
    assert [r[:2] for r in recorded] == [("claude", "s1")] * 2


def test_a_serve_job_keeps_idle_in_the_background(approver_home, monkeypatch):
    configure(device_key())
    monkeypatch.setenv("HORNCALL_JOB", "1")
    for module in (entry, _launcher()):
        assert not module.remote_foreground(["event", "claude", "idle"])


def test_hooks_of_an_older_version_are_recognised(tmp_path, monkeypatch):
    from approver import install

    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.setattr(install, "codex_hooks_file", lambda: tmp_path / "hooks.json")
    install.install_codex()
    assert not install.outdated("codex")
    path = tmp_path / "hooks.json"
    path.write_text(path.read_text(encoding="utf-8").replace(str(install.REMOTE_HOOK_TIMEOUT_S), "15"), encoding="utf-8")
    assert install.outdated("codex")
    assert install.state("codex") == "elsewhere"


@pytest.fixture(autouse=True)
def no_installed_hooks(tmp_path, monkeypatch):
    """The task-end hook reads the AI's own hook file: never this PC's real ones."""
    from approver import install

    for name in ("claude_settings", "codex_hooks_file", "copilot_hook_file", "codebuddy_settings", "gemini_settings",
                 "opencode_plugin_file"):
        monkeypatch.setattr(install, name, lambda name=name: tmp_path / "ai" / name)
