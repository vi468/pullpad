from __future__ import annotations

import asyncio
import os
from contextlib import suppress
from dataclasses import dataclass, replace
from pathlib import Path

DEFAULT_STATUS_TIMEOUT = 15.0
DEFAULT_FETCH_TIMEOUT = 20.0
DEFAULT_PULL_TIMEOUT = 120.0
TIMEOUT_CODE = 124


@dataclass(frozen=True, slots=True)
class RepoStatus:
    branch: str | None = None
    dirty: bool = False
    ahead: int | None = None
    behind: int | None = None
    error: str | None = None
    fetch_error: str | None = None

    @property
    def ok(self) -> bool:
        return self.error is None


@dataclass(frozen=True, slots=True)
class PullOutcome:
    ok: bool
    changed: bool
    summary: str
    output: str


def _git_env() -> dict[str, str]:
    env = os.environ.copy()
    env["LC_ALL"] = "C"
    env["LANG"] = "C"
    # Если нет сохранённых credentials, git не должен «зависать» на вопросе в TUI.
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def _first_line(text: str) -> str:
    for line in text.splitlines():
        line = line.strip()
        if line:
            return line
    return ""


def _clean(text: str) -> str:
    return text.strip()


async def _run_git(
    path: Path, *args: str, timeout: float
) -> tuple[int, str, str]:
    try:
        proc = await asyncio.create_subprocess_exec(
            "git",
            "-C",
            str(path),
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=_git_env(),
        )
    except FileNotFoundError:
        return 127, "", "git не найден в PATH"
    except OSError as exc:
        return 126, "", f"не удалось запустить git: {exc}"

    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        with suppress(ProcessLookupError):
            await proc.wait()
        return (
            TIMEOUT_CODE,
            "",
            f"git не ответил за {timeout:g} с — операция остановлена",
        )
    except asyncio.CancelledError:
        # Выход из TUI во время pull не должен оставлять git в фоне.
        with suppress(ProcessLookupError):
            proc.kill()
        with suppress(ProcessLookupError):
            await proc.wait()
        raise
    return (
        proc.returncode if proc.returncode is not None else -1,
        stdout.decode("utf-8", "replace"),
        stderr.decode("utf-8", "replace"),
    )


async def read_status(
    path: Path, *, timeout: float = DEFAULT_STATUS_TIMEOUT
) -> RepoStatus:
    """Локальный статус без обращения к сети (ahead/behind — по последнему fetch)."""
    code, out, err = await _run_git(
        path,
        "status",
        "--porcelain=v2",
        "--branch",
        "--untracked-files=normal",
        timeout=timeout,
    )
    if code != 0:
        message = (
            _first_line(err)
            or _first_line(out)
            or f"git status завершился с кодом {code}"
        )
        return RepoStatus(error=message)

    branch: str | None = None
    ahead: int | None = None
    behind: int | None = None
    dirty = False
    for line in out.splitlines():
        if line.startswith("# branch.head "):
            branch = line[len("# branch.head ") :].strip()
        elif line.startswith("# branch.ab "):
            parts = line.split()
            if len(parts) >= 4:
                try:
                    ahead = int(parts[2][1:])
                    behind = int(parts[3][1:])
                except (ValueError, IndexError):
                    ahead = behind = None
        elif line and not line.startswith("#"):
            dirty = True
    return RepoStatus(branch=branch, dirty=dirty, ahead=ahead, behind=behind)


async def refresh_status(
    path: Path,
    *,
    fetch_timeout: float = DEFAULT_FETCH_TIMEOUT,
    timeout: float = DEFAULT_STATUS_TIMEOUT,
) -> RepoStatus:
    """Статус после ``git fetch``: ``behind`` показывает новые коммиты на сервере.

    Сам fetch рабочее дерево не меняет — только remote-tracking ссылки.
    Если сеть или доступ не сработали, локальный статус всё равно возвращается,
    а причина лежит в ``fetch_error`` (тогда ahead/behind неизвестны — None).
    """
    code, out, err = await _run_git(path, "fetch", "--quiet", timeout=fetch_timeout)
    status = await read_status(path, timeout=timeout)
    if code == 0 or status.error is not None:
        return status
    message = (
        _first_line(err)
        or _first_line(out)
        or f"git fetch завершился с кодом {code}"
    )
    return replace(status, ahead=None, behind=None, fetch_error=message)


async def pull_ff_only(
    path: Path, *, timeout: float = DEFAULT_PULL_TIMEOUT
) -> PullOutcome:
    """``git pull --ff-only`` без интерактивного ввода и с таймаутом."""
    before_code, before_out, _ = await _run_git(
        path, "rev-parse", "--verify", "HEAD", timeout=min(timeout, 15.0)
    )
    before = before_out.strip() if before_code == 0 else None

    # Явно фиксируем стратегию: пользовательские pull.rebase=true и
    # rebase.autostash=true не должны менять поведение кнопки Pull.
    code, out, err = await _run_git(
        path,
        "pull",
        "--ff-only",
        "--no-rebase",
        "--no-autostash",
        timeout=timeout,
    )
    parts = [part for part in (_clean(out), _clean(err)) if part]
    output = "\n".join(parts)

    if code == 0:
        after_code, after_out, _ = await _run_git(
            path, "rev-parse", "--verify", "HEAD", timeout=min(timeout, 15.0)
        )
        after = after_out.strip() if after_code == 0 else None
        changed = after is not None and after != before
        summary = "обновлено" if changed else "уже актуально"
        return PullOutcome(ok=True, changed=changed, summary=summary, output=output)

    detail = (
        _first_line(err)
        or _first_line(out)
        or f"git pull завершился с кодом {code}"
    )
    return PullOutcome(ok=False, changed=False, summary=detail, output=output)
