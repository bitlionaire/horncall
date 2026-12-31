"""ntfy transport: publish a message body to a topic, stream message bodies from a topic."""

from __future__ import annotations

import http.client
import json
import os
import re
import socket
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Callable, Iterator

from . import __version__

USER_AGENT = f"horncall/{__version__}"
KEEPALIVE_SLACK_S = 60  # ntfy sends keepalives every ~45 s
STOP_CHECK_S = 8  # a waiting hook asks "does anybody still wait for me?" this often
MAX_LINE_BYTES = 64 * 1024  # a relay line longer than this is skipped
MAX_EVENT_DEPTH = 20  # an event nested deeper than this is skipped
_bad_logged = 0.0
_CURSOR_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")  # a relay message id, reused as the reconnect cursor
_CURSOR_WORDS = ("all", "latest", "none")  # `since` keywords, never an id


DEBUG = bool(os.environ.get("HORNCALL_DEBUG") or os.environ.get("ZUGZUG_DEBUG"))


def _debug(*parts) -> None:
    if DEBUG:
        print(f"[ntfy {time.strftime('%H:%M:%S')}]", *parts, file=sys.stderr, flush=True)


class TransportError(Exception):
    pass


def _too_deep(value, limit: int = MAX_EVENT_DEPTH) -> bool:
    """Iterative depth check (a recursive one could itself overflow)."""
    stack = [(value, 1)]
    while stack:
        item, depth = stack.pop()
        if isinstance(item, (dict, list)):
            if depth > limit:
                return True
            for child in (item.values() if isinstance(item, dict) else item):
                if isinstance(child, (dict, list)):
                    stack.append((child, depth + 1))
    return False


def _bad_event(reason: str) -> None:
    """Note a skipped relay line (reason only, never content); at most one log line a minute."""
    global _bad_logged
    _debug("relay-bad-event", reason)
    now = time.monotonic()
    if now - _bad_logged < 60 and _bad_logged:
        return
    _bad_logged = now
    try:
        from .config import log_path
        path = log_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps({"t": time.strftime("%Y-%m-%dT%H:%M:%S"), "event": "relay-bad-event", "reason": reason})
        with path.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


class Ntfy:
    def __init__(self, server: str):
        self.server = server.rstrip("/")

    def publish(self, topic: str, body: str, timeout: float = 15, priority: int = 4) -> None:
        req = urllib.request.Request(
            f"{self.server}/{topic}", data=body.encode("utf-8"), method="POST",
            # Priority 4 ("high"): the relay forwards to Firebase, which must wake a sleeping phone.
            # Status updates use 3: they can wait until the phone wakes anyway.
            headers={"User-Agent": USER_AGENT, "Content-Type": "text/plain; charset=utf-8", "X-Priority": str(priority)})
        _debug("publish", topic, len(body), "B")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                resp.read()
        except (urllib.error.URLError, OSError) as exc:
            raise TransportError(f"publish failed: {exc}") from exc

    def subscribe(self, topic: str, since: int | str, deadline: float,
                  on_open: Callable[[], None] | None = None,
                  stop: Callable[[], bool] | None = None, stop_check_s: float = STOP_CHECK_S) -> Iterator[str]:
        """Yield message bodies from `topic` until `deadline` (unix time). Reconnects on errors.

        `on_open` runs once, when the server confirms the first subscription. Publish anything you
        expect a reply to from there: ntfy.sh writes its cache in batches, so a reply sent before
        the subscription is live may be missed even with `since`.

        `stop` is asked every few seconds; once it says True the stream ends (nobody waits any more).
        """
        cursor: int | str = since
        backoff = 1.0
        # The wall-clock deadline is turned into a monotonic one once: a clock jump cannot stretch the wait.
        end = time.monotonic() + (deadline - time.time())

        def left() -> float:
            return end - time.monotonic()

        while left() > 0:
            if stop is not None and stop():
                return
            query = urllib.parse.urlencode({"since": cursor})
            req = urllib.request.Request(f"{self.server}/{topic}/json?{query}",
                                         headers={"User-Agent": USER_AGENT})
            remaining = left()
            # With a stop check the read times out sooner (and reconnects from the cursor), so it gets asked.
            patience = stop_check_s if stop is not None else KEEPALIVE_SLACK_S
            _debug("subscribe", topic, "since", cursor)
            try:
                with urllib.request.urlopen(req, timeout=min(remaining, patience) + 1) as resp:
                    backoff = 1.0
                    while left() > 0:
                        if stop is not None and stop():
                            return
                        line = resp.readline(MAX_LINE_BYTES + 1)
                        if left() <= 0:
                            return  # a slow or trickling read came back after the deadline: drop it
                        if not line:
                            break  # server closed the stream; reconnect
                        if len(line) > MAX_LINE_BYTES:
                            _bad_event("line-too-long")
                            while not line.endswith(b"\n") and left() > 0:  # swallow the rest of that line
                                line = resp.readline(MAX_LINE_BYTES + 1)
                                if not line:
                                    break
                            continue
                        try:
                            event = json.loads(line)
                        except (ValueError, RecursionError):
                            continue
                        if not isinstance(event, dict):
                            _bad_event("not-an-object")
                            continue
                        if _too_deep(event):
                            _bad_event("too-deep")
                            continue
                        _debug("event", event.get("event"), topic)
                        if event.get("event") == "open" and on_open is not None:
                            callback, on_open = on_open, None
                            callback()
                            if left() <= 0:
                                return
                        elif event.get("event") == "message":
                            seen = event.get("id")
                            if isinstance(seen, str) and _CURSOR_RE.fullmatch(seen) and seen not in _CURSOR_WORDS:
                                cursor = seen
                            elif seen is not None:
                                _bad_event("bad-id")
                            body = event.get("message", "")
                            if isinstance(body, str):
                                yield body
            except socket.timeout:
                _debug("read timeout, reconnecting")
                continue
            except (urllib.error.URLError, OSError, http.client.HTTPException) as exc:
                _debug("error", exc)
                time.sleep(min(backoff, max(0.0, left())))
                backoff = min(backoff * 2, 15)

    def latest_versions(self, timeout: float = 5) -> dict | None:
        """The relay's /app/version.json (published by tools/publish_update.py), or None."""
        try:
            req = urllib.request.Request(f"{self.server}/app/version.json", headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read())
        except (urllib.error.URLError, OSError, ValueError):
            return None

    def ping(self, timeout: float = 5) -> bool:
        try:
            req = urllib.request.Request(f"{self.server}/v1/health", headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read()).get("healthy", False) is True
        except (urllib.error.URLError, OSError, ValueError):
            return False
