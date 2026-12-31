"""Paths, configuration (pairing) and runtime state (on/off mode)."""

from __future__ import annotations

import json
import os
import platform
import subprocess
import tempfile
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

# Team relay (own ntfy on Oracle Cloud, no 250 msg/day limit). The old address
# https://132-145-60-229.sslip.io keeps working for existing pairings. Public fallback: https://ntfy.sh
DEFAULT_SERVER = "https://relay.bitlionaire.me"


def home_dir() -> Path:
    """~/.horncall (HORNCALL_HOME overrides). Data from before the rename (~/.zug-zug) is moved over
    on first use; if that fails (files in use), the old folder keeps being used. Keep in sync with
    plugin/hooks/approver_launcher.py, which must stay stdlib-only."""
    for var in ("HORNCALL_HOME", "ZUGZUG_HOME"):
        if os.environ.get(var):
            return Path(os.environ[var])
    new, old = Path.home() / ".horncall", Path.home() / ".zug-zug"
    if not new.exists() and old.exists():
        try:
            old.rename(new)
        except OSError:
            return old
    return new


def app_dir() -> Path:
    """Where setup installs the program itself (the add-on code), per OS conventions — so nobody has to
    pick a folder. Data and pairing stay in home_dir(). Keep in sync with plugin/hooks/approver_launcher.py."""
    if os.environ.get("HORNCALL_APP_DIR"):
        return Path(os.environ["HORNCALL_APP_DIR"])
    if os.name == "nt":
        return Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local") / "Horncall" / "app"
    if platform.system() == "Darwin":
        return Path.home() / "Library" / "Application Support" / "Horncall" / "app"
    return Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share") / "horncall" / "app"


def config_path() -> Path:
    return home_dir() / "config.json"


def serve_path() -> Path:
    """The phone's allowlist (`serve` settings). Its own file: an older add-on that rewrites config.json
    drops keys it does not know."""
    return home_dir() / "serve.json"


def state_path() -> Path:
    return home_dir() / "state.json"


def log_path() -> Path:
    return home_dir() / "hook.log"


def venv_dir() -> Path:
    return home_dir() / "venv"


SERVE_DEFAULTS = {"projects": [], "ais": [], "max_parallel": 1, "job_timeout_s": 1800, "resume_ttl_days": 14,
                  "queue_max": 5}


def _whole(value, default: int, low: int, high: int) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return default
    try:
        return max(low, min(high, int(value)))
    except ValueError:
        return default


def clean_serve(raw) -> dict:
    """The `serve` section with defaults filled in; anything of the wrong type is dropped, never trusted."""
    out = {key: list(value) if isinstance(value, list) else value for key, value in SERVE_DEFAULTS.items()}
    if not isinstance(raw, dict):
        return out
    projects = []
    for item in (raw["projects"] if isinstance(raw.get("projects"), list) else []):
        if not isinstance(item, dict) or not isinstance(item.get("path"), str) or not item["path"]:
            continue
        ais = [a for a in item.get("ais") or [] if isinstance(a, str)] if isinstance(item.get("ais"), list) else []
        name = item.get("name") if isinstance(item.get("name"), str) and item["name"] else Path(item["path"]).name
        row = {"path": item["path"], "name": name, "ais": ais, "auto": item.get("auto") is True}
        if isinstance(item.get("real"), str) and item["real"]:
            row["real"] = item["real"]  # folder identity recorded by `serve allow-dir` (catalog.recheck)
        projects.append(row)
    out["projects"] = projects
    out["ais"] = [a for a in raw["ais"] if isinstance(a, str)] if isinstance(raw.get("ais"), list) else []
    out["max_parallel"] = _whole(raw.get("max_parallel"), 1, 1, 3)
    out["job_timeout_s"] = _whole(raw.get("job_timeout_s"), 1800, 60, 7200)
    out["resume_ttl_days"] = _whole(raw.get("resume_ttl_days"), 14, 1, 90)
    out["queue_max"] = _whole(raw.get("queue_max"), 5, 1, 20)
    return out


