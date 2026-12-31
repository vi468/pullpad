from __future__ import annotations

import asyncio
import json
from pathlib import Path

from textual.widgets import Button, Label

from pullpad.app import PullpadApp
from pullpad.models import Repo, repo_key

from conftest import RemoteSetup, commit_file, run_git


def test_click_pull_updates_repo_moves_it_to_top_and_persists(
    remote_pair: RemoteSetup, tmp_path: Path
) -> None:
    clone1 = remote_pair.clone.resolve()
    clone2 = (tmp_path / "clone-two").resolve()
    run_git(tmp_path, "clone", str(remote_pair.origin), str(clone2))
    state_path = tmp_path / "state" / "state.json"
    repos = [Repo(clone1, "clone-one"), Repo(clone2, "clone-two")]

    async def scenario() -> None:
        app = PullpadApp(repos, state_path=state_path)
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.pause()
            await app.workers.wait_for_complete()
            await pilot.pause()

            # Исходный порядок, оба статуса прочитаны.
            assert [repo.path for repo in app.repos] == [clone1, clone2]
            assert app.statuses[clone1].branch == "main"
            assert app.statuses[clone2].branch == "main"

            commit_file(remote_pair.seed, "fresh.txt", "fresh\n", "fresh")
            run_git(remote_pair.seed, "push")

            button = app.query_one(f"#pull-{repo_key(clone2)}", Button)
            assert not button.disabled
            await pilot.click(f"#pull-{repo_key(clone2)}")
            await pilot.pause()
            await app.workers.wait_for_complete()
            await pilot.pause()

            assert app.repos[0].path == clone2
            assert (clone2 / "fresh.txt").read_text(encoding="utf-8") == "fresh\n"
            assert not (clone1 / "fresh.txt").exists()
            assert app.row_results[clone2][0] == "ok"
            assert "обновлено" in app.row_results[clone2][1]
            assert not app.busy

            saved = json.loads(state_path.read_text(encoding="utf-8"))
            assert str(clone2) in saved["last_pulled"]

            # Повторный клик: уже актуально, строка остаётся сверху.
            await pilot.click(f"#pull-{repo_key(clone2)}")
            await pilot.pause()
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert app.repos[0].path == clone2
            assert "актуально" in app.row_results[clone2][1]

    asyncio.run(scenario())

    saved = json.loads(state_path.read_text(encoding="utf-8"))
    restored = PullpadApp(
        list(reversed(repos)),
        state_path=state_path,
        last_pulled=saved["last_pulled"],
    )
    assert restored.repos[0].path == clone2


def test_failed_pull_keeps_order_and_shows_error(remote_pair: RemoteSetup) -> None:
    clone = remote_pair.clone.resolve()
    commit_file(clone, "local.txt", "local\n")
    commit_file(remote_pair.seed, "remote.txt", "remote\n")
    run_git(remote_pair.seed, "push")
    state_path = Path(clone).parent / "state.json"

    async def scenario() -> None:
        app = PullpadApp([Repo(clone, "clone")], state_path=state_path)
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.pause()
            await app.workers.wait_for_complete()
            await pilot.pause()

            await pilot.click(f"#pull-{repo_key(clone)}")
            await pilot.pause()
            await app.workers.wait_for_complete()
            await pilot.pause()

            assert app.row_results[clone][0] == "error"
            assert app.row_results[clone][1] == "ошибка — см. лог"
            assert app.repos == [Repo(clone, "clone")]
            assert not app.busy
            assert not state_path.exists()
            assert not app.query_one(f"#pull-{repo_key(clone)}", Button).disabled

    asyncio.run(scenario())


def test_refresh_key_rereads_local_status(remote_pair: RemoteSetup, tmp_path: Path) -> None:
    clone = remote_pair.clone.resolve()
    state_path = tmp_path / "state.json"

    async def scenario() -> None:
        app = PullpadApp([Repo(clone, "clone")], state_path=state_path)
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert not app.statuses[clone].dirty

            (clone / "draft.txt").write_text("draft\n", encoding="utf-8")
            await pilot.press("r")
            await pilot.pause()
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert app.statuses[clone].dirty

    asyncio.run(scenario())


def test_empty_repository_list_renders_hint(tmp_path: Path) -> None:
    async def scenario() -> None:
        app = PullpadApp([], state_path=tmp_path / "state.json")
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert app.query("#empty")

    asyncio.run(scenario())


def test_table_header_columns_align_with_rows_when_list_scrolls(tmp_path: Path) -> None:
    repos = [Repo(tmp_path / f"repo-{index:02}", f"repo-{index:02}") for index in range(30)]

    async def scenario() -> None:
        app = PullpadApp(repos, state_path=tmp_path / "state.json")
        async with app.run_test(size=(102, 24)) as pilot:
            await pilot.pause()
            await app.workers.wait_for_complete()
            await pilot.pause()

            header_labels = list(app.query_one("#table-header").query(Label))
            first_row = app.query(".repo-row").first()
            row_cells = [*first_row.query(Label), first_row.query_one(Button)]

            header_geometry = [(w.region.x, w.region.width) for w in header_labels]
            row_geometry = [(w.region.x, w.region.width) for w in row_cells]
            assert len(header_geometry) == len(row_geometry) == 4
            assert header_geometry == row_geometry
            assert app.query_one("#repo-list").show_vertical_scrollbar

    asyncio.run(scenario())


def test_hover_over_button_highlights_the_whole_row(tmp_path: Path) -> None:
    repos = [Repo(tmp_path / f"repo-{index}", f"repo-{index}") for index in range(3)]

    async def scenario() -> None:
        app = PullpadApp(repos, state_path=tmp_path / "state.json")
        async with app.run_test(size=(102, 24)) as pilot:
            await pilot.pause()
            await app.workers.wait_for_complete()
            await pilot.pause()
            rows = list(app.query(".repo-row"))

            await pilot.hover(rows[0].query_one(Button))
            await pilot.pause()
            assert rows[0].has_class("hovered")
            assert not rows[1].has_class("hovered")

            await pilot.hover(rows[1].query_one(Button))
            await pilot.pause()
            assert not rows[0].has_class("hovered")
            assert rows[1].has_class("hovered")

    asyncio.run(scenario())


def test_refresh_detects_remote_updates(remote_pair: RemoteSetup, tmp_path: Path) -> None:
    clone = remote_pair.clone.resolve()

    async def scenario() -> None:
        app = PullpadApp([Repo(clone, "clone")], state_path=tmp_path / "state.json")
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.pause()
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert app.statuses[clone].behind == 0

            commit_file(remote_pair.seed, "fresh.txt", "fresh\n", "fresh")
            run_git(remote_pair.seed, "push")

            await pilot.press("r")
            await pilot.pause()
            await app.workers.wait_for_complete()
            await pilot.pause()

            assert app.statuses[clone].behind == 1
            assert "есть обновления ↓1" in app._status_markup(app.repos[0])

    asyncio.run(scenario())
