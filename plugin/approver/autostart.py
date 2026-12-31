"""`serve --install-task` / `--uninstall-task`: start `horncall serve` at logon (Windows, current user).

A value in the user's `Run` registry key: no administrator rights (Task Scheduler refused a logon task without
them). A Run command may have at most 260 characters, so it only names a small launcher file in the Horncall data
folder, which puts the plugin folder on sys.path and runs `serve` in pythonw.exe (no console window).
"""

from __future__ import annotations

import sys
from pathlib import Path, PureWindowsPath

from .config import home_dir

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
VALUE_NAME = "Horncall serve"
LAUNCHER = "serve-autostart.pyw"
MAX_COMMAND = 260


def launcher_path() -> Path:
    return home_dir() / LAUNCHER


def launcher_code(plugin_dir: str) -> str:
    # ascii(): any folder name (quotes, non-ASCII) stays a valid Python string.
    return ("# Written by `horncall serve --install-task`; `--uninstall-task` removes it.\n"
            "import sys\n"
            f"sys.path.insert(0, {ascii(plugin_dir)})\n"
            "from approver.cli import main\n"
            "main(['serve'])\n")


def run_command(python_exe: str, launcher: str) -> str:
    """What Windows runs at logon: pythonw.exe next to python_exe, then the launcher file."""
    command = f'"{PureWindowsPath(python_exe).with_name("pythonw.exe")}" "{launcher}"'
    if len(command) > MAX_COMMAND:
        raise ValueError(f"the logon command is {len(command)} characters; Windows accepts {MAX_COMMAND}")
    return command


def _set_value(command: str) -> None:
    import winreg
    with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
        winreg.SetValueEx(key, VALUE_NAME, 0, winreg.REG_SZ, command)


def _delete_value() -> bool:
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
            winreg.DeleteValue(key, VALUE_NAME)
    except FileNotFoundError:
        return False
    return True


def install(python_exe: str, plugin_dir: str) -> None:
    """Writes the launcher and the Run value (replaces older ones)."""
    launcher = launcher_path()
    command = run_command(python_exe, str(launcher))
    launcher.parent.mkdir(parents=True, exist_ok=True)
    before = launcher.read_bytes() if launcher.is_file() else None
    launcher.write_text(launcher_code(plugin_dir), encoding="utf-8")
    try:
        _set_value(command)
    except OSError:  # nothing changed: an earlier install keeps its own launcher
        if before is None:
            launcher.unlink(missing_ok=True)
        else:
            launcher.write_bytes(before)
        raise


def uninstall() -> bool:
    """Removes both; False when there was no Run value."""
    removed = _delete_value()
    launcher_path().unlink(missing_ok=True)
    return removed


def require_windows() -> None:
    if sys.platform != "win32":
        raise ValueError("autostart is for Windows only; on this system start `serve` from your own session manager")
