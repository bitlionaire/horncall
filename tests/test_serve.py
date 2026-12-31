"""`serve` loop (stage B): trust, allowlist, dedupe, rate limit, resume rules. Fake transport and runner, no network."""
import json
import os
import time

import pytest

from approver import catalog, crypto, protocol, serve, sessions
from approver.config import Config, log_path
from approver.link import Link
from approver.runner import RunnerError
from test_hook import FakeTransport, device_key

MARKER = "SECRET-MARKER-ZX81 & calc %PATH%"


class FakeRunner:
    def __init__(self, result="running", error=None):
        self.calls, self.cancelled, self.result, self.error = [], [], result, error

    def submit(self, job_id, ai, text, cwd, session_id=None, auto=False, meta=None):
        self.calls.append({"job": job_id, "ai": ai, "text": text, "cwd": cwd, "session": session_id, "auto": auto,
                           "meta": meta})
        if self.error:
            raise self.error
        return self.result

    def cancel(self, job_id):
        self.cancelled.append(job_id)


class Env:
    def __init__(self, tmp_path, ais=("claude", "codex"), auto=False):
        self.phone = device_key()
        self.folder = tmp_path / "work" / "proj-one"
        self.folder.mkdir(parents=True)
        self.config = Config(key=crypto.new_key(), phones=[{"pub": self.phone[0], "added": 1}], signed_only=True)
        self.project = catalog.add_dir(self.config, str(self.folder), list(ais), auto=auto)
        self.config.save()
        self.config.save_serve()
        self.transport = FakeTransport()
        self.runner = FakeRunner()
        self.n = 0

    def serve(self, **kw):
        kw.setdefault("hook_ready", lambda ai: True)
        kw.setdefault("exe_found", lambda ai: True)
        return serve.Serve(link_factory=lambda key, server: Link(key, server, transport=self.transport),
                           runner=self.runner, **kw)

    def msg(self, kind, signer=None, **fields):
        self.n += 1
        message = {"v": protocol.PROTOCOL_VERSION, "type": kind, "id": f"id-{self.n}-{time.time_ns()}",
                   "ts": int(time.time()), **fields}
        pub, sign = signer or self.phone
        message["pub"] = pub
        payload = {"catalog_req": protocol.signed_catalog_req_payload, "run": protocol.signed_run_payload,
                   "resume": protocol.signed_resume_payload, "job_cancel": protocol.signed_cancel_payload}[kind]
        message["sig"] = sign(payload(message, self.pairing()))
        return message

    def pairing(self):
        return protocol.pairing_id(self.config.key)

    def run_msg(self, text="do it", **kw):
        fields = {"project_id": self.project.pid, "ai": "claude", "text": text}
        fields.update(kw)
        return self.msg("run", **fields)

    def sent(self):
        link = Link(self.config.key, "x", transport=self.transport)
        return [crypto.open_envelope(link.key, link.topic_req, body) for body in self.transport.topics.get(link.topic_req, [])]


def jid(env, n=-1):
    """serve's own job id of the n-th submit (the runner never sees the phone's message id)."""
    return env.runner.calls[n]["job"]


def states(env):
    return [(m["state"], m.get("reason")) for m in env.sent() if m["type"] == "job_state"]


@pytest.fixture
def env(tmp_path):
    return Env(tmp_path)


def test_valid_run_starts_job_with_resolved_cwd(env):
    message = env.run_msg("hello")
    env.serve().handle(message)
    [call] = env.runner.calls
    assert call["job"] != message["id"] and len(call["job"]) == 16 and int(call["job"], 16) >= 0
    assert {k: v for k, v in call.items() if k != "job"} == {
        "ai": "claude", "text": "hello", "cwd": env.project.path, "session": None, "auto": False,
        "meta": {"phone": env.phone[0], "project_id": env.project.pid, "ai": "claude", "resume": None,
                 "real": protocol.path_key(os.path.realpath(env.project.path)), "session_id": None,
                 "session_cwd": None}}


def test_auto_comes_from_the_project_only(tmp_path):
    env = Env(tmp_path, auto=True)
    message = env.run_msg("x", auto=False)  # a phone-supplied field means nothing
    env.serve().handle(message)
    assert env.runner.calls[0]["auto"] is True


def test_repeated_id_ignored_also_after_restart(env):
    message = env.run_msg()
    env.serve().handle(message)
    env.serve().handle(message)  # new Serve = restart
    env.serve().handle(message)
    assert len(env.runner.calls) == 1
    assert message["id"] in json.loads((log_path().parent / "serve-seen.json").read_text())


def test_unsigned_bad_signature_unknown_and_pairing_window(env):
    s = env.serve()
    unsigned = env.run_msg()
    del unsigned["sig"], unsigned["pub"]
    tampered = env.run_msg("original")
    tampered["text"] = "changed"
    stranger = env.run_msg(signer=device_key())
    s.handle(unsigned)
    s.handle(tampered)
    s.handle(stranger)
    env.config.pairing_until = time.time() + 300  # the door is open for pairing: commands still need a trusted phone
    env.config.save()
    s.handle(env.run_msg(signer=device_key()))
    assert env.runner.calls == []
    assert states(env) == [("rejected", "bad-sig")]  # only the trusted phone's bad signature is answered
    assert Config.load().phones == [{"pub": env.phone[0], "added": 1}]  # nobody was enrolled


