from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import hmac
import json
import secrets
import sys
import threading
import time
import traceback
from dataclasses import dataclass
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Sequence
from urllib.parse import urlsplit

from .fsutil import write_text_atomic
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
PBKDF2_ITERATIONS = 600_000
SESSION_COOKIE = "pullpad_session"
SESSION_TTL_SECONDS = 30 * 24 * 60 * 60
FAVICON_FILES = {
    "/favicon.ico": ("favicon.ico", "image/x-icon"),
    "/favicon.png": ("favicon.png", "image/png"),
    "/favicon.svg": ("favicon.svg", "image/svg+xml"),
}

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


class CredentialsError(Exception):
    """Файл с логином и паролем не читается или не сохраняется."""


@dataclass(frozen=True)
class Credentials:
    """Сохранённые учётные данные веб-интерфейса и ключ сессий."""

    username: str
    salt: bytes
    password_hash: bytes
    iterations: int
    session_secret: bytes


def _b64encode(value: bytes) -> str:
    return base64.b64encode(value).decode("ascii")


def _b64decode(value: str) -> bytes:
    return base64.b64decode(value.encode("ascii"), validate=True)


def save_credentials(
    path: Path,
    username: str,
    password: str,
    *,
    iterations: int = PBKDF2_ITERATIONS,
) -> Credentials:
    """Сохранить логин и хеш пароля (PBKDF2-HMAC-SHA256) в файл 0600."""
    username = username.strip()
    if not username:
        raise ValueError("логин не может быть пустым")
    if not password:
        raise ValueError("пароль не может быть пустым")

    salt = secrets.token_bytes(16)
    credentials = Credentials(
        username=username,
        salt=salt,
        password_hash=hashlib.pbkdf2_hmac(
            "sha256", password.encode("utf-8"), salt, iterations
        ),
        iterations=iterations,
        session_secret=secrets.token_bytes(32),
    )
    payload = {
        "version": 1,
        "username": credentials.username,
        "iterations": credentials.iterations,
        "salt": _b64encode(credentials.salt),
        "password_hash": _b64encode(credentials.password_hash),
        "session_secret": _b64encode(credentials.session_secret),
    }
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        write_text_atomic(path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
        path.chmod(0o600)
    except OSError as exc:
        raise CredentialsError(f"не удалось сохранить {path}: {exc}") from exc
    return credentials


def load_credentials(path: Path) -> Credentials | None:
    """Прочитать учётные данные; ``None``, если файла ещё нет."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise CredentialsError(f"не удалось прочитать {path}: {exc}") from exc
    try:
        data = json.loads(text)
        if not isinstance(data, dict) or data.get("version") != 1:
            raise ValueError("неизвестный формат")
        username = data["username"]
        iterations = data["iterations"]
        if not isinstance(username, str) or not username:
            raise ValueError("пустой логин")
        if (
            isinstance(iterations, bool)
            or not isinstance(iterations, int)
            or iterations < 1000
        ):
            raise ValueError("некорректные iterations")
        credentials = Credentials(
            username=username,
            salt=_b64decode(data["salt"]),
            password_hash=_b64decode(data["password_hash"]),
            iterations=iterations,
            session_secret=_b64decode(data["session_secret"]),
        )
    except (KeyError, TypeError, ValueError, binascii.Error) as exc:
        raise CredentialsError(f"файл {path} повреждён: {exc}") from exc
    if len(credentials.password_hash) != 32 or len(credentials.session_secret) != 32:
        raise CredentialsError(f"файл {path} повреждён: неожиданная длина ключа")
    return credentials


def verify_password(credentials: Credentials, username: str, password: str) -> bool:
    """Проверить логин и пароль; хеш считается всегда, без раннего выхода."""
    candidate = hashlib.pbkdf2_hmac(
        "sha256",
        password.encode("utf-8"),
        credentials.salt,
        credentials.iterations,
    )
    name_ok = hmac.compare_digest(
        username.encode("utf-8"), credentials.username.encode("utf-8")
    )
    hash_ok = hmac.compare_digest(candidate, credentials.password_hash)
    return name_ok and hash_ok


def make_session_cookie(
    credentials: Credentials,
    *,
    ttl_seconds: int = SESSION_TTL_SECONDS,
    now: float | None = None,
) -> str:
    """Подписанная кука сессии: срок + HMAC, без серверного хранилища."""
    current = time.time() if now is None else now
    expires = int(current + ttl_seconds)
    message = f"{credentials.username}\0{expires}".encode("utf-8")
    signature = hmac.new(
        credentials.session_secret, message, hashlib.sha256
    ).hexdigest()
    return f"{expires}.{signature}"


def session_is_valid(
    credentials: Credentials, value: str, *, now: float | None = None
) -> bool:
    try:
        expires_text, signature = value.split(".", 1)
        expires = int(expires_text)
    except (ValueError, AttributeError):
        return False
    current = time.time() if now is None else now
    if expires < current:
        return False
    message = f"{credentials.username}\0{expires}".encode("utf-8")
    expected = hmac.new(
        credentials.session_secret, message, hashlib.sha256
    ).hexdigest()
    return hmac.compare_digest(
        signature.encode("utf-8", "replace"), expected.encode("utf-8")
    )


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
        credentials: Credentials,
    ) -> None:
        super().__init__(address, _Handler)
        self.html = html
        self.state = state
        self.credentials = credentials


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
            favicon = FAVICON_FILES.get(path)
            if favicon is not None:
                if method != "GET":
                    self._method_not_allowed("GET")
                    return
                filename, content_type = favicon
                try:
                    data = Path(__file__).with_name(filename).read_bytes()
                except OSError:
                    self._json(404, {"error": "не найдено"})
                    return
                self._send(200, data, content_type)
                return
            if path == "/api/state":
                if method != "GET":
                    self._method_not_allowed("GET")
                    return
                if not self._authorized():
                    self._json(401, {"error": "нужен вход"})
                    return
                self._json(200, self.server.state.snapshot())
                return
            if path == "/api/pull":
                if method != "POST":
                    self._method_not_allowed("POST")
                    return
                self._pull()
                return
            if path == "/api/login":
                if method != "POST":
                    self._method_not_allowed("POST")
                    return
                self._login()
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
            self._json(401, {"error": "нужен вход"})
            return
        payload = self._read_json_body()
        if payload is None:
            return
        repo_id = payload.get("id")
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

    def _login(self) -> None:
        if not self._origin_ok():
            self._json(403, {"error": "запрос с чужого Origin"})
            return
        payload = self._read_json_body()
        if payload is None:
            return
        username = payload.get("username")
        password = payload.get("password")
        if (
            not isinstance(username, str)
            or not isinstance(password, str)
            or not username
            or not password
        ):
            self._json(400, {"error": "нужны логин и пароль"})
            return
        if not verify_password(self.server.credentials, username, password):
            # Небольшая пауза против перебора; ошибка не говорит, что именно не так.
            time.sleep(0.5)
            self._json(401, {"error": "неверный логин или пароль"})
            return
        value = make_session_cookie(self.server.credentials)
        cookie = (
            f"{SESSION_COOKIE}={value}; HttpOnly; SameSite=Strict; Path=/; "
            f"Max-Age={SESSION_TTL_SECONDS}"
        )
        self._json(
            200,
            {"ok": True, "username": self.server.credentials.username},
            headers={"Set-Cookie": cookie},
        )

    def _read_json_body(self) -> dict[str, Any] | None:
        content_type = (
            self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
        )
        if content_type != "application/json":
            self._json(415, {"error": "ожидается application/json"})
            return None
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            length = -1
        if length > MAX_BODY_BYTES:
            self._json(413, {"error": "слишком большое тело запроса"})
            return None
        if length < 0:
            self._json(400, {"error": "некорректная длина тела запроса"})
            return None
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._json(400, {"error": "некорректный JSON"})
            return None
        if not isinstance(payload, dict):
            self._json(400, {"error": "ожидался JSON-объект"})
            return None
        return payload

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
            # Не браузер (curl и т. п.): сессионная кука всё равно обязательна.
            return True
        port = self.server.server_address[1]
        return origin in (
            f"http://127.0.0.1:{port}",
            f"http://localhost:{port}",
        )

    def _session_value(self) -> str | None:
        raw = self.headers.get("Cookie", "")
        if not raw:
            return None
        jar = SimpleCookie()
        try:
            jar.load(raw)
        except CookieError:
            return None
        morsel = jar.get(SESSION_COOKIE)
        return morsel.value if morsel is not None else None

    def _authorized(self) -> bool:
        value = self._session_value()
        if not value:
            return False
        return session_is_valid(self.server.credentials, value)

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
    credentials: Credentials,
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
        credentials=credentials,
    )


def serve(
    repos: Sequence[Repo],
    *,
    state_path: Path,
    last_pulled: dict[str, float] | None = None,
    warnings: Sequence[str] = (),
    port: int = DEFAULT_PORT,
    pull_timeout: float = 120.0,
    credentials: Credentials,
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
            credentials=credentials,
        )
    except OSError as exc:
        print(
            f"Pullpad web: не удалось занять порт {port}: {exc}\n"
            "Попробуйте другой порт: pullpad web --port 8766",
            file=sys.stderr,
        )
        return 2

    actual_port = server.server_address[1]
    print(f"Pullpad web: http://127.0.0.1:{actual_port}/")
    print(
        f"Вход: логин {credentials.username}, пароль — тот, что задан при первом запуске. "
        "Только этот компьютер. Ctrl+C — остановить."
    )
    sys.stdout.flush()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nPullpad web: остановлен.")
    finally:
        server.server_close()
    return 0
