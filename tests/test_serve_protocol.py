"""Stage B protocol: serve messages (phone -> PC signed, PC -> phone builders)."""
import hashlib
import time

import pytest

from approver import crypto, protocol
from approver.config import Config
from approver import phones
from test_hook import device_key

PID = "0123456789"
PAIR = protocol.pairing_id("k")


def _signed(message, payload_fn, sign):
    message = dict(message)
    message["sig"] = sign(payload_fn(message, PAIR))
    return message


def _base(kind, **extra):
    return {"v": protocol.PROTOCOL_VERSION, "type": kind, "id": "01ABC", "ts": int(time.time()), **extra}


def _run(**kw):
    fields = {"project_id": PID, "ai": "claude", "text": "run the tests"}
    fields.update(kw)
    return _base("run", **fields)


def _resume(**kw):
    fields = {"session": "Alpha-1", "text": "go on"}
    fields.update(kw)
    return _base("resume", **fields)


CASES = [
    ("catalog_req", protocol.read_catalog_req, protocol.signed_catalog_req_payload, lambda: _base("catalog_req")),
    ("run", protocol.read_run, protocol.signed_run_payload, _run),
    ("resume", protocol.read_resume, protocol.signed_resume_payload, _resume),
    ("job_cancel", protocol.read_job_cancel, protocol.signed_cancel_payload, lambda: _base("job_cancel", job="01JOB")),
]


def _judge(message, payload_fn, tmp_path, monkeypatch, pub):
    monkeypatch.setenv("HORNCALL_HOME", str(tmp_path))
    config = Config(key="k", phones=[{"pub": pub, "added": 1}], signed_only=True)
    return phones.judge(config, message, payload=lambda m: payload_fn(m, PAIR))


def test_pairing_id_and_destination_binding(tmp_path, monkeypatch):
    assert PAIR == hashlib.sha256(b"horncall-pairing|k").hexdigest()[:16]
    pub, sign = device_key()
    other = protocol.pairing_id("another-key")
    for _, reader, payload_fn, make in CASES:
        message = {**make(), "pub": pub}
        message["sig"] = sign(payload_fn(message, other))  # signed for another PC
        got = reader(message, PAIR)
        assert not crypto.verify_signature(got.pub, got.sig, got.payload)
        assert _judge(message, payload_fn, tmp_path, monkeypatch, pub) == "bad-signature"


def test_payload_formats():
    digest = hashlib.sha256(b"abc").hexdigest()
    assert protocol.signed_catalog_req_payload({"id": "i", "ts": 5}, "P") == b"horncall-cat/1|P|i|5"
    assert protocol.signed_run_payload({"id": "i", "ts": 5, "project_id": PID, "ai": "claude", "text": "abc"}, "P") == \
        f"horncall-run/1|P|i|5|{PID}|claude|{digest}".encode()
    assert protocol.signed_resume_payload({"id": "i", "ts": 5, "session": "S", "text": "abc"}, "P") == \
        f"horncall-resume/1|P|i|5|S|{digest}".encode()
    assert protocol.signed_cancel_payload({"id": "i", "ts": 5, "job": "J"}, "P") == b"horncall-cancel/1|P|i|5|J"


@pytest.mark.parametrize("kind,reader,payload_fn,make", CASES)
def test_round_trip_with_real_signature(kind, reader, payload_fn, make, tmp_path, monkeypatch):
    pub, sign = device_key()
    message = {**_signed(make(), payload_fn, sign), "pub": pub}
    got = reader(message, PAIR)
    assert got is not None and got.kind == kind and got.pub == pub and got.sig == message["sig"]
    assert got.payload == payload_fn(message, PAIR)
    assert crypto.verify_signature(got.pub, got.sig, got.payload)
    assert _judge(message, payload_fn, tmp_path, monkeypatch, pub) == "ok"


@pytest.mark.parametrize("field,value", [("text", "run the testz"), ("project_id", "abcdef0123"),
                                         ("ai", "codex"), ("id", "01XYZ")])
def test_run_tamper_breaks_signature(field, value, tmp_path, monkeypatch):
    pub, sign = device_key()
    message = {**_signed(_run(), protocol.signed_run_payload, sign), "pub": pub}
    message[field] = value
    assert _judge(message, protocol.signed_run_payload, tmp_path, monkeypatch, pub) == "bad-signature"