def test_unsigned_refused_even_on_a_pairing_without_phones(tmp_path):
    env = Env(tmp_path)
    env.config.phones, env.config.signed_only = [], False  # the legacy state where phones.judge accepts unsigned
    env.config.save()
    message = env.run_msg()
    del message["sig"], message["pub"]
    env.serve().handle(message)
    assert env.runner.calls == []


def test_forged_message_does_not_burn_the_real_id(env):
    real = env.run_msg("real")
    forged = dict(real, text="forged")
    s = env.serve()
    s.handle(forged)
    s.handle(real)
    assert [c["text"] for c in env.runner.calls] == ["real"]


def test_not_allowed_project_and_ai(env):
    s = env.serve()
    s.handle(env.run_msg(project_id="ffffffffff"))
    s.handle(env.run_msg(ai="gemini"))  # not in this project's list
    assert env.runner.calls == []
    assert states(env) == [("rejected", "not-allowed")] * 2


def test_stale_timestamp_ignored(env):
    message = env.msg("run", project_id=env.project.pid, ai="claude", text="x")
    message["ts"] = int(time.time()) - 3600
    message["sig"] = env.phone[1](protocol.signed_run_payload(message, env.pairing()))
    env.serve().handle(message)
    assert env.runner.calls == [] and env.sent() == []


def test_excluded_and_unhooked_ais_rejected(env):
    s = env.serve(hook_ready=lambda ai: ai != "codex")
    s.handle(env.run_msg(ai="codex"))  # hook missing
    assert env.runner.calls == [] and states(env) == [("rejected", "not-allowed")]
    s2 = env.serve()
    s2.config_loader = lambda: env.config
    env.config.serve["ais"].append("opencode")
    env.config.serve["projects"][0]["ais"].append("opencode")
    s2.handle(env.run_msg(ai="opencode"))
    assert env.runner.calls == []


def test_ai_missing_executable(env):
    env.serve(exe_found=lambda ai: False).handle(env.run_msg())
    assert env.runner.calls == [] and states(env) == [("rejected", "ai-missing")]


def test_runner_busy_and_errors_reported(env):
    env.runner.result = "rejected:busy"
    env.serve().handle(env.run_msg())
    env.runner.result, env.runner.error = "running", RunnerError("bad-request")
    env.serve().handle(env.run_msg())
    assert states(env) == [("rejected", "busy"), ("rejected", "bad-request")]


def test_rate_limit_per_phone(env):
    s = env.serve()
    for _ in range(serve.RATE_MAX + 2):
        s.handle(env.run_msg())
    assert len(env.runner.calls) == serve.RATE_MAX
    assert states(env) == [("rejected", "busy")] * 2


def test_runner_callbacks_publish_states_with_session(env):
    s = env.serve()
    message = env.run_msg()
    s.handle(message)
    s.on_state(jid(env), "queued")
    s.on_state(jid(env), "running")
    s.on_state(jid(env), "failed", "timeout", "sess-9")
    s.on_state("not-ours", "done")  # unknown job: nothing
    got = [m for m in env.sent() if m["type"] == "job_state"]
    assert [(m["state"], m.get("reason")) for m in got] == [("queued", None), ("running", None), ("failed", "timeout")]
    handle = sessions.handle("claude", "sess-9")
    assert got[-1]["job"] == message["id"] and got[-1]["session"] == handle
    assert got[-1]["title"] == protocol.codename("sess-9", "claude")
    assert "sess-9" not in json.dumps(got)
    assert sessions.lookup(handle, time.time())["session_id"] == "sess-9"


def test_generic_failure_has_no_reason_and_shutdown_is_silent(env):
    s = env.serve()
    message = env.run_msg()
    s.handle(message)
    s.on_state(jid(env), "failed", "failed")
    assert states(env) == [("failed", None)]
    other = env.run_msg()
    s.handle(other)
    s.stop()
    s.on_state(jid(env), "cancelled")
    assert states(env) == [("failed", None)]


def _record(env, name="Scribe Test", cwd=None, age_days=0, agent="claude", sid="sid-1"):
    return sessions.record(agent, sid, str(cwd or env.folder), name, time.time() - age_days * 86400)


def test_resume_ok_expired_unknown(env):
    name = _record(env)
    s = env.serve()
    message = env.msg("resume", session=name, text="go on")
    s.handle(message)
    assert env.runner.calls[0]["session"] == "sid-1" and env.runner.calls[0]["cwd"] == env.project.path
    old = _record(env, "Old One", age_days=30, sid="sid-2")
    s.handle(env.msg("resume", session=old, text="x"))
    s.handle(env.msg("resume", session="0123456789abcdef", text="x"))
    assert len(env.runner.calls) == 1
    assert states(env) == [("rejected", "no-session")] * 2


def test_resume_session_folder_left_allowlist(env, tmp_path):
    name = _record(env)
    env.config.serve["projects"] = []
    env.config.save_serve()
    env.serve().handle(env.msg("resume", session=name, text="x"))
    assert env.runner.calls == [] and states(env) == [("rejected", "not-allowed")]


def test_resume_outside_allowlist_and_ai_not_allowed(env, tmp_path):
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    a = _record(env, "Out Sider", cwd=outside, sid="sid-3")
    b = _record(env, "Wrong Ai", agent="gemini", sid="sid-4")
    s = env.serve()
    s.handle(env.msg("resume", session=a, text="x"))
    s.handle(env.msg("resume", session=b, text="x"))
    assert env.runner.calls == [] and states(env) == [("rejected", "not-allowed")] * 2


