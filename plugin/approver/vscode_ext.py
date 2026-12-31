"""The VS Code extension that ships inside this package (folder vscode/): copy it into the user's
extensions folder or remove it. `setup` and `uninstall all` use it, so does tools/install_vscode.py."""

from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

SOURCE = Path(__file__).resolve().parent / "vscode"
PREFIX = "horncall.horncall-"


def extensions_dir() -> Path:
    return Path.home() / ".vscode" / "extensions"


def installed(extensions: Path | None = None) -> list[Path]:
    extensions = extensions or extensions_dir()
    return sorted(p for p in extensions.glob(PREFIX + "*") if p.is_dir())


def remove(extensions: Path | None = None) -> list[Path]:
    found = installed(extensions)
    for folder in found:
        shutil.rmtree(folder)
    return found


def install(extensions: Path | None = None, write_paths: bool = True) -> Path:
    """Replaces any installed version. paths.json tells the extension which Python and `approver` to run
    (the only way it finds a pip/pipx install)."""
    version = json.loads((SOURCE / "package.json").read_text(encoding="utf-8"))["version"]  # before removing
    target = (extensions or extensions_dir()) / f"{PREFIX}{version}"
    remove(extensions)  # one version at a time
    shutil.copytree(SOURCE, target)
    if write_paths:
        paths = {"python": sys.executable, "pluginDir": str(SOURCE.parents[1])}
        (target / "paths.json").write_text(json.dumps(paths, indent=2) + "\n", encoding="utf-8")
    return target