def test_resume_cancel_tamper_breaks_signature(tmp_path, monkeypatch):
    pub, sign = device_key()
    resume = {**_signed(_resume(), protocol.signed_resume_payload, sign), "pub": pub, "text": "other"}
    assert _judge(resume, protocol.signed_resume_payload, tmp_path, monkeypatch, pub) == "bad-signature"
    cancel = {**_signed(_base("job_cancel", job="J1"), protocol.signed_cancel_payload, sign), "pub": pub, "job": "J2"}
    assert _judge(cancel, protocol.signed_cancel_payload, tmp_path, monkeypatch, pub) == "bad-signature"
    cat = {**_signed(_base("catalog_req"), protocol.signed_catalog_req_payload, sign), "pub": pub, "ts": 1}
    assert _judge(cat, protocol.signed_catalog_req_payload, tmp_path, monkeypatch, pub) == "bad-signature"


def test_unsigned_is_exposed_as_unsigned(tmp_path, monkeypatch):
    pub, _ = device_key()
    message = _run()
    got = protocol.read_run(message, PAIR)
    assert got is not None and got.pub is None and got.sig is None
    assert _judge(message, protocol.signed_run_payload, tmp_path, monkeypatch, pub) == "unsigned"


def test_text_is_signed_and_passed_raw_blank_is_refused():
    got = protocol.read_run(_run(text="  go \n"), PAIR)
    assert got.text == "  go \n"
    assert protocol.read_resume(_resume(text=" \n\t"), PAIR)is None and protocol.read_run(_run(text="   "), PAIR) is None
    assert protocol.read_run(_run(text=" " + "x" * protocol.MAX_PROMPT_CHARS), PAIR) is None  # raw length
    assert protocol.read_run(_run(text=" " + "x" * (protocol.MAX_PROMPT_CHARS - 1)), PAIR) is not None
    assert got.payload == protocol.signed_run_payload(_run(text="  go \n") | {"id": got.id, "ts": got.ts}, PAIR)


@pytest.mark.parametrize("kind,reader,payload_fn,make", CASES)
def test_common_rejections(kind, reader, payload_fn, make):
    ok = make()
    assert reader(ok, PAIR) is not None
    stale = {**ok, "ts": int(time.time()) - 3600}
    future = {**ok, "ts": int(time.time()) + 3600}
    for name, bad in {
        "not a dict": "x", "stale": stale, "future": future, "wrong version": {**ok, "v": 99},
        "wrong type": {**ok, "type": "prompt"}, "missing id": {k: v for k, v in ok.items() if k != "id"},
        "id with bar": {**ok, "id": "a|b"}, "id with space": {**ok, "id": "a b"}, "id empty": {**ok, "id": ""},
        "id too long": {**ok, "id": "a" * 41}, "id not str": {**ok, "id": 7}, "ts missing": {k: v for k, v in ok.items() if k != "ts"},
        "ts str": {**ok, "ts": "1"}, "id unicode": {**ok, "id": "ab\u0105"},
    }.items():
        assert reader(bad, PAIR) is None, name


def test_run_field_rejections():
    for name, bad in {
        "oversize text": _run(text="x" * (protocol.MAX_PROMPT_CHARS + 1)),
        "empty text": _run(text="  "), "no text": {k: v for k, v in _run().items() if k != "text"},
        "text not str": _run(text=5),
        "pid upper": _run(project_id="ABCDEF0123"), "pid short": _run(project_id="abc"),
        "pid long": _run(project_id="0123456789a"), "pid bar": _run(project_id="01234|6789"),
        "pid missing": {k: v for k, v in _run().items() if k != "project_id"},
        "ai bar": _run(ai="claude|x"), "ai empty": _run(ai=""), "ai long": _run(ai="a" * 41),
        "ai shell": _run(ai="claude & calc"), "ai percent": _run(ai="%PATH%"), "ai missing": {k: v for k, v in _run().items() if k != "ai"},
        "ai list": _run(ai=["claude"]),
    }.items():
        assert protocol.read_run(bad, PAIR) is None, name
    assert protocol.read_run(_run(text="x" * protocol.MAX_PROMPT_CHARS), PAIR) is not None
    assert protocol.read_run(_run(ai="my ai_1.2-x"), PAIR) is not None


