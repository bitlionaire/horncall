"""Runner (stage B): no shell, phone text never in argv, queue, timeout, cancel."""

import io
import json
import os
import re
import subprocess
import sys
import threading
import time

import pytest

from approver import runner
from approver.runner import Runner, RunnerError, build_plan

FAKE = r'''
import json, os, subprocess, sys, time
out = os.environ["FAKE_OUT"]
mode = os.environ.get("FAKE_MODE", "echo")
stdin = sys.stdin.buffer.read() if os.environ.get("FAKE_READ", "1") == "1" else b""
rec = {"argv": sys.argv[1:], "stdin": stdin.decode("utf-8"), "cwd": os.getcwd()}
for a in sys.argv[1:]:
    if "task.txt" in a:
        path = a.split("from ", 1)[1].rsplit(" and do it", 1)[0]
        rec["task"] = open(path, encoding="utf-8").read()
        rec["task_path"] = path
with open(out + "." + str(os.getpid()), "w", encoding="utf-8") as fh:
    json.dump(rec, fh)
with open(out + ".log", "a") as fh:
    fh.write("start %s\n" % time.time())
if mode == "sleep":
    g = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
    open(out + ".grandchild", "w").write(str(g.pid))
    time.sleep(120)
elif mode == "slow":
    time.sleep(1.0)
elif mode == "fail":
    sys.exit(3)
print(json.dumps({"type": "result", "session_id": os.environ.get("FAKE_SID", "sess-1")}))
'''

HOSTILE = ["& calc", '"; rm -rf /', "%PATH%", "$(x)", "a\nb", "x" * 1500, "zażółć gęślą jaźń \u4e2d\u6587", "| type x ^ y"]


@pytest.fixture
def fake(tmp_path, monkeypatch):
    script = tmp_path / "fake_ai.py"
    script.write_text(FAKE, encoding="utf-8")
    out = tmp_path / "rec"
    monkeypatch.setenv("FAKE_OUT", str(out))
    base = {"exe": sys.executable, "base": [str(script), "--flag"], "auto": ["--AUTO"], "new": [],
            "resume": ["--resume", "{sid}"], "prompt": "stdin", "capture": True, "session": ("result", "session_id")}
    monkeypatch.setitem(runner.HEADLESS, "fake", base)
    monkeypatch.setitem(runner.HEADLESS, "filefake", dict(
        base, base=[str(script), "-p", "Read the task from {path} and do it"], prompt="file"))
    work = tmp_path / "work"
    work.mkdir()
    return tmp_path, out, work


def records(out):
    folder = out.parent
    res = []
    for p in folder.glob(out.name + ".*"):
        if p.suffix.lstrip(".").isdigit():
            res.append(json.loads(p.read_text(encoding="utf-8")))
    return res


def wait_for(cond, timeout=15):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.05)
    return False


class Collector:
    def __init__(self):
        self.events = []

    def __call__(self, job_id, state, reason=None, session_id=None):
        self.events.append((job_id, state, reason, session_id))

    def states(self, job_id):
        return [e[1] for e in self.events if e[0] == job_id]

    def last(self, job_id):
        return [e for e in self.events if e[0] == job_id][-1]


def make(tmp, **kw):
    col = Collector()
    kw.setdefault("timeout_s", 20)
    return Runner(on_state=col, jobs_dir=tmp / "jobs", **kw), col


def test_text_on_stdin_not_argv(fake):
    tmp, out, work = fake
    for i, text in enumerate(HOSTILE):
        r, col = make(tmp)
        assert r.submit("j%d" % i, "fake", text, str(work)) == "running"
        assert wait_for(lambda: col.last("j%d" % i)[1] == "done" if col.events and any(e[0] == "j%d" % i for e in col.events) else False)
    recs = records(out)
    assert len(recs) == len(HOSTILE)
    texts = {r_["stdin"] for r_ in recs}
    assert texts == set(HOSTILE)
    for rec in recs:
        assert rec["cwd"] == str(work) or os.path.samefile(rec["cwd"], str(work))
        for text in HOSTILE:
            assert all(text not in a for a in rec["argv"])
        assert rec["argv"] == ["--flag"]


