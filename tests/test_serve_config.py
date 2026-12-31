"""0.10 stage B: the PC's allowlist of projects and AIs for the phone (`serve` commands, catalog, config)."""
import json
import os
import shutil
from pathlib import Path

import pytest

from approver import catalog, cli, protocol, serve
from approver.config import Config, clean_serve, config_path, serve_path
from test_hook import setup


@pytest.fixture
def home(tmp_path, monkeypatch):
    """Home folder for the user, so the 'home folder itself' rule can be tested."""
    fake_home = tmp_path / "userhome"
    fake_home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    setup()
    return fake_home


def project(tmp_path, name="proj"):
    folder = tmp_path / "work" / name
    folder.mkdir(parents=True)
    return folder


def test_add_list_remove(tmp_path, home, capsys):
    folder = project(tmp_path)
    cli.main(["serve", "allow-dir", str(folder), "--ai", "claude,codex", "--name", "Demo"])
    assert "Allowed for the phone: Demo" in capsys.readouterr().out
    entry = Config.load().serve["projects"][0]
    assert entry["name"] == "Demo" and entry["ais"] == ["claude", "codex"] and entry["auto"] is False
    cli.main(["serve", "list"])
    out = capsys.readouterr().out
    assert protocol.project_id(str(folder)) in out and "Demo" in out
    cli.main(["serve", "remove", "Demo"])
    assert "Removed" in capsys.readouterr().out
    assert Config.load().serve["projects"] == []


def test_duplicate_and_nested_paths_are_refused(tmp_path, home, capsys):
    folder = project(tmp_path)
    cli.main(["serve", "allow-dir", str(folder)])
    (folder / "sub").mkdir()
    for again in (folder, folder / "sub"):
        with pytest.raises(SystemExit):
            cli.main(["serve", "allow-dir", str(again)])
    assert "already allowed" in capsys.readouterr().out
    assert len(Config.load().serve["projects"]) == 1


def test_nonexistent_path_is_refused(tmp_path, home):
    with pytest.raises(SystemExit):
        cli.main(["serve", "allow-dir", str(tmp_path / "missing")])
    assert Config.load().serve["projects"] == []


def test_drive_root_and_home_folder_are_refused(home):
    for root in (Path("/").resolve(), home):
        with pytest.raises(SystemExit):
            cli.main(["serve", "allow-dir", str(root)])
    assert Config.load().serve["projects"] == []


def test_pipe_in_path_is_refused(tmp_path, home):
    # Windows cannot create a folder named with '|', so the refusal must not depend on the folder existing.
    with pytest.raises(SystemExit):
        cli.main(["serve", "allow-dir", str(tmp_path / "a|b")])


def test_bad_and_excluded_ai_names_are_refused(tmp_path, home, capsys):
    folder = project(tmp_path)
    for ai in ("nope", ","):
        with pytest.raises(SystemExit):
            cli.main(["serve", "allow-dir", str(folder), "--ai", ai])
    out = capsys.readouterr().out
    assert "unknown AI" in out and "give at least one AI" in out
    with pytest.raises(SystemExit):
        cli.main(["serve", "allow-ai", "nope"])
    assert Config.load().serve["projects"] == [] and Config.load().serve["ais"] == []


def test_default_ais_are_all_supported(tmp_path, home):
    cli.main(["serve", "allow-dir", str(project(tmp_path))])
    ais = Config.load().serve["projects"][0]["ais"]
    assert "claude" in ais and set(ais) == set(catalog.supported_ais())


def test_auto_flag_round_trip_and_listing(tmp_path, home, capsys):
    cli.main(["serve", "allow-dir", str(project(tmp_path, "auto")), "--ai", "claude", "--auto"])
    assert Config.load().serve["projects"][0]["auto"] is True
    cli.main(["serve", "list"])
    assert "AUTO (no questions asked)" in capsys.readouterr().out
    cli.main(["serve", "allow-dir", str(project(tmp_path, "plain")), "--ai", "claude"])
    assert [p["auto"] for p in Config.load().serve["projects"]] == [True, False]


