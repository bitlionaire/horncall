"""Hybrid wait: the idle hook stops waiting for a phone instruction once somebody uses the PC."""

import json

import pytest

from approver import agents, hook, presence
from approver.config import Config
from test_hook import device_key
from test_remote_hook import TEXT, Relay, configure, idle, phone_prompts

REAL_IDLE_SECONDS = presence.idle_seconds  # before conftest replaces it


class FakePc:
    """A clock that moves 1 s per look at the input; the last input happened at `input_at` s of the wait."""

    def __init__(self, monkeypatch, input_at=None, unknown=False):
        self.now, self.input_at, self.unknown, self.looks = 0.0, input_at, unknown, 0
        monkeypatch.setattr(presence, "clock", lambda: self.now)
        monkeypatch.setattr(presence, "idle_seconds", self.idle)
        monkeypatch.setattr(hook, "PRESENCE_EVERY_S", 0.01)

    def idle(self):
        if self.unknown:
            return None
        self.looks += 1
        self.now += 1
        if self.input_at is None or self.now < self.input_at:
            return self.now + 600  # nobody since long before the wait
        return self.now - self.input_at


def _log(home):
    return (home / "hook.log").read_text(encoding="utf-8")


def test_no_input_waits_the_full_time(approver_home, monkeypatch):
    configure(device_key())
    pc = FakePc(monkeypatch)
    relay = Relay()
    # 3, not 1: listen_until is cut to whole seconds, so this waits 2-3 s.
    assert idle("claude", relay, monkeypatch, wait_s=3) == ""
    assert pc.looks > 12  # well past the grace period
    assert "wait-yielded" not in _log(approver_home) and '"listen-timeout"' in _log(approver_home)
    assert len(relay.statuses) == 1


def test_input_after_the_grace_period_releases_and_withdraws_the_field(approver_home, monkeypatch):
    monkeypatch.setattr(hook.reply, "read", lambda agent, raw: "ANSWER START")
    recorded = []
    monkeypatch.setattr(hook.sessions, "record", lambda *a: recorded.append(a))
    configure(device_key())
    FakePc(monkeypatch, input_at=15)
    relay = Relay()
    assert idle("claude", relay, monkeypatch, wait_s=600) == ""
    line = next(json.loads(x) for x in _log(approver_home).splitlines() if "wait-yielded" in x)
    assert set(line) == {"t", "event", "waited_s"} and 14 <= line["waited_s"] < 30
    first, second = relay.statuses
    assert "listen_id" in first and "listen_id" not in second and "listen_until" not in second
    assert second["id"] != first["id"] and second["seq"] == first["seq"] + 1 and second["reply"] == "ANSWER START"
    assert "worked_s" not in second
    assert [r[:2] for r in recorded] == [("claude", "s1")]  # stays resumable


def test_input_inside_the_grace_period_only_keeps_waiting(approver_home, monkeypatch):
    configure(device_key())
    pc = FakePc(monkeypatch, input_at=5)
    assert idle("claude", Relay(), monkeypatch, wait_s=3) == ""
    assert pc.looks > 12 and "wait-yielded" not in _log(approver_home)


@pytest.mark.parametrize("unknown", [True, False])
def test_unknown_input_or_the_key_off_waits_as_before(approver_home, monkeypatch, unknown):
    configure(device_key(), remote_yield_on_input=unknown)  # key off only in the run with a working source
    FakePc(monkeypatch, input_at=15, unknown=unknown)
    monkeypatch.setattr(hook, "_listen_until_input", lambda *a: pytest.fail("must wait as before"))
    assert idle("claude", Relay(), monkeypatch, wait_s=1) == ""
    assert "wait-yielded" not in _log(approver_home) and '"listen-timeout"' in _log(approver_home)


def test_a_received_instruction_is_not_discarded_because_of_input(approver_home, monkeypatch):
    phone = device_key()
    configure(phone)
    pc = FakePc(monkeypatch)
    original = hook.phones.judge

    def judge(*args, **kwargs):
        pc.input_at = 0
        pc.now = 100  # input arrives while the instruction is being checked
        return original(*args, **kwargs)
    monkeypatch.setattr(hook.phones, "judge", judge)
    out = idle("claude", Relay(phone_prompts(phone)), monkeypatch)
    assert out == json.dumps(agents.get("claude").continue_output(agents.get("claude").phone_instruction(TEXT)))


def test_the_key_defaults_to_true_and_survives_a_save(approver_home):
    configure(None)
    assert Config.load().remote_yield_on_input is True
    configure(None, remote_yield_on_input=False)
    Config.load().save()
    assert Config.load().remote_yield_on_input is False


def test_tick_difference_handles_the_32_bit_wrap():
    assert presence.elapsed_ms(5000, 2000) == 3000
    assert presence.elapsed_ms(500, 0xFFFFFFFF - 499) == 1000
    assert presence.elapsed_ms(2000, 2016) == 0  # the input's tick slightly ahead of ours


def test_the_real_source_answers_or_says_unknown():
    value = REAL_IDLE_SECONDS()
    assert value is None or value >= 0