def test_session_id_returned(fake):
    tmp, out, work = fake
    r, col = make(tmp)
    r.submit("j1", "fake", "hi", str(work))
    assert wait_for(lambda: "done" in col.states("j1"))
    assert col.last("j1") == ("j1", "done", None, "sess-1")


def test_session_id_regex_rejects_bad(fake, monkeypatch):
    tmp, out, work = fake
    for bad in (";calc", "a b"):
        monkeypatch.setenv("FAKE_SID", bad)
        r, col = make(tmp)
        r.submit("j" + str(len(bad)), "fake", "hi", str(work))
        assert wait_for(lambda: "done" in col.states("j" + str(len(bad))))
        assert col.last("j" + str(len(bad)))[3] is None
    with pytest.raises(RunnerError) as e:
        build_plan("fake", "x", str(work), session_id=";calc", job_dir=tmp / "jd")
    assert e.value.code == "bad-request"
    with pytest.raises(RunnerError):
        build_plan("fake", "x", str(work), session_id="a b", job_dir=tmp / "jd")


def test_resume_and_auto_flags(fake):
    tmp, out, work = fake
    p = build_plan("fake", "x", str(work), job_dir=tmp / "jd")
    assert "--AUTO" not in p.argv and "--resume" not in p.argv
    p = build_plan("fake", "x", str(work), auto=True, session_id="abc-1", job_dir=tmp / "jd")
    assert p.argv[-3:] == ["--AUTO", "--resume", "abc-1"]
    assert p.stdin == b"x"


def test_file_prompt_fixed_argv_and_cleanup(fake):
    tmp, out, work = fake
    r, col = make(tmp)
    text = "& calc %PATH% \u4e2d"
    r.submit("jf", "filefake", text, str(work))
    assert wait_for(lambda: "done" in col.states("jf"))
    rec = records(out)[0]
    assert rec["task"] == text
    assert rec["stdin"] == ""
    assert not any(text in a for a in rec["argv"])
    assert rec["argv"][1] == "Read the task from %s and do it" % rec["task_path"]
    job_dir = os.path.dirname(rec["task_path"])
    assert os.path.dirname(job_dir) == str(tmp / "jobs") and os.path.basename(job_dir) != "jf"
    assert re.fullmatch(r"[0-9a-f]{16}", os.path.basename(job_dir))
    assert wait_for(lambda: not os.path.exists(job_dir))


def test_file_prompt_unsafe_path_rejected(fake):
    tmp, out, work = fake
    with pytest.raises(RunnerError) as e:
        build_plan("filefake", "x", str(work), job_dir=tmp / "a&b")
    assert e.value.code == "bad-request"


def test_errors(fake):
    tmp, out, work = fake
    with pytest.raises(RunnerError) as e:
        build_plan("fake", "x", str(tmp / "nope"), job_dir=tmp / "jd")
    assert e.value.code == "bad-request"
    with pytest.raises(RunnerError) as e:
        build_plan("nosuchai", "x", str(work), job_dir=tmp / "jd")
    assert e.value.code == "ai-missing"
    r, col = make(tmp)
    with pytest.raises(RunnerError) as e:
        r.submit("j1", "fake", "x", str(tmp / "nope"))
    assert e.value.code == "bad-request"
    with pytest.raises(RunnerError) as e:
        r.submit("j1", "nosuchai", "x", str(work))
    assert e.value.code == "ai-missing"
    with pytest.raises(RunnerError):
        r.submit("bad id;", "fake", "x", str(work))


def test_missing_executable(fake, monkeypatch):
    tmp, out, work = fake
    monkeypatch.setitem(runner.HEADLESS, "ghost", dict(runner.HEADLESS["fake"], exe="no-such-exe-xyz"))
    with pytest.raises(RunnerError) as e:
        build_plan("ghost", "x", str(work), job_dir=tmp / "jd")
    assert e.value.code == "ai-missing"


