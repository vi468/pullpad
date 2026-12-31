from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable

from .models import Repo

# Каталоги, в которые незачем заходить при поиске репозиториев.
SKIP_DIRS = frozenset(
    {
        "node_modules",
        "vendor",
        ".venv",
        "venv",
        "env",
        "__pycache__",
        ".git",
        "dist",
        "build",
        "target",
        ".tox",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        ".idea",
        ".next",
        ".turbo",
    }
)


@dataclass
class Discovery:
    repos: list[Repo] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def is_git_repo(path: Path) -> bool:
    """Обычный репозиторий или worktree (.git — файл) — оба подходят."""
    try:
        return (path / ".git").exists()
    except OSError:
        return False


def _unique_names(paths: list[Path]) -> dict[Path, str]:
    """Имя папки, а при совпадении — столько родительских частей, сколько нужно."""
    counts = Counter(path.name for path in paths)
    names: dict[Path, str] = {}
    for path in paths:
        if counts[path.name] == 1:
            names[path] = path.name
            continue
        parts = path.parts
        candidate = path.name
        for length in range(2, len(parts) + 1):
            candidate = "/".join(parts[-length:])
            others = [
                "/".join(other.parts[-length:])
                for other in paths
                if other != path
            ]
            if candidate not in others:
                break
        names[path] = candidate
    return names


def discover_repos(
    *,
    roots: Iterable[Path] = (),
    repos: Iterable[Path] = (),
    depth: int = 1,
) -> Discovery:
    """Найти репозитории.

    ``repos`` — явные пути. ``roots`` — папки для сканирования: сама папка,
    если она репозиторий, и вложенные каталоги до ``depth`` уровней.
    В найденный репозиторий дальше не спускаемся.
    """
    result = Discovery()
    found: list[Path] = []
    seen_repos: set[Path] = set()

    def add_repo(directory: Path) -> None:
        try:
            resolved = directory.resolve()
        except OSError:
            resolved = directory.absolute()
        if resolved not in seen_repos:
            seen_repos.add(resolved)
            found.append(resolved)

    for raw in repos:
        path = Path(raw).expanduser()
        try:
            exists = path.exists()
        except OSError:
            exists = False
        if not exists:
            result.warnings.append(f"Репозиторий не найден: {path}")
            continue
        if not path.is_dir():
            result.warnings.append(f"Не папка: {path}")
            continue
        if not is_git_repo(path):
            result.warnings.append(f"Не git-репозиторий: {path}")
            continue
        add_repo(path)

    visited: set[Path] = set()

    def walk(directory: Path, remaining: int) -> None:
        try:
            resolved = directory.resolve()
        except OSError:
            resolved = directory.absolute()
        if resolved in visited:
            return
        visited.add(resolved)

        if is_git_repo(directory):
            add_repo(directory)
            return
        if remaining <= 0:
            return
        try:
            children = sorted(directory.iterdir(), key=lambda item: item.name.lower())
        except OSError as exc:
            result.warnings.append(
                f"Не удалось прочитать папку {directory}: {exc.strerror or exc}"
            )
            return
        for child in children:
            if child.name.startswith(".") or child.name in SKIP_DIRS:
                continue
            try:
                is_dir = child.is_dir()
            except OSError:
                continue
            if is_dir:
                walk(child, remaining - 1)

    for raw in roots:
        path = Path(raw).expanduser()
        try:
            exists = path.exists()
        except OSError:
            exists = False
        if not exists:
            result.warnings.append(f"Папка не найдена: {path}")
            continue
        if not path.is_dir():
            result.warnings.append(f"Не папка: {path}")
            continue
        walk(path, depth)

    names = _unique_names(found)
    result.repos = [Repo(path=path, name=names[path]) for path in found]
    return result