def test_resume_dotdot_escape_refused(env, tmp_path):
    name = _record(env, "Dot Dot", cwd=str(env.folder / ".." / ".."), sid="sid-5")
    env.serve().handle(env.msg("resume", session=name, text="x"))
    assert env.runner.calls == []


def test_resume_of_running_session_is_busy(env):
    name = _record(env)
    s = env.serve()
    s.handle(env.msg("resume", session=name, text="one"))
    s.handle(env.msg("resume", session=name, text="two"))
    assert len(env.runner.calls) == 1 and states(env) == [("rejected", "busy")]


def test_cancel_only_own_jobs(env):
    s = env.serve()
    mine = env.run_msg()
    s.handle(mine)
    s.handle(env.msg("job_cancel", job="unknown-job"))
    assert env.runner.cancelled == []
    other_phone = device_key()
    env.config.phones.append({"pub": other_phone[0], "added": 2})
    env.config.save()
    s.handle(env.msg("job_cancel", signer=other_phone, job=mine["id"]))  # trusted, but not the starter
    assert env.runner.cancelled == []
    s.handle(env.msg("job_cancel", job=mine["id"]))
    assert env.runner.cancelled == [jid(env)] and jid(env) != mine["id"]


def test_catalog_has_names_only_and_filtered_ais(tmp_path):
    env = Env(tmp_path, ais=("claude", "codex", "opencode"))
    s = env.serve(hook_ready=lambda ai: ai in ("claude", "opencode"))
    request = env.msg("catalog_req")
    s.handle(request)
    reply = [m for m in env.sent() if m["type"] == "catalog"][0]
    assert reply["ais"] == ["claude"]  # codex: hook missing; opencode: no jobs yet
    assert reply["projects"] == [{"pid": env.project.pid, "name": "proj-one"}]
    raw = json.dumps(reply)
    assert "/" not in raw.replace("\\/", "") and "\\" not in raw and "work" not in raw
    assert reply["request"] == request["id"]


def test_config_reloaded_for_every_message(env):
    s = env.serve()
    s.handle(env.run_msg())
    fresh = Config.load()
    fresh.phones = []  # `phones forget`
    fresh.save()
    s.handle(env.run_msg())
    assert len(env.runner.calls) == 1 and states(env) == []  # no longer a phone of ours: dropped without a word
    fresh = Config.load()
    fresh.serve["projects"] = []  # allowlist emptied (phone trusted again would still be refused)
    fresh.phones = [{"pub": env.phone[0], "added": 1}]
    fresh.save()
    fresh.save_serve()
    s.handle(env.run_msg())
    assert len(env.runner.calls) == 1 and states(env)[-1] == ("rejected", "not-allowed")


def test_no_text_in_logs_or_state_files(env, tmp_path):
    s = env.serve()
    s.handle(env.run_msg(MARKER))
    s.handle(env.run_msg(MARKER, project_id="ffffffffff"))
    bad = env.run_msg(MARKER)
    bad["text"] = MARKER + "!"
    s.handle(bad)
    s.handle(env.msg("resume", session="0123456789abcdef", text=MARKER))
    logged = log_path().read_text(encoding="utf-8")
    assert "serve-start" in logged and "chars" in logged
    assert "SECRET-MARKER" not in logged and "calc" not in logged
    for path in (tmp_path / "home").rglob("*"):
        if path.is_file() and path.name != "config.json":
            assert "SECRET-MARKER" not in path.read_text(encoding="utf-8", errors="ignore")
    assert "SECRET-MARKER" not in json.dumps(env.sent())


def test_loop_reads_topic_and_survives_garbage(env):
    link = Link(env.config.key, "x", transport=env.transport)
    message = env.run_msg("via loop")
    env.transport.topics[link.topic_res] = ["not an envelope", crypto.seal(link.key, link.topic_res, message)]

    class Slow(FakeTransport):
        def subscribe(self, *a, **k):
            yield from super().subscribe(*a, **k)
            time.sleep(0.05)

    env.transport.__class__ = Slow
    env.serve().run(deadline_s=0.3)
    assert [c["text"] for c in env.runner.calls] == ["via loop"]


def test_lock_is_exclusive_and_released(tmp_path):
    path = tmp_path / "serve.lock"
    a, b = serve.ServeLock(path), serve.ServeLock(path)
    assert a.acquire()
    assert not b.acquire()
    a.release()
    assert b.acquire()
    b.release()


def test_serve_command_with_second_instance_exits(env, capsys):
    held = serve.ServeLock()
    assert held.acquire()
    try:
        assert serve.main() == 1
        assert "already running" in capsys.readouterr().out
    finally:
        held.release()


# --- R2-T12b hardening -------------------------------------------------------------------------------------------

def _offset_clock(offset):
    return lambda: time.time() + offset[0]


def test_600_fresh_ids_do_not_evict_the_first(env):
    s = env.serve()
    for i in range(601):
        assert s._remember(f"m{i}")
    assert "m0" in s._seen and len(s._seen) == 601
    assert "m0" in env.serve()._seen  # and after a restart


