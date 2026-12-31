from __future__ import annotations

import asyncio
import hmac
import json
import secrets
import sys
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Sequence
from urllib.parse import urlsplit

from .git_ops import (
    PullOutcome,
    RepoStatus,
    pull_ff_only,
    read_status,
    refresh_status,
)
from .models import Repo
from .state import order_repos, save_state

DEFAULT_PORT = 8765
LOG_OUTPUT_LIMIT = 3000
MAX_BODY_BYTES = 4096

HTML_CSP = (
    "default-src 'none'; "
    "style-src 'unsafe-inline'; "
    "script-src 'unsafe-inline'; "
    "connect-src 'self'; "
    "img-src 'self' data:; "
    "base-uri 'none'; "
    "form-action 'none'; "
    "frame-ancestors 'none'"
)


class UnknownRepo(Exception):
    """В запросе пришёл id, которого нет в списке Pullpad."""


class RepoBusy(Exception):
    """Этот репозиторий уже обновляется другим запросом."""


def _trim_output(output: str) -> str:
    text = output.strip()
    if len(text) > LOG_OUTPUT_LIMIT:
        text = (
            text[:LOG_OUTPUT_LIMIT].rstrip()
            + f"\n… вывод обрезан (всего {len(text)} символов)"
        )
    return text


async def _read_all_statuses(
    repos: Sequence[Repo], busy: set[str], *, fetch: bool
) -> dict[Path, RepoStatus]:
    tasks = []
    for repo in repos:
        if fetch and repo.key not in busy:
            tasks.append(refresh_status(repo.path))
        else:
            # Занятой репозиторий не дёргаем лишним fetch; после Pull он уже не нужен.
            tasks.append(read_status(repo.path))
    results = await asyncio.gather(
        *tasks, return_exceptions=True
    )
    statuses: dict[Path, RepoStatus] = {}
    for repo, result in zip(repos, results):
        if isinstance(result, BaseException):
            result = RepoStatus(error=str(result))
        statuses[repo.path] = result
    return statuses


class WebState:
    """Общее состояние веб-версии: список репо, результаты и занятость."""

    def __init__(
        self,
        repos: Sequence[Repo],
        *,
        state_path: Path,
        last_pulled: dict[str, float] | None = None,
        warnings: Sequence[str] = (),
        pull_timeout: float = 120.0,
    ) -> None:
        self._lock = threading.Lock()
        self._repos = order_repos(repos, last_pulled or {})
        self._state_path = state_path
        self._last_pulled = dict(last_pulled or {})
        self._warnings = list(warnings)
        self._pull_timeout = pull_timeout
        self._busy: set[str] = set()
        self._results: dict[str, dict[str, Any]] = {}

    def snapshot(self, *, fetch: bool = True) -> dict[str, Any]:
        with self._lock:
            repos = list(self._repos)
            last_pulled = dict(self._last_pulled)
            busy = set(self._busy)
            results = {key: dict(value) for key, value in self._results.items()}
            warnings = list(self._warnings)

        statuses = asyncio.run(_read_all_statuses(repos, busy, fetch=fetch))
        items: list[dict[str, Any]] = []
        for repo in repos:
            status = statuses.get(repo.path) or RepoStatus(error="статус недоступен")
            items.append(
                {
                    "id": repo.key,
                    "name": repo.name,
                    "path": str(repo.path),
                    "status": {
                        "branch": status.branch,
                        "dirty": status.dirty,
                        "ahead": status.ahead,
                        "behind": status.behind,
                        "error": status.error,
                        "fetch_error": status.fetch_error,
                    },
                    "busy": repo.key in busy,
                    "last_pulled": last_pulled.get(repo.state_key),
                    "result": results.get(repo.key),
                }
            )
        return {"home": str(Path.home()), "repos": items, "warnings": warnings}

    def pull(self, repo_id: str) -> dict[str, Any]:
        with self._lock:
            repo = next((item for item in self._repos if item.key == repo_id), None)
            if repo is None:
                raise UnknownRepo(repo_id)
            if repo_id in self._busy:
                raise RepoBusy(repo_id)
            self._busy.add(repo_id)

        try:
            try:
                outcome = asyncio.run(
                    pull_ff_only(repo.path, timeout=self._pull_timeout)
                )
            except Exception as exc:  # noqa: BLE001 — сервер не должен падать
                outcome = PullOutcome(
                    ok=False,
                    changed=False,
                    summary=f"непредвиденная ошибка — {exc}",
                    output="",
                )

            timestamp = time.time()
            state_error: str | None = None
            if outcome.ok:
                with self._lock:
                    self._last_pulled[repo.state_key] = timestamp
                    self._repos = order_repos(self._repos, self._last_pulled)
                    try:
                        save_state(self._state_path, self._last_pulled)
                    except OSError as exc:
                        state_error = str(exc)

            result = {
                "ok": outcome.ok,
                "changed": outcome.changed,
                "summary": outcome.summary,
                "output": _trim_output(outcome.output),
                "time": timestamp,
            }
            with self._lock:
                self._results[repo_id] = result
        finally:
            with self._lock:
                self._busy.discard(repo_id)

        # Только что сделанный pull уже сходил в сеть; остальные репозитории
        # не перепроверяем, чтобы не устраивать лишний шторм fetch'ей.
        return {
            "result": result,
            "state": self.snapshot(fetch=False),
            "state_error": state_error,
        }


class PullpadHTTPServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(
        self,
        address: tuple[str, int],
        *,
        html: bytes,
        state: WebState,
        token: str,
    ) -> None:
        super().__init__(address, _Handler)
        self.html = html
        self.state = state
        self.token = token
        self.token_bytes = token.encode("utf-8")


class _Handler(BaseHTTPRequestHandler):
    server_version = "Pullpad"
    sys_version = ""

    server: PullpadHTTPServer

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        """Тихий access-лог: в терминале только ссылка и предупреждения."""

    # ------------------------------------------------------------------ маршруты

    def do_GET(self) -> None:  # noqa: N802 — имя диктует http.server
        self._handle("GET")

    def do_POST(self) -> None:  # noqa: N802
        self._handle("POST")

    def _handle(self, method: str) -> None:
        try:
            if not self._host_ok():
                self._json(403, {"error": "недопустимый Host"})
                return
            path = urlsplit(self.path).path

            if path == "/":
                if method != "GET":
                    self._method_not_allowed("GET")
                    return
                self._send(
                    200,
                    self.server.html,
                    "text/html; charset=utf-8",
                    headers={
                        "Content-Security-Policy": HTML_CSP,
                        "X-Frame-Options": "DENY",
                    },
                )
                return
            if path == "/favicon.ico":
                self._send(204, b"", "image/x-icon")
                return
            if path == "/api/state":
                if method != "GET":
                    self._method_not_allowed("GET")
                    return
                if not self._authorized():
                    self._json(401, {"error": "нужен токен"})
                    return
                self._json(200, self.server.state.snapshot())
                return
            if path == "/api/pull":
                if method != "POST":
                    self._method_not_allowed("POST")
                    return
                self._pull()
                return
            self._json(404, {"error": "не найдено"})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:  # noqa: BLE001 — последний рубеж HTTP-обработчика
            traceback.print_exc()
            try:
                self._json(500, {"error": "внутренняя ошибка сервера"})
            except OSError:
                pass

    def _pull(self) -> None:
        if not self._origin_ok():
            self._json(403, {"error": "запрос с чужого Origin"})
            return
        if not self._authorized():
            self._json(401, {"error": "нужен токен"})
            return

        content_type = (
            self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
        )
        if content_type != "application/json":
            self._json(415, {"error": "ожидается application/json"})
            return
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            length = -1
        if length > MAX_BODY_BYTES:
            self._json(413, {"error": "слишком большое тело запроса"})
            return
        if length < 0:
            self._json(400, {"error": "некорректная длина тела запроса"})
            return
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._json(400, {"error": "некорректный JSON"})
            return

        repo_id = payload.get("id") if isinstance(payload, dict) else None
        if not isinstance(repo_id, str) or not repo_id:
            self._json(400, {"error": "нужно поле id"})
            return

        try:
            result = self.server.state.pull(repo_id)
        except UnknownRepo:
            self._json(404, {"error": "неизвестный репозиторий"})
        except RepoBusy:
            self._json(409, {"error": "этот репозиторий уже обновляется"})
        else:
            self._json(200, result)

    # ------------------------------------------------------------------ проверки

    def _host_ok(self) -> bool:
        host = self.headers.get("Host", "").strip().lower()
        if not host:
            return False
        hostname = host.split(":", 1)[0]
        return hostname in ("127.0.0.1", "localhost")

    def _origin_ok(self) -> bool:
        origin = self.headers.get("Origin")
        if origin is None:
            # Не браузер (curl и т. п.): токен всё равно обязателен.
            return True
        port = self.server.server_address[1]
        return origin in (
            f"http://127.0.0.1:{port}",
            f"http://localhost:{port}",
        )

    def _authorized(self) -> bool:
        header = self.headers.get("Authorization", "")
        scheme, separator, value = header.partition(" ")
        if not separator or scheme.lower() != "bearer":
            return False
        provided = value.strip().encode("utf-8", "replace")
        return hmac.compare_digest(provided, self.server.token_bytes)

    # ------------------------------------------------------------------ ответы

    def _send(
        self,
        code: int,
        body: bytes,
        content_type: str,
        *,
        headers: dict[str, str] | None = None,
    ) -> None:
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _json(
        self,
        code: int,
        payload: dict[str, Any],
        *,
        headers: dict[str, str] | None = None,
    ) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send(code, body, "application/json; charset=utf-8", headers=headers)

    def _method_not_allowed(self, allow: str) -> None:
        self._json(405, {"error": "метод не поддерживается"}, headers={"Allow": allow})