def test_serial_queue_and_busy(fake, monkeypatch):
    tmp, out, work = fake
    monkeypatch.setenv("FAKE_MODE", "slow")
    r, col = make(tmp, max_parallel=1, queue_max=2)
    assert r.submit("a", "fake", "1", str(work)) == "running"
    assert r.submit("b", "fake", "2", str(work)) == "queued"
    assert r.submit("c", "fake", "3", str(work)) == "queued"
    assert r.submit("d", "fake", "4", str(work)) == "rejected:busy"
    assert wait_for(lambda: all("done" in col.states(j) for j in "abc"), 30)
    order = [e[0] for e in col.events if e[1] == "running"]
    assert order == ["a", "b", "c"]
    done_a = col.events.index(("a", "done", None, "sess-1"))
    run_b = col.events.index(("b", "running", None, None))
    assert done_a < run_b  # b started only after a finished


def test_max_parallel_clamped():
    assert Runner(max_parallel=9).max_parallel == 3
    assert Runner(max_parallel=0).max_parallel == 1
    assert Runner().max_parallel == 1


def pid_alive(pid):
    if sys.platform == "win32":
        res = subprocess.run(["tasklist", "/FI", "PID eq %d" % pid, "/NH"], capture_output=True, text=True)
        return str(pid) in res.stdout
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def test_timeout_kills_tree(fake, monkeypatch):
    tmp, out, work = fake
    monkeypatch.setenv("FAKE_MODE", "sleep")
    r, col = make(tmp, timeout_s=2)
    r.submit("t", "fake", "x", str(work))
    assert wait_for(lambda: (out.parent / "rec.grandchild").exists())
    gpid = int((out.parent / "rec.grandchild").read_text())
    assert wait_for(lambda: "failed" in col.states("t"), 30)
    assert col.last("t")[:3] == ("t", "failed", "timeout")
    assert wait_for(lambda: not pid_alive(gpid), 15)


def test_cancel_kills_tree_and_queued(fake, monkeypatch):
    tmp, out, work = fake
    monkeypatch.setenv("FAKE_MODE", "sleep")
    r, col = make(tmp, queue_max=2)
    r.submit("c1", "fake", "x", str(work))
    assert r.submit("c2", "fake", "y", str(work)) == "queued"
    r.cancel("c2")
    assert col.last("c2")[1] == "cancelled"
    assert wait_for(lambda: (out.parent / "rec.grandchild").exists())
    gpid = int((out.parent / "rec.grandchild").read_text())
    r.cancel("c1")
    assert wait_for(lambda: "cancelled" in col.states("c1"), 30)
    assert wait_for(lambda: not pid_alive(gpid), 15)
    assert "running" not in col.states("c2")


def test_shutdown_kills(fake, monkeypatch):
    tmp, out, work = fake
    monkeypatch.setenv("FAKE_MODE", "sleep")
    r, col = make(tmp)
    r.submit("s1", "fake", "x", str(work))
    assert wait_for(lambda: (out.parent / "rec.grandchild").exists())
    gpid = int((out.parent / "rec.grandchild").read_text())
    r.shutdown()
    assert wait_for(lambda: "cancelled" in col.states("s1"), 30)
    assert wait_for(lambda: not pid_alive(gpid), 15)
    assert r.submit("s2", "fake", "x", str(work)) == "rejected:busy"


def test_nonzero_exit_is_failed(fake, monkeypatch):
    tmp, out, work = fake
    monkeypatch.setenv("FAKE_MODE", "fail")
    r, col = make(tmp)
    r.submit("f", "fake", "x", str(work))
    assert wait_for(lambda: "failed" in col.states("f"))
    assert col.last("f")[2] == "failed"


def test_gemini_reads_the_text_on_stdin_in_an_untrusted_folder(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "_resolve", lambda *a: "gemini.cmd")
    plan = build_plan("gemini", "/memory & calc", str(tmp_path), job_dir=tmp_path / "jobs" / "j")
    assert "--skip-trust" in plan.argv and plan.task_file is None and not (tmp_path / "jobs").exists()
    assert plan.stdin == b"Task:\n/memory & calc" and not any("calc" in a for a in plan.argv)
    assert all(ai == "gemini" or "--skip-trust" not in s["base"] for ai, s in runner.HEADLESS.items())


