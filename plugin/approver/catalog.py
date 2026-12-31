"""0.10 remote control, stage B: the projects and AIs the phone may start (the PC's allowlist).

Only this PC's `serve` commands change the list; nothing can be added from the phone. An empty list rejects everything.
The phone only ever sees the project id (protocol.project_id) and the folder's last name, never the path.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from . import agents as agent_registry, protocol
from .config import Config

MAX_NAME = 40


def supported_ais() -> list[str]:
    return list(agent_registry.AGENTS)


@dataclass(frozen=True)
class Project:
    pid: str
    path: str
    name: str
    ais: tuple[str, ...]
    auto: bool


def _is_under(key: str, parent: str) -> bool:
    key, parent = key.rstrip("/"), parent.rstrip("/")
    return key == parent or key.startswith(parent + "/")


def _clean_name(name: str) -> str:
    name = name.strip()
    if not name or len(name) > MAX_NAME or "|" in name or any(ord(ch) < 32 for ch in name):
        raise ValueError(f"the name must be 1-{MAX_NAME} printable characters without '|'")
    return name


def add_dir(config: Config, path: str, ais: list[str], name: str | None = None, auto: bool = False) -> Project:
    """Allow a project folder (mutates config.serve; the caller saves). Raises ValueError with the reason."""
    if "|" in path:
        raise ValueError("the path may not contain '|'")
    if not os.path.isdir(path):
        raise ValueError(f"not an existing folder: {path}")
    real = os.path.realpath(path)
    if os.path.dirname(real) == real:
        raise ValueError("a drive or file-system root cannot be allowed: pick a project folder")
    home = os.path.realpath(str(Path.home()))
    if protocol.path_key(real) == protocol.path_key(home):
        raise ValueError("the home folder itself cannot be allowed: pick a project folder inside it")
    if not ais:
        raise ValueError("give at least one AI")
    unknown = [a for a in ais if a not in supported_ais()]
    if unknown:
        raise ValueError(f"unknown AI: {', '.join(unknown)} (supported: {', '.join(supported_ais())})")
    key = protocol.path_key(real)
    given = protocol.path_key(path)
    stale = None
    for entry in config.serve["projects"]:
        # Re-adding a folder whose identity is unknown or changed replaces the old row (the owner confirms it).
        if (not entry.get("real") or not _identity_ok(entry)) and given == protocol.path_key(entry["path"]):
            stale = entry
            break
    for entry in config.serve["projects"]:
        if entry is not stale and _is_under(key, protocol.path_key(entry["path"])):
            raise ValueError(f"already allowed, or inside an allowed folder: {entry['name']}")
    new_id = protocol.project_id(real)
    for entry in config.serve["projects"]:
        if entry is not stale and protocol.project_id(entry["path"]) == new_id:
            raise ValueError(f"project id {new_id} is already used by '{entry['name']}': rename or move the folder")
    name = _clean_name(name or os.path.basename(real.rstrip("\\/")) or real)
    ais = list(dict.fromkeys(ais))
    if stale is not None:
        config.serve["projects"].remove(stale)
    config.serve["projects"].append({"path": real, "real": real, "name": name, "ais": ais, "auto": bool(auto)})
    config.serve["ais"] = list(dict.fromkeys(list(config.serve["ais"]) + ais))
    return Project(protocol.project_id(real), real, name, tuple(ais), bool(auto))


def allow_ai(config: Config, ai: str) -> None:
    """Let the phone see this AI at all (a project still needs it in its own list)."""
    if ai not in supported_ais():
        raise ValueError(f"unknown AI: {ai} (supported: {', '.join(supported_ais())})")
    config.serve["ais"] = list(dict.fromkeys(list(config.serve["ais"]) + [ai]))


def remove(config: Config, key: str) -> dict:
    """Forget a project by its name or id. Raises ValueError if none or more than one matches."""
    hits = [e for e in config.serve["projects"]
            if key in (protocol.project_id(e["path"]), e["name"])]
    if not hits:
        raise ValueError(f"no allowed project named or with id '{key}'")
    if len(hits) > 1:
        raise ValueError(f"'{key}' matches {len(hits)} projects: use the id instead")
    config.serve["projects"].remove(hits[0])
    return hits[0]


def _identity_ok(entry: dict) -> bool:
    """The folder is still the one that was allowed (a junction/symlink swap changes its real path).
    Old rows without "real" are accepted until `serve allow-dir` records it."""
    if not os.path.isdir(entry["path"]):
        return False
    stored = entry.get("real")
    if not stored:
        return True
    return protocol.path_key(os.path.realpath(entry["path"])) == protocol.path_key(stored)


def resolve(config: Config, pid, ai) -> Project | None:
    """The allowed project for a phone's request, or None: unknown id, AI not allowed, the folder is gone or swapped."""
    if not isinstance(pid, str) or not isinstance(ai, str) or ai not in config.serve["ais"]:
        return None
    entry = _row(config, pid)
    if entry is None or ai not in entry["ais"] or not _identity_ok(entry):
        return None
    return Project(pid, entry["path"], entry["name"], tuple(entry["ais"]), bool(entry.get("auto")))


def _row(config: Config, pid: str) -> dict | None:
    """The one row with this id; a duplicated id is refused outright (which row's rights would apply?)."""
    rows = [e for e in config.serve["projects"] if protocol.project_id(e["path"]) == pid]
    return rows[0] if len(rows) == 1 else None


def recheck(config: Config, project_id) -> bool:
    """True if exactly one row has this id and its folder is still the enrolled one (call just before launching)."""
    if not isinstance(project_id, str):
        return False
    entry = _row(config, project_id)
    return entry is not None and _identity_ok(entry)


def build_catalog(config: Config) -> tuple[list[tuple[str, str]], list[str]]:
    """(projects as (pid, name), ais) for protocol.make_catalog. Only folders that still exist; no paths."""
    projects = [(protocol.project_id(e["path"]), e["name"]) for e in config.serve["projects"]
                if e["ais"] and os.path.isdir(e["path"])]
    ais = [a for a in config.serve["ais"] if a in supported_ais()]
    return projects, ais
