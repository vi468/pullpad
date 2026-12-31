from __future__ import annotations

import json
import os
import tomllib
from dataclasses import dataclass
from pathlib import Path

from .fsutil import write_text_atomic


class ConfigError(Exception):
    """Ошибка в файле конфигурации."""


@dataclass(frozen=True)
class Config:
    roots: tuple[Path, ...] = ()
    repos: tuple[Path, ...] = ()
    depth: int = 1


def default_config_dir() -> Path:
    override = os.environ.get("PULLPAD_CONFIG_DIR")
    if override:
        return Path(override).expanduser()
    xdg = os.environ.get("XDG_CONFIG_HOME")
    if xdg:
        return Path(xdg).expanduser() / "pullpad"
    return Path.home() / ".config" / "pullpad"


def default_config_path() -> Path:
    return default_config_dir() / "config.toml"


def default_state_dir() -> Path:
    override = os.environ.get("PULLPAD_STATE_DIR")
    if override:
        return Path(override).expanduser()
    xdg = os.environ.get("XDG_STATE_HOME")
    if xdg:
        return Path(xdg).expanduser() / "pullpad"
    return Path.home() / ".local" / "state" / "pullpad"


def default_state_path() -> Path:
    return default_state_dir() / "state.json"


def _resolve_path(raw: str, base: Path) -> Path:
    expanded = os.path.expandvars(os.path.expanduser(raw))
    path = Path(expanded)
    if not path.is_absolute():
        path = base / path
    return path.resolve()


def load_config(path: Path) -> Config:
    """Прочитать TOML. Отсутствующий файл — это пустая конфигурация."""
    if not path.exists():
        return Config()
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigError(f"Не удалось прочитать {path}: {exc}") from exc
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"Ошибка в {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError(f"Ожидался TOML-объект в {path}")

    base = path.parent
    lists: dict[str, tuple[Path, ...]] = {}
    for key in ("roots", "repos"):
        raw_value = data.get(key, [])
        if not isinstance(raw_value, list) or not all(
            isinstance(item, str) for item in raw_value
        ):
            raise ConfigError(f"{key} в {path} должен быть списком путей в кавычках")
        lists[key] = tuple(_resolve_path(item, base) for item in raw_value)

    depth = data.get("depth", 1)
    if (
        isinstance(depth, bool)
        or not isinstance(depth, int)
        or not 0 <= depth <= 10
    ):
        raise ConfigError(f"depth в {path} должен быть целым числом от 0 до 10")

    return Config(roots=lists["roots"], repos=lists["repos"], depth=depth)


def render_config(*, roots: tuple[Path, ...], repos: tuple[Path, ...], depth: int) -> str:
    lines = [
        "# Конфигурация Pullpad.",
        "# roots — папки, в которых Pullpad ищет git-репозитории.",
        "# repos — отдельные репозитории (необязательно).",
        f"depth = {depth}",
        "",
        "roots = [",
    ]
    lines.extend(f"  {json.dumps(str(path), ensure_ascii=False)}," for path in roots)
    lines.append("]")
    lines.append("")
    lines.append("repos = [")
    lines.extend(f"  {json.dumps(str(path), ensure_ascii=False)}," for path in repos)
    lines.append("]")
    lines.append("")
    return "\n".join(lines)


def write_config(config: Config, path: Path) -> None:
    text = render_config(roots=config.roots, repos=config.repos, depth=config.depth)
    write_text_atomic(path, text)
