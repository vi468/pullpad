from __future__ import annotations

from pathlib import Path

import pytest

from pullpad.cli import main
from pullpad.config import Config, ConfigError, load_config, write_config


def test_missing_config_is_empty(tmp_path: Path) -> None:
    assert load_config(tmp_path / "config.toml") == Config()


def test_load_config_resolves_relative_and_tilde_paths(tmp_path: Path) -> None:
    config_dir = tmp_path / "cfg"
    config_dir.mkdir()
    config_path = config_dir / "config.toml"
    config_path.write_text(
        'depth = 2\nroots = ["../projects"]\nrepos = ["~/single-repo"]\n',
        encoding="utf-8",
    )
    config = load_config(config_path)
    assert config.depth == 2
    assert config.roots == ((tmp_path / "projects").resolve(),)
    assert config.repos == ((Path.home() / "single-repo").resolve(),)


def test_bad_depth_raises_config_error(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text("depth = 99\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="depth"):
        load_config(path)


def test_wrong_types_raise_config_error(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text('roots = "~/dev"\n', encoding="utf-8")
    with pytest.raises(ConfigError, match="roots"):
        load_config(path)
    path.write_text("this is [not toml\n", encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config(path)


def test_init_writes_config_and_refuses_overwrite_without_force(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config_dir = tmp_path / "cfg"
    monkeypatch.setenv("PULLPAD_CONFIG_DIR", str(config_dir))
    monkeypatch.setenv("PULLPAD_STATE_DIR", str(tmp_path / "state"))
    projects = tmp_path / "projects"
    (projects / "repo-a" / ".git").mkdir(parents=True)

    assert main(["init", str(projects)]) == 0
    config_path = config_dir / "config.toml"
    config = load_config(config_path)
    assert config.roots == (projects.resolve(),)
    assert config.depth == 1
    assert "Найдено репозиториев: 1" in capsys.readouterr().out

    assert main(["init", str(projects)]) == 1
    assert main(["init", "--force", "--depth", "2", str(projects)]) == 0
    assert load_config(config_path).depth == 2


def test_no_repos_message_is_friendly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("PULLPAD_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setenv("PULLPAD_STATE_DIR", str(tmp_path / "state"))
    empty = tmp_path / "empty"
    empty.mkdir()
    assert main([str(empty)]) == 1
    captured = capsys.readouterr()
    assert "не найдены" in captured.err
    assert "pullpad init" in captured.err


def test_main_uses_saved_roots_and_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_dir = tmp_path / "cfg"
    state_dir = tmp_path / "state"
    monkeypatch.setenv("PULLPAD_CONFIG_DIR", str(config_dir))
    monkeypatch.setenv("PULLPAD_STATE_DIR", str(state_dir))
    projects = tmp_path / "projects"
    (projects / "repo-a" / ".git").mkdir(parents=True)
    write_config(
        Config(roots=(projects.resolve(),), repos=(), depth=1),
        config_dir / "config.toml",
    )

    captured: dict[str, object] = {}

    class FakeApp:
        def __init__(self, repos, **kwargs):
            captured["repos"] = repos
            captured["kwargs"] = kwargs

        def run(self) -> None:
            captured["ran"] = True

    monkeypatch.setattr("pullpad.cli.PullpadApp", FakeApp)
    assert main([]) == 0
    assert captured["ran"] is True
    repos = captured["repos"]
    assert [repo.name for repo in repos] == ["repo-a"]
    assert captured["kwargs"]["state_path"] == state_dir / "state.json"
    assert captured["kwargs"]["last_pulled"] == {}
