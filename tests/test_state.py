from __future__ import annotations

import json
from pathlib import Path

from pullpad.models import Repo
from pullpad.state import load_state, order_repos, save_state


def test_order_repos_puts_recently_pulled_first(tmp_path: Path) -> None:
    repos = [
        Repo(tmp_path / "one", "one"),
        Repo(tmp_path / "two", "two"),
        Repo(tmp_path / "three", "three"),
    ]
    last_pulled = {
        str(repos[1].path): 200.0,
        str(repos[2].path): 100.0,
    }
    ordered = order_repos(repos, last_pulled)
    assert [repo.name for repo in ordered] == ["two", "three", "one"]


def test_state_roundtrip(tmp_path: Path) -> None:
    path = tmp_path / "nested" / "state.json"
    save_state(path, {"/repo/a": 123.5, "/repo/b": 456.0})
    loaded, warnings = load_state(path)
    assert warnings == []
    assert loaded == {"/repo/a": 123.5, "/repo/b": 456.0}
    assert json.loads(path.read_text(encoding="utf-8"))["version"] == 1


def test_missing_state_is_empty(tmp_path: Path) -> None:
    loaded, warnings = load_state(tmp_path / "does-not-exist.json")
    assert loaded == {}
    assert warnings == []


def test_corrupt_state_warns_and_falls_back_to_empty(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    path.write_text("{not json", encoding="utf-8")
    loaded, warnings = load_state(path)
    assert loaded == {}
    assert len(warnings) == 1
    assert "состояние" in warnings[0]


def test_bad_entries_are_dropped_with_warning(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "last_pulled": {
                    "/repo/a": 10,
                    "/repo/b": "oops",
                    "/repo/c": True,
                },
            }
        ),
        encoding="utf-8",
    )
    loaded, warnings = load_state(path)
    assert loaded == {"/repo/a": 10.0}
    assert warnings
