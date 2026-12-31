"""Copy the Horncall VS Code extension (plugin/approver/vscode/) into the user's extensions folder, or remove it.

Usage: python tools/install_vscode.py [--remove] [--extensions-dir DIR]
Restart VS Code (or "Developer: Reload Window") afterwards. `horncall setup` offers the same install.
"""
import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugin"))
from approver import vscode_ext  # noqa: E402

installed = vscode_ext.installed


def install(extensions: Path, remove: bool = False) -> list[str]:
    lines = [f"removed {old}" for old in vscode_ext.remove(extensions)]
    if remove:
        return lines or ["nothing to remove"]
    # No paths.json: the Python running this script may not have the add-on's packages.
    target = vscode_ext.install(extensions, write_paths=False)
    return lines + [f"installed {target}", "Restart VS Code or run 'Developer: Reload Window'."]


def main(argv=None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--remove", action="store_true")
    parser.add_argument("--extensions-dir", type=Path, default=vscode_ext.extensions_dir())
    args = parser.parse_args(argv)
    print("\n".join(install(args.extensions_dir, args.remove)))


if __name__ == "__main__":
    main()
