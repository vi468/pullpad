from __future__ import annotations

import asyncio
import time
from datetime import datetime
from pathlib import Path
from typing import Sequence

from rich.markup import escape
from rich.text import Text
from textual import events
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, VerticalScroll
from textual.css.query import NoMatches
from textual.widgets import Button, Footer, Header, Label, RichLog, Static

from .git_ops import RepoStatus, pull_ff_only, read_status, refresh_status
from .models import Repo, repo_key
from .state import order_repos, save_state

LOG_OUTPUT_LIMIT = 3000

# Яркие цвета, читаемые на тёмной теме Textual по умолчанию.
COLOR_OK = "#64D484"
COLOR_ERROR = "#FF7B93"
COLOR_WARN = "#FFBA41"
COLOR_MUTED = "#A8B3C1"
COLOR_SYNC = "#5AA9FF"


def format_time(timestamp: float) -> str:
    moment = datetime.fromtimestamp(timestamp)
    if moment.date() == datetime.now().date():
        return moment.strftime("%H:%M")
    return moment.strftime("%d.%m %H:%M")


def shorten_path(path: Path) -> str:
    home = Path.home()
    # На macOS /tmp и /private/tmp — один и тот же каталог; пробуем оба варианта.
    for base in (home, home.resolve()):
        try:
            relative = path.relative_to(base)
        except ValueError:
            continue
        return "~" if str(relative) == "." else f"~/{relative.as_posix()}"
    return str(path)


class RepoRow(Horizontal):
    """Строка таблицы: подсвечивается целиком, даже когда курсор на кнопке."""

    def on_enter(self, event: events.Enter) -> None:
        self.add_class("hovered")

    def on_leave(self, event: events.Leave) -> None:
        self.remove_class("hovered")


