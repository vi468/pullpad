from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass
from pathlib import Path

import pytest

TEST_GIT_ENV = {
    "GIT_AUTHOR_NAME": "Pullpad Test",
    "GIT_AUTHOR_EMAIL": "pullpad@example.test",
    "GIT_COMMITTER_NAME": "Pullpad Test",
    "GIT_COMMITTER_EMAIL": "pullpad@example.test",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_TERMINAL_PROMPT": "0",
}


def run_git(cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env.update(TEST_GIT_ENV)
    result = subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    if check and result.returncode != 0:
        raise AssertionError(
            f"git {' '.join(args)} failed with {result.returncode}\n"
            f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
        )
    return result


def init_repo(path: Path, *, initial_commit: bool = True) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    run_git(path, "init", "-b", "main")
    run_git(path, "config", "user.name", "Pullpad Test")
    run_git(path, "config", "user.email", "pullpad@example.test")
    if initial_commit:
        (path / "README.md").write_text("initial\n", encoding="utf-8")
        run_git(path, "add", "README.md")
        run_git(path, "commit", "-m", "initial")
    return path


def commit_file(repo: Path, name: str, content: str, message: str | None = None) -> None:
    (repo / name).write_text(content, encoding="utf-8")
    run_git(repo, "add", name)
    run_git(repo, "commit", "-m", message or f"add {name}")


@dataclass
class RemoteSetup:
    origin: Path
    seed: Path
    clone: Path


@pytest.fixture
def remote_pair(tmp_path: Path) -> RemoteSetup:
    """Bare origin + seed (автор изменений) + clone (куда тянем)."""
    origin = tmp_path / "origin.git"
    origin.mkdir()
    run_git(origin, "init", "--bare", "--initial-branch=main")

    seed = init_repo(tmp_path / "seed")
    run_git(seed, "remote", "add", "origin", str(origin))
    run_git(seed, "push", "-u", "origin", "main")

    clone = tmp_path / "clone"
    run_git(tmp_path, "clone", str(origin), str(clone))
    run_git(clone, "config", "user.name", "Pullpad Test")
    run_git(clone, "config", "user.email", "pullpad@example.test")
    return RemoteSetup(origin=origin, seed=seed, clone=clone)
