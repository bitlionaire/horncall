"""Is someone at this PC? Seconds since the last keyboard or mouse input (Windows only, stdlib only).

The idle hook waits for a phone instruction only while nobody touches the PC (remote_yield_on_input). None means
"unknown" and the caller then behaves as if this module did not exist."""

from __future__ import annotations

import os
import time

clock = time.monotonic  # replaced by tests


def idle_seconds() -> float | None:
    """Seconds since the last input of this desktop session, or None (not Windows, API failure, no desktop)."""
    if os.name != "nt":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        class LastInput(ctypes.Structure):
            _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]

        class UserObjectFlags(ctypes.Structure):
            _fields_ = [("fInherit", wintypes.BOOL), ("fReserved", wintypes.BOOL), ("dwFlags", wintypes.DWORD)]

        # Own instances: argtypes set here must not leak into other users of ctypes.windll.
        user32 = ctypes.WinDLL("user32")
        kernel32 = ctypes.WinDLL("kernel32")
        user32.GetProcessWindowStation.restype = wintypes.HANDLE
        user32.GetUserObjectInformationW.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
                                                     ctypes.c_void_p]
        kernel32.GetTickCount.restype = wintypes.DWORD
        flags = UserObjectFlags()
        # A service or SSH session has an invisible window station: nobody can type there.
        if not user32.GetUserObjectInformationW(user32.GetProcessWindowStation(), 1, ctypes.byref(flags),
                                                ctypes.sizeof(flags), None) or not flags.dwFlags & 1:
            return None
        info = LastInput(cbSize=ctypes.sizeof(LastInput))
        if not user32.GetLastInputInfo(ctypes.byref(info)) or not info.dwTime:
            return None
        return elapsed_ms(kernel32.GetTickCount(), info.dwTime) / 1000
    except Exception:
        return None


def elapsed_ms(now_tick: int, then_tick: int) -> int:
    """Difference of two 32-bit millisecond tick counts (they wrap every 49.7 days)."""
    passed = (now_tick - then_tick) & 0xFFFFFFFF
    # The input's tick can be a few ms ahead of ours: that is "just now", not 49 days ago.
    return 0 if passed > 0xFFFFFFFF - 60_000 else passed


def input_since(started: float, grace_s: float) -> bool:
    """True when there was input more than grace_s after `started` (a `clock` value)."""
    idle = idle_seconds()
    return idle is not None and clock() - idle > started + grace_s