def test_ledger_evicts_by_age_only_and_keeps_active_ids(env):
    offset = [0]
    s = env.serve(clock=_offset_clock(offset))
    message = env.run_msg()
    s.handle(message)  # active job: its id must outlive the window
    s._remember("old")
    offset[0] = serve.LEDGER_TTL_S + 5
    s._remember("fresh")
    assert "old" not in s._seen and "fresh" in s._seen and message["id"] in s._seen
    s.on_state(jid(env), "done")
    offset[0] += serve.LEDGER_TTL_S + 5
    s._remember("later")
    assert message["id"] not in s._seen


def test_full_ledger_refuses_instead_of_forgetting(env, monkeypatch):
    monkeypatch.setattr(serve, "SEEN_MAX", 3)
    s = env.serve()
    assert all(s._remember(f"m{i}") for i in range(3))
    assert not s._remember("m3") and "m0" in s._seen


def test_unwritable_ledger_refuses_commands_but_answers_catalog(env, monkeypatch):
    def boom(*a, **k):
        raise OSError("disk full")
    monkeypatch.setattr(serve, "_write_private", boom)
    s = env.serve()
    s.handle(env.run_msg())
    s.handle(env.msg("job_cancel", job="whatever"))
    s.handle(env.msg("catalog_req"))
    assert env.runner.calls == [] and env.runner.cancelled == []
    assert states(env) == [("rejected", "busy")] * 2
    assert [m["type"] for m in env.sent()].count("catalog") == 1
    assert '"ledger-error"' in log_path().read_text(encoding="utf-8")


def test_unreadable_ledger_leaves_serve_blind_until_it_cannot_matter(env):
    serve.seen_path().write_text("{broken", encoding="utf-8")
    offset = [0]
    s = env.serve(clock=_offset_clock(offset))
    s.handle(env.run_msg())
    s.handle(env.msg("catalog_req"))
    assert env.runner.calls == [] and states(env) == [("rejected", "busy")]
    assert [m["type"] for m in env.sent()].count("catalog") == 1
    offset[0] = serve.LEDGER_TTL_S + 1
    s.handle(env.run_msg())
    assert len(env.runner.calls) == 1


def test_catalog_req_does_not_use_the_ledger(env):
    s = env.serve()
    request = env.msg("catalog_req")
    s.handle(request)
    s.handle(request)  # a replay only re-sends a catalog
    assert [m["type"] for m in env.sent()].count("catalog") == 2
    assert request["id"] not in s._seen


def test_equal_codenames_get_two_handles_and_resume_picks_the_right_one(env):
    a = sessions.record("claude", "sid-a", str(env.folder), "Same Name", time.time())
    b = sessions.record("claude", "sid-b", str(env.folder), "Same Name", time.time())
    assert a != b
    s = env.serve()
    s.handle(env.msg("resume", session=a, text="one"))
    s.handle(env.msg("resume", session=b, text="two"))
    assert [(c["session"], c["meta"]["resume"]) for c in env.runner.calls] == [("sid-a", a), ("sid-b", b)]
    s.handle(env.msg("resume", session="Same Name", text="by codename"))  # no longer a key
    assert len(env.runner.calls) == 2


def test_text_with_surrounding_spaces_verifies_and_is_passed_raw(env):
    env.serve().handle(env.run_msg("  hello \n"))
    assert [c["text"] for c in env.runner.calls] == ["  hello \n"]


def test_untrusted_pub_costs_nothing(env, monkeypatch):
    calls = []
    real_judge, real_verify = serve.phones.judge, serve.crypto.verify_signature
    monkeypatch.setattr(serve.phones, "judge", lambda *a, **k: calls.append("judge") or real_judge(*a, **k))
    monkeypatch.setattr(serve.crypto, "verify_signature", lambda *a, **k: calls.append("verify") or real_verify(*a, **k))
    s = env.serve()
    stranger = device_key()
    for message in (env.run_msg(signer=stranger), env.msg("catalog_req", signer=stranger),
                    env.msg("resume", signer=stranger, session="0123456789abcdef", text="x")):
        s.handle(message)
    nopub = env.run_msg()
    del nopub["pub"]
    s.handle(nopub)
    assert calls == [] and env.sent() == [] and env.runner.calls == []
    assert not serve.seen_path().exists() and not s._msg_rate and not s._msg_all


def test_flood_is_capped_and_the_loop_stays_alive(env, monkeypatch):
    judged = []
    real_judge = serve.phones.judge
    monkeypatch.setattr(serve.phones, "judge", lambda *a, **k: judged.append(1) or real_judge(*a, **k))
    link = Link(env.config.key, "x", transport=env.transport)
    env.transport.topics[link.topic_res] = [crypto.seal(link.key, link.topic_res, env.run_msg()) for _ in range(100)]
    s = env.serve()
    s.run(deadline_s=0.5)
    assert len(judged) == serve.PHONE_MSG_MAX
    assert len(env.runner.calls) == serve.RATE_MAX
    s.handle(env.msg("catalog_req"))  # alive (and capped: this phone has used its minute)
    assert s._worker is None  # the reply worker was shut down with the loop


def test_global_cap_counts_all_phones(env):
    other = [device_key() for _ in range(5)]
    env.config.phones += [{"pub": p[0], "added": 2} for p in other]
    env.config.save()
    s = env.serve()
    admitted = 0
    for i in range(40):
        pub = other[i % 5][0]
        admitted += s._admit(pub)
    assert admitted == serve.GLOBAL_MSG_MAX  # 12 per phone would allow 60; the global cap wins


