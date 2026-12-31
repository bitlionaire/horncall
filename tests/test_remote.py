"""0.9.0: the phone's next instruction for an idle AI unit (building blocks: messages, reader, per-agent answer)."""
import hashlib
import time

from approver import agents, protocol

LISTEN = "01LISTEN"


def fresh_prompt(text="run the tests", listen_id=LISTEN, ts=None):
    message = protocol.make_prompt(listen_id, text)
    if ts is not None:
        message["ts"] = ts
    return message


def test_make_prompt_shape():
    message = protocol.make_prompt(LISTEN, "hello")
    assert message["v"] == protocol.PROTOCOL_VERSION
    assert message["type"] == "prompt" and message["id"] == LISTEN and message["text"] == "hello"
    assert abs(message["ts"] - time.time()) < 5
    assert set(message) == {"v", "type", "id", "ts", "text"}


def test_make_prompt_end_shape():
    message = protocol.make_prompt_end(LISTEN)
    assert message["v"] == protocol.PROTOCOL_VERSION
    assert message["type"] == "prompt_end" and message["id"] == LISTEN
    assert "text" not in message
    assert set(message) == {"v", "type", "id", "ts"}


def test_read_prompt_returns_stripped_text():
    assert protocol.read_prompt(fresh_prompt("  go on  \n"), LISTEN) == ("text", "go on")


def test_read_prompt_accepts_the_maximum_length():
    text = "x" * protocol.MAX_PROMPT_CHARS
    assert protocol.read_prompt(fresh_prompt(text), LISTEN) == ("text", text)


def test_read_prompt_end():
    assert protocol.read_prompt(protocol.make_prompt_end(LISTEN), LISTEN) == ("end", None)


def test_read_prompt_rejects_each_bad_case():
    cases = {
        "not a dict": "run",
        "wrong id": fresh_prompt(listen_id="01OTHER"),
        "stale ts": fresh_prompt(ts=int(time.time()) - 3600),
        "future ts": fresh_prompt(ts=int(time.time()) + 3600),
        "too long": fresh_prompt("x" * (protocol.MAX_PROMPT_CHARS + 1)),
        "empty": fresh_prompt(""),
        "whitespace": fresh_prompt(" \t\n "),
        "text not a str": {**fresh_prompt(), "text": 42},
        "wrong type": {**fresh_prompt(), "type": "response"},
        "unknown type": {**fresh_prompt(), "type": "cancel"},
        "wrong version": {**fresh_prompt(), "v": 99},
    }
    for name, message in cases.items():
        assert protocol.read_prompt(message, LISTEN) is None, name


def test_read_prompt_does_not_check_the_signature():
    message = fresh_prompt("unsigned text")
    assert "sig" not in message
    assert protocol.read_prompt(message, LISTEN) == ("text", "unsigned text")


def test_signed_prompt_payload_format():
    message = {"type": "prompt", "id": LISTEN, "ts": 1760430000, "text": "abc"}
    digest = hashlib.sha256(b"abc").hexdigest()
    expected = f"horncall-prompt/1|{LISTEN}|prompt|1760430000|{digest}".encode("utf-8")
    assert protocol.signed_prompt_payload(message) == expected


def test_signed_prompt_payload_changes_when_text_changes():
    base = {"type": "prompt", "id": LISTEN, "ts": 1760430000, "text": "abc"}
    other = {**base, "text": "abd"}
    assert protocol.signed_prompt_payload(base) != protocol.signed_prompt_payload(other)


def test_signed_prompt_payload_for_prompt_end_has_empty_text_digest():
    message = protocol.make_prompt_end(LISTEN)
    digest = hashlib.sha256(b"").hexdigest()
    assert protocol.signed_prompt_payload(message).decode("utf-8").endswith(f"|{digest}")


def test_signed_prompt_payload_is_ascii_for_ascii_input():
    payload = protocol.signed_prompt_payload(fresh_prompt("plain"))
    payload.decode("ascii")


def status_hook_input():
    return {"cwd": "/work/demo", "session_id": "s-1"}  # forward slashes: a folder path on every system


def test_make_status_without_listen_fields_has_no_listen_keys():
    message = protocol.make_status(status_hook_input(), "PC-1", "claude", "idle", 1760430000)
    assert "listen_id" not in message and "listen_until" not in message
    assert message["state"] == "idle" and message["project"] == "demo"


def test_make_status_with_listen_fields():
    message = protocol.make_status(status_hook_input(), "PC-1", "claude", "idle", 1760430000,
                                   listen_id=LISTEN, listen_until=1760430300)
    assert message["listen_id"] == LISTEN
    assert message["listen_until"] == 1760430300
    assert isinstance(message["listen_until"], int)


def test_make_status_needs_both_listen_fields():
    only_id = protocol.make_status(status_hook_input(), "PC-1", "claude", "idle", 1, listen_id=LISTEN)
    only_until = protocol.make_status(status_hook_input(), "PC-1", "claude", "idle", 1, listen_until=5)
    assert "listen_id" not in only_id and "listen_until" not in only_id
    assert "listen_id" not in only_until and "listen_until" not in only_until


def test_phone_instruction_names_its_source_and_keeps_the_text():
    for name, agent in agents.AGENTS.items():
        said = agent.phone_instruction("run the tests")
        assert said.endswith("run the tests"), name
        assert (said == "run the tests") == (name == "opencode"), name


def test_continue_output_per_agent():
    text = "keep going"
    assert agents.AGENTS["claude"].continue_output(text) == {"decision": "block", "reason": text}
    assert agents.AGENTS["codex"].continue_output(text) == {"decision": "block", "reason": text}
    assert agents.AGENTS["codebuddy"].continue_output(text) == {"decision": "block", "reason": text}
    assert agents.AGENTS["copilot"].continue_output(text) == {"decision": "block", "reason": text}
    assert agents.AGENTS["gemini"].continue_output(text) == {"decision": "deny", "reason": text}
    assert agents.AGENTS["opencode"].continue_output(text) == {"prompt": text}


def test_continue_output_covers_every_registered_agent():
    for name, agent in agents.AGENTS.items():
        result = agent.continue_output("x")
        assert result is None or isinstance(result, dict), name
    assert set(agents.AGENTS) == {"claude", "gemini", "copilot", "codex", "codebuddy", "opencode"}
