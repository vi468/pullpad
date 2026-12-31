from __future__ import annotations

import asyncio
from pathlib import Path

from pullpad.git_ops import (
    TIMEOUT_CODE,
    _run_git,
    pull_ff_only,
    read_status,
    refresh_status,
)

from conftest import RemoteSetup, commit_file, run_git


def test_status_shows_branch_clean_state(remote_pair: RemoteSetup) -> None:
    status = asyncio.run(read_status(remote_pair.clone))
    assert status.ok
    assert status.branch == "main"
    assert not status.dirty
    assert status.ahead == 0
    assert status.behind == 0


def test_status_detects_untracked_and_local_commits(remote_pair: RemoteSetup) -> None:
    clone = remote_pair.clone
    (clone / "notes.txt").write_text("draft\n", encoding="utf-8")
    status = asyncio.run(read_status(clone))
    assert status.dirty
    assert status.ahead == 0

    run_git(clone, "add", "notes.txt")
    run_git(clone, "commit", "-m", "local work")
    status = asyncio.run(read_status(clone))
    assert not status.dirty
    assert status.ahead == 1
    assert status.behind == 0


def test_status_of_missing_path_is_an_error(tmp_path) -> None:
    status = asyncio.run(read_status(tmp_path / "missing"))
    assert not status.ok
    assert status.error


def test_pull_fast_forwards_and_reports_changed(remote_pair: RemoteSetup) -> None:
    commit_file(remote_pair.seed, "feature.txt", "one\n")
    run_git(remote_pair.seed, "push")

    first = asyncio.run(pull_ff_only(remote_pair.clone))
    assert first.ok
    assert first.changed
    assert first.summary == "обновлено"
    assert (remote_pair.clone / "feature.txt").read_text(encoding="utf-8") == "one\n"

    second = asyncio.run(pull_ff_only(remote_pair.clone))
    assert second.ok
    assert not second.changed
    assert second.summary == "уже актуально"


def test_pull_refuses_diverged_history_and_keeps_local_commit(
    remote_pair: RemoteSetup,
) -> None:
    clone = remote_pair.clone
    commit_file(clone, "local.txt", "local\n")
    commit_file(remote_pair.seed, "remote.txt", "remote\n")
    run_git(remote_pair.seed, "push")
    head_before = run_git(clone, "rev-parse", "HEAD").stdout.strip()

    outcome = asyncio.run(pull_ff_only(clone))

    assert not outcome.ok
    assert "fast-forward" in outcome.output.lower() or "diverg" in outcome.output.lower()
    assert run_git(clone, "rev-parse", "HEAD").stdout.strip() == head_before
    assert (clone / "local.txt").exists()
    assert not (clone / "remote.txt").exists()


def test_pull_refuses_to_overwrite_dirty_file(remote_pair: RemoteSetup) -> None:
    clone = remote_pair.clone
    (clone / "README.md").write_text("my unsaved changes\n", encoding="utf-8")
    commit_file(remote_pair.seed, "README.md", "upstream change\n")
    run_git(remote_pair.seed, "push")

    outcome = asyncio.run(pull_ff_only(clone))

    assert not outcome.ok
    assert outcome.output
    assert (clone / "README.md").read_text(encoding="utf-8") == "my unsaved changes\n"


def test_pull_ignores_rebase_and_autostash_user_config(remote_pair: RemoteSetup) -> None:
    clone = remote_pair.clone
    # Воспроизводим настройки, при которых голый `git pull --ff-only`
    # спрятал бы изменения в autostash и попытался применить их обратно.
    run_git(clone, "config", "pull.rebase", "true")
    run_git(clone, "config", "rebase.autostash", "true")
    (clone / "README.md").write_text("my unsaved changes\n", encoding="utf-8")
    commit_file(remote_pair.seed, "README.md", "upstream change\n")
    run_git(remote_pair.seed, "push")

    outcome = asyncio.run(pull_ff_only(clone))

    assert not outcome.ok
    assert (clone / "README.md").read_text(encoding="utf-8") == "my unsaved changes\n"
    assert run_git(clone, "stash", "list").stdout.strip() == ""


def test_fast_forward_works_even_with_pull_rebase_config(remote_pair: RemoteSetup) -> None:
    clone = remote_pair.clone
    run_git(clone, "config", "pull.rebase", "true")
    run_git(clone, "config", "rebase.autostash", "true")
    commit_file(remote_pair.seed, "feature.txt", "one\n")
    run_git(remote_pair.seed, "push")

    outcome = asyncio.run(pull_ff_only(clone))

    assert outcome.ok and outcome.changed
    assert (clone / "feature.txt").read_text(encoding="utf-8") == "one\n"


def test_timeout_kills_process_and_reports(monkeypatch) -> None:
    class HangingProcess:
        returncode = None
        killed = False

        async def communicate(self):
            await asyncio.sleep(10)

        def kill(self) -> None:
            self.killed = True
            self.returncode = -9

        async def wait(self) -> int:
            return self.returncode

    process = HangingProcess()

    async def fake_exec(*args, **kwargs):
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    code, _out, err = asyncio.run(_run_git(Path("/tmp"), "pull", timeout=0.01))
    assert code == TIMEOUT_CODE
    assert "не ответил" in err
    assert process.killed


def test_refresh_status_sees_remote_commits(remote_pair: RemoteSetup) -> None:
    clone = remote_pair.clone
    commit_file(remote_pair.seed, "fresh.txt", "fresh\n", "fresh")
    run_git(remote_pair.seed, "push")

    # Без fetch локальные remote-tracking ссылки ещё старые.
    stale = asyncio.run(read_status(clone))
    assert stale.behind == 0

    fresh = asyncio.run(refresh_status(clone))
    assert fresh.ok
    assert fresh.fetch_error is None
    assert fresh.behind == 1
    assert fresh.ahead == 0
    assert not fresh.dirty


def test_refresh_status_keeps_local_status_when_fetch_fails(
    remote_pair: RemoteSetup, tmp_path
) -> None:
    clone = remote_pair.clone
    (clone / "draft.txt").write_text("draft\n", encoding="utf-8")
    run_git(clone, "remote", "set-url", "origin", str(tmp_path / "missing.git"))

    status = asyncio.run(refresh_status(clone))

    assert status.ok
    assert status.fetch_error
    assert status.branch == "main"
    assert status.dirty is True
    assert status.ahead is None
    assert status.behind is None