def test_list_never_prints_the_pairing_key(tmp_path, home, capsys):
    cli.main(["serve", "allow-dir", str(project(tmp_path))])
    capsys.readouterr()
    cli.main(["serve", "list"])
    assert Config.load().key not in capsys.readouterr().out


def test_garbage_serve_section_gives_defaults(home):
    for garbage in ("junk", 7, ["x"], {"projects": "no", "max_parallel": "many"}):
        serve_path().write_text(json.dumps(garbage), encoding="utf-8")
        serve = Config.load().serve
        assert serve["projects"] == [] and serve["ais"] == []
        assert serve["max_parallel"] == 1 and serve["job_timeout_s"] == 1800
        assert serve["resume_ttl_days"] == 14 and serve["queue_max"] == 5


def test_clean_serve_drops_bad_entries_and_clamps():
    serve = clean_serve({"projects": [{"path": "C:/x/y", "ais": ["claude", 3], "auto": "yes"}, "bad", {"path": ""}],
                         "max_parallel": 9, "job_timeout_s": 5, "resume_ttl_days": 0, "queue_max": 99})
    assert serve["projects"] == [{"path": "C:/x/y", "name": "y", "ais": ["claude"], "auto": False}]
    assert serve["max_parallel"] == 3 and serve["job_timeout_s"] == 60
    assert serve["resume_ttl_days"] == 1 and serve["queue_max"] == 20


def test_resolve_known_project(tmp_path, home):
    folder = project(tmp_path)
    cli.main(["serve", "allow-dir", str(folder), "--ai", "claude,codex"])
    cli.main(["serve", "allow-ai", "claude"])
    config = Config.load()
    found = catalog.resolve(config, protocol.project_id(str(folder)), "claude")
    assert found is not None and found.path == str(Path(folder).resolve()) and found.name == "proj"


def test_resolve_rejects_unknown_id_and_ai_not_allowed(tmp_path, home):
    folder = project(tmp_path)
    cli.main(["serve", "allow-dir", str(folder), "--ai", "claude"])
    cli.main(["serve", "allow-ai", "codex"])
    config = Config.load()
    pid = protocol.project_id(str(folder))
    assert catalog.resolve(config, "0000000000", "claude") is None
    assert catalog.resolve(config, pid, "codex") is None  # globally visible, but not for this folder
    assert catalog.resolve(config, pid, "gemini") is None
    assert catalog.resolve(config, None, "claude") is None


def test_resolve_rejects_empty_allowlist_and_deleted_folder(tmp_path, home):
    folder = project(tmp_path)
    cli.main(["serve", "allow-dir", str(folder), "--ai", "claude"])
    pid = protocol.project_id(str(folder))
    assert catalog.resolve(Config.load(), pid, "claude") is not None
    shutil.rmtree(folder)
    assert catalog.resolve(Config.load(), pid, "claude") is None
    serve_path().unlink()  # nothing allowed any more
    assert catalog.resolve(Config.load(), pid, "claude") is None


def test_build_catalog_returns_only_last_segments(tmp_path, home):
    folder = project(tmp_path, "secret-name")
    cli.main(["serve", "allow-dir", str(folder), "--ai", "claude"])
    projects, ais = catalog.build_catalog(Config.load())
    assert projects == [(protocol.project_id(str(folder)), "secret-name")]
    assert ais == ["claude"]
    message = protocol.make_catalog(projects, ais)
    assert str(tmp_path) not in json.dumps(message)
    assert all("/" not in p["name"] and "\\" not in p["name"] for p in message["projects"])


def test_bad_name_is_refused(tmp_path, home):
    with pytest.raises(SystemExit):
        cli.main(["serve", "allow-dir", str(project(tmp_path)), "--name", "x" * 50])
    assert Config.load().serve["projects"] == []


