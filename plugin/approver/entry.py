"""The `horncall` command of a pip/pipx install (the plugin folder uses hooks/approver_launcher.py).

Hooks run on every permission question, prompt and (posttool) every tool call: while Horncall is
off they must cost nothing, so this checks the mode before importing the rest (cryptography etc.).
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

from .config import home_dir


def _is_on() -> bool:
    try:
        state = json.loads((home_dir() / "state.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    until = state.get("on_until")
    return state.get("mode") == "on" and (until is None or time.time() < until)


# Agents whose task-end hook can continue the session (agents.Agent.continue_output); duplicated in
# hooks/approver_launcher.py, which must not import the package. opencode has its own plugin.
REMOTE_AGENTS = ("claude", "codex", "codebuddy", "gemini", "copilot", "opencode")
# `codebuddy -p` exits right after its Stop hook and the detached sender dies with it: always send in the foreground.
KILLS_BACKGROUND = ("codebuddy",)


def remote_foreground(args: list[str]) -> bool:
    """`event <agent> idle` with remote control on must stay in the foreground: its stdout is the agent's answer.
    Also for KILLS_BACKGROUND agents, whatever the setting."""
    if len(args) < 3 or args[0] != "event" or args[2] != "idle" or args[1] not in REMOTE_AGENTS:
        return False
    if args[1] in KILLS_BACKGROUND:
        return True
    if os.environ.get("HORNCALL_JOB") == "1":  # a headless job of `serve` never waits for an instruction
        return False
    try:
        config = json.loads((home_dir() / "config.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(config, dict) and config.get("remote", True) is not False


def background_flags() -> list[str]:
    """Interpreter flags for the background sender. Not -I: it also drops the user site-packages and PYTHONPATH,
    so `pip install --user horncall` couldn't import itself and every task report died silently (review of 0.7.3).
    The process runs in ~/.horncall, never in the project, so a json.py planted in a project is out of reach;
    -P (3.11+) also keeps that folder off sys.path."""
    return ["-P"] if sys.version_info >= (3, 11) else []


def _event_in_background(args: list[str]) -> None:
    """`event …` only tells the phone: imports and the network send run in a detached process and the hook
    returns at once (same as hooks/approver_launcher.py run_event_in_background, which explains why)."""
    import subprocess
    t = time.time()
    try:
        data = sys.stdin.buffer.read()
        inbox = home_dir() / "events"
        inbox.mkdir(parents=True, exist_ok=True)
        path = inbox / f"{t:.6f}-{os.getpid()}.json"
        path.write_bytes(data)
        env = dict(os.environ, PYTHONIOENCODING="utf-8", HORNCALL_CWD=os.getcwd(),
                   HORNCALL_EVENT_T=repr(t), HORNCALL_EVENT_INPUT=str(path))
        # No console window: pythonw where it exists, CREATE_NO_WINDOW otherwise (see the launcher's DETACHED).
        detached = {"creationflags": 0x08000000 | 0x00000200} if os.name == "nt" else {"start_new_session": True}
        python = Path(sys.executable)
        if os.name == "nt" and python.with_name("pythonw.exe").exists():
            python = python.with_name("pythonw.exe")
        subprocess.Popen([str(python), *background_flags(), "-m", "approver", *args], env=env, cwd=str(home_dir()),
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **detached)
    except (OSError, ValueError):
        pass


def main(argv: list[str] | None = None) -> int:
    called_at = time.time()
    args = sys.argv[1:] if argv is None else argv
    if args[:1] == ["statusline"]:
        from .statusline import main as statusline
        return statusline()
    if args[:1] in (["hook"], ["event"], ["posttool"]):
        if not _is_on():
            return 0  # let the agent show its normal dialog / carry on
        if args[:1] == ["event"] and argv is None and not remote_foreground(args):
            _event_in_background(args)
            return 0
        if args[:1] == ["event"] and argv is None:
            # Foreground idle (remote control): status ordering compares the moment the agent called.
            os.environ["HORNCALL_EVENT_T"] = repr(called_at)
        if args[:1] == ["posttool"]:
            pending = home_dir() / "pending"
            if not pending.is_dir() or not any(pending.iterdir()):
                return 0
    from .cli import main as cli
    cli(args or ["--help"], prog="horncall")
    return 0


if __name__ == "__main__":
    sys.exit(main())
