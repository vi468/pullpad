from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from pathlib import Path


def repo_key(path: Path) -> str:
    """Короткий стабильный ключ для DOM-id и словарей."""
    return hashlib.sha1(os.fsencode(str(path))).hexdigest()[:12]


@dataclass(frozen=True, slots=True)
class Repo:
    path: Path
    name: str

    @property
    def key(self) -> str:
        return repo_key(self.path)

    @property
    def state_key(self) -> str:
        return str(self.path)