def test_add_dir_records_real_path_and_clean_serve_keeps_it(tmp_path, home):
    folder = project(tmp_path)
    cli.main(["serve", "allow-dir", str(folder)])
    entry = Config.load().serve["projects"][0]
    assert entry["real"] == entry["path"] == str(Path(folder).resolve())


def test_swapped_directory_is_refused(tmp_path, home, monkeypatch):
    folder = project(tmp_path)
    cli.main(["serve", "allow-dir", str(folder), "--ai", "claude"])
    config = Config.load()
    pid = protocol.project_id(str(folder))
    assert catalog.resolve(config, pid, "claude") is not None and catalog.recheck(config, pid) is True
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    real_realpath = catalog.os.path.realpath
    target = str(Path(folder).resolve())

    def swapped(p, *a, **kw):
        return str(elsewhere.resolve()) if protocol.path_key(str(p)) == protocol.path_key(target) else real_realpath(p, *a, **kw)

    monkeypatch.setattr(catalog.os.path, "realpath", swapped)
    assert catalog.resolve(config, pid, "claude") is None
    assert catalog.recheck(config, pid) is False


def test_real_junction_swap_is_refused(tmp_path, home):
    folder = project(tmp_path, "swap")
    cli.main(["serve", "allow-dir", str(folder), "--ai", "claude"])
    pid = protocol.project_id(str(folder))
    elsewhere = tmp_path / "elsewhere2"
    elsewhere.mkdir()
    folder.rmdir()
    try:
        if os.name == "nt":
            import subprocess
            subprocess.run(["cmd", "/c", "mklink", "/J", str(folder), str(elsewhere)], check=True, capture_output=True)
        else:
            os.symlink(elsewhere, folder)
    except Exception:
        pytest.skip("cannot create a junction/symlink here")
    config = Config.load()
    assert catalog.resolve(config, pid, "claude") is None and catalog.recheck(config, pid) is False
    # the owner re-adds it: the stale row is replaced, not duplicated
    cli.main(["serve", "allow-dir", str(folder), "--ai", "claude"])
    assert len(Config.load().serve["projects"]) == 1
    assert catalog.recheck(Config.load(), protocol.project_id(str(elsewhere))) is True


def test_old_row_without_real_is_accepted_and_rechecked_true(tmp_path, home):
    folder = project(tmp_path)
    config = Config.load()
    config.serve["projects"].append({"path": str(folder), "name": "old", "ais": ["claude"], "auto": False})
    config.serve["ais"] = ["claude"]
    pid = protocol.project_id(str(folder))
    assert catalog.resolve(config, pid, "claude") is not None and catalog.recheck(config, pid) is True
    assert catalog.recheck(config, "nope") is False and catalog.recheck(config, None) is False
    catalog.add_dir(config, str(folder), ["claude"])  # re-adding an old row records its identity
    assert [e.get("real") for e in config.serve["projects"]] == [str(Path(folder).resolve())]


def test_duplicate_project_id_is_refused(tmp_path, home, monkeypatch):
    first, second = project(tmp_path, "one"), project(tmp_path, "two")
    cli.main(["serve", "allow-dir", str(first)])
    monkeypatch.setattr(protocol, "project_id", lambda p: "abcdef0123")
    with pytest.raises(SystemExit):
        cli.main(["serve", "allow-dir", str(second)])
    assert len(Config.load().serve["projects"]) == 1


def test_resolve_judges_the_matched_row_not_the_first(tmp_path, home, monkeypatch):
    one, two = project(tmp_path, "one"), project(tmp_path, "two")
    config = Config.load()
    config.serve["ais"] = ["claude", "codex"]
    config.serve["projects"] = [
        {"path": str(one), "name": "one", "ais": ["codex"], "auto": False},
        {"path": str(two), "name": "two", "ais": ["claude"], "auto": False}]
    monkeypatch.setattr(protocol, "project_id", lambda p: "samesameid")
    # a duplicated id is refused before any filtering: nobody's rights are picked
    assert catalog.resolve(config, "samesameid", "claude") is None
    assert catalog.resolve(config, "samesameid", "codex") is None
    assert catalog.recheck(config, "samesameid") is False


