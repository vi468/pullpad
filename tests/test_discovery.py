from __future__ import annotations

from pathlib import Path

from pullpad.discovery import discover_repos


def fake_repo(path: Path) -> Path:
    (path / ".git").mkdir(parents=True)
    return path.resolve()


def test_depth_limits_scanning_and_skips_noise(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    alpha = fake_repo(root / "alpha")
    beta = fake_repo(root / "group" / "beta")
    gamma = fake_repo(root / "group" / "deep" / "gamma")
    fake_repo(root / ".hidden")
    fake_repo(root / "node_modules" / "package")
    # В найденный репозиторий дальше не спускаемся.
    fake_repo(root / "alpha" / "nested")

    depth_one = discover_repos(roots=[root], depth=1)
    assert [repo.path for repo in depth_one.repos] == [alpha]

    depth_two = discover_repos(roots=[root], depth=2)
    assert {repo.path for repo in depth_two.repos} == {alpha, beta}

    depth_three = discover_repos(roots=[root], depth=3)
    assert {repo.path for repo in depth_three.repos} == {alpha, beta, gamma}


def test_root_that_is_a_repo_is_included_but_not_descended(tmp_path: Path) -> None:
    root_repo = fake_repo(tmp_path / "solo")
    fake_repo(root_repo / "nested")
    result = discover_repos(roots=[root_repo], depth=5)
    assert [repo.path for repo in result.repos] == [root_repo]


def test_explicit_repos_and_duplicates(tmp_path: Path) -> None:
    first = fake_repo(tmp_path / "one" / "same")
    second = fake_repo(tmp_path / "two" / "same")
    result = discover_repos(
        roots=[tmp_path / "one", tmp_path / "two"],
        repos=[first],
        depth=1,
    )
    assert [repo.path for repo in result.repos] == [first, second]
    assert {repo.name for repo in result.repos} == {"one/same", "two/same"}


def test_bad_paths_produce_warnings_instead_of_crashing(tmp_path: Path) -> None:
    not_a_repo = tmp_path / "plain"
    not_a_repo.mkdir()
    result = discover_repos(
        roots=[tmp_path / "missing"],
        repos=[tmp_path / "nope", not_a_repo],
    )
    assert result.repos == []
    assert any("Папка не найдена" in warning for warning in result.warnings)
    assert any("Репозиторий не найден" in warning for warning in result.warnings)
    assert any("Не git-репозиторий" in warning for warning in result.warnings)


def test_default_depth_finds_direct_children(tmp_path: Path) -> None:
    root = tmp_path / "projects"
    child = fake_repo(root / "child")
    result = discover_repos(roots=[root])
    assert [repo.path for repo in result.repos] == [child]