def _load_serve(legacy) -> dict:
    """serve.json, normalised. Missing or unreadable = nothing allowed. `legacy` is a `serve` section still in
    config.json (unreleased code): moved over once, only while serve.json does not exist."""
    try:
        return clean_serve(json.loads(serve_path().read_text(encoding="utf-8")))
    except FileNotFoundError:
        pass
    except (OSError, ValueError):
        return clean_serve(None)
    if not isinstance(legacy, dict):
        return clean_serve(None)
    serve = clean_serve(legacy)
    try:
        _write_serve(serve)
    except OSError:
        return clean_serve(None)
    return serve


def _write_serve(serve: dict) -> None:
    """Atomic: a unique temp file (CLI commands may run side by side), synced and made private before it
    replaces the old one (the ACL travels with the file)."""
    path = serve_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
    tmp = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(serve, indent=2))
            fh.flush()
            os.fsync(fh.fileno())
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        _restrict_acl(tmp)
        for attempt in range(20):
            try:
                os.replace(tmp, path)
                break
            except PermissionError:  # Windows: `serve` is reading the old file right now
                if attempt == 19:
                    raise
                time.sleep(0.05)
    finally:
        tmp.unlink(missing_ok=True)


def forget_serve() -> None:
    """Drop the allowlist (unpair, a new pairing key)."""
    serve_path().unlink(missing_ok=True)