def test_duplicated_id_is_refused_even_if_only_one_row_would_match(tmp_path, home):
    folder = project(tmp_path)
    config = Config.load()
    config.serve["ais"] = ["claude"]
    row = {"path": str(folder), "name": "p", "ais": ["claude"], "auto": False}
    config.serve["projects"] = [row, dict(row, ais=[], auto=True)]
    pid = protocol.project_id(str(folder))
    assert catalog.resolve(config, pid, "claude") is None and catalog.recheck(config, pid) is False


def test_resume_takes_the_rights_of_the_row_containing_the_folder(tmp_path, home):
    outer = project(tmp_path, "outer")
    inner = outer / "inner"
    inner.mkdir()
    config = Config.load()
    config.serve["ais"] = ["claude"]
    config.serve["projects"] = [
        {"path": str(outer), "name": "outer", "ais": ["claude"], "auto": True},
        {"path": str(inner), "name": "inner", "ais": ["claude"], "auto": False}]
    found = serve.Serve._project_of(config, str(inner), "claude")
    assert found.name == "inner" and found.auto is False
    config.serve["projects"][1]["ais"] = []
    assert serve.Serve._project_of(config, str(inner), "claude") is None  # the outer row's rights are not borrowed


def _old_addon_save(**extra):
    """What an add-on without serve.json does: rewrite config.json from the keys it knows, plus `extra`."""
    data = json.loads(config_path().read_text(encoding="utf-8"))
    data.pop("serve", None)
    data.update(extra)
    config_path().write_text(json.dumps(data), encoding="utf-8")


def test_old_addon_saving_config_keeps_the_allowlist(tmp_path, home):
    cli.main(["serve", "allow-dir", str(project(tmp_path)), "--ai", "claude"])
    assert "serve" not in json.loads(config_path().read_text(encoding="utf-8"))
    _old_addon_save()
    assert [p["name"] for p in Config.load().serve["projects"]] == ["proj"]
    assert not list(serve_path().parent.glob("serve.json.*"))  # no temp files left


def test_stale_config_save_does_not_restore_a_removed_project(tmp_path, home):
    cli.main(["serve", "allow-dir", str(project(tmp_path)), "--ai", "claude"])
    stale = Config.load()
    cli.main(["serve", "remove", "proj"])
    stale.save()
    assert Config.load().serve["projects"] == []


def test_serve_section_in_config_is_migrated_once(tmp_path, home):
    row = {"path": str(project(tmp_path)), "name": "proj", "ais": ["claude"], "auto": False}
    legacy = {"projects": [row], "ais": ["claude"]}
    _old_addon_save(serve=legacy)
    assert Config.load().serve["projects"] == [row] and serve_path().is_file()
    cli.main(["serve", "remove", "proj"])
    _old_addon_save(serve=legacy)  # serve.json exists: the leftover section is ignored
    assert Config.load().serve["projects"] == []


def test_unreadable_serve_file_allows_nothing(tmp_path, home):
    row = {"path": str(project(tmp_path)), "name": "proj", "ais": ["claude"], "auto": False}
    _old_addon_save(serve={"projects": [row], "ais": ["claude"]})
    serve_path().write_text("{broken", encoding="utf-8")
    assert Config.load().serve["projects"] == []


@pytest.mark.parametrize("command", [["unpair"], ["pair", "--new", "--open"]])
def test_unpair_and_new_key_drop_the_allowlist(tmp_path, home, monkeypatch, command):
    cli.main(["serve", "allow-dir", str(project(tmp_path)), "--ai", "claude"])
    monkeypatch.setattr(cli, "open_qr_page", lambda uri, name: None)
    cli.main(command)
    assert not serve_path().exists()