def test_rate_buckets_of_forgotten_phones_are_dropped(env):
    s = env.serve()
    s.handle(env.run_msg())
    assert env.phone[0] in s._msg_rate
    fresh = Config.load()
    fresh.phones = [{"pub": device_key()[0], "added": 3}]
    fresh.save()
    s.handle(env.run_msg())
    assert env.phone[0] not in s._msg_rate and env.phone[0] not in s._rate


def test_reply_queue_is_bounded_and_keeps_final_states(env):
    s = env.serve()
    s._worker = object()  # pretend a worker exists: nothing drains
    for i in range(10):
        s._publish(protocol.make_job_state(f"ok{i}", "done"), env.config)
    for i in range(10):
        s._publish(protocol.make_job_state(f"run{i}", "running"), env.config)
    for i in range(8):
        s._publish(protocol.make_job_state(f"no{i}", "rejected", "bad-sig"), env.config)
    for i in range(10):
        s._publish(protocol.make_job_state(f"end{i}", "failed"), env.config)
    s._publish(protocol.make_job_state("late", "queued"), env.config)  # worth less than everything queued: dropped
    assert len(s._outbox) == serve.OUTBOX_MAX
    jobs = [m["job"] for m, _ in s._outbox]
    assert jobs == [f"ok{i}" for i in range(10)] + [f"end{i}" for i in range(10)]
    s._worker = None
    s._drain()
    assert len(env.sent()) == serve.OUTBOX_MAX


def test_a_blocking_publish_does_not_stall_the_receive_loop(env):
    link = Link(env.config.key, "x", transport=env.transport)
    env.transport.topics[link.topic_res] = [crypto.seal(link.key, link.topic_res, env.msg("catalog_req"))
                                            for _ in range(5)]
    release = time.time() + 0.6

    class Stuck(FakeTransport):
        def publish(self, topic, body, timeout=15, priority=4):
            while time.time() < release:
                time.sleep(0.02)
            super().publish(topic, body, timeout, priority)
    stuck = Stuck()
    stuck.topics = env.transport.topics
    env.transport = stuck
    s = env.serve()
    started = time.time()
    s.run(deadline_s=0.2)
    assert time.time() - started < 8  # the loop ended by its deadline; the worker is joined afterwards
    # the fake relay replays the topic on every resubscribe; the per-phone cap (12) stops the repeats
    assert 5 <= [m["type"] for m in env.sent()].count("catalog") <= serve.PHONE_MSG_MAX


def test_same_message_id_from_two_phones_second_is_busy_first_untouched(env):
    other = device_key()
    env.config.phones.append({"pub": other[0], "added": 2})
    env.config.save()
    s = env.serve()
    mine = env.run_msg("first")
    s.handle(mine)
    clash = env.msg("run", signer=other, project_id=env.project.pid, ai="claude", text="second")
    clash["id"] = mine["id"]
    clash["sig"] = other[1](protocol.signed_run_payload(clash, env.pairing()))
    s.handle(clash)
    s.handle(mine)  # the relay replays the first one: ignored without a word
    assert len(env.runner.calls) == 1 and env.runner.calls[0]["text"] == "first"
    assert states(env) == [("rejected", "busy")]
    assert s._jobs[mine["id"]].pub == env.phone[0]
    s.handle(env.msg("job_cancel", job=mine["id"]))  # still cancellable by its owner
    assert env.runner.cancelled == [jid(env)]


def test_job_ids_are_serves_own_and_unique(env):
    s = env.serve()
    for _ in range(3):
        s.handle(env.run_msg())
    jobs = [c["job"] for c in env.runner.calls]
    assert len(set(jobs)) == 3 and all(len(j) == 16 for j in jobs)
    s.handle(env.run_msg())
    hostile = env.run_msg()
    hostile["id"] = "..-..-evil"
    hostile["sig"] = env.phone[1](protocol.signed_run_payload(hostile, env.pairing()))
    s.handle(hostile)
    assert all("evil" not in c["job"] for c in env.runner.calls)


def _info(env, **meta):
    base = {"phone": env.phone[0], "project_id": env.project.pid, "ai": "claude", "resume": None,
            "real": protocol.path_key(os.path.realpath(env.project.path))}
    base.update(meta)
    return {"job_id": "x", "ai": base["ai"], "cwd": env.project.path, "auto": False, "meta": base}


def test_authorize_cases(tmp_path):
    env = Env(tmp_path)
    s = env.serve()
    assert s.authorize(_info(env)) is None
    assert s.authorize(_info(env, phone="someone-else")) == "forgotten"
    assert s.authorize(_info(env, project_id="ffffffffff")) == "not-allowed"
    assert s.authorize(_info(env, ai="gemini")) == "not-allowed"
    handle = sessions.record("claude", "sid-1", str(env.folder), "N", time.time())
    queued = {"resume": handle, "session_id": "sid-1", "session_cwd": str(env.folder)}
    assert s.authorize(_info(env, **queued)) is None
    assert s.authorize(_info(env, **dict(queued, session_id="sid-9"))) == "no-session"
    assert s.authorize(_info(env, resume="0123456789abcdef")) == "no-session"
    changed = Config.load()
    changed.serve["projects"][0]["auto"] = True  # the owner turned auto on after the phone asked
    changed.save_serve()
    assert s.authorize(_info(env)) == "not-allowed"
    forgotten = Config.load()
    forgotten.phones = []
    forgotten.save()
    assert s.authorize(_info(env)) == "forgotten"


