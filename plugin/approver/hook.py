"""Permission hook for every supported AI agent (SPEC section 3.4; adapters in agents.py).

Contract: never prompt, always exit 0. Printing nothing leaves the agent's normal permission
dialog in charge; printing a decision object answers the request.
"""

from __future__ import annotations

import io
import json
import os
import re
import sys
import threading
import time
from pathlib import Path
from typing import TextIO

from . import agents, compat, crypto, pcdialog, phones, presence, protocol, reply, sessions, vitals
from .config import Config, State, home_dir, log_path
from .link import Link


def decision_output(behavior: str, message: str | None = None) -> dict:
    """Claude Code's answer shape (kept for callers and tests that use it directly)."""
    claude = agents.get("claude")
    return claude.allow() if behavior == "allow" else claude.deny(message or "")


LOG_MAX_BYTES = 1_000_000  # then hook.log becomes hook.log.1 (the previous .1 goes): at most ~2 MB on disk


CODEX_TAIL_BYTES = 2_000_000


def codex_reviewer(raw: dict, retry_s: float = 0.3) -> str | None:
    """Who approves this Codex turn: "auto_review" (the "Approve for me" mode), "user", or None when unknown.

    The hook input is the same in both modes (permission_mode "default", captured with Codex 0.167); the mode is
    only in the session file: one {"type":"turn_context","payload":{"turn_id":…,"approvals_reviewer":…}} line per
    turn. Undocumented, so best effort: only the line of THIS turn counts, never an older turn's, and anything
    unexpected means None (the phone is asked as before). One short retry in case the line isn't written yet."""
    turn_id = raw.get("turn_id")
    path = raw.get("transcript_path")
    if not turn_id or not path:
        return None
    for attempt in range(2):
        # 2 MB, not the usual 256 KB: a long turn writes a lot after its turn_context line (review of 0.8.0).
        for line in reversed(vitals.tail_lines(path, CODEX_TAIL_BYTES)):
            if '"turn_context"' not in line or turn_id not in line:
                continue
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            payload = entry.get("payload") if isinstance(entry, dict) else None
            if entry.get("type") == "turn_context" and isinstance(payload, dict) and payload.get("turn_id") == turn_id:
                reviewer = payload.get("approvals_reviewer")
                return reviewer if isinstance(reviewer, str) else None
        if attempt == 0 and retry_s:
            time.sleep(retry_s)
    return None


def _read_input(stdin: TextIO) -> str:
    """The hook's JSON. A leading byte-order mark (some shells add one when piping) used to make it unreadable,
    and the hook then did nothing, silently."""
    return (stdin.read() or "{}").lstrip("﻿") or "{}"


def log(event: str, **fields) -> None:
    """Metadata-only log (no commands or file contents) — useful to verify the hook fires."""
    try:
        line = json.dumps({"t": time.strftime("%Y-%m-%dT%H:%M:%S"), "event": event, **fields})
        path = log_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            if path.stat().st_size > LOG_MAX_BYTES:
                os.replace(path, path.with_name(path.name + ".1"))
        except OSError:
            pass  # no log yet, or another hook rotated it a moment ago
        with path.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


# --- Capture mode (HORNCALL_CAPTURE=1): real input samples for tests/fixtures/agents (docs/AGENTS.md) ---

# Values worth keeping: they name things, they don't carry the user's commands, paths or text.
CAPTURE_KEEP = {"tool_name", "toolName", "hook_event_name", "hookEventName", "hookName", "permission_mode",
                "agentType", "stopReason", "kind", "tool", "type", "model", "stop_hook_active"}


def _redact(value, key: str = ""):
    if isinstance(value, dict):
        return {k: _redact(v, k) for k, v in value.items()}
    if isinstance(value, list):
        return [_redact(v, key) for v in value]
    if isinstance(value, str) and key not in CAPTURE_KEEP:
        return f"<redacted:{len(value)}>"
    return value


def _agent_version(agent: str) -> str:
    try:
        return compat.installed_version(compat.load()[agent]) or "unknown"
    except Exception:
        return "unknown"


def capture(agent: str, kind: str, raw: dict) -> None:
    """Save the input's shape (values redacted) with the agent's version. Off unless HORNCALL_CAPTURE=1."""
    if os.environ.get("HORNCALL_CAPTURE") != "1":
        return
    try:
        version = _agent_version(agent)
        name = str(raw.get("tool_name") or raw.get("toolName") or kind)
        folder = home_dir() / "captures" / agent / version
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{kind}-{re.sub(r'[^A-Za-z0-9_.-]', '_', name)[:40]}-{time.strftime('%Y%m%d-%H%M%S')}.json"
        sample = {"agent": agent, "agent_version": version, "kind": kind,
                  "captured": time.strftime("%Y-%m-%d"), "source": "capture", "input": _redact(raw)}
        path.write_text(json.dumps(sample, indent=2) + "\n", encoding="utf-8")
    except Exception:
        pass  # capturing must never break the agent


