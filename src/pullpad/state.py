from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Iterable

from .fsutil import write_text_atomic
from .models import Repo


def load_state(path: Path) -> tuple[dict[str, float], list[str]]:
    """Вернуть ``{путь: время последнего успешного pull}`` и предупреждения."""
    warnings: list[str] = []
    if not path.exists():
        return {}, warnings
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        warnings.append(f"Не удалось прочитать состояние {path}: {exc}")
        return {}, warnings
    if not isinstance(data, dict) or not isinstance(data.get("last_pulled"), dict):
        warnings.append(f"Файл состояния {path} повреждён — начинаю с чистого листа")
        return {}, warnings

    last_pulled: dict[str, float] = {}
    raw = data["last_pulled"]
    for key, value in raw.items():
        if (
            isinstance(key, str)
            and isinstance(value, (int, float))
            and not isinstance(value, bool)
            and math.isfinite(value)
        ):
            last_pulled[key] = float(value)
    if len(last_pulled) != len(raw):
        warnings.append("В файле состояния пропущены некоторые некорректные записи")
    return last_pulled, warnings


def save_state(path: Path, last_pulled: dict[str, float]) -> None:
    payload = {
        "version": 1,
        "last_pulled": {
            key: last_pulled[key] for key in sorted(last_pulled)
        },
    }
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    write_text_atomic(path, text)


def order_repos(repos: Iterable[Repo], last_pulled: dict[str, float]) -> list[Repo]:
    """Сначала недавно обновлённые; остальные — в исходном порядке (stable sort)."""
    return sorted(
        list(repos),
        key=lambda repo: -last_pulled.get(repo.state_key, 0.0),
    )