def test_authorize_refuses_a_replaced_folder(env, monkeypatch):
    monkeypatch.setattr(catalog, "recheck", lambda config, pid: False)
    assert env.serve().authorize(_info(env)) == "not-allowed"


def test_forgotten_reason_reaches_the_phone_as_not_allowed(env):
    s = env.serve()
    message = env.run_msg()
    s.handle(message)
    s.on_state(jid(env), "rejected", "forgotten")
    assert states(env)[-1] == ("rejected", "not-allowed")
    env.runner.error = RunnerError("forgotten")
    s.handle(env.run_msg())
    assert states(env)[-1] == ("rejected", "not-allowed")


def test_catalog_lists_only_projects_with_a_usable_ai(tmp_path):
    env = Env(tmp_path, ais=("codex",))
    s = env.serve(hook_ready=lambda ai: ai != "codex")  # allowed there, but no hook: nothing to offer
    s.handle(env.msg("catalog_req"))
    reply = [m for m in env.sent() if m["type"] == "catalog"][0]
    assert reply["projects"] == [] and reply["ais"] == []
    env2 = Env(tmp_path / "b", ais=("opencode",))
    env2.serve().handle(env2.msg("catalog_req"))
    assert [m for m in env2.sent() if m["type"] == "catalog"][0]["projects"] == []


def test_serve_does_not_import_the_hook_module():
    import subprocess
    import sys
    code = "import sys; sys.path.insert(0, r'%s'); import approver.serve; print('approver.hook' in sys.modules)" % (
        serve.__file__.rsplit("approver", 1)[0].rstrip("\\/"))
    out = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True, timeout=60)
    assert out.stdout.strip() == "False", out.stderr[-300:]


class _Resp:
    def __init__(self, lines):
        self.lines = list(lines)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def readline(self, limit=-1):
        if not self.lines:
            return b""
        line = self.lines[0]
        if limit is not None and limit >= 0 and len(line) > limit:
            self.lines[0] = line[limit:]
            return line[:limit]
        return self.lines.pop(0)


def test_relay_garbage_is_skipped_and_never_ends_the_stream(monkeypatch):
    from approver import transport
    ok = json.dumps({"event": "message", "id": "1", "message": "good"}).encode() + b"\n"
    nested = b'{"event":"message","message":"deep","x":' + b"[" * 30 + b"]" * 30 + b"}\n"
    huge = json.dumps({"event": "message", "id": "9", "message": "A" * 100_000}).encode() + b"\n"
    lines = [b"[1, 2]\n", b"42\n", b'"str"\n', nested, huge, b"{not json\n", b"[" * 5000 + b"\n",
             json.dumps({"event": "message", "id": "2", "message": 5}).encode() + b"\n", ok]
    monkeypatch.setattr(transport.urllib.request, "urlopen", lambda req, timeout=None: _Resp(lines))
    got = []
    for body in transport.Ntfy("http://x").subscribe("t", 0, time.time() + 0.5):
        got.append(body)
        if body == "good":
            break
    assert got == ["good"]
    assert "relay-bad-event" in log_path().read_text(encoding="utf-8")
    assert "AAAA" not in log_path().read_text(encoding="utf-8")


# --- R2-T13 --------------------------------------------------------------------------------------------------------

def _queued_info(env):
    """What the runner would hand to authorize for the last submit."""
    call = env.runner.calls[-1]
    return {"job_id": call["job"], "ai": call["ai"], "cwd": call["cwd"], "auto": call["auto"], "meta": call["meta"]}


def test_launch_folder_must_be_the_approved_one(env, tmp_path):
    sub = env.folder / "sub"
    sub.mkdir()
    name = _record(env, cwd=sub)
    s = env.serve()
    s.handle(env.msg("resume", session=name, text="go"))
    info = _queued_info(env)
    assert s.authorize(info) is None
    outside = tmp_path / "outside"
    outside.mkdir()
    assert s.authorize(dict(info, cwd=str(outside))) == "not-allowed"
    assert s.authorize(dict(info, cwd=env.project.path)) == "not-allowed"  # allowed folder, but not the approved one
    sub.rmdir()
    assert s.authorize(info) is not None


def test_launch_folder_swapped_after_queueing_is_refused(env, tmp_path, monkeypatch):
    s = env.serve()
    s.handle(env.run_msg())
    info = _queued_info(env)
    assert s.authorize(info) is None
    other = tmp_path / "other"
    other.mkdir()
    real = os.path.realpath
    monkeypatch.setattr(serve.os.path, "realpath",
                        lambda p: real(str(other)) if str(p) == info["cwd"] else real(p))
    assert s.authorize(info) == "not-allowed"


def test_resume_refused_when_the_session_entry_changed_while_queued(env, tmp_path):
    name = _record(env)
    s = env.serve()
    s.handle(env.msg("resume", session=name, text="go"))
    info = _queued_info(env)
    sub = env.folder / "sub"
    sub.mkdir()
    data = json.loads(sessions.sessions_path().read_text(encoding="utf-8"))
    data[name]["cwd"] = str(sub)
    sessions.sessions_path().write_text(json.dumps(data), encoding="utf-8")
    assert s.authorize(info) == "no-session"


