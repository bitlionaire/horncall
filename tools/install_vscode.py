"""Copy the Horncall VS Code extension (vscode/) into the user's extensions folder, or remove it.

Usage: python tools/install_vscode.py [--remove] [--extensions-dir DIR]
Restart VS Code (or "Developer: Reload Window") afterwards.
"""
import argparse
import json
import shutil
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[1] / "vscode"
PREFIX = "horncall.horncall-"


def installed(extensions: Path) -> list[Path]:
    return sorted(p for p in extensions.glob(PREFIX + "*") if p.is_dir())


def install(extensions: Path, remove: bool = False) -> list[str]:
    lines = []
    for old in installed(extensions):  # one version at a time
        shutil.rmtree(old)
        lines.append(f"removed {old}")
    if remove:
        return lines or ["nothing to remove"]
    version = json.loads((SOURCE / "package.json").read_text(encoding="utf-8"))["version"]
    target = extensions / f"{PREFIX}{version}"
    shutil.copytree(SOURCE, target)
    return lines + [f"installed {target}", "Restart VS Code or run 'Developer: Reload Window'."]


def main(argv=None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--remove", action="store_true")
    parser.add_argument("--extensions-dir", type=Path, default=Path.home() / ".vscode" / "extensions")
    args = parser.parse_args(argv)
    print("\n".join(install(args.extensions_dir, args.remove)))


if __name__ == "__main__":
    main()
