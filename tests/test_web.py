from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from pullpad.models import Repo
from pullpad.state import load_state
from pullpad.web import (
    CredentialsError,
    PBKDF2_ITERATIONS,
    create_server,
    load_credentials,
    make_session_cookie,
    save_credentials,
    verify_password,
)

from conftest import RemoteSetup, commit_file, run_git

TEST_USER = "tester"
TEST_PASSWORD = "correct horse battery staple"
TEST_ITERATIONS = 1000  # чтобы тесты не ждали 600 000 итераций PBKDF2


def request(
    server,
    method: str,
    path: str,
    *,
    cookie: str | None = None,
    body: Any = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, Any, bytes]:
    url = f"http://127.0.0.1:{server.server_address[1]}{path}"
    hdrs = dict(headers or {})
    data: bytes | None = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")
    if cookie is not None:
        hdrs["Cookie"] = cookie
    req = urllib.request.Request(url, data=data, method=method, headers=hdrs)
    try:
        with urllib.request.urlopen(req, timeout=20) as response:
            return response.status, response.headers, response.read()
    except urllib.error.HTTPError as error:
        return error.code, error.headers, error.read()


@pytest.fixture
def start_web(tmp_path: Path):
    servers: list[tuple[Any, threading.Thread]] = []
    auth_path = tmp_path / "web-auth.json"
    credentials = save_credentials(
        auth_path, TEST_USER, TEST_PASSWORD, iterations=TEST_ITERATIONS
    )

    def start(
        repos: list[Repo],
        *,
        last_pulled: dict[str, float] | None = None,
    ) -> tuple[Any, Path]:
        state_path = tmp_path / f"state-{len(servers)}.json"
        server = create_server(
            repos,
            state_path=state_path,
            last_pulled=last_pulled,
            port=0,
            credentials=credentials,
        )
        thread = threading.Thread(
            target=server.serve_forever,
            kwargs={"poll_interval": 0.05},
            daemon=True,
        )
        thread.start()
        servers.append((server, thread))
        return server, state_path

    yield start

    for server, thread in servers:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def repo_for(path: Path, name: str = "clone") -> Repo:
    return Repo(path, name)


def login(server, username: str = TEST_USER, password: str = TEST_PASSWORD) -> str:
    """Войти и вернуть готовый заголовок Cookie для следующих запросов."""
    status, headers, body = request(
        server,
        "POST",
        "/api/login",
        body={"username": username, "password": password},
    )
    assert status == 200, body
    set_cookie = headers.get("Set-Cookie", "")
    assert "pullpad_session=" in set_cookie
    return set_cookie.split(";", 1)[0]


def test_page_is_served_without_login_and_has_login_form(
    remote_pair: RemoteSetup, start_web
) -> None:
    server, _ = start_web([repo_for(remote_pair.clone)])

    status, headers, body = request(server, "GET", "/")

    assert status == 200
    assert headers.get_content_type() == "text/html"
    html = body.decode("utf-8")
    assert "<title>Pullpad</title>" in html
    assert 'id="login-form"' in html
    assert 'id="login-password"' in html
    assert "/api/state" in html
    csp = headers.get("Content-Security-Policy", "")
    assert "default-src 'none'" in csp
    assert "frame-ancestors 'none'" in csp
    assert headers.get("X-Content-Type-Options") == "nosniff"
    assert headers.get("Cache-Control") == "no-store"


def test_state_requires_session_and_reports_local_status(
    remote_pair: RemoteSetup, start_web
) -> None:
    clone = remote_pair.clone
    server, _ = start_web([repo_for(clone)])

    status, _, _ = request(server, "GET", "/api/state")
    assert status == 401
    status, _, _ = request(
        server, "GET", "/api/state", cookie="pullpad_session=garbage"
    )
    assert status == 401
    # Старый способ с токеном в Authorization больше не работает.
    status, _, _ = request(
        server,
        "GET",
        "/api/state",
        headers={"Authorization": "Bearer test-token"},
    )
    assert status == 401

    cookie = login(server)
    status, _, body = request(server, "GET", "/api/state", cookie=cookie)
    assert status == 200
    data = json.loads(body)
    assert data["home"] == str(Path.home())
    assert data["warnings"] == []
    assert [item["name"] for item in data["repos"]] == ["clone"]

    repo = data["repos"][0]
    assert repo["path"] == str(clone)
    assert repo["status"]["branch"] == "main"
    assert repo["status"]["dirty"] is False
    assert repo["busy"] is False
    assert repo["last_pulled"] is None
    assert repo["result"] is None

    (clone / "draft.txt").write_text("draft\n", encoding="utf-8")
    status, _, body = request(server, "GET", "/api/state", cookie=cookie)
    assert status == 200
    assert json.loads(body)["repos"][0]["status"]["dirty"] is True