def test_refused_launch_does_not_touch_the_session_registry(env):
    s = env.serve()
    name = _record(env)
    s.handle(env.msg("resume", session=name, text="go"))
    sessions.sessions_path().unlink()
    s.on_state(jid(env), "failed", "no-session")
    assert not sessions.sessions_path().exists()


@pytest.mark.parametrize("change", ["forget", "remove", "auto-off"])
def test_serve_never_writes_the_config(tmp_path, monkeypatch, change):
    env = Env(tmp_path, auto=True)
    stale = Config.load()  # what serve read just before the CLI changed the file
    fresh = Config.load()
    if change == "forget":
        fresh.phones = []
    elif change == "remove":
        fresh.serve["projects"] = []
    else:
        fresh.serve["projects"][0]["auto"] = False
    fresh.save()
    fresh.save_serve()
    before = [(log_path().parent / name).read_bytes() for name in ("config.json", "serve.json")]
    saved = []
    monkeypatch.setattr(Config, "save", lambda self: saved.append(1))
    monkeypatch.setattr(Config, "save_serve", lambda self: saved.append(1))
    env.serve(config_loader=lambda: stale).handle(env.run_msg())
    assert saved == [] and [(log_path().parent / name).read_bytes() for name in ("config.json", "serve.json")] == before


def test_command_signed_for_another_pc_is_refused(env):
    message = env.run_msg()
    message["sig"] = env.phone[1](protocol.signed_run_payload(message, protocol.pairing_id(crypto.new_key())))
    env.serve().handle(message)
    assert env.runner.calls == [] and states(env) == [("rejected", "bad-sig")]


def test_key_change_rejects_commands_and_stops_without_logging_keys(env):
    s = env.serve()
    s.handle(env.run_msg())
    old = env.config.key
    fresh = Config.load()
    fresh.key = crypto.new_key()
    fresh.save()
    env.config.key = fresh.key  # the phone signs for the new pairing
    s.handle(env.run_msg())
    assert len(env.runner.calls) == 1 and s._stop.is_set()
    assert s.authorize(_info(env)) == "not-allowed"
    logged = log_path().read_text(encoding="utf-8")
    assert "key-changed" in logged and old not in logged and fresh.key not in logged


def test_loop_ends_when_the_key_changes(env):
    s = env.serve()
    s._key = "the-key-we-subscribed-with"
    started = time.time()
    s.run(deadline_s=30)
    assert s._stop.is_set() and time.time() - started < 5


def test_ledger_is_synced_before_the_job_is_dispatched(env, monkeypatch):
    order = []
    real = os.fsync
    monkeypatch.setattr(os, "fsync", lambda fd: order.append("fsync") or real(fd))
    submit = env.runner.submit
    env.runner.submit = lambda *a, **k: order.append("submit") or submit(*a, **k)
    env.serve().handle(env.run_msg())
    assert order == ["fsync", "submit"]


@pytest.mark.parametrize("content", ['{"a": 1, "b": "x"}', '{"a": true}', '{"a": NaN}', '["a", 2]', '5'])
def test_ledger_with_one_bad_entry_is_unreadable(env, content):
    serve.seen_path().write_text(content, encoding="utf-8")
    s = env.serve()
    s.handle(env.run_msg())
    assert env.runner.calls == [] and states(env) == [("rejected", "busy")]


def test_main_sweeps_leftover_job_folders(env, monkeypatch):
    left = log_path().parent / "jobs" / "0123456789abcdef"
    left.mkdir(parents=True)
    (left / "task.txt").write_text("secret task", encoding="utf-8")
    monkeypatch.setattr(serve.Serve, "run", lambda self: None)
    assert serve.main() == 0
    assert not left.exists()


@pytest.mark.parametrize("bad", ["x&since=0", "all", "", "a" * 65, 7, {"a": 1}])
def test_relay_id_is_validated_before_it_becomes_the_cursor(monkeypatch, bad):
    import http.client

    from approver import transport
    urls = []

    def fake(req, timeout=None):
        urls.append(req.full_url)
        if len(urls) == 1:
            return _Resp([json.dumps({"event": "message", "id": "good1", "message": "a"}).encode() + b"\n",
                          json.dumps({"event": "message", "id": bad, "message": "b"}).encode() + b"\n"])
        if len(urls) == 2:
            raise http.client.IncompleteRead(b"")
        return _Resp([json.dumps({"event": "message", "id": "good2", "message": "c"}).encode() + b"\n"])
    monkeypatch.setattr(transport.urllib.request, "urlopen", fake)
    monkeypatch.setattr(transport.time, "sleep", lambda s: None)
    got = []
    for body in transport.Ntfy("http://x").subscribe("t", 0, time.time() + 5):
        got.append(body)
        if body == "c":
            break
    assert got == ["a", "b", "c"]
    assert urls[1].endswith("since=good1") and urls[2].endswith("since=good1")


def resumable(env):
    return [m for m in env.sent() if m["type"] == "session_state"]


def remember(env, sid, cwd=None, ai="claude", age=0):
    return sessions.record(ai, sid, str(cwd or env.folder), protocol.codename(sid, ai), time.time() - age)


