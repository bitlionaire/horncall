"""Session registry for resume (stage B): ids only, TTL, cap, never breaks the hook."""

import io
import json
import time

from approver import hook, sessions
from test_remote_hook import Relay, configure, factory, idle
from test_hook import device_key

DAY = 86400


def test_record_lookup_and_refresh(approver_home):
    h = sessions.record("claude", "sid-1", "/repo", "brave-fox", 1000)
    assert h == sessions.handle("claude", "sid-1") and len(h) == 16 and int(h, 16) >= 0
    assert sessions.lookup(h, 1000) == {"agent": "claude", "session_id": "sid-1", "cwd": "/repo", "last_seen": 1000,
                                        "codename": "brave-fox", "handle": h}
    sessions.record("claude", "sid-1", "/repo", "brave-fox", 2000)  # same session: last_seen moves
    assert sessions.lookup(h, 2000)["last_seen"] == 2000
    assert len(sessions.list_resumable(2000)) == 1
    assert sessions.lookup("brave-fox", 2000) is None and sessions.lookup("0" * 16, 2000) is None


def test_same_codename_different_sessions_stay_apart(approver_home):
    a = sessions.record("claude", "sid-a", "/repo-a", "brave-fox", 1000)
    b = sessions.record("claude", "sid-b", "/repo-b", "brave-fox", 1001)
    c = sessions.record("codex", "sid-a", "/repo-c", "brave-fox", 1002)  # same id, other agent
    assert len({a, b, c}) == 3
    assert sessions.lookup(a, 1002)["cwd"] == "/repo-a" and sessions.lookup(b, 1002)["session_id"] == "sid-b"
    listed = sessions.list_resumable(1002)
    assert [e["handle"] for e in listed] == [c, b, a]
    assert set(listed[0]) == {"handle", "codename", "agent", "cwd", "last_seen"}


def test_legacy_codename_keys_and_forged_keys_are_ignored(approver_home):
    sessions.sessions_path().parent.mkdir(parents=True, exist_ok=True)
    wrong = sessions.handle("claude", "other")
    sessions.sessions_path().write_text(json.dumps({
        "brave-fox": {"agent": "claude", "session_id": "s", "cwd": "/r", "last_seen": 1000},
        wrong: {"agent": "claude", "session_id": "s", "cwd": "/r", "last_seen": 1000}}), encoding="utf-8")
    assert sessions.list_resumable(1000) == [] and sessions.lookup("brave-fox", 1000) is None
    assert sessions.lookup(wrong, 1000) is None  # the key must be the handle of its own entry


def test_expiry(approver_home):
    old = sessions.record("claude", "a", "/r", "old", 0)
    new = sessions.record("claude", "b", "/r", "new", 10 * DAY)
    assert sessions.lookup(old, 14 * DAY) is not None
    assert sessions.lookup(old, 14 * DAY + 1) is None
    assert [e["codename"] for e in sessions.list_resumable(14 * DAY + 1)] == ["new"]
    assert sessions.forget_expired(14 * DAY + 1) == 1
    assert list(json.loads(sessions.sessions_path().read_text(encoding="utf-8"))) == [new]
    assert sessions.lookup(new, 10 * DAY, ttl_days=1) is not None
    assert sessions.lookup(new, 12 * DAY, ttl_days=1) is None


def test_cap_keeps_the_newest_200(approver_home):
    for i in range(205):
        sessions.record("claude", f"s{i}", "/r", f"n{i}", 1000 + i)
    data = json.loads(sessions.sessions_path().read_text(encoding="utf-8"))
    assert len(data) == 200
    assert sessions.handle("claude", "s204") in data and sessions.handle("claude", "s5") in data
    assert sessions.handle("claude", "s4") not in data