def test_no_shell_used(fake, monkeypatch):
    tmp, out, work = fake
    seen = {}
    real = subprocess.Popen

    def spy(args, **kw):
        seen.setdefault("args", args)
        seen.setdefault("kw", kw)
        return real(args, **kw)

    monkeypatch.setattr(runner.subprocess, "Popen", spy)
    r, col = make(tmp)
    r.submit("n", "fake", "& calc", str(work))
    assert wait_for(lambda: "done" in col.states("n"))
    assert isinstance(seen["args"], list) and not seen["kw"].get("shell")
    assert seen["kw"]["stdout"] == subprocess.PIPE and seen["kw"]["stderr"] == subprocess.DEVNULL


# --- R2-T12a hardening ---------------------------------------------------------------------------------------

def jobs_left(tmp):
    d = tmp / "jobs"
    return list(d.iterdir()) if d.exists() else []


def test_dangerous_job_ids_rejected(fake):
    tmp, out, work = fake
    r, col = make(tmp)
    for bad in ("..", ".", "...", "CON", "con", "nul.txt", "Com1", "LPT9.log", "aux"):
        with pytest.raises(RunnerError) as e:
            r.submit(bad, "fake", "x", str(work))
        assert e.value.code == "bad-request", bad
    assert not runner.valid_job_id("..") and runner.valid_job_id("job-1.a") and runner.valid_job_id("console")


def test_job_dir_is_random_and_removed_everywhere(fake, monkeypatch):
    tmp, out, work = fake
    seen = []
    orig = runner.build_plan

    def spy(*a, **kw):
        seen.append(os.path.basename(str(kw["job_dir"])))
        return orig(*a, **kw)

    monkeypatch.setattr(runner, "build_plan", spy)
    r, col = make(tmp, timeout_s=2)
    r.submit("ok1", "filefake", "x", str(work))
    assert wait_for(lambda: "done" in col.states("ok1"))
    monkeypatch.setenv("FAKE_MODE", "fail")
    r.submit("bad1", "filefake", "x", str(work))
    assert wait_for(lambda: "failed" in col.states("bad1"))
    monkeypatch.setenv("FAKE_MODE", "sleep")
    r.submit("slow1", "filefake", "x", str(work))
    assert wait_for(lambda: col.last("slow1")[1:3] == ("failed", "timeout") if "slow1" in [e[0] for e in col.events] else False, 30)
    assert len(seen) == 3 and all(re.fullmatch(r"[0-9a-f]{16}", n) for n in seen)
    assert not {"ok1", "bad1", "slow1"} & set(seen) and len(set(seen)) == 3
    assert wait_for(lambda: not jobs_left(tmp))


def test_failed_write_removes_dir(fake, monkeypatch):
    tmp, out, work = fake

    def boom(path, data):
        with open(path, "wb") as fh:
            fh.write(b"partial")
        raise OSError("disk full")

    monkeypatch.setattr(runner, "_write_task", boom)
    r, col = make(tmp)
    r.submit("w1", "filefake", "x", str(work))
    assert wait_for(lambda: "failed" in col.states("w1"))
    assert col.last("w1")[2] == "bad-request"
    assert wait_for(lambda: not jobs_left(tmp))


def test_task_file_never_follows_planted_file_or_link(fake):
    tmp, out, work = fake
    jd = tmp / "jd"
    jd.mkdir()
    target = tmp / "victim.txt"
    target.write_text("keep", encoding="utf-8")
    try:
        os.symlink(target, jd / "task.txt")
    except (OSError, NotImplementedError):
        (jd / "task.txt").write_text("planted", encoding="utf-8")  # no link privilege: a plain file also must not be reused
    with pytest.raises(RunnerError) as e:
        build_plan("filefake", "overwritten", str(work), job_dir=jd)
    assert e.value.code == "bad-request"
    assert target.read_text(encoding="utf-8") == "keep"
    assert "overwritten" not in (jd / "task.txt").read_text(encoding="utf-8") if not os.path.islink(jd / "task.txt") else True


