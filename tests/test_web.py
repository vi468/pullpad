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
from pullpad.web import create_server

from conftest import RemoteSetup, commit_file, run_git

TOKEN = "test-token"


def request(
    server,
    method: str,
    path: str,
    *,
    token: str | None = None,
    body: Any = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, Any, bytes]:
    url = f"http://127.0.0.1:{server.server_address[1]}{path}"
    hdrs = dict(headers or {})
    data: bytes | None = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")
    if token is not None:
        hdrs["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, data=data, method=method, headers=hdrs)
    try:
        with urllib.request.urlopen(req, timeout=20) as response:
            return response.status, response.headers, response.read()
    except urllib.error.HTTPError as error:
        return error.code, error.headers, error.read()


@pytest.fixture
def start_web(tmp_path: Path):
    servers: list[tuple[Any, threading.Thread]] = []

    def start(
        repos: list[Repo],
        *,
        last_pulled: dict[str, float] | None = None,
        token: str = TOKEN,
    ) -> tuple[Any, Path]:
        state_path = tmp_path / f"state-{len(servers)}.json"
        server = create_server(
            repos,
            state_path=state_path,
            last_pulled=last_pulled,
            port=0,
            token=token,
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


def test_page_is_served_without_token_and_with_strict_headers(
    remote_pair: RemoteSetup, start_web
) -> None:
    server, _ = start_web([repo_for(remote_pair.clone)])

    status, headers, body = request(server, "GET", "/")

    assert status == 200
    assert headers.get_content_type() == "text/html"
    html = body.decode("utf-8")
    assert "<title>Pullpad</title>" in html
    assert "/api/state" in html
    csp = headers.get("Content-Security-Policy", "")
    assert "default-src 'none'" in csp
    assert "frame-ancestors 'none'" in csp
    assert headers.get("X-Content-Type-Options") == "nosniff"
    assert headers.get("Cache-Control") == "no-store"


def test_state_requires_token_and_reports_local_status(
    remote_pair: RemoteSetup, start_web
) -> None:
    clone = remote_pair.clone
    server, _ = start_web([repo_for(clone)])

    status, _, _ = request(server, "GET", "/api/state")
    assert status == 401
    status, _, _ = request(server, "GET", "/api/state", token="wrong-token")
    assert status == 401

    status, _, body = request(server, "GET", "/api/state", token=TOKEN)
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
    status, _, body = request(server, "GET", "/api/state", token=TOKEN)
    assert status == 200
    assert json.loads(body)["repos"][0]["status"]["dirty"] is True


def test_pull_updates_repo_moves_it_to_top_and_persists(
    remote_pair: RemoteSetup, tmp_path: Path, start_web
) -> None:
    clone_a = remote_pair.clone
    clone_b = tmp_path / "clone-b"
    run_git(tmp_path, "clone", str(remote_pair.origin), str(clone_b))

    alpha = repo_for(clone_a, "alpha")
    beta = repo_for(clone_b, "beta")
    server, state_path = start_web([alpha, beta], last_pulled={str(clone_b): 100.0})

    status, _, body = request(server, "GET", "/api/state", token=TOKEN)
    assert status == 200
    assert [item["name"] for item in json.loads(body)["repos"]] == ["beta", "alpha"]

    commit_file(remote_pair.seed, "note.txt", "new\n")
    run_git(remote_pair.seed, "push")

    status, _, body = request(
        server, "POST", "/api/pull", token=TOKEN, body={"id": alpha.key}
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
        server, "POST", "/api/pull", token=TOKEN, body={"id": alpha.key}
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
    origin = f"http://127.0.0.1:{server.server_address[1]}"

    status, _, _ = request(
        server,
        "POST",
        "/api/pull",
        token=TOKEN,
        body={"id": repo.key},
        headers={"Origin": "http://evil.example"},
    )
    assert status == 403

    status, _, _ = request(server, "POST", "/api/pull", body={"id": repo.key})
    assert status == 401

    status, _, _ = request(
        server, "POST", "/api/pull", token=TOKEN, body={"id": "deadbeef"}
    )
    assert status == 404

    status, _, _ = request(server, "POST", "/api/pull", token=TOKEN, body={})
    assert status == 400

    status, _, _ = request(
        server,
        "POST",
        "/api/pull",
        token=TOKEN,
        body={"id": repo.key},
        headers={"Content-Type": "text/plain"},
    )
    assert status == 415

    status, _, _ = request(server, "GET", "/api/pull", token=TOKEN)
    assert status == 405

    status, _, _ = request(
        server, "POST", "/api/state", token=TOKEN, body={"id": repo.key}
    )
    assert status == 405

    status, _, _ = request(
        server, "GET", "/api/state", token=TOKEN, headers={"Host": "evil.example"}
    )
    assert status == 403

    # Свой Origin пропускается: запрос доходит до проверки id.
    status, _, _ = request(
        server,
        "POST",
        "/api/pull",
        token=TOKEN,
        body={"id": "deadbeef"},
        headers={"Origin": origin},
    )
    assert status == 404

    status, _, _ = request(server, "GET", "/nope")
    assert status == 404


def test_busy_repo_returns_conflict(remote_pair: RemoteSetup, start_web) -> None:
    repo = repo_for(remote_pair.clone)
    server, _ = start_web([repo])

    with server.state._lock:
        server.state._busy.add(repo.key)

    status, _, body = request(
        server, "POST", "/api/pull", token=TOKEN, body={"id": repo.key}
    )
    assert status == 409
    assert "ошибка" not in json.loads(body)


def test_tokens_are_random_per_server(remote_pair: RemoteSetup, tmp_path: Path) -> None:
    first = create_server(
        [repo_for(remote_pair.clone)], state_path=tmp_path / "a.json", port=0
    )
    second = create_server(
        [repo_for(remote_pair.clone)], state_path=tmp_path / "b.json", port=0
    )
    try:
        assert first.token != second.token
        assert len(first.token) >= 32
    finally:
        first.server_close()
        second.server_close()


def test_state_fetches_remote_updates(remote_pair: RemoteSetup, start_web) -> None:
    clone = remote_pair.clone
    server, _ = start_web([repo_for(clone)])

    commit_file(remote_pair.seed, "fresh.txt", "fresh\n", "fresh")
    run_git(remote_pair.seed, "push")

    status, _, body = request(server, "GET", "/api/state", token=TOKEN)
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
    (clone / "draft.txt").write_text("draft\n", encoding="utf-8")
    run_git(clone, "remote", "set-url", "origin", str(tmp_path / "missing.git"))

    status, _, body = request(server, "GET", "/api/state", token=TOKEN)
    assert status == 200
    repo = json.loads(body)["repos"][0]
    assert repo["status"]["dirty"] is True
    assert repo["status"]["fetch_error"]
    assert repo["status"]["ahead"] is None
    assert repo["status"]["behind"] is None