class PullpadApp(App[None]):
    """Панель репозиториев: одна кнопка — один безопасный pull."""

    TITLE = "Pullpad"
    SUB_TITLE = "git pull --ff-only — в один клик"

    CSS = """
    Screen {
        background: $background;
    }
    Header {
        background: $primary-background;
        color: $text;
    }
    #repo-list {
        width: 100%;
        height: 1fr;
        padding: 0 2;
        scrollbar-size-vertical: 1;
        scrollbar-gutter: stable;
    }
    #table-header {
        height: 1;
        margin: 0 3 0 2;
        padding: 0 1;
        background: $boost;
        border-left: solid $boost;
        align: left middle;
    }
    .table-heading {
        height: 1;
        color: $text-muted;
        text-style: bold;
    }
    .repo-row {
        height: 1;
        padding: 0 1;
        background: $surface;
        border-left: solid $primary;
        align: left middle;
    }
    .repo-row.even {
        background: $surface-lighten-1;
    }
    .repo-row.hovered,
    .repo-row:focus-within {
        background: $primary-background-darken-1;
        border-left: solid $accent;
    }
    .repo-name {
        width: 1fr;
        height: 1;
        padding: 0 1 0 0;
        text-wrap: nowrap;
        text-overflow: ellipsis;
    }
    .repo-meta {
        width: 24;
        height: 1;
        padding: 0 1;
        text-wrap: nowrap;
        text-overflow: ellipsis;
    }
    .repo-status {
        width: 20;
        height: 1;
        padding: 0 1;
        text-wrap: nowrap;
        text-overflow: ellipsis;
    }
    .pull-button {
        width: 8;
        min-width: 8;
        height: 1;
        padding: 0 1;
        border: none;
    }
    .header-action {
        width: 8;
        height: 1;
    }
    #log {
        height: 5;
        margin: 0 2 0 2;
        padding: 0 1;
        border: round $primary-background-lighten-2;
        background: $surface;
    }
    .empty {
        padding: 2 1;
        color: $text-muted;
    }
    """

    BINDINGS = [
        Binding("q", "quit", "Выход"),
        Binding("r", "refresh", "Обновить"),
    ]

    def __init__(
        self,
        repos: Sequence[Repo],
        *,
        state_path: Path,
        last_pulled: dict[str, float] | None = None,
        warnings: Sequence[str] = (),
        pull_timeout: float = 120.0,
    ) -> None:
        super().__init__()
        self.state_path = state_path
        self.last_pulled: dict[str, float] = dict(last_pulled or {})
        self.pull_timeout = pull_timeout
        self.repos = order_repos(repos, self.last_pulled)
        self.statuses: dict[Path, RepoStatus] = {}
        # Итог последней операции в этой сессии: путь -> (kind, текст).
        self.row_results: dict[Path, tuple[str, str]] = {}
        self.busy: set[Path] = set()
        self.warnings = list(warnings)
        self._button_to_path: dict[str, Path] = {}
        self._render_lock = asyncio.Lock()

    def compose(self) -> ComposeResult:
        yield Header(show_clock=True, icon="↓")
        yield Horizontal(
            Label("ПРОЕКТ", classes="repo-name table-heading"),
            Label("ВЕТКА / СОСТОЯНИЕ", classes="repo-meta table-heading"),
            Label("СТАТУС", classes="repo-status table-heading"),
            Label("", classes="header-action"),
            id="table-header",
        )
        yield VerticalScroll(id="repo-list")
        yield RichLog(
            id="log",
            markup=False,
            wrap=True,
            highlight=False,
            min_width=0,
            max_lines=400,
        )
        yield Footer()

    async def on_mount(self) -> None:
        self._write_log(
            "Pullpad запущен. Кликните Pull напротив репозитория.", style="bold"
        )
        for warning in self.warnings:
            self._write_log(f"⚠ {warning}", style=COLOR_WARN)
        await self._render_rows()
        self.run_worker(
            self._refresh_all(),
            group="refresh",
            exclusive=True,
            exit_on_error=False,
        )

    # ------------------------------------------------------------------ отрисовка

    async def _render_rows(self) -> None:
        async with self._render_lock:
            container = self.query_one("#repo-list", VerticalScroll)
            await container.remove_children()
            self._button_to_path.clear()
            if not self.repos:
                await container.mount(
                    Static(
                        "Репозитории не найдены.\n\n"
                        "Запустите pullpad из папки с проектами, передайте путь "
                        "аргументом или сохраните его: pullpad init ~/dev",
                        id="empty",
                        classes="empty",
                    )
                )
                return

            rows: list[Horizontal] = []
            for index, repo in enumerate(self.repos):
                key = repo.key
                button_id = f"pull-{key}"
                self._button_to_path[button_id] = repo.path
                is_busy = repo.path in self.busy
                rows.append(
                    RepoRow(
                        Label(self._name_markup(repo), classes="repo-name"),
                        Label(
                            self._meta_markup(repo),
                            id=f"meta-{key}",
                            classes="repo-meta",
                        ),
                        Label(
                            self._status_markup(repo),
                            id=f"status-{key}",
                            classes="repo-status",
                        ),
                        Button(
                            "Тяну…" if is_busy else "Pull",
                            id=button_id,
                            variant="success",
                            classes="pull-button",
                            disabled=is_busy,
                            compact=True,
                        ),
                        id=f"row-{key}",
                        classes="repo-row even" if index % 2 else "repo-row",
                    )
                )
            await container.mount_all(rows)

    def _name_markup(self, repo: Repo) -> str:
        return (
            f"[bold]{escape(repo.name)}[/]  "
            f"[{COLOR_MUTED}]{escape(shorten_path(repo.path))}[/]"
        )

    def _meta_markup(self, repo: Repo) -> str:
        status = self.statuses.get(repo.path)
        if status is None:
            return f"[{COLOR_MUTED}]статус…[/]"
        if status.error:
            return f"[{COLOR_ERROR}]нет статуса[/]"
        branch = status.branch or "?"
        if branch == "(detached)":
            branch = "detached"
        parts = [escape(branch)]
        if status.dirty:
            parts.append(f"[{COLOR_WARN}]● правки[/]")
        else:
            parts.append(f"[{COLOR_OK}]● чисто[/]")
        if status.ahead is not None and status.behind is not None:
            if status.ahead or status.behind:
                sync: list[str] = []
                if status.ahead:
                    sync.append(f"↑{status.ahead}")
                if status.behind:
                    sync.append(f"↓{status.behind}")
                parts.append(f"[{COLOR_SYNC}]" + " ".join(sync) + "[/]")
        return "  ".join(parts)

    def _status_markup(self, repo: Repo) -> str:
        if repo.path in self.busy:
            return f"[{COLOR_WARN}]тяну…[/]"
        result = self.row_results.get(repo.path)
        if result is not None and result[0] != "ok":
            return f"[{COLOR_ERROR}]{escape(result[1])}[/]"
        status = self.statuses.get(repo.path)
        if status is not None and status.error:
            return f"[{COLOR_ERROR}]ошибка статуса[/]"
        if status is not None and status.fetch_error:
            return f"[{COLOR_WARN}]нет проверки[/]"
        if status is not None and status.behind:
            return f"[{COLOR_SYNC}]есть обновления ↓{status.behind}[/]"
        if result is not None:
            return f"[{COLOR_OK}]{escape(result[1])}[/]"
        timestamp = self.last_pulled.get(repo.state_key)
        if timestamp is not None:
            return f"[{COLOR_MUTED}]обновлён {format_time(timestamp)}[/]"
        if status is None:
            return f"[{COLOR_MUTED}]проверяю…[/]"
        if status.ahead is None or status.behind is None:
            return f"[{COLOR_MUTED}]нет upstream[/]"
        return f"[{COLOR_MUTED}]актуально[/]"

    def _show_busy(self, path: Path, busy: bool) -> None:
        key = repo_key(path)
        try:
            button = self.query_one(f"#pull-{key}", Button)
            status = self.query_one(f"#status-{key}", Label)
        except NoMatches:
            return
        button.disabled = busy
        button.label = "Тяну…" if busy else "Pull"
        if busy:
            status.update(f"[{COLOR_WARN}]тяну…[/]")

    # ------------------------------------------------------------------ лог

    def _write_log(self, message: str, *, style: str = "", output: str = "") -> None:
        try:
            log = self.query_one("#log", RichLog)
        except NoMatches:
            return
        log.write(Text(message, style=style))
        if output:
            text = output.strip()
            if len(text) > LOG_OUTPUT_LIMIT:
                text = (
                    text[:LOG_OUTPUT_LIMIT].rstrip()
                    + f"\n… вывод обрезан (всего {len(text)} символов)"
                )
            log.write(Text(text, style="dim"))

    # ------------------------------------------------------------------ действия

    def on_button_pressed(self, event: Button.Pressed) -> None:
        path = self._button_to_path.get(event.button.id or "")
        if path is None:
            return
        event.stop()
        if path in self.busy:
            return
        self.busy.add(path)
        self.row_results.pop(path, None)
        self._show_busy(path, True)
        self.run_worker(
            self._pull_one(path),
            group="pull",
            exclusive=False,
            exit_on_error=False,
        )

    def action_refresh(self) -> None:
        self.run_worker(
            self._refresh_all(),
            group="refresh",
            exclusive=True,
            exit_on_error=False,
        )

    async def _refresh_all(self) -> None:
        if not self.repos:
            return
        results = await asyncio.gather(
            *(
                read_status(repo.path)
                if repo.path in self.busy
                else refresh_status(repo.path)
                for repo in self.repos
            ),
            return_exceptions=True,
        )
        for repo, result in zip(self.repos, results):
            if isinstance(result, BaseException):
                result = RepoStatus(error=str(result))
            self.statuses[repo.path] = result
            if result.error:
                self._write_log(
                    f"⚠ {repo.name}: статус недоступен — {result.error}",
                    style=COLOR_WARN,
                )
            elif result.fetch_error:
                self._write_log(
                    f"⚠ {repo.name}: обновления не проверены — {result.fetch_error}",
                    style=COLOR_WARN,
                )
        await self._render_rows()

    async def _pull_one(self, path: Path) -> None:
        repo = next((item for item in self.repos if item.path == path), None)
        name = repo.name if repo is not None else path.name
        try:
            outcome = await pull_ff_only(path, timeout=self.pull_timeout)
            if outcome.ok:
                now = time.time()
                self.last_pulled[str(path)] = now
                self.row_results[path] = (
                    "ok",
                    f"{outcome.summary} {format_time(now)}",
                )
                self.repos = order_repos(self.repos, self.last_pulled)
                self._write_log(
                    f"✓ {name}: {outcome.summary}",
                    style=f"bold {COLOR_OK}",
                    output=outcome.output or "git не вывел сообщений.",
                )
                state_error = self._persist_state()
                if state_error:
                    self._write_log(
                        f"⚠ не удалось сохранить состояние: {state_error}",
                        style=COLOR_WARN,
                    )
                self.notify(
                    f"{name}: {outcome.summary}",
                    title="Pullpad",
                    timeout=2,
                )
            else:
                self.row_results[path] = ("error", "ошибка — см. лог")
                self._write_log(
                    f"✗ {name}: {outcome.summary}",
                    style=f"bold {COLOR_ERROR}",
                    output=outcome.output or "git не вывел сообщений.",
                )
                self.notify(
                    f"{name}: {outcome.summary}",
                    title="Pullpad",
                    severity="error",
                    timeout=5,
                )
            self.statuses[path] = await read_status(path)
        except Exception as exc:  # noqa: BLE001 — граница UI не должна падать
            self.row_results[path] = ("error", "ошибка — см. лог")
            self._write_log(
                f"✗ {name}: непредвиденная ошибка — {exc}",
                style=f"bold {COLOR_ERROR}",
            )
            self.notify(
                f"{name}: непредвиденная ошибка",
                title="Pullpad",
                severity="error",
                timeout=5,
            )
        finally:
            self.busy.discard(path)
            await self._render_rows()

    def _persist_state(self) -> str | None:
        try:
            save_state(self.state_path, self.last_pulled)
        except OSError as exc:
            return str(exc)
        return None