def test_auto_must_be_a_real_bool(fake):
    tmp, out, work = fake
    r, col = make(tmp)
    for bad in ("false", "true", 1, 0, None, "no"):
        with pytest.raises(RunnerError) as e:
            r.submit("a-%s" % repr(bad).strip("'"), "fake", "x", str(work), auto=bad)
        assert e.value.code == "bad-request"
        with pytest.raises(RunnerError):
            build_plan("fake", "x", str(work), auto=bad, job_dir=tmp / "jd")
    assert not col.events


def test_executable_inside_cwd_or_jobs_dir_is_refused(fake, monkeypatch):
    tmp, out, work = fake
    exe = work / ("onlyhere.exe" if sys.platform == "win32" else "onlyhere")
    exe.write_bytes(b"x")
    exe.chmod(0o755)
    monkeypatch.setenv("PATH", str(work))
    monkeypatch.setitem(runner.HEADLESS, "local", dict(runner.HEADLESS["fake"], exe="onlyhere"))
    with pytest.raises(RunnerError) as e:
        build_plan("local", "x", str(work), job_dir=tmp / "jd", jobs_dir=tmp / "jobs")
    assert e.value.code == "ai-missing"
    other = tmp / "other"
    other.mkdir()
    build_plan("local", "x", str(other), job_dir=tmp / "jd", jobs_dir=tmp / "jobs")  # same program, project elsewhere: found
    with pytest.raises(RunnerError):
        build_plan("local", "x", str(other), job_dir=tmp / "jd", jobs_dir=work)
    if sys.platform == "win32":
        assert build_plan("fake", "x", str(work), job_dir=tmp / "jd").env["NoDefaultCurrentDirectoryInExePath"] == "1"


def test_authorize_blocks_spawn_also_for_queued_job(fake, monkeypatch):
    tmp, out, work = fake
    monkeypatch.setenv("FAKE_MODE", "slow")
    calls = []

    def authorize(info):
        calls.append(info)
        return "forgotten" if info["meta"] == {"sid": "gone"} else None

    r, col = make(tmp, authorize=authorize, queue_max=2)
    assert r.submit("a", "fake", "1", str(work), meta={"sid": "ok"}) == "running"
    assert r.submit("b", "fake", "2", str(work), meta={"sid": "gone"}) == "queued"
    assert wait_for(lambda: "failed" in col.states("b") and "done" in col.states("a"), 30)
    assert col.last("b") == ("b", "failed", "forgotten", None)
    assert len(records(out)) == 1
    assert [c["job_id"] for c in calls] == ["a", "b"]
    assert set(calls[1]) == {"job_id", "ai", "cwd", "auto", "meta"} and calls[1]["auto"] is False


def test_authorize_exception_and_unknown_reason_mean_not_allowed(fake):
    tmp, out, work = fake

    def boom(info):
        raise RuntimeError("x")

    for i, fn in enumerate((boom, lambda info: "weird")):
        r, col = make(tmp, authorize=fn)
        r.submit("z%d" % i, "fake", "x", str(work))
        assert wait_for(lambda: "failed" in col.states("z%d" % i))
        assert col.last("z%d" % i)[2] == "not-allowed"
    assert records(out) == []


def test_known_ids_are_dropped_after_completion(fake):
    tmp, out, work = fake
    r, col = make(tmp)
    r.submit("k1", "fake", "x", str(work))
    with pytest.raises(RunnerError):
        r.submit("k1", "fake", "x", str(work))  # still running
    assert wait_for(lambda: "done" in col.states("k1") and not r._running)
    assert r._known == set()


def test_cancel_returns_fast_while_kill_is_slow(fake, monkeypatch):
    tmp, out, work = fake
    monkeypatch.setenv("FAKE_MODE", "sleep")
    real_kill = runner.kill_tree

    def slow_kill(proc):
        time.sleep(2.5)
        real_kill(proc)

    r, col = make(tmp)
    r.submit("c1", "fake", "x", str(work))
    assert wait_for(lambda: (out.parent / "rec.grandchild").exists())
    gpid = int((out.parent / "rec.grandchild").read_text())
    monkeypatch.setattr(runner, "kill_tree", slow_kill)
    t0 = time.monotonic()
    r.cancel("c1")
    assert time.monotonic() - t0 < 1.0
    assert wait_for(lambda: "cancelled" in col.states("c1"), 30)
    assert wait_for(lambda: not pid_alive(gpid), 15)


