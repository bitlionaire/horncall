"""`horncall serve` (stage B): the loop on the PC that turns signed phone messages into AI jobs.

Order of checks for every message from the phone (work/tasks/R2-T05.md, R2-T12b, R2-T13):
the config still holds the key we listen with -> shape + freshness (protocol.read_*) -> sender must be in the CURRENT config.phones (else dropped silently, no crypto) ->
replay ledger lookup -> ingress caps (30/min total, 12/min per phone) -> signature (phones.judge, never enrolling) ->
ledger write (fail closed) -> rate limit -> allowlist (catalog.resolve) -> runner.submit (with authorize= re-checked
right before the launch). Paths never come from the phone; a phone's message id never reaches the runner (serve makes
its own job id); text goes only to the runner (stdin or a task file), never to a log or to argv.
Logs: message id, type, ai, project id, state, chars=N.
"""

from __future__ import annotations

import json
import math
import os
import re
import secrets
import signal
import sys
import threading
import time
from collections import deque
from typing import Callable

from . import catalog, crypto, install, phones, protocol, runner as runner_mod, sessions, setup
from .config import Config, _write_private, home_dir, log_path
from .link import Link
from .runner import Runner, RunnerError

EXCLUDED_AIS = {"opencode"}  # no jobs yet: opencode --standalone has no hooks
SEEN_MAX = 5000  # ledger cap; ids leave only by age (a full ledger refuses commands instead of forgetting)
LEDGER_TTL_S = 2 * protocol.MAX_AGE_S  # twice the freshness window
GLOBAL_MSG_MAX = 30  # messages accepted for processing per minute, all phones
PHONE_MSG_MAX = 12  # ... per phone key
OUTBOX_MAX = 20  # pending replies
RESUMABLE_MAX = 10  # session_state messages sent after one catalog answer
TITLE_MAX = 40
PUBLISH_RETRY_S = 2  # one more attempt for a reply the relay did not take
_NOT_TITLE = re.compile(r"[^A-Za-z0-9 _.-]")  # outside protocol's token charset the phone drops the whole title
LOG_MAX_BYTES = 1_000_000
RATE_MAX = 6  # run/resume per minute per phone key
RATE_WINDOW_S = 60
BAD_SIG_REPLIES_PER_MIN = 6  # answers to forged run/resume messages, so forgeries cannot make us a noise machine
TERMINAL = ("done", "failed", "cancelled", "rejected")
CHUNK_S = 3600  # the subscription is renewed every hour; config (key, server) is re-read then
WIRE_REASONS = {"forgotten": "not-allowed"}  # runner reasons the phone has no word for


def log(event: str, **fields) -> None:
    """Metadata-only line in hook.log (same format as hook.log(); a light copy so serve does not import the hook)."""
    try:
        line = json.dumps({"t": time.strftime("%Y-%m-%dT%H:%M:%S"), "event": event, **fields})
        path = log_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            if path.stat().st_size > LOG_MAX_BYTES:
                os.replace(path, path.with_name(path.name + ".1"))
        except OSError:
            pass
        with path.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def lock_path():
    return home_dir() / "serve.lock"


def seen_path():
    return home_dir() / "serve-seen.json"


class ServeLock:
    """An OS file lock: released by the OS when the process dies, so a crash never leaves a stale lock."""

    def __init__(self, path=None):
        self.path = path or lock_path()
        self._fh = None

    def acquire(self) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(self.path, "a+b")
        try:
            if os.name == "nt":
                import msvcrt
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            fh.close()
            return False
        self._fh = fh
        return True

    def release(self) -> None:
        fh, self._fh = self._fh, None
        if fh is None:
            return
        try:
            if os.name == "nt":
                import msvcrt
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        fh.close()


def hook_installed(ai: str) -> bool:
    """Is Horncall's hook installed for this AI (a job whose approvals cannot reach the phone must not be offered)?"""
    try:
        if ai == "claude":
            return bool(setup.claude_plugin_installed() or install.claude_installed())
        entry = install.INSTALLERS.get(ai)
        return bool(entry and entry[2]())
    except Exception:
        return False


