"""Registry of ended AI sessions that the phone may resume (remote control, stage B).

~/.horncall/sessions.json maps an opaque `handle` (first 16 hex of sha256("agent|session_id")) to
{agent, session_id, cwd, last_seen, codename}. The codename is for display only (two sessions may share one).
Nothing else is ever stored: no prompt, no reply, no environment. Entries written by older versions (keyed by the
codename) are ignored: a key that is not the handle of its own entry never matches.
Every function swallows file errors: a broken registry must never reach a hook.
Writes: read-modify-write under a cross-process lock file (sessions.lock), unique temp file, private mode/ACL.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import secrets
import time

from . import protocol
from .config import _restrict_acl, home_dir

MAX_ENTRIES = 200
DEFAULT_TTL_DAYS = 14
LOCK_WAIT_S = 3.0
_FIELDS = ("agent", "session_id", "cwd", "last_seen", "codename")
_HANDLE_RE = re.compile(r"[0-9a-f]{16}")


def sessions_path():
    return home_dir() / "sessions.json"


def lock_path():
    return home_dir() / "sessions.lock"


def handle(agent: str, session_id: str) -> str:
    """The opaque name the phone uses for a session: stable, not reversible, no codename collisions."""
    return hashlib.sha256(f"{agent}|{session_id}".encode("utf-8")).hexdigest()[:16]


def _valid(key, entry) -> bool:
    return (isinstance(key, str) and _HANDLE_RE.fullmatch(key) is not None and isinstance(entry, dict)
            and isinstance(entry.get("last_seen"), (int, float)) and isinstance(entry.get("agent"), str)
            and isinstance(entry.get("session_id"), str) and handle(entry["agent"], entry["session_id"]) == key)


def _load() -> dict:
    try:
        data = json.loads(sessions_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {k: v for k, v in data.items() if _valid(k, v)}


@contextlib.contextmanager
def _locked():
    """An exclusive cross-process lock (msvcrt / fcntl, like serve.lock); waits a little, raises OSError if busy."""
    path = lock_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    fh = open(path, "a+b")
    try:
        end = time.monotonic() + LOCK_WAIT_S
        while True:
            try:
                if os.name == "nt":
                    import msvcrt
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() >= end:
                    raise
                time.sleep(0.02)
        try:
            yield
        finally:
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
    finally:
        fh.close()


def _save(entries: dict) -> None:
    """Unique temp file (parallel hooks never share one), private before it replaces the registry."""
    path = sessions_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    try:
        tmp.write_text(json.dumps(entries, indent=1), encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        _restrict_acl(tmp)  # the ACL travels with the file through os.replace
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise


def _alive(entry: dict, now: float, ttl_days: float) -> bool:
    return now - entry["last_seen"] <= ttl_days * 86400


def _folder(path) -> str:
    return protocol.path_key(os.path.realpath(str(path)))


def record(agent: str, session_id: str, cwd: str | None, codename: str, now: float,
           ttl_days: float = DEFAULT_TTL_DAYS) -> str | None:
    """Remember (or refresh) the session; returns its handle (None when nothing could be recorded).
    A known session never moves to another folder: such a call changes nothing and returns None."""
    if not session_id:
        return None
    key = handle(str(agent), str(session_id))
    try:
        with _locked():
            entries = {k: v for k, v in _load().items() if _alive(v, now, ttl_days)}
            old = entries.get(key, {}).get("cwd")
            new = None if cwd is None else str(cwd)
            if old is not None and new is not None and _folder(old) != _folder(new):
                return None
            entries[key] = {"agent": str(agent), "session_id": str(session_id),
                            "cwd": old if new is None else new, "last_seen": int(now),
                            "codename": str(codename or "")}
            if len(entries) > MAX_ENTRIES:
                newest = sorted(entries, key=lambda k: entries[k]["last_seen"], reverse=True)[:MAX_ENTRIES]
                entries = {k: entries[k] for k in newest}
            _save(entries)
    except (OSError, ValueError, TypeError, KeyError):
        return None
    return key


def lookup(session_handle: str, now: float, ttl_days: float = DEFAULT_TTL_DAYS) -> dict | None:
    entry = _load().get(str(session_handle))
    if entry is None or not _alive(entry, now, ttl_days):
        return None
    return {**{f: entry.get(f) for f in _FIELDS}, "handle": str(session_handle)}


def list_resumable(now: float, ttl_days: float = DEFAULT_TTL_DAYS) -> list[dict]:
    """Not expired entries, newest first: handle, codename, agent, cwd (and last_seen)."""
    found = [{"handle": k, "codename": e.get("codename") or "", "agent": e.get("agent"), "cwd": e.get("cwd"),
              "last_seen": e["last_seen"]} for k, e in _load().items() if _alive(e, now, ttl_days)]
    return sorted(found, key=lambda e: e["last_seen"], reverse=True)


def forget_expired(now: float, ttl_days: float = DEFAULT_TTL_DAYS) -> int:
    """Drop expired (and unrecognised legacy) entries from the file; returns how many went."""
    try:
        with _locked():
            entries = _load()
            kept = {k: v for k, v in entries.items() if _alive(v, now, ttl_days)}
            if len(kept) != len(entries):
                _save(kept)
            return len(entries) - len(kept)
    except (OSError, ValueError, TypeError):
        return 0