def test_corrupted_file_is_empty(approver_home):
    sessions.sessions_path().parent.mkdir(parents=True, exist_ok=True)
    for junk in ("{not json", "[1, 2]", '{"x": 5}', '{"x": {"last_seen": "soon"}}'):
        sessions.sessions_path().write_text(junk, encoding="utf-8")
        assert sessions.list_resumable(1000) == [] and sessions.lookup("x", 1000) is None
    h = sessions.record("claude", "a", "/r", "fresh", 1000)  # and it recovers
    assert sessions.lookup(h, 1000)["session_id"] == "a"


def test_parallel_writers_lose_nothing_and_leave_no_temp_files(approver_home):
    import threading
    handles, errors = [], []

    def work(n):
        try:
            handles.append(sessions.record("claude", f"p{n}", "/r", "same", 1000 + n))
        except Exception as exc:  # pragma: no cover
            errors.append(exc)
    threads = [threading.Thread(target=work, args=(n,)) for n in range(12)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert not errors and None not in handles
    assert len(json.loads(sessions.sessions_path().read_text(encoding="utf-8"))) == 12
    assert [p.name for p in sessions.sessions_path().parent.glob("sessions.json.*")] == []


def test_a_held_lock_makes_record_give_up_quietly(approver_home, monkeypatch):
    monkeypatch.setattr(sessions, "LOCK_WAIT_S", 0.1)
    with sessions._locked():
        # another handle on the same lock file (a second process would behave the same)
        assert sessions.record("claude", "blocked", "/r", "x", 1000) is None
    assert sessions.record("claude", "free", "/r", "x", 1000) is not None


def test_hook_idle_records_one_entry_without_text(approver_home, monkeypatch):
    monkeypatch.setattr(hook.reply, "read", lambda agent, raw: "REPLY-MARKER-77")
    configure(device_key(), send_replies=True)
    relay = Relay()
    idle("claude", relay, monkeypatch, wait_s=1, session="sess-abc")
    raw = sessions.sessions_path().read_text(encoding="utf-8")
    [entry] = sessions.list_resumable(time.time())
    assert entry["handle"] == sessions.handle("claude", "sess-abc")
    assert entry["agent"] == "claude" and entry["cwd"] == "/repo"
    assert entry["codename"] == relay.statuses[0]["session"]
    assert "REPLY-MARKER-77" not in raw
    assert set(json.loads(raw)[entry["handle"]]) == {"agent", "session_id", "cwd", "last_seen", "codename"}


def test_not_recorded_without_remote_or_when_off(approver_home, monkeypatch):
    from approver.config import State
    configure(device_key(), remote=False)
    idle("claude", Relay(), monkeypatch, session="s-no-remote")
    assert not sessions.sessions_path().exists()
    configure(device_key())
    State(mode="off").save()
    idle("claude", Relay(), monkeypatch, wait_s=1)
    assert not sessions.sessions_path().exists()


def test_a_failing_registry_never_changes_the_hook_result(approver_home, monkeypatch):
    configure(device_key())

    def boom(*a, **k):
        raise RuntimeError("disk on fire")
    monkeypatch.setattr(sessions, "record", boom)
    relay = Relay()
    out = idle("claude", relay, monkeypatch, wait_s=1)
    assert out == "" and len(relay.statuses) == 1
    assert '"error"' not in (approver_home / "hook.log").read_text(encoding="utf-8")


def test_a_known_session_never_moves_to_another_folder(approver_home, tmp_path):
    one, two = tmp_path / "one", tmp_path / "two"
    one.mkdir()
    two.mkdir()
    h = sessions.record("claude", "sid-1", str(one), "n", 1000)
    assert sessions.record("claude", "sid-1", str(two), "n", 2000) is None
    assert sessions.lookup(h, 2000)["cwd"] == str(one) and sessions.lookup(h, 2000)["last_seen"] == 1000
    assert sessions.record("claude", "sid-1", str(one / ".." / "one"), "n", 3000) == h  # same folder, other spelling
    assert sessions.record("claude", "sid-1", None, "n", 4000) == h
    assert sessions.lookup(h, 4000)["cwd"] is not None
