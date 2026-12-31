"""`status --json` (for the VS Code extension) and the extension's plain JavaScript."""
import json
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from approver import cli, crypto, install, serve, sessions, setup as setup_mod, statusjson
from approver.config import Config, State
from test_hook import setup as pair  # not `setup`: pytest 6 would run that name before every test

ROOT = Path(__file__).resolve().parents[1]
KEYS = {"schema", "version", "paired", "device", "mode", "on_until", "paused_until", "reachable", "remote",
        "remote_wait_min", "serve_running", "agents", "supported_ais", "phone_ais", "phones", "folders",
        "resumable", "folder"}


@pytest.fixture(autouse=True)
def no_machine(monkeypatch):
    """Nothing from the developer's PC: no AI settings, no network."""
    monkeypatch.setattr(setup_mod, "claude_plugin_installed", lambda: False)
    for name in list(install.COMMANDS):
        monkeypatch.setitem(install.COMMANDS, name, lambda: [])
    monkeypatch.setattr(statusjson, "reachable", lambda server, timeout=0: True)


def status(capsys, *extra):
    cli.main(["status", "--json", *extra])
    out = capsys.readouterr().out
    assert len(out.strip().splitlines()) == 1
    return json.loads(out), out


def test_not_paired(capsys):
    data, _ = status(capsys)
    assert set(data) == KEYS
    assert data["paired"] is False and data["mode"] == "off" and data["reachable"] is None
    assert data["phones"] == [] and data["folders"] == [] and data["serve_running"] is False


def test_no_secret_in_output(tmp_path, capsys):
    pair()
    config = Config.load()
    pub = crypto.b64u_encode(b"\x04" + b"p" * 64)
    config.phones = [{"pub": pub, "added": 1, "last": 2}]
    config.save()
    State(mode="on").save()
    data, out = status(capsys)
    assert set(data) == KEYS and data["paired"] is True and data["mode"] == "on" and data["reachable"] is True
    assert data["phones"] == [{"key": crypto.fingerprint(pub), "last_seen": 2}]
    for secret in (config.key, pub, config.server, crypto.derive_topic(config.key, "req"),
                   crypto.derive_topic(config.key, "res")):
        assert secret not in out


def test_paused_and_expired(capsys):
    pair()
    State(mode="on", paused_until=time.time() + 600).save()
    assert status(capsys)[0]["mode"] == "paused"
    State(mode="on", on_until=time.time() - 1).save()
    assert status(capsys)[0]["mode"] == "off"


def test_folders_and_resumable(tmp_path, capsys):
    pair()
    folder = tmp_path / "work" / "shop"
    (folder / "sub").mkdir(parents=True)
    other = tmp_path / "work" / "other"
    other.mkdir()
    cli.main(["serve", "allow-dir", str(folder), "--ai", "claude"])
    capsys.readouterr()
    now = time.time()
    sessions.record("claude", "s1", str(folder), "Grunt", now)
    sessions.record("codex", "s2", str(folder), "Peon", now)  # this AI is not allowed there
    sessions.record("claude", "s3", str(other), "Peon", now)
    data, _ = status(capsys, "--folder", str(folder / "sub"))
    assert data["resumable"] == 1
    assert data["folders"][0]["name"] == "shop" and data["folders"][0]["ais"] == ["claude"]
    assert data["folders"][0]["auto"] is False
    assert data["folder"]["allowed"] is True and data["folder"]["entry"]["name"] == "shop"
    assert {a["name"]: a["last_seen"] for a in data["agents"]}["claude"] == int(now)
    data, _ = status(capsys, "--folder", str(other))
    assert data["folder"] == {"path": str(other), "allowed": False, "entry": None, "resumable": 0}


def test_serve_running(capsys):
    pair()
    lock = serve.ServeLock()
    assert lock.acquire()
    try:
        assert status(capsys)[0]["serve_running"] is True
    finally:
        lock.release()
    assert status(capsys)[0]["serve_running"] is False


def test_broken_hook(tmp_path, monkeypatch, capsys):
    pair()
    gone = tmp_path / "gone" / "approver_launcher.py"
    monkeypatch.setitem(install.COMMANDS, "codex", lambda: [f'"{sys.executable}" "{gone}" hook codex'])
    monkeypatch.setitem(install.COMMANDS, "gemini", lambda: [f'"{sys.executable}" hook gemini'])
    agents = {a["name"]: a for a in status(capsys)[0]["agents"]}
    assert agents["codex"]["installed"] and agents["codex"]["broken"]
    assert agents["gemini"]["installed"] and not agents["gemini"]["broken"]
    assert not agents["copilot"]["installed"]


def test_slow_server_does_not_block(monkeypatch):
    from approver.transport import Ntfy
    monkeypatch.setattr(Ntfy, "ping", lambda self, timeout=0: time.sleep(5) or True)
    started = time.time()
    assert REAL_REACHABLE("https://relay.invalid", timeout=0.2) is False
    assert time.time() - started < 2


REAL_REACHABLE = statusjson.reachable


@pytest.mark.skipif(not (ROOT / "vscode").is_dir(), reason="no extension in this copy")
def test_install_script(tmp_path):
    sys.path.insert(0, str(ROOT / "tools"))
    try:
        import install_vscode
    finally:
        sys.path.pop(0)
    install_vscode.install(tmp_path)
    copied = install_vscode.installed(tmp_path)
    assert len(copied) == 1 and (copied[0] / "extension.js").is_file()
    install_vscode.install(tmp_path, remove=True)
    assert install_vscode.installed(tmp_path) == []


@pytest.mark.skipif(not (ROOT / "vscode").is_dir() or not shutil.which("node"), reason="needs vscode/ and node")
def test_extension_javascript():
    node = shutil.which("node")
    for script in sorted((ROOT / "vscode").glob("*.js")):
        subprocess.run([node, "--check", str(script)], check=True, capture_output=True)
    subprocess.run([node, str(ROOT / "tests" / "vscode_logic_test.js")], check=True, capture_output=True)
