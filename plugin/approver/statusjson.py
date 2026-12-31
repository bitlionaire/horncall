"""`status --json`: the state of this PC as one JSON object, for tools such as the VS Code extension.

Keys are stable and always present. Nothing secret goes in: never the pairing key, the topic or the server URL;
phones appear only as their short fingerprint. Only local files are read, plus one health check with a short timeout.
"""

from __future__ import annotations

import os
import re
import threading
import time

from . import __version__, catalog, crypto, install, protocol, serve, sessions, setup
from .config import Config, State
from .transport import Ntfy

SCHEMA = 1
PING_TIMEOUT_S = 2.0
_TOKEN = re.compile(r"\"([^\"]+)\"|'([^']+)'|(\S+)")


def reachable(server: str, timeout: float = PING_TIMEOUT_S) -> bool:
    """A health check that never takes much longer than `timeout` (urllib's own does not cover name lookup)."""
    result: list[bool] = []

    def ping():
        try:
            result.append(Ntfy(server).ping(timeout=timeout))
        except Exception:
            result.append(False)

    worker = threading.Thread(target=ping, daemon=True)
    worker.start()
    worker.join(timeout + 0.5)
    return bool(result and result[0])


def missing_file(command: str) -> bool:
    """True when the hook command names a program or script (absolute path) that is gone."""
    for match in _TOKEN.finditer(command):
        token = next(g for g in match.groups() if g)
        if token.lower().endswith((".py", ".exe")) and os.path.isabs(token) and not os.path.isfile(token):
            return True
    return False


def _claude_plugin_problem() -> bool:
    """The Claude plugin's hooks cannot run: their Python is gone, or they need Git Bash and there is none."""
    from . import update
    root = install.zip_install_root()
    copy = install.claude_plugin_copy(root) if root else None
    used = (copy / "hooks" / "hooks.json") if copy else (root or update.INSTALL_ROOT) / "plugin" / "hooks" / "hooks.json"
    direct = install.direct_hooks_python(used)
    if direct is not None:
        return not direct.is_file()
    return not setup.git_bash_found()


def _agents(last_seen: dict) -> list[dict]:
    rows = []
    for name in install.INSTALLERS:
        if name == "claude-statusline":
            continue
        how, broken = [], False
        try:
            if name == "claude" and setup.claude_plugin_installed():
                how.append("plugin")
                broken = _claude_plugin_problem()
            commands = install.COMMANDS[name]()
            if commands:
                how.append("hooks")
                broken = broken or any(missing_file(c) for c in commands)
        except Exception:  # an unreadable settings file must not hide the rest of the status
            how, broken = how or ["hooks"], True
        rows.append({"name": name, "installed": bool(how), "how": how, "broken": broken,
                     "last_seen": last_seen.get(name)})
    return rows


def _serve_running() -> bool:
    """`serve` holds its lock file while it runs; we look without creating the file."""
    if not serve.lock_path().exists():
        return False
    lock = serve.ServeLock()
    try:
        if not lock.acquire():
            return True
    except OSError:
        return False
    lock.release()
    return False


def _covers(row: dict, folder) -> bool:
    """`folder` is the allowed row's folder or inside it."""
    if not folder:
        return False
    root = protocol.path_key(os.path.realpath(row["path"])).rstrip("/")
    key = protocol.path_key(os.path.realpath(str(folder)))
    return key.rstrip("/") == root or key.startswith(root + "/")


def _folder_row(entry: dict) -> dict:
    return {"id": protocol.project_id(entry["path"]), "name": entry["name"], "path": entry["path"],
            "ais": list(entry["ais"]), "auto": bool(entry.get("auto")),
            "missing": not catalog._identity_ok(entry)}


def build(folder: str | None = None, now: float | None = None) -> dict:
    now = time.time() if now is None else now
    config = Config.load()
    state = State.load()
    mode = "off"
    if state.mode == "on" and not (state.on_until and state.on_until <= now):
        mode = "paused" if (state.paused_until or 0) > now else "on"
    ttl = config.serve["resume_ttl_days"] if config else sessions.DEFAULT_TTL_DAYS
    chats = sessions.list_resumable(now, ttl)
    last_seen: dict = {}
    for chat in chats:  # newest first
        last_seen.setdefault(chat["agent"], int(chat["last_seen"]))
    projects = config.serve["projects"] if config else []

    def resumable(rows):
        return [c for c in chats if any(c["agent"] in r["ais"] and _covers(r, c["cwd"]) for r in rows)]

    out = {
        "schema": SCHEMA,
        "version": __version__,
        "paired": config is not None,
        "device": config.device_name if config else None,
        "mode": mode,
        "on_until": state.on_until if mode != "off" else None,
        "paused_until": state.paused_until if mode == "paused" else None,
        "reachable": reachable(config.server) if config else None,
        "remote": bool(config.remote) if config else None,
        "remote_wait_min": config.remote_wait_min if config else None,
        "serve_running": _serve_running(),
        "agents": _agents(last_seen),
        "supported_ais": catalog.supported_ais(),
        "phone_ais": list(config.serve["ais"]) if config else [],
        "phones": [{"key": crypto.fingerprint(p["pub"]), "last_seen": p.get("last") or None}
                   for p in (config.phones if config else [])],
        "folders": [_folder_row(e) for e in projects],
        "resumable": len(resumable(projects)),
        "folder": None,
    }
    if folder:
        rows = [e for e in projects if _covers(e, folder) and catalog._identity_ok(e)]
        row = _folder_row(rows[0]) if rows else None
        out["folder"] = {
            "path": os.path.abspath(folder),
            "allowed": row is not None,
            "entry": row,  # the allowed row covering it: may be a parent folder
            "resumable": sum(1 for c in resumable(rows[:1]) if _covers({"path": folder}, c["cwd"])),
        }
    return out