def test_login_sets_strict_http_only_cookie_and_rejects_bad_input(
    remote_pair: RemoteSetup, start_web
) -> None:
    server, _ = start_web([repo_for(remote_pair.clone)])

    status, headers, body = request(
        server,
        "POST",
        "/api/login",
        body={"username": TEST_USER, "password": "wrong-password"},
    )
    assert status == 401
    assert headers.get("Set-Cookie") is None
    assert "неверный логин или пароль" in json.loads(body)["error"]

    status, _, _ = request(
        server,
        "POST",
        "/api/login",
        body={"username": "someone-else", "password": TEST_PASSWORD},
    )
    assert status == 401

    status, _, _ = request(
        server, "POST", "/api/login", body={"username": TEST_USER}
    )
    assert status == 400

    status, _, _ = request(
        server,
        "POST",
        "/api/login",
        body={"username": TEST_USER, "password": TEST_PASSWORD},
        headers={"Origin": "http://evil.example"},
    )
    assert status == 403

    status, _, _ = request(
        server,
        "POST",
        "/api/login",
        body={"username": TEST_USER, "password": TEST_PASSWORD},
        headers={"Content-Type": "text/plain"},
    )
    assert status == 415

    status, headers, body = request(
        server,
        "POST",
        "/api/login",
        body={"username": TEST_USER, "password": TEST_PASSWORD},
    )
    assert status == 200
    assert json.loads(body) == {"ok": True, "username": TEST_USER}
    set_cookie = headers.get("Set-Cookie", "")
    assert set_cookie.startswith("pullpad_session=")
    assert "HttpOnly" in set_cookie
    assert "SameSite=Strict" in set_cookie
    assert "Path=/" in set_cookie
    assert "Max-Age=2592000" in set_cookie
    assert TEST_PASSWORD not in set_cookie


def test_session_cookie_survives_restart_and_expires(
    remote_pair: RemoteSetup, tmp_path: Path, start_web
) -> None:
    repo = repo_for(remote_pair.clone)
    first, _ = start_web([repo])
    cookie = login(first)

    # «Перезапуск»: второй сервер с теми же сохранёнными кредами.
    second, _ = start_web([repo])
    status, _, _ = request(second, "GET", "/api/state", cookie=cookie)
    assert status == 200

    credentials = load_credentials(tmp_path / "web-auth.json")
    assert credentials is not None

    status, _, _ = request(second, "GET", "/api/state", cookie=cookie + "0")
    assert status == 401

    expired = "pullpad_session=" + make_session_cookie(credentials, ttl_seconds=-1)
    status, _, _ = request(second, "GET", "/api/state", cookie=expired)
    assert status == 401