def executable_found(ai: str) -> bool:
    spec = runner_mod.HEADLESS.get(ai)
    if spec is None:
        return False
    try:
        runner_mod._resolve(spec["exe"])
        return True
    except RunnerError:
        return False


def _within(key: str, root: str) -> bool:
    """path_key `key` is the folder `root` or inside it."""
    root = root.rstrip("/")
    return key.rstrip("/") == root or key.startswith(root + "/")


class _Job:
    """One accepted run/resume. `message_id` is what the phone knows; `job_id` is serve's own id for the runner."""

    def __init__(self, message_id: str, job_id: str, ai: str, cwd: str, pub: str, sig: str | None,
                 session_id: str | None):
        self.message_id, self.job_id, self.ai, self.cwd, self.pub, self.sig = message_id, job_id, ai, cwd, pub, sig
        self.session_id = session_id


class Serve:
    def __init__(self, link_factory: Callable = Link, runner=None, config_loader: Callable = Config.load,
                 clock: Callable[[], float] = time.time, hook_ready: Callable[[str], bool] = hook_installed,
                 exe_found: Callable[[str], bool] = executable_found):
        self.link_factory = link_factory
        self.runner = runner
        self.config_loader = config_loader
        self.clock = clock
        self.hook_ready = hook_ready
        self.exe_found = exe_found
        self._jobs: dict[str, _Job] = {}  # message id -> job
        self._internal: dict[str, str] = {}  # serve's job id -> message id
        self._jobs_lock = threading.Lock()
        self._rate: dict[str, deque] = {}
        self._msg_rate: dict[str, deque] = {}
        self._msg_all: deque = deque()
        self._flood_logged = 0.0
        self._bad_sig: deque = deque()
        self._blind_until = 0.0
        self._key: str | None = None  # the pairing key we listen with (set on first use)
        self._seen: dict[str, float] = self._load_seen()
        self._outbox: list = []
        self._out_lock = threading.Lock()
        self._out_event = threading.Event()
        self._worker: threading.Thread | None = None
        self._stop = threading.Event()

    # --- persistent replay ledger ----------------------------------------------------------------------------
    def _load_seen(self) -> dict[str, float]:
        """id -> time first seen. A file that exists but cannot be read leaves us blind: commands are refused until
        every message that could have been recorded in it is too old to pass the freshness check anyway."""
        try:
            data = json.loads(seen_path().read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, ValueError):
            data = None
        now = self.clock()
        # one bad entry means the file cannot be trusted at all: dropping it could forget a used id
        if isinstance(data, dict) and all(
                isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) for v in data.values()):
            return {k: float(v) for k, v in data.items()}
        if isinstance(data, list) and all(isinstance(i, str) for i in data):
            return {i: now for i in data}  # the pre-0.9 format had no times: count them as seen now
        log("ledger-error", during="read")
        self._blind_until = now + LEDGER_TTL_S
        return {}

    def _ledger_ready(self) -> bool:
        return self.clock() >= self._blind_until

    def _remember(self, message_id: str) -> bool:
        """Record a verified id. False = it could not be recorded (caller refuses the command: fail closed)."""
        now = self.clock()
        with self._jobs_lock:
            active = set(self._jobs)
        self._seen = {i: t for i, t in self._seen.items() if now - t <= LEDGER_TTL_S or i in active}
        if message_id not in self._seen and len(self._seen) >= SEEN_MAX:
            log("ledger-error", during="full")
            return False
        self._seen.setdefault(message_id, now)
        try:
            _write_private(seen_path(), json.dumps(self._seen), sync=True)  # on disk before the job starts
        except OSError:
            log("ledger-error", during="write")
            return False
        return True

    # --- publishing: replies leave through a small bounded queue so a flood cannot block the receive loop -------
    def _publish(self, message: dict, config: Config | None = None) -> None:
        config = config or self.config_loader()
        if config is None:
            return
        with self._out_lock:
            if len(self._outbox) >= OUTBOX_MAX:
                victim = self._droppable(message)
                if victim is None:
                    return
                del self._outbox[victim]
            self._outbox.append((message, config))
        self._out_event.set()
        if self._worker is None:
            self._drain()

    @staticmethod
    def _rank(message: dict) -> int:
        """How much a pending reply is worth: the lowest goes first. Final job states outlive progress reports."""
        kind, state = message.get("type"), message.get("state")
        if kind == "session_state":
            return 0  # a hint only
        if kind == "catalog":
            return 4
        if state not in TERMINAL:
            return 1
        return 2 if message.get("reason") == "bad-sig" else 3  # answers to forgeries are noise

    def _droppable(self, incoming: dict) -> int | None:
        """Which pending reply to lose for `incoming` (under _out_lock); None = drop `incoming` itself.
        Among equals the oldest goes; session hints are sent newest first, so there the newcomer is the one dropped."""
        ranks = [self._rank(m) for m, _ in self._outbox]
        lowest, rank = min(ranks), self._rank(incoming)
        if rank < lowest or rank == lowest == 0:
            return None
        return ranks.index(lowest)

    def _drain(self) -> None:
        while True:
            with self._out_lock:
                if not self._outbox:
                    return
                message, config = self._outbox.pop(0)
            self._send(message, config)

    def _send(self, message: dict, config: Config) -> None:
        body = None
        for attempt in (1, 2):
            try:
                link = self.link_factory(config.key, config.server)
                body = body or crypto.seal(link.key, link.topic_req, message)  # same bytes: the phone drops a double
                link.transport.publish(link.topic_req, body, priority=3)
                return
            except Exception as exc:  # transport down: the phone asks again
                log("serve-error", during="publish", error=exc.__class__.__name__)
            if attempt == 1 and self._worker is not None:
                self._stop.wait(PUBLISH_RETRY_S)

    def _pump(self) -> None:
        while self._worker is not None:
            self._out_event.wait(0.5)
            self._out_event.clear()
            self._drain()

    def _start_worker(self) -> None:
        self._worker = threading.Thread(target=self._pump, name="serve-replies", daemon=True)
        self._worker.start()

    def _stop_worker(self) -> None:
        worker, self._worker = self._worker, None
        if worker is not None:
            self._out_event.set()
            worker.join(10)
        self._drain()

    def _job_state(self, job: str, state: str, reason: str | None = None, session: str | None = None,
                   config: Config | None = None, title: str | None = None) -> None:
        reason = WIRE_REASONS.get(reason, reason)
        if reason not in protocol.JOB_REASONS:
            reason = None
        log("serve-job", job=job, state=state, reason=reason)
        try:
            self._publish(protocol.make_job_state(job, state, reason, session, title), config)
        except ValueError:
            log("serve-error", during="job-state")

    # --- runner callbacks (called from runner threads) -------------------------------------------------------
    def on_state(self, job_id, state, reason=None, session_id=None) -> None:
        with self._jobs_lock:
            message_id = self._internal.get(job_id)
            job = self._jobs.get(message_id) if message_id else None
            if job is None:
                return
            if state in TERMINAL:
                self._jobs.pop(message_id, None)
                self._internal.pop(job_id, None)
        if state not in protocol.JOB_STATES or self._stop.is_set():
            return  # after stop() (shutdown kills the children) nothing more is published
        handle = title = None
        sid = session_id or (job.session_id if state in TERMINAL else None)
        if sid:
            title = protocol.codename(sid, job.ai)
            handle = sessions.handle(job.ai, sid)
            # a refused launch records nothing: it must not revive or refresh a session
            if state in ("done", "failed") and reason not in runner_mod.AUTHORIZE_REASONS:
                try:
                    sessions.record(job.ai, sid, job.cwd, title, self.clock(), self._ttl())
                except Exception:
                    pass
        self._job_state(message_id, state, reason, handle, title=title)

    def _ttl(self) -> float:
        config = self.config_loader()
        return config.serve["resume_ttl_days"] if config is not None else sessions.DEFAULT_TTL_DAYS

    # --- the message pipeline --------------------------------------------------------------------------------
    def handle(self, message) -> None:
        if not isinstance(message, dict):
            return
        kind = message.get("type")
        reader = {"catalog_req": protocol.read_catalog_req, "run": protocol.read_run,
                  "resume": protocol.read_resume, "job_cancel": protocol.read_job_cancel}.get(kind)
        if reader is None:
            return
        config = self.config_loader()  # never a stale snapshot: phones, allowlist, key are read per message
        if config is None or not self._key_ok(config):
            return
        item = reader(message, protocol.pairing_id(self._key))
        if item is None:
            log("serve-ignored", type=str(kind)[:12], reason="shape-or-stale")
            return
        trusted = {p.get("pub") for p in config.phones if isinstance(p, dict) and isinstance(p.get("pub"), str)}
        self._prune_buckets(trusted)
        if not item.pub or item.pub not in trusted:
            return  # not a phone of ours: no reply, no ledger, no crypto
        active = item.kind in ("run", "resume") and item.id in self._jobs
        if item.kind != "catalog_req" and item.id in self._seen and not active:
            return
        if not self._admit(item.pub):
            return
        verdict = self._judge(config, message, item)
        if verdict != "ok":
            log("serve-rejected", id=item.id, type=item.kind, reason=verdict)
            if item.kind in ("run", "resume") and self._may_reply_bad_sig():
                self._job_state(item.id, "rejected", "bad-sig", config=config)
            return
        if active:
            self._on_active_duplicate(config, item)
            return
        if item.kind != "catalog_req":
            # only a verified id is consumed (a forgery cannot burn the real message's id); no ledger, no command
            if not self._ledger_ready() or not self._remember(item.id):
                log("ledger-error", id=item.id, type=item.kind)
                self._job_state(item.id, "rejected", "busy", config=config)
                return
        if item.kind == "catalog_req":
            self._on_catalog_req(config, item)
        elif item.kind == "job_cancel":
            self._on_cancel(item)
        elif item.kind == "run":
            self._on_run(config, item)
        else:
            self._on_resume(config, item)

    def _key_ok(self, config: Config) -> bool:
        """False once the config's key is not the one we listen with (unpaired/re-paired): serve then stops."""
        if self._key is None:
            self._key = config.key
        if config.key == self._key:
            return True
        if not self._stop.is_set():
            log("serve-error", during="key-changed")
            self.stop()
        return False

    def _on_active_duplicate(self, config: Config, item) -> None:
        """A run/resume whose message id belongs to a running job. The same signed message again is a relay replay
        (ignored); anything else (another phone, another signature) is refused and the existing record stays."""
        with self._jobs_lock:
            job = self._jobs.get(item.id)
            replay = job is not None and job.pub == item.pub and job.sig == item.sig
        if replay:
            return
        log("serve-rejected", id=item.id, type=item.kind, reason="id-in-use")
        self._job_state(item.id, "rejected", "busy", config=config)

    def _admit(self, pub: str) -> bool:
        """Cheap ingress caps before any signature work: 30/min in total, 12/min per phone key."""
        now = self.clock()
        total, own = self._msg_all, self._msg_rate.setdefault(pub, deque())
        for window in (total, own):
            while window and now - window[0] > RATE_WINDOW_S:
                window.popleft()
        if len(total) >= GLOBAL_MSG_MAX or len(own) >= PHONE_MSG_MAX:
            if now - self._flood_logged > RATE_WINDOW_S:
                self._flood_logged = now
                log("serve-ignored", reason="flood")
            return False
        total.append(now)
        own.append(now)
        return True

    def _prune_buckets(self, trusted: set) -> None:
        for table in (self._msg_rate, self._rate):
            for key in [k for k in table if k not in trusted]:
                del table[key]

    @staticmethod
    def _judge(config: Config, message: dict, item) -> str:
        """phones.judge plus what serve demands on top: a signature always, and a phone that is already trusted."""
        if not item.pub or not item.sig:
            return "unsigned"  # judge() lets unsigned answers pass on old pairings: never for commands
        # note_use=False: serve never writes the config (a stale copy could undo `phones forget` or `serve remove`)
        verdict = phones.judge(config, message, payload=lambda m: item.payload, allow_join=False, note_use=False)
        if verdict != "ok":
            return verdict
        return "ok" if any(p.get("pub") == item.pub for p in config.phones) else "unknown-phone"

    def _may_reply_bad_sig(self) -> bool:
        now = self.clock()
        while self._bad_sig and now - self._bad_sig[0] > RATE_WINDOW_S:
            self._bad_sig.popleft()
        if len(self._bad_sig) >= BAD_SIG_REPLIES_PER_MIN:
            return False
        self._bad_sig.append(now)
        return True

    def _rate_ok(self, pub: str) -> bool:
        now = self.clock()
        window = self._rate.setdefault(pub, deque())
        while window and now - window[0] > RATE_WINDOW_S:
            window.popleft()
        if len(window) >= RATE_MAX:
            return False
        window.append(now)
        return True

    def visible_ais(self, config: Config) -> list[str]:
        """The AIs the phone may be offered: allowed on this PC, jobs supported, hook installed."""
        _, ais = catalog.build_catalog(config)
        return [a for a in ais if a not in EXCLUDED_AIS and a in runner_mod.HEADLESS and self.hook_ready(a)]

    def _on_catalog_req(self, config: Config, item) -> None:
        projects, _ = catalog.build_catalog(config)
        visible = self.visible_ais(config)
        # only projects where the phone could really start something
        projects = [(pid, name) for pid, name in projects if any(catalog.resolve(config, pid, a) for a in visible)]
        rows = self._resumable(config, visible)
        reply = protocol.make_catalog(projects, visible, request=item.id, sessions=[r["session"] for r in rows])
        # the sealed envelope must fit one relay message: the last projects give way
        while reply["projects"] and len(crypto.seal(config.key, "", reply).encode("utf-8")) > protocol.BODY_BUDGET:
            reply["projects"].pop()
        log("serve-catalog", id=item.id, projects=len(reply["projects"]))
        self._publish(reply, config)
        for n, message in enumerate(rows):
            # the phone orders chats by ts: one second apart keeps "newest first" there
            message["ts"] = reply["ts"] - n
            self._publish(message, config)
        if rows:
            log("serve-sessions", id=item.id, sessions=len(rows))

    def _resumable(self, config: Config, visible: list[str]) -> list[dict]:
        """One `session_state ended` per chat that `resume` would accept now, newest first."""
        with self._jobs_lock:
            busy = {(j.ai, j.session_id) for j in self._jobs.values() if j.session_id}
        ready = [ai for ai in visible if self.exe_found(ai)]
        rows: list[dict] = []
        for row in sessions.list_resumable(self.clock(), config.serve["resume_ttl_days"]):
            if len(rows) >= RESUMABLE_MAX:
                break
            entry, project, reason = self._resume_target(config, row["handle"])
            if reason or entry["agent"] not in ready or (entry["agent"], entry["session_id"]) in busy:
                continue
            # codename first: a long folder name must not cut it off
            parts = (str(entry.get("codename") or ""), os.path.basename(project.path))
            title = _NOT_TITLE.sub("_", " - ".join(p for p in parts if p))[:TITLE_MAX]
            rows.append(protocol.make_session_state(row["handle"], "ended", title, ai=entry["agent"],
                                                    ended=row["last_seen"]))
        return rows

    def _start(self, config: Config, item, ai: str, project, session_id: str | None, handle: str | None,
               session_cwd: str | None = None) -> None:
        if ai in EXCLUDED_AIS or ai not in self.visible_ais(config):
            self._job_state(item.id, "rejected", "not-allowed", config=config)
            return
        if not self.exe_found(ai):
            self._job_state(item.id, "rejected", "ai-missing", config=config)
            return
        if not self._rate_ok(item.pub):
            log("serve-rejected", id=item.id, type=item.kind, reason="rate")
            self._job_state(item.id, "rejected", "busy", config=config)
            return
        job_id = secrets.token_hex(8)  # ours: a phone's id never becomes a runner key or a directory name
        with self._jobs_lock:
            if item.id in self._jobs or (session_id and any(
                    j.session_id == session_id and j.ai == ai for j in self._jobs.values())):
                busy = True
            else:
                busy = False
                self._jobs[item.id] = _Job(item.id, job_id, ai, project.path, item.pub, item.sig, session_id)
                self._internal[job_id] = item.id
        if busy:
            self._job_state(item.id, "rejected", "busy", config=config)
            return
        log("serve-start", id=item.id, type=item.kind, ai=ai, project_id=project.pid, chars=len(item.text))
        meta = {"phone": item.pub, "project_id": project.pid, "ai": ai, "resume": handle,
                "real": protocol.path_key(os.path.realpath(project.path)),  # the approved launch folder
                "session_id": session_id, "session_cwd": session_cwd}
        try:
            result = self.runner.submit(job_id, ai, item.text, project.path, session_id=session_id,
                                        auto=project.auto, meta=meta)
        except RunnerError as exc:
            self._forget(item.id)
            code = WIRE_REASONS.get(exc.code, exc.code)
            self._job_state(item.id, "rejected", code if code in protocol.JOB_REASONS else "bad-request",
                            config=config)
            return
        except Exception:
            self._forget(item.id)
            log("serve-error", during="submit")
            self._job_state(item.id, "rejected", "bad-request", config=config)
            return
        if isinstance(result, str) and result.startswith("rejected"):
            self._forget(item.id)
            self._job_state(item.id, "rejected", "busy", config=config)
        # "queued" / "running" are published by the runner's state callbacks (on_state), once each.

    def _forget(self, message_id: str) -> None:
        with self._jobs_lock:
            job = self._jobs.pop(message_id, None)
            if job is not None:
                self._internal.pop(job.job_id, None)

    def authorize(self, info: dict) -> str | None:
        """Runner hook, called right before the AI is spawned: None = go, else a reason. Everything is read afresh.
        info["cwd"] is the folder the AI will run in: it must still be the approved one, inside the allowlist."""
        try:
            meta = info.get("meta") or {}
            config = self.config_loader()
            if config is None or not self._key_ok(config):
                return "not-allowed"
            if not any(p.get("pub") == meta.get("phone") for p in config.phones if isinstance(p, dict)):
                return "forgotten"
            pid, ai = meta.get("project_id"), meta.get("ai")
            if meta.get("resume"):
                entry = sessions.lookup(meta["resume"], self.clock(), config.serve["resume_ttl_days"])
                if entry is None or (entry["agent"], entry["session_id"], entry["cwd"]) != (
                        ai, meta.get("session_id"), meta.get("session_cwd")):
                    return "no-session"
                project = self._project_of(config, entry["cwd"], ai)
            else:
                project = catalog.resolve(config, pid, ai)
            if project is None or project.pid != pid or ai in EXCLUDED_AIS or not catalog.recheck(config, pid):
                return "not-allowed"
            if bool(project.auto) != bool(info.get("auto")):
                return "not-allowed"  # the allowlist changed since the phone asked: never run with other rights
            cwd = info.get("cwd")
            if not isinstance(cwd, str) or not os.path.isdir(cwd):
                return "not-allowed"
            real = protocol.path_key(os.path.realpath(cwd))
            roots = [protocol.path_key(os.path.realpath(e["path"])) for e in config.serve["projects"]
                     if protocol.project_id(e["path"]) == pid]
            if real != meta.get("real") or not any(_within(real, root) for root in roots):
                return "not-allowed"
            return None
        except Exception:
            return "not-allowed"

    def _on_run(self, config: Config, item) -> None:
        project = catalog.resolve(config, item.project_id, item.ai)
        if project is None:
            log("serve-rejected", id=item.id, type="run", reason="not-allowed", project_id=item.project_id, ai=item.ai)
            self._job_state(item.id, "rejected", "not-allowed", config=config)
            return
        self._start(config, item, item.ai, project, None, None)

    def _resume_target(self, config: Config, handle: str) -> tuple:
        """(entry, project, None) for a chat that may be resumed, else (entry or None, None, reason)."""
        entry = sessions.lookup(handle, self.clock(), config.serve["resume_ttl_days"])
        if entry is None or not runner_mod.valid_sid(entry.get("session_id")) or entry.get("agent") not in runner_mod.HEADLESS:
            return None, None, "no-session"
        project = self._project_of(config, entry.get("cwd"), entry["agent"])
        return entry, project, None if project else "not-allowed"

    def _on_resume(self, config: Config, item) -> None:
        entry, project, reason = self._resume_target(config, item.session)
        if reason:
            if reason == "not-allowed":
                log("serve-rejected", id=item.id, type="resume", reason=reason, ai=entry["agent"])
            self._job_state(item.id, "rejected", reason, config=config)
            return
        # run in the session's own folder (it is inside the allowed project)
        self._start(config, item, entry["agent"], project, entry["session_id"], item.session, entry["cwd"])

    @staticmethod
    def _project_of(config: Config, cwd, ai: str):
        """The allowlisted row containing the session's folder (symlinks resolved), with that row's `ai` and `auto`;
        the returned path is the session folder itself."""
        if not isinstance(cwd, str) or not cwd or not os.path.isdir(cwd):
            return None
        key = protocol.path_key(os.path.realpath(cwd))
        roots = [(protocol.path_key(os.path.realpath(e["path"])), e) for e in config.serve["projects"]]
        hits = sorted([(r, e) for r, e in roots if _within(key, r)], key=lambda h: len(h[0]), reverse=True)
        if not hits or (len(hits) > 1 and hits[1][0] == hits[0][0]):
            return None
        project = catalog.resolve(config, protocol.project_id(hits[0][1]["path"]), ai)
        if project is None:
            return None
        return catalog.Project(project.pid, os.path.realpath(cwd), project.name, project.ais, project.auto)

    def _on_cancel(self, item) -> None:
        with self._jobs_lock:
            job = self._jobs.get(item.job)
        if job is None or job.pub != item.pub:
            log("serve-ignored", id=item.id, type="job_cancel", reason="not-ours")
            return
        self.runner.cancel(job.job_id)  # the runner reports `cancelled` through on_state

    # --- the loop --------------------------------------------------------------------------------------------
    def stop(self) -> None:
        self._stop.set()

    def run(self, deadline_s: float | None = None) -> None:
        """Listen until stop() (or `deadline_s` seconds, for tests). Config is re-read for each subscription chunk."""
        end = None if deadline_s is None else self.clock() + deadline_s
        since = int(self.clock()) - protocol.MAX_AGE_S  # backlog since the last run; dedupe stops repeats
        self._start_worker()
        try:
            self._loop(end, since)
        finally:
            self._stop_worker()

    def _loop(self, end, since) -> None:
        while not self._stop.is_set() and (end is None or self.clock() < end):
            config = self.config_loader()
            if config is None:
                log("serve-error", during="config")
                self._stop.wait(5)
                continue
            if not self._key_ok(config):
                break
            link = self.link_factory(config.key, config.server)
            deadline = self.clock() + (CHUNK_S if end is None else min(CHUNK_S, end - self.clock()))
            for body in link.transport.subscribe(link.topic_res, since, deadline, None, stop=self._stop.is_set):
                try:
                    message = crypto.open_envelope(link.key, link.topic_res, body)
                except crypto.CryptoError:
                    continue  # noise or forgery
                try:
                    self.handle(message)
                except Exception as exc:  # one bad message never ends the loop
                    log("serve-error", during="handle", error=exc.__class__.__name__)
            since = int(self.clock()) - protocol.MAX_AGE_S


def main() -> int:
    lock = ServeLock()
    if not lock.acquire():
        print("Horncall serve is already running on this PC (lock: " + str(lock.path) + ").")
        return 1
    config = Config.load()
    if config is None:
        lock.release()
        print("Not paired yet: run pair first.")
        return 1
    if not config.serve["projects"]:
        print("Note: nothing is allowed yet, so the phone can start no task. Add a folder: serve allow-dir <path>")
    server = Serve()
    server.runner = Runner(max_parallel=config.serve["max_parallel"], queue_max=config.serve["queue_max"],
                           timeout_s=config.serve["job_timeout_s"], on_state=server.on_state,
                           authorize=server.authorize)
    server.runner.sweep_leftovers()  # we hold the lock: whatever is there is from a serve that was killed

    def shutdown(*_):
        server.stop()

    try:
        signal.signal(signal.SIGTERM, shutdown)
    except (ValueError, OSError):
        pass
    print("Horncall serve is listening for the phone. Ctrl+C to stop.")
    log("serve-start-loop")
    try:
        server.run()
    except KeyboardInterrupt:
        pass
    finally:
        server.stop()  # first: the cancellations the shutdown causes are not published
        server.runner.shutdown()  # kills the children
        lock.release()
        log("serve-stopped")
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