# --- R2-T13 --------------------------------------------------------------------------------------------------------

def _sid_of(ai, output):
    class Proc:
        stdout = io.BytesIO(output)

    job = runner._Job("j", ai, "t", ".", None, False)
    job.proc = Proc()
    Runner._drain(job)
    return job.found_sid


def _lines(*events):
    return b"".join(json.dumps(e).encode() + b"\n" for e in events)


@pytest.mark.parametrize("ai,event", [
    ("claude", {"type": "result", "session_id": "real-1"}),
    ("codebuddy", {"type": "result", "session_id": "real-1"}),
    ("codex", {"type": "thread.started", "thread_id": "real-1"}),
    ("gemini", {"type": "init", "session_id": "real-1"}),
    ("copilot", {"type": "result", "sessionId": "real-1"}),
    ("opencode", {"type": "step_start", "sessionID": "real-1"}),
])
def test_session_id_only_from_the_clis_own_event(ai, event):
    fake_sid = {"session_id": "evil", "sessionId": "evil", "sessionID": "evil", "thread_id": "evil"}
    tool = {"type": "tool_result", "output": fake_sid, "text": json.dumps(dict(fake_sid, type=event["type"]))}
    assert _sid_of(ai, _lines(tool, event)) == "real-1"
    nested = {"type": event["type"], "data": fake_sid}
    assert _sid_of(ai, _lines(nested)) is None
    assert _sid_of(ai, b"not json\n" + _lines(tool)) is None


def test_session_id_from_a_whole_document_output():
    events = [{"type": "tool", "session_id": "evil"}, {"type": "result", "session_id": "real-2"}]
    assert _sid_of("codebuddy", json.dumps(events, indent=2).encode()) == "real-2"
    assert _sid_of("claude", json.dumps(events[1], indent=2).encode()) == "real-2"


@pytest.mark.parametrize("bad", ["-x", "--help", "a b", "a;b", "x" * 65, "", ".."])
def test_session_id_characters_and_length(bad, tmp_path):
    assert _sid_of("claude", _lines({"type": "result", "session_id": bad})) is None
    with pytest.raises(RunnerError):
        Runner(jobs_dir=tmp_path / "jobs").submit("j", "claude", "x", str(tmp_path), session_id=bad or "-")


def test_sweep_removes_only_our_leftover_job_folders(tmp_path):
    jobs = tmp_path / "jobs"
    ours, foreign, busy = jobs / "00ff00ff00ff00ff", jobs / "notes", jobs / "1111111111111111"
    for folder in (ours, foreign, busy):
        folder.mkdir(parents=True)
        (folder / "task.txt").write_text("t", encoding="utf-8")
    (busy / "other.txt").write_text("keep", encoding="utf-8")
    Runner(jobs_dir=jobs).sweep_leftovers()
    assert not ours.exists() and (foreign / "task.txt").exists()
    assert (busy / "other.txt").exists() and not (busy / "task.txt").exists()
    Runner(jobs_dir=tmp_path / "none").sweep_leftovers()  # no folder yet: nothing to do


def test_the_child_is_marked_as_a_job(fake):
    tmp, _, work = fake
    assert build_plan("fake", "x", str(work), job_dir=tmp / "jd").env["HORNCALL_JOB"] == "1"


@pytest.mark.parametrize("session_id", [None, "abc-1"])
def test_codex_runs_outside_a_git_repository(fake, monkeypatch, session_id):
    tmp, _, work = fake
    monkeypatch.setattr(runner, "_resolve", lambda *a: sys.executable)
    argv = build_plan("codex", "x", str(work), session_id=session_id, job_dir=tmp / "jd").argv
    tail = ["resume", "abc-1", "-"] if session_id else ["-"]
    assert argv[1:] == ["exec", "--json", "--skip-git-repo-check"] + tail