def test_pull_updates_repo_moves_it_to_top_and_persists(
    remote_pair: RemoteSetup, tmp_path: Path, start_web
) -> None:
    clone_a = remote_pair.clone
    clone_b = tmp_path / "clone-b"
    run_git(tmp_path, "clone", str(remote_pair.origin), str(clone_b))

    alpha = repo_for(clone_a, "alpha")
    beta = repo_for(clone_b, "beta")
    server, state_path = start_web([alpha, beta], last_pulled={str(clone_b): 100.0})
    cookie = login(server)

    status, _, body = request(server, "GET", "/api/state", cookie=cookie)
    assert status == 200
    assert [item["name"] for item in json.loads(body)["repos"]] == ["beta", "alpha"]

    commit_file(remote_pair.seed, "note.txt", "new\n")
    run_git(remote_pair.seed, "push")

    status, _, body = request(
        server, "POST", "/api/pull", cookie=cookie, body={"id": alpha.key}
    )
    assert status == 200
    data = json.loads(body)

    result = data["result"]
    assert result["ok"] is True
    assert result["changed"] is True
    assert result["summary"] == "обновлено"
    assert isinstance(result["time"], float)
    assert isinstance(result["output"], str)
    assert data["state_error"] is None

    assert [item["name"] for item in data["state"]["repos"]] == ["alpha", "beta"]
    top = data["state"]["repos"][0]
    assert top["id"] == alpha.key
    assert top["last_pulled"] == result["time"]
    assert top["result"]["ok"] is True
    assert top["result"]["changed"] is True
    assert top["status"]["ahead"] == 0
    assert top["status"]["behind"] == 0
    assert top["status"]["dirty"] is False

    assert (clone_a / "note.txt").read_text(encoding="utf-8") == "new\n"
    assert not (clone_b / "note.txt").exists()

    saved, warnings = load_state(state_path)
    assert warnings == []
    assert saved[str(clone_a)] == result["time"]

    # Повторный Pull: успех, но без изменений.
    status, _, body = request(
        server, "POST", "/api/pull", cookie=cookie, body={"id": alpha.key}
    )
    assert status == 200
    again = json.loads(body)
    assert again["result"]["ok"] is True
    assert again["result"]["changed"] is False
    assert again["result"]["summary"] == "уже актуально"


def test_pull_rejects_bad_requests_and_foreign_origin(
    remote_pair: RemoteSetup, start_web
) -> None:
    repo = repo_for(remote_pair.clone)
    server, _ = start_web([repo])
    cookie = login(server)
    origin = f"http://127.0.0.1:{server.server_address[1]}"

    status, _, _ = request(
        server,
        "POST",
        "/api/pull",
        cookie=cookie,
        body={"id": repo.key},
        headers={"Origin": "http://evil.example"},
    )
    assert status == 403

    status, _, _ = request(server, "POST", "/api/pull", body={"id": repo.key})
    assert status == 401

    status, _, _ = request(
        server, "POST", "/api/pull", cookie=cookie, body={"id": "deadbeef"}
    )
    assert status == 404

    status, _, _ = request(server, "POST", "/api/pull", cookie=cookie, body={})
    assert status == 400

    status, _, _ = request(
        server,
        "POST",
        "/api/pull",
        cookie=cookie,
        body={"id": repo.key},
        headers={"Content-Type": "text/plain"},
    )
    assert status == 415

    status, _, _ = request(server, "GET", "/api/pull", cookie=cookie)
    assert status == 405

    status, _, _ = request(
        server, "POST", "/api/state", cookie=cookie, body={"id": repo.key}
    )
    assert status == 405

    status, _, _ = request(
        server, "GET", "/api/state", cookie=cookie, headers={"Host": "evil.example"}
    )
    assert status == 403

    # Свой Origin пропускается: запрос доходит до проверки id.
    status, _, _ = request(
        server,
        "POST",
        "/api/pull",
        cookie=cookie,
        body={"id": "deadbeef"},
        headers={"Origin": origin},
    )
    assert status == 404

    status, _, _ = request(server, "GET", "/nope")
    assert status == 404


def test_busy_repo_returns_conflict(remote_pair: RemoteSetup, start_web) -> None:
    repo = repo_for(remote_pair.clone)
    server, _ = start_web([repo])
    cookie = login(server)

    with server.state._lock:
        server.state._busy.add(repo.key)

    status, _, body = request(
        server, "POST", "/api/pull", cookie=cookie, body={"id": repo.key}
    )
    assert status == 409
    assert "ошибка" not in json.loads(body)


def test_state_fetches_remote_updates(remote_pair: RemoteSetup, start_web) -> None:
    clone = remote_pair.clone
    server, _ = start_web([repo_for(clone)])
    cookie = login(server)

    commit_file(remote_pair.seed, "fresh.txt", "fresh\n", "fresh")
    run_git(remote_pair.seed, "push")

    status, _, body = request(server, "GET", "/api/state", cookie=cookie)
    assert status == 200
    repo = json.loads(body)["repos"][0]
    assert repo["status"]["behind"] == 1
    assert repo["status"]["ahead"] == 0
    assert repo["status"]["fetch_error"] is None