def default_webui_path() -> Path:
    return Path(__file__).with_name("webui.html")


def create_server(
    repos: Sequence[Repo],
    *,
    state_path: Path,
    last_pulled: dict[str, float] | None = None,
    warnings: Sequence[str] = (),
    port: int = DEFAULT_PORT,
    pull_timeout: float = 120.0,
    token: str | None = None,
) -> PullpadHTTPServer:
    html = default_webui_path().read_bytes()
    state = WebState(
        repos,
        state_path=state_path,
        last_pulled=last_pulled,
        warnings=warnings,
        pull_timeout=pull_timeout,
    )
    return PullpadHTTPServer(
        ("127.0.0.1", port),
        html=html,
        state=state,
        token=token or secrets.token_urlsafe(32),
    )


def serve(
    repos: Sequence[Repo],
    *,
    state_path: Path,
    last_pulled: dict[str, float] | None = None,
    warnings: Sequence[str] = (),
    port: int = DEFAULT_PORT,
    pull_timeout: float = 120.0,
) -> int:
    for warning in warnings:
        print(f"  ⚠ {warning}", file=sys.stderr)
    try:
        server = create_server(
            repos,
            state_path=state_path,
            last_pulled=last_pulled,
            warnings=warnings,
            port=port,
            pull_timeout=pull_timeout,
        )
    except OSError as exc:
        print(
            f"Pullpad web: не удалось занять порт {port}: {exc}\n"
            "Попробуйте другой порт: pullpad web --port 8766",
            file=sys.stderr,
        )
        return 2

    actual_port = server.server_address[1]
    print(f"Pullpad web: http://127.0.0.1:{actual_port}/#{server.token}")
    print("Только этот компьютер. Ctrl+C — остановить.")
    sys.stdout.flush()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nPullpad web: остановлен.")
    finally:
        server.server_close()
    return 0