@dataclass
class Config:
    key: str  # base64url, 32 bytes
    server: str = DEFAULT_SERVER
    device_name: str = field(default_factory=platform.node)
    # How long a question waits on the phone. It's open on the PC meanwhile (answering there drops the
    # phone card), so it can wait long: you may be far from the desk.
    timeout_s: int = 1800
    on_timeout: str = "dialog"  # "dialog" | "deny"
    max_preview_chars: int = 1500
    danger_patterns: list[str] | None = None  # None = built-in defaults
    labels: dict[str, str] = field(default_factory=dict)  # project folder (path_key) -> label
    # Phones whose signed answers are trusted: [{"pub": base64url DER, "added": unix time}].
    phones: list[dict] = field(default_factory=list)
    # Until this unix time a not-yet-known phone may join (set by `pair`).
    pairing_until: float | None = None
    # Created by a plugin that knows phone signatures: unsigned answers are never accepted (no
    # unsigned grace period as for pairings from before 0.5.5). New Config() objects get True;
    # configs saved by older plugins load without the key, so the default for loading is False.
    signed_only: bool = True
    # Opt-in: a task end also sends the start of the AI's last answer (encrypted, cut short; see reply.py).
    send_replies: bool = False
    # Codex, Gemini, Copilot hide their own prompt while our hook waits: show the order in a window on the PC too.
    pc_dialog: bool = True
    # Where no PC window can open (SSH, no desktop), how long those agents wait for the phone before asking in the
    # terminal themselves. 0 = phone only, for the whole timeout_s.
    noscreen_wait_s: int = 120
    # Unpacked-ZIP installs: once a day a task end installs a new signed release (autoupdate.py). Opt-in.
    auto_update: bool = False
    # Codex "Approve for me" (its own reviewer decides): "follow" sends no card for it (risky commands still go to
    # the phone), "always-ask" sends every permission question to the phone as before.
    codex_auto_review: str = "follow"
    # A deny from the phone / PC window ends Claude Code's turn, like "No" in its own dialog (owner 2026-11-13: a
    # "no" usually means the whole thing goes the wrong way). `deny-stops off`: the AI is told not to retry or work
    # around it, and goes on with the rest of the task if it can.
    deny_stops: bool = True
    # 0.9.0 remote control: while the mode is on, a finished task waits up to remote_wait_min minutes for the next
    # instruction from the phone and hands it to the AI (owner 2026-12-14). `remote off`: task ends only report.
    remote: bool = True
    remote_wait_min: int = 30
    # That wait ends as soon as somebody uses this PC's keyboard or mouse (Windows), so the AI's chat is free again;
    # false in config.json: wait the whole remote_wait_min (owner 2026-12-26).
    remote_yield_on_input: bool = True
    # 0.10 remote control (stage B): the projects and AIs the phone may start. Only this PC's `serve` commands
    # change it; the phone cannot add to it. Normalised by clean_serve() on load. Only the in-memory view: it is
    # stored in serve.json by save_serve(), never by save() (a hook's old copy must not bring a removed row back).
    serve: dict = field(default_factory=lambda: clean_serve(None))

    @classmethod
    def load(cls) -> "Config | None":
        try:
            data = json.loads(config_path().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        known = {k: v for k, v in data.items() if k in cls.__dataclass_fields__}
        if "key" not in known:
            return None
        if known.get("timeout_s") == 120:
            known["timeout_s"] = 1800  # the default before 0.5.7, saved into every config
        known.setdefault("signed_only", False)  # saved by a plugin without signatures: keep its grace period
        # Saved by a plugin without remote control: an update never starts waiting for the phone by itself.
        known.setdefault("remote", False)
        known["serve"] = _load_serve(known.get("serve"))  # missing or garbage -> safe defaults (empty allowlist)
        return cls(**known)

    def save(self) -> None:
        data = asdict(self)
        del data["serve"]
        _write_private(config_path(), json.dumps(data, indent=2))
        _restrict_acl(config_path())

    def save_serve(self) -> None:
        """Only the PC's `serve` commands call this."""
        _write_serve(self.serve)


@dataclass
class State:
    mode: str = "off"  # "on" = forward requests to the phone
    on_until: float | None = None  # unix time after which mode falls back to "off"
    on_since: float | None = None  # when the mode was switched on
    # `off --hours N` (or the PC window's 2 h button): this PC sends nothing to the phone until then, then sends again.
    paused_until: float | None = None

    @classmethod
    def load(cls) -> "State":
        try:
            data = json.loads(state_path().read_text(encoding="utf-8"))
            return cls(mode=data.get("mode", "off"), on_until=data.get("on_until"), on_since=data.get("on_since"),
                       paused_until=data.get("paused_until"))
        except (OSError, ValueError):
            return cls()

    def save(self) -> None:
        _write_private(state_path(), json.dumps(asdict(self)))

    def is_on(self, now: float | None = None) -> bool:
        if self.mode != "on":
            return False
        now = now or time.time()
        if (self.paused_until or 0) > now:
            return False
        return self.on_until is None or now < self.on_until


def _write_private(path: Path, text: str, sync: bool = False) -> None:
    """sync=True: the data is on disk (flush + fsync) before the file replaces the old one."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    if sync:
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
    else:
        tmp.write_text(text, encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, path)


def write_secret(path: Path, text: str) -> None:
    """A file that holds the pairing key (the QR pages): readable by this user only, like config.json."""
    _write_private(path, text)
    _restrict_acl(path)


def _restrict_acl(path: Path) -> None:
    """Windows ignores chmod: give the file to the current user only (no inherited access).

    The account is named DOMAIN\\user — a bare user name can match the computer instead. If the file
    can't be read afterwards, the default (inherited) access is put back.
    """
    user, domain = os.environ.get("USERNAME"), os.environ.get("USERDOMAIN")
    if os.name != "nt" or not user or not domain:
        return
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        subprocess.run(["icacls", str(path), "/inheritance:r", "/grant:r", f"{domain}\\{user}:F"],
                       capture_output=True, timeout=10, creationflags=flags)
        try:
            path.read_bytes()
        except OSError:
            subprocess.run(["icacls", str(path), "/reset"], capture_output=True, timeout=10, creationflags=flags)
    except (OSError, subprocess.SubprocessError):
        pass
