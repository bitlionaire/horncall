"""0.9.0: `remote on|off|wait N` (a finished task waits for the next instruction from the phone)."""
import pytest

from approver import cli
from approver.config import Config
from test_hook import setup


def test_remote_is_on_by_default_with_a_30_minute_wait(capsys):
    setup()
    cli.main(["remote"])
    out = capsys.readouterr().out
    assert "remote: on" in out and "30 min" in out
    assert Config.load().remote is True and Config.load().remote_wait_min == 30


def test_remote_off_and_on_are_saved(capsys):
    setup()
    cli.main(["remote", "off"])
    assert "remote: off" in capsys.readouterr().out and Config.load().remote is False
    cli.main(["remote", "on"])
    assert Config.load().remote is True


def test_remote_wait_takes_minutes_between_1_and_120(capsys):
    setup()
    cli.main(["remote", "wait", "45"])
    assert "45 min" in capsys.readouterr().out and Config.load().remote_wait_min == 45
    for bad in ("0", "121", "abc"):
        with pytest.raises(SystemExit):
            cli.main(["remote", "wait", bad])
        assert Config.load().remote_wait_min == 45
    with pytest.raises(SystemExit):
        cli.main(["remote", "wait"])


def test_status_shows_the_remote_line(capsys):
    setup()
    cli.main(["status"])
    assert "remote: on" in capsys.readouterr().out