def run(stdin: TextIO, stdout: TextIO, link_factory=Link, agent: str = "claude") -> int:
    adapter = agents.get(agent)
    try:
        raw = json.loads(_read_input(stdin))
    except ValueError:
        log("bad-input", agent=adapter.name)
        return 0
    if not isinstance(raw, dict):
        return 0
    capture(adapter.name, "permission", raw)
    if adapter.name != "claude":
        # Field names only (never values): lets us confirm each agent's input shape from a real run.
        tool_args = raw.get("toolInput") or raw.get("toolArgs") or raw.get("tool_input")
        log("input-shape", agent=adapter.name, keys=sorted(raw)[:30],
            tool=str(raw.get("toolName") or raw.get("tool_name") or "")[:40],
            input_keys=sorted(tool_args)[:20] if isinstance(tool_args, dict) else type(tool_args).__name__)

    state = State.load()
    config = Config.load()
    if not state.is_on() or config is None:
        log("skip", agent=adapter.name, mode=state.mode, paired=config is not None)
        return 0
    hook_input = adapter.parse(raw)
    if hook_input is None:
        return 0  # not a question for the phone (e.g. Gemini reading a file)

    wait_s = min(config.timeout_s, adapter.max_wait_s)
    # No screen for the PC window (SSH, no desktop) and the agent shows nothing while we wait: don't block the
    # terminal for half an hour. After noscreen_wait_s the agent asks in its own way (the phone card times out).
    terminal_fallback = adapter.blocks_own_prompt and config.noscreen_wait_s > 0 and not pcdialog.can_show()
    if terminal_fallback:
        wait_s = min(wait_s, config.noscreen_wait_s)
    request = protocol.build_request(hook_input.as_claude(), config.device_name, wait_s,
                                     config.max_preview_chars, config.danger_patterns,
                                     labels=config.labels, agent=adapter.name)
    unit_vitals = vitals.read(adapter.name, raw)
    if unit_vitals:
        request["vitals"] = unit_vitals  # the unit's HP: plan limit left, chat memory left
    if state.on_until:
        # The phone shows the remaining duty time as a mana bar.
        request["duty_until"] = int(state.on_until)
        request["duty_since"] = int(state.on_since or request["ts"])
    link = link_factory(config.key, config.server)
    if hook_input.notify_only:
        request["expires_at"] = request["ts"] + config.timeout_s  # nothing waits on it: the agent's hook limit doesn't apply
        return _notify_question(link, request, hook_input, adapter.name)
    if adapter.name == "codex" and config.codex_auto_review == "follow" and request["risk"] != "danger" \
            and codex_reviewer(raw) == "auto_review":
        # "Approve for me": Codex's own reviewer decides. No card, no PC window, no opinion; risky commands still
        # come to the phone (the owner's choice, 2026-11-12). Switch: `approver codex-review always-ask`.
        log("codex-auto-review", id=request["id"], tool=hook_input.tool, session=request.get("session"))
        return 0
    deadline = time.time() + wait_s
    log("request", id=request["id"], agent=adapter.name, tool=hook_input.tool, risk=request["risk"],
        session=request.get("session"), fp=request["fp"])

    def accept(response: dict) -> bool:
        verdict = phones.judge(config, response)
        if verdict == "joined":
            log("phone-joined", key=crypto.fingerprint(response["pub"]))
        elif verdict != "ok":
            log("rejected", id=request["id"], reason=verdict)  # e.g. someone with a copy of the key
        return verdict in ("ok", "joined")

    # While we wait, the same question is open on the PC. If it's answered there, the agent may kill
    # this process (the marker stays and the PostToolUse / Stop hook tells the phone, see posttool) or
    # leave it running (Claude Code does): then posttool / run_event removes the marker and we give up.
    if request.get("needs_pc"):
        # A new plan or question in this chat: the previous one was answered or refused on the PC (a refusal
        # fires no hook). Its card leaves the phone; its waiting hook sees the marker gone and ends.
        for old in _same_tool_markers(hook_input.session_id, hook_input.tool):
            _resolve(old, adapter.name, config, link_factory, via="superseded")
    marker = _pending_marker(request["fp"], hook_input.session_id, request["id"], hook_input.tool)
    # The agent shows nothing while we wait: the same order goes to a window on the PC (pcdialog), first answer wins.
    dialog = pcdialog.start(request, adapter.title, pcdialog_dir()) \
        if config.pc_dialog and adapter.blocks_own_prompt and not request.get("needs_pc") else None

    def stop() -> bool:
        nonlocal dialog
        if dialog is not None and dialog.answer() == "off":
            # "Turn PC windows off": this window goes, the order keeps waiting on the phone.
            _pc_windows_off()
            dialog.close()
            dialog = None
        return (marker is not None and not marker.exists()) or (dialog is not None and dialog.answer() is not None)

    progress = adapter.progress(WAIT_WITH_WINDOW if dialog is not None else WAIT_ON_PHONE)
    if progress:
        try:
            stdout.write(progress + "\n")
            stdout.flush()  # the agent reads it while we wait, not when we exit
        except (OSError, ValueError):
            pass

    answered_on_pc = False
    on_pc = None
    try:
        faster = {"stop_every_s": 2} if dialog is not None else {}  # a click on the PC counts within seconds
        response = link.request_and_wait(request, deadline, accept=accept,
                                         stop=stop if marker is not None or dialog is not None else None, **faster)
        on_pc = dialog.answer() if dialog is not None and response is None else None
        answered_on_pc = response is None and on_pc is None and marker is not None and not marker.exists()
    except Exception as exc:  # network trouble must never break the agent
        log("error", id=request["id"], error=exc.__class__.__name__)
        response = None
    finally:
        _drop(marker)
        if dialog is not None:
            dialog.close()

    if on_pc == "offduty":
        # "Off duty for 2 h": you're at this PC. Nothing from it goes to the phone for 2 h, and this order is handed
        # back to the agent, which asks in its own way (no opinion); its card leaves the phone.
        state = State.load()
        state.paused_until = time.time() + OFF_DUTY_S
        state.save()
        log("off-duty", id=request["id"], hours=OFF_DUTY_S // 3600)
        try:
            link.send_cancel(request["id"], "off-duty")
            # The phone shows this PC as paused (apps 0.8.0+); it never knew before and kept saying "on duty".
            link.send_pc_state(config.device_name, int(state.paused_until))
        except Exception:
            pass
        return 0

    if on_pc is not None:
        # Answered in Horncall's PC window: the agent gets it as if from the phone, the phone drops the card.
        log("response", id=request["id"], decision=on_pc, via="pc")
        try:
            link.send_resolved(request["fp"], request["id"])
        except Exception:
            pass
        if on_pc == "allow":
            _emit(stdout, adapter.allow())
        elif on_pc == "deny":
            _emit(stdout, _deny_and_stop(adapter, "The user denied this on the PC (Horncall window).", config.deny_stops))
        return 0

    if answered_on_pc:
        # The card is already gone from the phone (it was told "resolved"): nothing to cancel, nothing to say.
        log("answered-on-pc", id=request["id"])
        return 0

    if response is None:
        log("timeout", id=request["id"], on_timeout=config.on_timeout)
        try:
            link.send_cancel(request["id"], "timeout")  # the card leaves the phone too
        except Exception:
            pass
        if config.on_timeout == "deny" and not terminal_fallback:  # the fallback's point is the terminal's own question
            _emit(stdout, adapter.deny("No answer from the phone (Horncall timeout)."))
        return 0

    log("response", id=request["id"], decision=response["decision"], via=response.get("via"))
    if isinstance(response.get("pc_window"), bool) and response["pc_window"] != config.pc_dialog:
        _set_pc_windows(response["pc_window"])  # the app's "windows on the PC" switch (app 0.7.0+)
    # Several trusted phones (or a second app): the ones that did not answer kept the card until it expired
    # (owner 2026-11-13). Tell them it is answered. One phone only: nothing to send, the answer is not delayed.
    told_others = len(config.phones) > 1
    if told_others:
        try:
            link.send_resolved(request["fp"], request["id"])
        except Exception:
            told_others = False
    if response["decision"] == "pass":
        # The phone is muted ("ask me at the PC"): no opinion, the agent's own dialog decides. The phone
        # showed no card, so there is nothing to cancel.
        log("passed-by-phone", id=request["id"], via=response.get("via"))
        return 0
    if response["decision"] == "allow" and request.get("needs_pc"):
        # A choice or a plan decision: Claude Code needs the answer itself, a bare allow answers nothing.
        # Say nothing (the question stays on the PC) and take the card off the phone quietly.
        log("needs-pc", id=request["id"], tool=hook_input.tool)
        if not told_others:
            try:
                link.send_resolved(request["fp"], request["id"])
            except Exception:
                pass
        return 0
    if response["decision"] == "allow":
        _emit(stdout, adapter.allow())
    else:
        via = response.get("via", "phone")
        _emit(stdout, _deny_and_stop(adapter, f"The user denied this from their phone ({via}).", config.deny_stops))
    return 0


OFF_DUTY_S = 2 * 3600
# Shown by an agent that supports a status line while our hook waits (Copilot; Codex has its statusMessage).
WAIT_ON_PHONE = "Horncall: answer on your phone"
WAIT_WITH_WINDOW = "Horncall: answer on your phone or in the Horncall window"


def _pc_windows_off() -> None:
    """The PC window's "turn PC windows off" link (back on: the phone app's switch, or `pcdialog on`)."""
    _set_pc_windows(False)


def _set_pc_windows(on: bool) -> None:
    config = Config.load()  # reloaded: it may have changed while we waited
    if config is not None and config.pc_dialog != on:
        config.pc_dialog = on
        config.save()
        log("pc-window", choice="on" if on else "off")


def _notify_question(link, request: dict, hook_input, agent: str) -> int:
    """A question the agent asks on the PC anyway (Codex): put a card on the phone and return at once,
    with no output, so the question shows on the PC without waiting for us.

    It leaves the phone like any question answered on the PC: request_user_input when the tool returns
    (PostToolUse finds the marker); request_user_input_async returns at once and is answered later as a new
    user message, so no marker: the next "working" of that chat takes the card off (the app drops older orders).
    """
    if hook_input.answered_later:
        request["answered_later"] = True  # apps 0.6.2+ keep the card when the turn ends; older ones drop it then
    try:
        link.send_request(request)
    except Exception as exc:  # network trouble must never break the agent
        log("error", id=request["id"], error=exc.__class__.__name__)
        return 0
    if not hook_input.answered_later:
        _pending_marker(request["fp"], hook_input.session_id, request["id"], hook_input.tool)
    log("question-sent", id=request["id"], agent=agent, session=request.get("session"), fp=request["fp"],
        later=hook_input.answered_later)
    return 0


MAX_TASK_S = 6 * 3600  # longer "tasks" are sessions that died mid-task: no worked_s is sent
TASK_FORGET_S = 12 * 3600  # task starts older than this are dropped from tasks.json silently


REMOTE_MAX_WAIT_MIN = 120  # install.REMOTE_HOOK_TIMEOUT_S is this + 60 s


def remote_active(adapter, config, state) -> bool:
    """Remote control (0.9.0): a task end waits for the next instruction from the phone and hands it to the agent."""
    if not (state.is_on() and config is not None and config.remote and adapter.continue_output("x") is not None):
        return False
    from . import install
    # An older version's hook is killed by the AI after seconds: offering the phone a field would be a dead end.
    return not install.outdated(adapter.name)


def _wait_seconds(config) -> int:
    return max(0, min(int(config.remote_wait_min), REMOTE_MAX_WAIT_MIN) * 60)


def run_event(stdin: TextIO, agent: str, state_name: str, link_factory=Link, stdout: TextIO | None = None) -> int:
    """Task start/end hooks (Claude: UserPromptSubmit / Stop): tell the phone the unit's work state.

    Only while the mode is on — at the desk you see it yourself, and it would only use up messages.
    Prints nothing and exits 0, so the agent carries on untouched - except a task end with remote control on
    (`stdout` given): then it waits for the next instruction from the phone and prints the agent's "go on" answer.
    """
    if stdout is None or state_name != "idle":
        return _report_event(stdin, agent, state_name, link_factory)
    listen: dict = {}
    with _status_lock():  # only while sending, never while waiting
        code = _report_event(stdin, agent, state_name, link_factory, listen)
    if not listen:
        return code
    return _wait_for_instruction(stdout, listen, link_factory)


def _report_event(stdin: TextIO, agent: str, state_name: str, link_factory=Link, listen: dict | None = None) -> int:
    adapter = agents.get(agent)
    try:
        raw = json.loads(_read_input(stdin))
    except ValueError:
        return 0
    if isinstance(raw, dict):
        capture(adapter.name, state_name, raw)
    state = State.load()
    config = Config.load()
    if not isinstance(raw, dict) or not state.is_on() or config is None:
        return 0
    session_id = raw.get("session_id") or raw.get("sessionId")
    if adapter.name != "claude":
        # Field names and a short session id only: shows whether start and end report the same chat.
        log("event-shape", agent=adapter.name, state=state_name, keys=sorted(raw)[:30],
            session=str(session_id or "")[:8], transcript=Path(str(raw.get("transcript_path") or "")).name[:60])
    called_at = _called_at()
    newest, newer_start = _event_order(str(session_id or "?"), called_at, state_name)
    late_idle = False
    if not newest:
        if state_name == "working" or newer_start is None:
            # A background sender that started late: the session already reported a newer start/end.
            log("status-stale", agent=adapter.name, state=state_name)
            return 0
        # The end of the previous turn, overtaken by the next turn's start (two events milliseconds apart, the
        # background senders raced): still close that task and send its report; the phone orders them by seq.
        late_idle = True
        log("status-late-idle", agent=adapter.name)
    if state_name == "working":
        _resolve_session_markers(str(session_id) if session_id else None, adapter.name, config, link_factory,
                                 before=called_at)
    now = int(called_at)
    transcript = str(raw.get("transcript_path") or "")
    started, task_session = _task_clock(str(session_id or "?"), state_name, now, transcript)
    if late_idle:
        if started is not None and started > now:
            started = None  # that was the next turn's own start (no start of the old turn was known)
        # The next turn's start kept the old start time (it was still there): give it its own.
        _task_clock(str(task_session or session_id or "?"), "working", int(newer_start), transcript)
    if task_session and task_session != str(session_id):
        # The end came with another session id than the start (seen with Gemini CLI) but from the same
        # chat file: report it for the unit that started, so its timer stops on the phone.
        log("session-matched-by-transcript", agent=adapter.name)
        session_id = task_session
    if state_name == "idle":
        _clear_session_markers(session_id, before=called_at)
    hook_input = {"session_id": session_id, "cwd": raw.get("cwd")}
    worked = now - started if state_name == "idle" and started else None
    if worked is not None and worked > MAX_TASK_S:
        # A session killed mid-task never says idle; a late idle would count the whole gap as work.
        log("worked-capped", agent=adapter.name, worked_s=worked)
        worked = None
    announce = {}
    # A headless job of `serve` (runner sets HORNCALL_JOB) must end with its task: it never waits for the next
    # instruction. Its status and session record stay as for any other task end.
    job = os.environ.get("HORNCALL_JOB") == "1"
    if listen is not None and not job and not late_idle and state_name == "idle" \
            and remote_active(adapter, config, state):
        announce = {"listen_id": protocol.new_id(), "listen_until": int(now + _wait_seconds(config))}
    status = protocol.make_status(hook_input, config.device_name, adapter.name, state_name, now, worked, config.labels,
                                  seq=int(called_at * 1000) * 2 + (1 if state_name == "working" else 0), **announce)
    unit_vitals = vitals.read(adapter.name, raw)
    if unit_vitals:
        status["vitals"] = unit_vitals
    # Remote control needs it (owner 2026-12-16): to write the next instruction you must see what the AI answered.
    if state_name == "idle" and (config.send_replies or remote_active(adapter, config, state)):
        answer = reply.read(adapter.name, raw)
        if answer:
            status["reply"] = answer
    try:
        link_factory(config.key, config.server).send_status(status)
        log("status", agent=adapter.name, state=state_name, worked_s=worked, session=status.get("session"),
            **({"reply_chars": len(status["reply"])} if "reply" in status else {}))
        if announce:
            listen.update(announce, adapter=adapter, config=config, called_at=called_at, status=status,
                          session_key=str(raw.get("session_id") or raw.get("sessionId") or "?"),
                          session=status.get("session"))
        if announce or job and state_name == "idle" and not late_idle and remote_active(adapter, config, state):
            _remember_session(adapter.name, session_id, raw.get("cwd"), status.get("session"), now, config)
    except Exception as exc:
        log("error", during="status", error=exc.__class__.__name__)
    return 0


def _remember_session(agent: str, session_id, cwd, codename, now: int, config) -> None:
    """Stage B: note the ended session (ids only, never text) so the phone can resume it. Never raises."""
    try:
        sessions.record(agent, str(session_id or ""), cwd, str(codename or ""), now,
                        getattr(config, "resume_ttl_days", sessions.DEFAULT_TTL_DAYS))
    except Exception:
        pass


def _newer_start(session_key: str, called_at: float) -> bool:
    """A task start of this session was recorded after the end called at `called_at` (the user typed at the PC)."""
    try:
        seen = json.loads(log_path().with_name("status-seq.json").read_text(encoding="utf-8"))
        t, rank = _event_key(seen.get(session_key))
    except (OSError, ValueError, AttributeError):
        return False
    return rank == 1 and t >= called_at


WAIT_FOR_INSTRUCTION = "Horncall: waiting for your next instruction on the phone"
LISTEN_STOP_EVERY_S = 5
PRESENCE_EVERY_S = 1
PRESENCE_GRACE_S = 10  # input in the first seconds is the user still letting go of the PC


def _listen_until_input(link, listen: dict, accept, stop) -> tuple[dict | None, float | None]:
    """link.listen_prompt, given up when somebody uses this PC: (message, None), or (None, seconds waited).

    The relay stream is read in a thread: its read blocks for seconds while nothing arrives, and reconnecting every
    second or two to look at the keyboard would run into the relay's rate limit. A thread left behind ends at its next
    stop check, or with the process."""
    lock = threading.Lock()
    released = threading.Event()
    done = threading.Event()
    result: dict = {}

    def taking(message: dict) -> bool:
        # Under the lock: an instruction is either taken (and then delivered) or the wait was already released.
        with lock:
            if released.is_set() or not accept(message):
                return False
            result["taken"] = True
            return True

    def work() -> None:
        try:
            result["message"] = link.listen_prompt(listen["listen_id"], listen["listen_until"], taking,
                                                   lambda: released.is_set() or stop(), LISTEN_STOP_EVERY_S)
        except Exception as exc:
            result["error"] = exc
        finally:
            done.set()

    started = presence.clock()
    threading.Thread(target=work, daemon=True).start()
    while not done.wait(PRESENCE_EVERY_S):
        if presence.input_since(started, PRESENCE_GRACE_S):
            with lock:
                if "taken" not in result:
                    released.set()
                    return None, presence.clock() - started
    if "error" in result:
        raise result["error"]
    return result["message"], None


WITHDRAW_WAIT_S = 3


def _withdraw_listening(link, listen: dict) -> None:
    """The phone shows the waiting field until listen_until: after an early end, send the same "idle" again without
    it (what was typed there would reach nobody). Without worked_s: the app would count that task twice."""
    status = {k: v for k, v in listen["status"].items() if k not in ("listen_id", "listen_until", "worked_s")}
    status.update(id=protocol.new_id(), ts=int(time.time()))
    if "seq" in status:
        status["seq"] += 1  # the phone drops the first "idle" if it arrives after this one

    def send() -> None:
        try:
            with _status_lock(wait_s=WITHDRAW_WAIT_S):
                if not _newer_start(listen["session_key"], listen["called_at"]):
                    link.send_status(status)
        except Exception as exc:
            log("error", during="listen-withdraw", error=exc.__class__.__name__)

    # The user is waiting for the chat: a slow relay gets a few seconds, then we leave (the OS frees the lock).
    worker = threading.Thread(target=send, daemon=True)
    worker.start()
    worker.join(WITHDRAW_WAIT_S)


def _wait_for_instruction(stdout: TextIO, listen: dict, link_factory=Link) -> int:
    """After the idle status went out: wait for a signed `prompt` from a trusted phone and print the agent's answer
    that continues the session with it. Silence (exit 0, empty stdout) on end, timeout or any stop."""
    adapter, config, listen_id = listen["adapter"], listen["config"], listen["listen_id"]
    progress = adapter.progress(WAIT_FOR_INSTRUCTION)
    if progress:
        try:
            stdout.write(progress + "\n")
            stdout.flush()
        except (OSError, ValueError):
            pass
    reason = None

    def stop() -> bool:
        nonlocal reason
        if not State.load().is_on():
            reason = "off"
        elif _newer_start(listen["session_key"], listen["called_at"]):
            reason = "newer-start"
        return reason is not None

    def accept(message: dict) -> bool:
        if not message.get("pub") or not message.get("sig"):
            # An instruction becomes the agent's next order: never accept it unsigned (no grace period of older
            # pairings, which phones.judge allows for answers).
            log("rejected", id=message.get("id"), reason="unsigned")
            return False
        # An instruction never enrols a phone: only one that already answered an approval (or the setup test) is trusted.
        verdict = phones.judge(config, message, payload=protocol.signed_prompt_payload, allow_join=False)
        if verdict != "ok":
            log("rejected", id=message.get("id"), reason=verdict)
        return verdict == "ok"

    yielded = None
    try:
        link = link_factory(config.key, config.server)
        if config.remote_yield_on_input and presence.idle_seconds() is not None:
            message, yielded = _listen_until_input(link, listen, accept, stop)
        else:
            message = link.listen_prompt(listen_id, listen["listen_until"], accept, stop, LISTEN_STOP_EVERY_S)
    except Exception as exc:
        log("error", during="listen", error=exc.__class__.__name__)
        return 0
    if yielded is not None:
        log("wait-yielded", waited_s=int(yielded))
        _withdraw_listening(link, listen)
        return 0
    if message is None:
        if reason:
            log("listen-stopped", agent=adapter.name, reason=reason)
        else:
            log("listen-timeout", agent=adapter.name)
        return 0
    kind, text = protocol.read_prompt(message, listen_id)
    if kind != "text":
        log("listen-ended", agent=adapter.name)
        return 0
    stale = _stale_reason(listen, message)
    if stale:
        log("listen-stopped", agent=adapter.name, reason=stale)
        return 0
    _emit(stdout, adapter.continue_output(adapter.phone_instruction(text)))
    log("prompt-received", agent=adapter.name, chars=len(text), session=listen.get("session"))  # never the text
    return 0


def _stale_reason(listen: dict, message: dict) -> str | None:
    """Last look at fresh state before the agent is told to continue: why the instruction must be dropped, or None."""
    if not State.load().is_on():
        return "mode-off"
    config = Config.load()
    if config is None or not config.remote:
        return "remote-off"
    if not any(p.get("pub") == message.get("pub") for p in config.phones):
        return "forgotten"
    if time.time() >= listen["listen_until"]:
        return "expired"
    if _newer_start(listen["session_key"], listen["called_at"]):
        return "newer-start"
    return None


def _called_at() -> float:
    """When the agent called the hook: the launcher's stamp for a background run, else now."""
    try:
        return float(os.environ["HORNCALL_EVENT_T"])
    except (KeyError, ValueError):
        return time.time()


SEQ_KEEP_S = 7 * 24 * 3600


def _event_key(value) -> tuple[float, int]:
    """(call time, rank) of a stored event: in the same instant a start (1) is newer than an end (0) — the end of
    one turn and the start of the next. Before 0.8.0 only the time was stored."""
    if isinstance(value, (int, float)):
        return float(value), 0
    if isinstance(value, list) and len(value) == 2 and all(isinstance(x, (int, float)) for x in value):
        return float(value[0]), int(value[1])
    return 0.0, 0


def _event_order(session_id: str, called_at: float, state_name: str) -> tuple[bool, float | None]:
    """Records this event for the session. Returns (newest, newer_start): newest is False when an event called
    later was already handled; newer_start is that event's call time when it was a task start."""
    path = log_path().with_name("status-seq.json")
    try:
        seen = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(seen, dict):
            seen = {}
    except (OSError, ValueError):
        seen = {}
    rank = 1 if state_name == "working" else 0
    last = seen.get(session_id)
    if last is not None and _event_key(last) > (called_at, rank):
        last_t, last_rank = _event_key(last)
        return False, (last_t if last_rank == 1 else None)
    seen = {k: v for k, v in seen.items() if called_at - _event_key(v)[0] < SEQ_KEEP_S}
    seen[session_id] = [called_at, rank]
    try:
        path.write_text(json.dumps(seen), encoding="utf-8")
    except OSError:
        pass
    return True, None


def _task_clock(session_id: str, state_name: str, now: int, transcript: str = "") -> tuple[int | None, str | None]:
    """Remembers when each session's current task started. On idle returns (start, session it belongs to)
    and forgets it — matched by session id, else by the chat's transcript file."""
    path = log_path().with_name("tasks.json")
    try:
        tasks = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    except (OSError, ValueError):
        tasks = {}
    # Entries were plain start times before 0.5.13 of the plugin; now {"t": start, "tr": transcript}.
    tasks = {k: (v if isinstance(v, dict) else {"t": v, "tr": ""}) for k, v in tasks.items()}
    owner: str | None = session_id
    if state_name == "working":
        tasks.setdefault(session_id, {"t": now, "tr": transcript})
        started = tasks[session_id]["t"]
    else:
        entry = tasks.pop(session_id, None)
        if entry is None and transcript:
            owner = next((k for k, v in tasks.items() if v.get("tr") == transcript), None)
            entry = tasks.pop(owner, None) if owner else None
        started = entry["t"] if entry else None
    tasks = {k: v for k, v in tasks.items() if now - v["t"] < TASK_FORGET_S}  # forget abandoned sessions
    try:
        path.write_text(json.dumps(tasks), encoding="utf-8")
    except OSError:
        pass
    return started, (owner if started is not None else None)


def pending_dir():
    return log_path().with_name("pending")


def pcdialog_dir():
    # Not in pending/: the markers there are looked up by fingerprint, an order file would pass for one.
    return log_path().with_name("pcdialog")


def _pending_marker(fp: str, session_id: str | None, request_id: str, tool: str | None = None):
    # One marker per request: two identical calls running at once each keep their own.
    path = pending_dir() / f"{fp}.{request_id}"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        # t with milliseconds: a late task report compares it with the moment it was called (_asked_before).
        # Cut, never rounded up: a marker made in the same millisecond as the call must not look newer (CI 11-14).
        path.write_text(json.dumps({"session": session_id, "id": request_id, "t": int(time.time() * 1000) / 1000, "tool": tool, "fp": fp}),
                        encoding="utf-8")
    except OSError:
        return None
    return path


def _drop(path) -> None:
    if path is not None:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass


def run_posttool(stdin: TextIO, agent: str, link_factory=Link) -> int:
    """PostToolUse: if this tool call was still waiting on the phone, it was answered on the PC —
    tell the phone to drop the card. Silent, always exits 0."""
    adapter = agents.get(agent)
    try:
        raw = json.loads(_read_input(stdin))
    except ValueError:
        return 0
    if not isinstance(raw, dict):
        return 0
    capture(adapter.name, "posttool", raw)
    hook_input = adapter.parse(raw)
    config = Config.load()
    if hook_input is None or config is None:
        return 0
    fp = protocol.order_fp(hook_input.session_id, hook_input.tool, hook_input.tool_input)
    folder = pending_dir()
    markers = sorted(folder.glob(f"{fp}.*"), key=_mtime) if folder.exists() else []
    if not markers:
        marker = _lone_marker(hook_input.session_id, hook_input.tool)
        if marker is not None:
            # Some tools come back with other input than they were asked with (AskUserQuestion adds the
            # answers): the only waiting call of this chat and tool is the one that just ran.
            _resolve(marker, adapter.name, config, link_factory, via="same-tool")
            return 0
        if hook_input.tool in protocol.NEEDS_PC_TOOLS:
            # A chat shows one plan or question dialog at a time: older ones of this tool were refused on the PC
            # (no hook says so), and ExitPlanMode comes back with another plan text than it asked with.
            for marker in _same_tool_markers(hook_input.session_id, hook_input.tool):
                _resolve(marker, adapter.name, config, link_factory, via="same-tool")
            return 0
        # Runs only while some order waits (the launcher skips it otherwise): a call that is not one of
        # them is normal (parallel tools), but this line tells a real mismatch apart when a card stays.
        waiting = len(list(folder.glob("*"))) if folder.exists() else 0
        if waiting:
            log("posttool-other", agent=adapter.name, tool=hook_input.tool, fp=fp, waiting=waiting)
        return 0
    _resolve(markers[0], adapter.name, config, link_factory)  # the oldest identical call is the one that just ran
    return 0


def _mtime(path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0  # removed meanwhile by the hook that owned it


def _marker_data(path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _lone_marker(session_id: str | None, tool: str):
    """The one waiting order of this chat for this tool, or None (none, or several: no guessing).
    Never for shell commands: a wrong guess would take a card down while the agent still waits for it."""
    if tool in ("Bash", "PowerShell"):
        return None
    same = _same_tool_markers(session_id, tool)
    return same[0] if len(same) == 1 else None


def _same_tool_markers(session_id: str | None, tool: str) -> list:
    folder = pending_dir()
    if not folder.exists():
        return []
    return sorted((p for p in folder.iterdir() if (d := _marker_data(p)).get("session") == session_id
                   and d.get("tool") == tool), key=_mtime)


def _resolve(marker, agent: str, config, link_factory, via: str = "fp") -> None:
    """The call behind this marker was answered on the PC: drop the marker and the phone's card."""
    fp, _, request_id = marker.name.partition(".")
    data = _marker_data(marker)
    request_id = data.get("id") or request_id
    _drop(marker)
    try:
        link_factory(config.key, config.server).send_resolved(fp, request_id)
        log("resolved-on-pc", agent=agent, fp=fp, id=request_id, via=via)
    except Exception as exc:
        log("error", during="resolved", error=exc.__class__.__name__)


def _asked_before(data: dict, before: float | None) -> bool:
    """The marker's question was asked before the event was called. Task reports go out in the background and can
    be late: a question asked after the agent called the event belongs to the new turn and must stay."""
    return before is None or data.get("t", 0) <= before


def _resolve_session_markers(session_id: str | None, agent: str, config, link_factory,
                             before: float | None = None) -> None:
    """A new task started in this chat: whatever it still "asked" was answered on the PC (or refused there,
    which no hook reports). The phone drops those cards."""
    folder = pending_dir()
    if not folder.exists() or not session_id:
        return
    for marker in sorted(folder.iterdir(), key=_mtime):
        data = _marker_data(marker)
        if data.get("session") == session_id and _asked_before(data, before):
            _resolve(marker, agent, config, link_factory, via="new-task")


def _clear_session_markers(session_id: str | None, before: float | None = None) -> None:
    """The chat finished its turn: nothing of it is waiting any more (the phone clears its cards itself)."""
    folder = pending_dir()
    if not folder.exists():
        return
    now = time.time()
    for path in folder.iterdir():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if (data.get("session") == session_id and _asked_before(data, before)) or now - data.get("t", 0) > 2 * 3600:
                path.unlink(missing_ok=True)
        except (OSError, ValueError):
            pass


# After a deny the model often tried another way to do the same thing: the costly, risky part (2026-11-13).
STOP_AFTER_DENY = ("Do not retry it or work around it in another way: stop what you are doing and wait for the "
                   "user to tell you how to proceed.")
GO_ON_AFTER_DENY = ("Do not retry it or work around it in another way. Go on with the rest of the task if you can "
                    "without it; otherwise stop and wait for the user's instructions.")


def _deny_and_stop(adapter, reason: str, stop: bool = True) -> dict:
    """A deny the user gave (phone or PC window): no workarounds; by default (`deny-stops on`) stop and wait, and
    Claude Code and Copilot also end the turn (`interrupt`, documented for their permission request hooks), like
    "No" in their own dialogs. Not for timeouts: nobody said no there."""
    out = adapter.deny(f"{reason} {STOP_AFTER_DENY if stop else GO_ON_AFTER_DENY}")
    if stop and adapter.name == "claude":  # CodeBuddy (its fork) may not know the field: left as it was
        out["hookSpecificOutput"]["decision"]["interrupt"] = True
    elif stop and adapter.name == "copilot":  # permissionRequest: "with deny, stops the agent entirely"
        out["interrupt"] = True
    return out


def _emit(stdout: TextIO, payload: dict) -> None:
    stdout.write(json.dumps(payload))
    stdout.flush()


def main(agent: str = "claude") -> int:
    stdin = open(sys.stdin.fileno(), encoding="utf-8", closefd=False)
    stdout = open(sys.stdout.fileno(), "w", encoding="utf-8", closefd=False)
    return run(stdin, stdout, agent=agent)


def main_posttool(agent: str) -> int:
    return run_posttool(open(sys.stdin.fileno(), encoding="utf-8", closefd=False), agent)


def main_event(agent: str, state_name: str) -> int:
    inbox = os.environ.get("HORNCALL_EVENT_INPUT")
    if inbox:  # started in the background by the launcher: the hook's JSON waits in a file
        path = Path(inbox)
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            text = ""
        _drop(path)
        _sweep_events(path.parent)
        with _status_lock():
            code = run_event(io.StringIO(text), agent, state_name)
            try:
                from . import install
                if install.ensure_direct_hooks():
                    log("direct-hooks-restored")
            except Exception as exc:
                log("error", during="direct-hooks", error=exc.__class__.__name__)
            return code
    return run_event(open(sys.stdin.fileno(), encoding="utf-8", closefd=False), agent, state_name,
                     stdout=open(sys.stdout.fileno(), "w", encoding="utf-8", closefd=False))


def _sweep_events(folder: Path, older_than_s: int = 3600) -> None:
    """Inputs left by a background process that died before reading its file."""
    try:
        for leftover in folder.glob("*.json"):
            if time.time() - _mtime(leftover) > older_than_s:
                _drop(leftover)
    except OSError:
        pass


class _status_lock:
    """One background status sender at a time, so sends go out in order and tasks.json / status-seq.json
    are never written by two at once. Waits up to `wait_s`, then carries on without it (never hangs)."""

    def __init__(self, wait_s: float = 30):
        self.wait_s = wait_s
        self.file = None

    def __enter__(self):
        try:
            path = log_path().with_name("status.lock")
            path.parent.mkdir(parents=True, exist_ok=True)
            self.file = open(path, "a+b")
        except OSError:
            return self
        deadline = time.time() + self.wait_s
        while True:
            try:
                if os.name == "nt":
                    import msvcrt
                    self.file.seek(0)
                    msvcrt.locking(self.file.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(self.file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                return self
            except OSError:
                if time.time() > deadline:
                    log("status-lock-timeout")
                    self.file.close()
                    self.file = None
                    return self
                time.sleep(0.05)

    def __exit__(self, *exc):
        if self.file is None:
            return False
        try:
            if os.name == "nt":
                import msvcrt
                self.file.seek(0)
                msvcrt.locking(self.file.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.file.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        self.file.close()
        return False