def test_state_surfaces_fetch_error_without_losing_local_status(
    remote_pair: RemoteSetup, tmp_path: Path, start_web
) -> None:
    clone = remote_pair.clone
    server, _ = start_web([repo_for(clone)])
    cookie = login(server)
    (clone / "draft.txt").write_text("draft\n", encoding="utf-8")
    run_git(clone, "remote", "set-url", "origin", str(tmp_path / "missing.git"))

    status, _, body = request(server, "GET", "/api/state", cookie=cookie)
    assert status == 200
    repo = json.loads(body)["repos"][0]
    assert repo["status"]["dirty"] is True
    assert repo["status"]["fetch_error"]
    assert repo["status"]["ahead"] is None
    assert repo["status"]["behind"] is None


def test_credentials_are_salted_hashed_and_private(tmp_path: Path) -> None:
    path = tmp_path / "web-auth.json"
    credentials = save_credentials(
        path, TEST_USER, TEST_PASSWORD, iterations=TEST_ITERATIONS
    )

    text = path.read_text(encoding="utf-8")
    assert TEST_PASSWORD not in text
    assert path.stat().st_mode & 0o777 == 0o600

    loaded = load_credentials(path)
    assert loaded == credentials
    assert loaded is not None
    assert verify_password(loaded, TEST_USER, TEST_PASSWORD)
    assert not verify_password(loaded, TEST_USER, "wrong-password")
    assert not verify_password(loaded, "someone-else", TEST_PASSWORD)

    second = save_credentials(
        path, TEST_USER, TEST_PASSWORD, iterations=TEST_ITERATIONS
    )
    assert second.salt != credentials.salt
    assert second.password_hash != credentials.password_hash
    assert second.session_secret != credentials.session_secret

    assert load_credentials(tmp_path / "missing.json") is None

    path.write_text("not json", encoding="utf-8")
    with pytest.raises(CredentialsError):
        load_credentials(path)


def test_default_pbkdf2_iterations_are_large() -> None:
    assert PBKDF2_ITERATIONS >= 600_000


def test_ask_web_credentials_prompts_and_saves(tmp_path: Path, monkeypatch) -> None:
    from pullpad import cli

    path = tmp_path / "web-auth.json"
    monkeypatch.setattr("builtins.input", lambda prompt="": "")
    passwords = iter(["secret-pass", "secret-pass"])
    monkeypatch.setattr(cli.getpass, "getpass", lambda prompt="": next(passwords))
    monkeypatch.setattr(cli.getpass, "getuser", lambda: "tester")

    credentials = cli._ask_web_credentials(path)

    assert credentials is not None
    assert credentials.username == "tester"
    assert verify_password(credentials, "tester", "secret-pass")
    assert load_credentials(path) == credentials


def test_ask_web_credentials_rejects_mismatch(tmp_path: Path, monkeypatch) -> None:
    from pullpad import cli

    path = tmp_path / "web-auth.json"
    monkeypatch.setattr("builtins.input", lambda prompt="": "tester")
    passwords = iter(["one-password", "another-password"])
    monkeypatch.setattr(cli.getpass, "getpass", lambda prompt="": next(passwords))

    assert cli._ask_web_credentials(path) is None
    assert not path.exists()


def test_favicons_are_served_and_linked(remote_pair: RemoteSetup, start_web) -> None:
    server, _ = start_web([repo_for(remote_pair.clone)])

    expected = {
        "/favicon.ico": ("image/x-icon", b"\x00\x00\x01\x00"),
        "/favicon.png": ("image/png", b"\x89PNG\r\n\x1a\n"),
        "/favicon.svg": ("image/svg+xml", b"<svg"),
    }
    for path, (content_type, magic) in expected.items():
        status, headers, body = request(server, "GET", path)
        assert status == 200, path
        assert headers.get_content_type() == content_type
        assert body.startswith(magic)
        assert headers.get("Cache-Control") == "no-store"

    status, _, body = request(server, "GET", "/")
    assert status == 200
    assert b'rel="icon"' in body
    assert b'href="/favicon.svg"' in body
    assert b'href="/favicon.png"' in body
    assert b'href="/favicon.ico"' in body
