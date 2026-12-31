"""The VS Code extension shipped with the package: offered by `setup`, removed by `uninstall all`."""
import json
import re
import sys
from pathlib import Path

import pytest

from approver import cli, install, setup, vscode_ext
from test_setup import AnsweringLink, isolated

ROOT = Path(__file__).resolve().parent.parent
QUESTION = "VS Code extension"


@pytest.fixture
def extensions(tmp_path, monkeypatch):
    isolated(tmp_path, monkeypatch, found=())
    folder = tmp_path / "vscode-extensions"
    folder.mkdir()
    return folder


def run_setup(answer=""):
    asked, said = [], []

    def ask(question):
        asked.append(question)
        return answer if QUESTION in question else ""

    code = setup.run(ask=ask, say=said.append, open_page=lambda u: True, link_factory=AnsweringLink, test_timeout=1)
    return code, [q for q in asked if QUESTION in q], "\n".join(said)


def test_accepted_installs_with_paths(extensions):
    code, asked, out = run_setup("")  # default is yes
    assert code == 0 and len(asked) == 1 and "[Y/n]" in asked[0]
    [target] = vscode_ext.installed()
    assert (target / "extension.js").is_file()
    paths = json.loads((target / "paths.json").read_text(encoding="utf-8"))
    assert paths["python"] == sys.executable
    assert (Path(paths["pluginDir"]) / "approver" / "__main__.py").is_file()


def test_declined_installs_nothing(extensions):
    code, asked, _ = run_setup("n")
    assert code == 0 and len(asked) == 1 and not vscode_ext.installed()


def test_not_asked_without_vscode(tmp_path, monkeypatch):
    isolated(tmp_path, monkeypatch, found=())
    _, asked, _ = run_setup()
    assert not asked and not (tmp_path / "vscode-extensions").exists()


def test_redirected_input_never_installs(extensions, monkeypatch):
    class Stdin:
        def isatty(self):
            return False

    monkeypatch.setattr(sys, "stdin", Stdin())
    monkeypatch.setattr(setup.run, "__defaults__", (lambda q: "",) + setup.run.__defaults__[1:])
    monkeypatch.setattr(setup, "input", setup.run.__defaults__[0], raising=False)  # "the real input"
    code = setup.run(say=lambda s: None, open_page=lambda u: True, link_factory=AnsweringLink, test_timeout=1)
    assert code == 0 and not vscode_ext.installed()


def test_closed_input_never_installs(extensions):
    def closed(question):
        raise EOFError

    code = setup.run(ask=closed, say=lambda s: None, open_page=lambda u: True, link_factory=AnsweringLink,
                     test_timeout=1)
    assert code == 0 and not vscode_ext.installed()


def test_installed_one_is_refreshed_without_asking(extensions):
    old = extensions / f"{vscode_ext.PREFIX}0.0.1"
    old.mkdir()
    _, asked, _ = run_setup("n")
    [target] = vscode_ext.installed()
    assert not asked and target != old and (target / "paths.json").is_file()


def test_failure_is_one_line_and_setup_goes_on(extensions, monkeypatch):
    def broken(*a, **kw):
        raise PermissionError("locked")

    monkeypatch.setattr(vscode_ext, "install", broken)
    code, _, out = run_setup("y")
    assert code == 0 and out.count("VS Code extension: locked") == 1


def test_uninstall_all_removes_it(extensions, monkeypatch, capsys):
    vscode_ext.install()
    monkeypatch.setattr(install, "INSTALLERS", {})
    monkeypatch.setattr(install, "RETIRED", {})
    monkeypatch.setattr(setup, "uninstall_claude_plugin", lambda: "claude: skipped")
    monkeypatch.setattr(setup, "remove_app_dir", lambda: "program: kept")
    cli.cmd_uninstall(type("Args", (), {"agent": "all"}))
    assert not vscode_ext.installed() and "VS Code extension: removed" in capsys.readouterr().out


def test_package_data_ships_the_extension():
    # No tomllib: it is missing before Python 3.11 and this test must not be skipped there.
    text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    section = re.search(r"\[tool\.setuptools\.package-data\]\s*approver = (\[[^\]]*\])", text).group(1)
    package = ROOT / "plugin" / "approver"
    shipped = {p for pattern in json.loads(section) for p in package.glob(pattern)}
    files = {p for p in vscode_ext.SOURCE.rglob("*") if p.is_file()}
    assert {"extension.js", "logic.js", "package.json", "strings.js"} <= {p.name for p in files}
    assert files <= shipped