def test_resume_and_cancel_field_rejections():
    for name, bad in {
        "session bar": _resume(session="a|b"), "session empty": _resume(session=""), "session long": _resume(session="s" * 41),
        "session slash": _resume(session="../x"), "oversize": _resume(text="x" * 1501), "empty": _resume(text=""),
        "no session": {k: v for k, v in _resume().items() if k != "session"},
    }.items():
        assert protocol.read_resume(bad, PAIR) is None, name
    for name, bad in {
        "job bar": _base("job_cancel", job="a|b"), "job empty": _base("job_cancel", job=""),
        "job missing": _base("job_cancel"), "job long": _base("job_cancel", job="j" * 41),
    }.items():
        assert protocol.read_job_cancel(bad, PAIR) is None, name


def test_pub_sig_with_bar_are_dropped():
    got = protocol.read_catalog_req({**_base("catalog_req"), "pub": "a|b", "sig": 5}, PAIR)
    assert got is not None and got.pub is None and got.sig is None


def test_job_state_builder():
    message = protocol.make_job_state("01JOB", "rejected", "not-allowed")
    assert message["type"] == "job_state" and message["job"] == "01JOB"
    assert message["state"] == "rejected" and message["reason"] == "not-allowed"
    assert "reason" not in protocol.make_job_state("01JOB", "running")
    for state in protocol.JOB_STATES:
        protocol.make_job_state("j", state)
    for reason in protocol.JOB_REASONS:
        protocol.make_job_state("j", "failed", reason)
    with pytest.raises(ValueError):
        protocol.make_job_state("j", "exploded")
    with pytest.raises(ValueError):
        protocol.make_job_state("j", "failed", "because")


def test_session_handle_and_title_in_builders():
    h = "0123456789abcdef"
    assert protocol.make_job_state("j", "done", session=h, title="Grunt Ironjaw")["title"] == "Grunt Ironjaw"
    assert "title" not in protocol.make_job_state("j", "done", session=h, title="bad|name")
    assert "title" not in protocol.make_job_state("j", "done", title="Grunt")  # a title only travels with a handle
    assert len(protocol.make_session_state(h, "ended", title="x" * 80).get("title", "")) <= 40
    with pytest.raises(ValueError):
        protocol.make_job_state("j", "done", session="a|b")


def test_session_state_builder():
    assert protocol.make_session_state("Alpha-1", "waiting")["state"] == "waiting"
    assert protocol.make_session_state("Alpha-1", "ended")["type"] == "session_state"
    assert "ended" not in protocol.make_session_state("Alpha-1", "ended")
    assert protocol.make_session_state("Alpha-1", "ended", ended=1760000000.7)["ended"] == 1760000000
    with pytest.raises(ValueError):
        protocol.make_session_state("Alpha-1", "sleeping")


def test_catalog_builder_limits():
    projects = [(protocol.project_id(f"C:\\work\\p{i}"), f"C:\\work\\{'n' * 60}{i}") for i in range(60)]
    message = protocol.make_catalog(projects, ["claude", "codex", "bad|ai"] + [f"ai{i}" for i in range(20)])
    assert message["type"] == "catalog" and len(message["projects"]) == protocol.MAX_CATALOG_PROJECTS
    assert all(len(p["name"]) <= 40 and "\\" not in p["name"] for p in message["projects"])
    assert len(message["ais"]) == 10 and "bad|ai" not in message["ais"]
    named = protocol.make_catalog([(PID, "/home/u/proj/")], ["claude"], request="01R")
    assert named["projects"] == [{"pid": PID, "name": "proj"}] and named["request"] == "01R"
    with pytest.raises(ValueError):
        protocol.make_catalog([("ZZ", "x")], [])


def test_project_id_is_10_lowercase_hex_and_stable():
    pid = protocol.project_id("C:\\Work\\App")
    assert len(pid) == 10 and pid == pid.lower() and int(pid, 16) >= 0
    assert pid == protocol.project_id("C:\\Work\\App")
