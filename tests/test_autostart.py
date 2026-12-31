"""serve --install-task / --uninstall-task: Run value and launcher, dry run, refusals. The registry is always fake."""
import sys
from pathlib import Path

import pytest

from approver import autostart, cli
from approver.config import Config
from test_hook import setup


@pytest.fixture
def home(tmp_path, monkeypatch):
    fake_home = tmp_path / "userhome"
    fake_home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    setup()
    return fake_home


@pytest.fixture
def python_with_pythonw(tmp_path, monkeypatch):
    """An interpreter folder that has pythonw.exe next to python.exe, as a real install does."""
    folder = tmp_path / "Program Files" / "Python"
    folder.mkdir(parents=True)
    (folder / "python.exe").write_bytes(b"")
    (folder / "pythonw.exe").write_bytes(b"")
    from approver import install
    monkeypatch.setattr(cli.sys, "executable", str(folder / "python.exe"))
    return folder


def add_project(tmp_path):
    folder = tmp_path / "work" / "proj"
    folder.mkdir(parents=True)
    config = Config.load()
    config.serve["projects"] = [{"path": str(folder), "name": "proj", "ais": ["claude"], "auto": False}]
    config.save_serve()
    return folder


@pytest.fixture
def registry(monkeypatch):
    """The Run key as a dict; pretends we are on Windows."""
    values = {}
    monkeypatch.setattr(autostart, "_set_value", lambda command: values.__setitem__(autostart.VALUE_NAME, command))
    monkeypatch.setattr(autostart, "_delete_value", lambda: values.pop(autostart.VALUE_NAME, None) is not None)
    monkeypatch.setattr(autostart, "MAX_COMMAND", 2000)  # pytest folders are long; the limit has its own test
    monkeypatch.setattr(sys, "platform", "win32")
    return values


def test_run_command_is_pythonw_and_the_launcher():
    command = autostart.run_command(r"C:\Program Files\Python\python.exe", r"C:\Users\me\.horncall\serve-autostart.pyw")
    assert command == r'''"C:\Program Files\Python\pythonw.exe" "C:\Users\me\.horncall\serve-autostart.pyw"'''


def test_too_long_command_is_refused():
    with pytest.raises(ValueError, match="Windows accepts 260"):
        autostart.run_command(r"C:\Python\python.exe", "C:\\" + "x" * 300)


def test_launcher_carries_any_folder_name():
    folder = "C:\\it's \u017c\\plugin"
    code = autostart.launcher_code(folder)
    assert code.isascii() and "main(['serve'])" in code
    line = next(x for x in code.splitlines() if x.startswith("sys.path.insert"))
    paths = []
    exec(line, {"sys": type("S", (), {"path": paths})})
    assert paths == [folder]


def test_install_and_uninstall(tmp_path, home, registry, python_with_pythonw, capsys):
    add_project(tmp_path)
    cli.main(["serve", "--install-task"])
    assert "pythonw.exe" in registry[autostart.VALUE_NAME] and autostart.LAUNCHER in registry[autostart.VALUE_NAME]
    assert "main(['serve'])" in autostart.launcher_path().read_text(encoding="utf-8")
    assert "Installed" in capsys.readouterr().out
    cli.main(["serve", "--uninstall-task"])
    assert registry == {} and not autostart.launcher_path().exists()
    assert "Removed" in capsys.readouterr().out
    cli.main(["serve", "--uninstall-task"])
    assert "was not set" in capsys.readouterr().out


def test_dry_run_changes_nothing(tmp_path, home, registry, python_with_pythonw, capsys):
    add_project(tmp_path)
    cli.main(["serve", "--install-task", "--dry-run"])
    out = capsys.readouterr().out
    assert "Dry run, nothing changed" in out and "pythonw.exe" in out
    assert registry == {} and not autostart.launcher_path().exists()
    cli.main(["serve", "--uninstall-task", "--dry-run"])
    assert "would remove" in capsys.readouterr().out


def test_refused_registry_is_reported(tmp_path, home, registry, python_with_pythonw, monkeypatch, capsys):
    def refuse(command):
        raise PermissionError("denied")

    add_project(tmp_path)
    monkeypatch.setattr(autostart, "_set_value", refuse)
    with pytest.raises(SystemExit) as stop:
        cli.main(["serve", "--install-task"])
    assert stop.value.code == 1
    assert "Autostart not changed" in capsys.readouterr().out
    assert not autostart.launcher_path().exists()


def test_install_refused_without_allowed_folder(home, registry, python_with_pythonw, capsys):
    with pytest.raises(SystemExit) as stop:
        cli.main(["serve", "--install-task"])
    assert "no folder is allowed" in str(stop.value.code)
    assert registry == {}


def test_install_refused_when_not_paired(tmp_path, monkeypatch, registry, python_with_pythonw):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "nobody"))
    with pytest.raises(SystemExit):
        cli.main(["serve", "--install-task"])
    assert registry == {}


def test_non_windows_is_refused(tmp_path, home, registry, monkeypatch, capsys):
    monkeypatch.setattr(sys, "platform", "linux")
    add_project(tmp_path)
    with pytest.raises(SystemExit):
        cli.main(["serve", "--install-task", "--dry-run"])
    assert "Windows only" in capsys.readouterr().out
    assert registry == {}


def test_flags_cannot_be_combined(home, registry):
    with pytest.raises(SystemExit):
        cli.main(["serve", "--install-task", "--uninstall-task"])
    with pytest.raises(SystemExit):
        cli.main(["serve", "--install-task", "list"])
    with pytest.raises(SystemExit):
        cli.main(["serve", "--dry-run"])
    assert registry == {}


def test_pythonw_missing_is_refused(tmp_path, home, registry, monkeypatch, capsys):
    from approver import install
    monkeypatch.setattr(cli.sys, "executable", str(tmp_path / "bare" / "python.exe"))
    add_project(tmp_path)
    with pytest.raises(SystemExit) as stop:
        cli.main(["serve", "--install-task", "--dry-run"])
    assert "no pythonw.exe" in str(stop.value.code)
    assert registry == {}