def test_catalog_req_sends_resumable_sessions_newest_first(env):
    old = remember(env, "sid-old", age=100)
    new = remember(env, "sid-new", age=10)
    env.serve().handle(env.msg("catalog_req"))
    assert [m["type"] for m in env.sent()] == ["catalog", "session_state", "session_state"]
    first, second = resumable(env)
    assert [first["session"], second["session"]] == [new, old]
    assert first["state"] == "ended" and first["ts"] > second["ts"]
    assert first["title"] == f"{protocol.codename('sid-new', 'claude')} - proj-one"[:40]
    assert set(first) == {"v", "type", "id", "ts", "session", "state", "title", "ai", "ended"}
    assert first["ended"] > second["ended"]
    assert "sid-new" not in json.dumps(env.sent()) and str(env.folder.parent) not in first["title"]


def test_only_sessions_resume_would_accept(env, tmp_path):
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    good = remember(env, "sid-good")
    remember(env, "sid-outside", cwd=outside)
    remember(env, "sid-expired", age=15 * 86400)
    remember(env, "sid-ai-not-in-row", ai="gemini")
    remember(env, "sid-gone", cwd=env.folder / "removed")
    remember(env, "-bad-sid")
    remember(env, "sid-codex", ai="codex")
    env.serve(exe_found=lambda ai: ai != "codex").handle(env.msg("catalog_req"))
    assert [m["session"] for m in resumable(env)] == [good]


def test_running_session_is_not_offered(env):
    handle = remember(env, "sid-busy")
    s = env.serve()
    s.handle(env.msg("resume", session=handle, text="go on"))
    s.handle(env.msg("catalog_req"))
    assert len(env.runner.calls) == 1 and resumable(env) == []


def test_resumable_limit_and_title_charset(env):
    odd = env.folder / "zk (x|y) \u0142".replace("|", "+")
    odd.mkdir()
    for i in range(serve.RESUMABLE_MAX + 3):
        remember(env, f"sid-{i}", cwd=odd, age=100 - i)
    env.serve().handle(env.msg("catalog_req"))
    rows = resumable(env)
    assert len(rows) == serve.RESUMABLE_MAX and rows[0]["session"] == sessions.handle("claude", "sid-12")
    assert rows[0]["title"].endswith(" - zk _x_y_ _") and len(rows[0]["title"]) <= 40


def test_no_sessions_without_a_signed_catalog_req(env):
    remember(env, "sid-a")
    s = env.serve()
    message = env.msg("catalog_req")
    message["sig"] = device_key()[1](b"x")
    s.handle(message)
    s.handle(env.run_msg())
    assert resumable(env) == []


def test_full_queue_keeps_the_catalog_answers(env):
    for i in range(serve.RESUMABLE_MAX):
        remember(env, f"sid-{i}", age=i)
    s = env.serve()
    s._worker = object()  # nothing drains: the relay is slow
    for _ in range(3):
        s.handle(env.msg("catalog_req"))
    for i in range(serve.OUTBOX_MAX - 3):
        s._job_state(f"job-{i}", "running")
    queued = [m["type"] for m, _ in s._outbox]
    assert len(queued) == serve.OUTBOX_MAX and queued.count("catalog") == 3 and "session_state" not in queued


@pytest.mark.parametrize("failures, delivered", [(1, 1), (2, 0)])
def test_failed_publish_is_retried_once_with_the_same_bytes(env, failures, delivered):
    attempts = []

    class Flaky(FakeTransport):
        def publish(self, topic, body, timeout=15, priority=4):
            attempts.append(body)
            if len(attempts) <= failures:
                raise OSError("down")
            super().publish(topic, body, timeout, priority)
    env.transport = Flaky()
    env.serve()._job_state("job-1", "done")
    assert len(attempts) == 2 and attempts[0] == attempts[1]
    assert len(env.sent()) == delivered


def test_catalog_fits_one_relay_message(env, monkeypatch):
    rows = [(f"{i:010x}", "\u0142" * 40) for i in range(protocol.MAX_CATALOG_PROJECTS)]
    monkeypatch.setattr(catalog, "build_catalog", lambda config: (rows, ["claude"]))
    monkeypatch.setattr(catalog, "resolve", lambda config, pid, ai: True)
    for i in range(serve.RESUMABLE_MAX):
        remember(env, f"sid-{i}", age=i)
    monkeypatch.setattr(serve.Serve, "_resume_target", lambda self, config, handle: (
        sessions.lookup(handle, time.time()), env.project, None))
    env.serve().handle(env.msg("catalog_req"))
    link = Link(env.config.key, "x", transport=env.transport)
    assert len(env.transport.topics[link.topic_req][0].encode()) <= protocol.NTFY_MAX_BODY
    reply = env.sent()[0]
    assert 0 < len(reply["projects"]) < len(rows)
    assert [p["pid"] for p in reply["projects"]] == [pid for pid, _ in rows[:len(reply["projects"])]]


def test_catalog_lists_the_offered_chats(env):
    handle = remember(env, "sid-a")
    env.serve().handle(env.msg("catalog_req"))
    reply, row = env.sent()
    assert reply["sessions"] == [handle] and row["ai"] == "claude" and row["ts"] == reply["ts"]


def test_long_folder_keeps_the_codename_in_the_title(env):
    long = env.folder / ("very-long-folder-name-" * 3)
    long.mkdir()
    remember(env, "sid-long", cwd=long)
    env.serve().handle(env.msg("catalog_req"))
    assert resumable(env)[0]["title"].startswith(protocol.codename("sid-long", "claude") + " - very")
