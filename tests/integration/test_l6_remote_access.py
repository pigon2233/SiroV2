"""L6: tailnet visitors proxied by `tailscale serve` must log in; local use is unchanged."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from siro.services.presentation.gateway import create_app
from siro.services.presentation.remote_access import (
    COOKIE_NAME,
    LoginLocked,
    RemoteAccess,
    is_remote_request,
)

REMOTE_ORIGIN = "https://siro.tail1234.ts.net"
PASSWORD = "correct horse battery"  # pragma: allowlist secret
PROXIED = {"x-forwarded-for": "100.64.0.7", "origin": REMOTE_ORIGIN}


def remote_access(**kwargs: object) -> RemoteAccess:
    return RemoteAccess(password=PASSWORD, origins=frozenset({REMOTE_ORIGIN}), **kwargs)  # type: ignore[arg-type]


def remote_client(access: RemoteAccess | None) -> TestClient:
    return TestClient(
        create_app(remote_access=access), base_url=REMOTE_ORIGIN, follow_redirects=False
    )


def login(client: TestClient, password: str = PASSWORD) -> object:
    return client.post("/remote/login", data={"password": password}, headers=PROXIED)


def test_local_requests_are_unchanged_when_remote_is_configured() -> None:
    with TestClient(create_app(remote_access=remote_access())) as client:
        assert client.get("/").status_code == 200
        token = client.post("/v1/session", headers={"origin": "http://127.0.0.1:8000"})
        assert token.status_code == 200
        assert client.get("/health/ready").status_code == 200


def test_remote_without_configuration_is_refused() -> None:
    with remote_client(None) as client:
        page = client.get("/", headers=PROXIED)
        assert page.status_code == 403
        session = client.post("/v1/session", headers=PROXIED)
        assert session.status_code == 403


def test_remote_page_and_api_need_login() -> None:
    with remote_client(remote_access()) as client:
        page = client.get("/", headers=PROXIED)
        assert page.status_code == 303
        assert page.headers["location"] == "/remote/login"
        # Forging a loopback Origin through the proxy must not mint a token.
        forged = client.post(
            "/v1/session",
            headers={"x-forwarded-for": "100.64.0.7", "origin": "http://127.0.0.1:8000"},
        )
        assert forged.status_code == 401
        assert client.get("/v1/snapshot", headers=PROXIED).status_code == 401
        assert client.get("/health/ready", headers=PROXIED).status_code == 303
        form = client.get("/remote/login", headers=PROXIED)
        assert form.status_code == 200
        assert 'type="password"' in form.text


def test_remote_websocket_without_login_is_closed() -> None:
    from starlette.websockets import WebSocketDisconnect

    with (
        remote_client(remote_access()) as client,
        pytest.raises(WebSocketDisconnect) as closed,
        client.websocket_connect("/ws/control", headers=PROXIED),
    ):
        pass
    assert closed.value.code == 1008


def test_remote_login_then_full_access() -> None:
    with remote_client(remote_access()) as client:
        wrong = login(client, "nope nope nope")
        assert wrong.status_code == 401
        assert COOKIE_NAME not in wrong.cookies
        ok = login(client)
        assert ok.status_code == 303
        cookie = ok.headers["set-cookie"]
        assert "HttpOnly" in cookie and "Secure" in cookie and "SameSite=Strict" in cookie
        assert client.get("/", headers=PROXIED).status_code == 200
        session = client.post("/v1/session", headers=PROXIED)
        assert session.status_code == 200
        token = session.json()["token"]
        snapshot = client.get(
            "/v1/snapshot", headers={**PROXIED, "authorization": f"Bearer {token}"}
        )
        assert snapshot.status_code == 200
        # Browsers send the login cookie on the WebSocket upgrade; the test client does not.
        login_cookie = {"cookie": f"{COOKIE_NAME}={ok.cookies[COOKIE_NAME]}"}
        with client.websocket_connect("/ws/control", headers={**PROXIED, **login_cookie}) as socket:
            socket.send_json({"type": "authenticate", "token": token})
            assert isinstance(socket.receive_json(), dict)
        out = client.get("/remote/logout", headers=PROXIED)
        assert out.status_code == 303
        assert client.get("/", headers=PROXIED).status_code == 303


def test_login_requires_tailnet_origin() -> None:
    with remote_client(remote_access()) as client:
        response = client.post(
            "/remote/login",
            data={"password": PASSWORD},
            headers={"x-forwarded-for": "100.64.0.7", "origin": "https://evil.example"},
        )
        assert response.status_code == 403


def test_repeated_wrong_passwords_lock_login() -> None:
    now = [0.0]
    access = remote_access(max_failures=3, lockout_seconds=60, clock=lambda: now[0])
    for _ in range(3):
        assert access.login("wrong password!!") is None
    with pytest.raises(LoginLocked):
        access.login(PASSWORD)
    now[0] = 61.0
    assert access.login(PASSWORD) is not None


def test_login_cookie_expires() -> None:
    now = [0.0]
    access = remote_access(ttl_seconds=10, clock=lambda: now[0])
    token = access.login(PASSWORD)
    assert access.valid(token)
    now[0] = 11.0
    assert not access.valid(token)


def test_configuration_validation() -> None:
    assert RemoteAccess.from_env({}) is None
    with pytest.raises(ValueError):
        RemoteAccess.from_env({"SIRO_REMOTE_PASSWORD": PASSWORD})
    with pytest.raises(ValueError):
        RemoteAccess(password="short", origins=frozenset({REMOTE_ORIGIN}))
    with pytest.raises(ValueError):
        RemoteAccess(password=PASSWORD, origins=frozenset({"http://siro.tail1234.ts.net"}))
    access = RemoteAccess.from_env(
        {"SIRO_REMOTE_PASSWORD": PASSWORD, "SIRO_REMOTE_ORIGINS": f" {REMOTE_ORIGIN} "}
    )
    assert access is not None and access.origins == frozenset({REMOTE_ORIGIN})


@pytest.mark.parametrize(
    ("headers", "remote"),
    [
        ([(b"host", b"127.0.0.1:8000")], False),
        ([(b"host", b"localhost:8000")], False),
        ([(b"host", b"[::1]:8000")], False),
        ([(b"host", b"siro.tail1234.ts.net")], True),
        ([(b"host", b"127.0.0.1:8000"), (b"x-forwarded-for", b"100.64.0.7")], True),
        ([(b"host", b"127.0.0.1:8000"), (b"tailscale-user-login", b"me@example.com")], True),
    ],
)
def test_remote_detection(headers: list[tuple[bytes, bytes]], remote: bool) -> None:
    assert is_remote_request({"type": "http", "headers": headers}) is remote


def test_launcher_loads_l6_remote_and_telegram_keys_from_env_local(tmp_path: Path) -> None:
    import importlib.util

    repo_root = Path(__file__).resolve().parents[2]
    spec = importlib.util.spec_from_file_location(
        "launch_companion_l6_check", repo_root / "scripts" / "launch_companion.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    (tmp_path / ".env.local").write_text(
        "SIRO_REMOTE_PASSWORD=synthetic-long-passphrase\n"
        "SIRO_REMOTE_ORIGINS=https://siro.tail1234.ts.net\n"
        "SIRO_TELEGRAM_BOT_TOKEN=123456:synthetic-token\n"
        "SIRO_TELEGRAM_ALLOWED_CHAT_IDS=111222333\n",
        encoding="utf-8",
    )
    env: dict[str, str] = {}
    module.load_host_env(tmp_path, env)
    assert env["SIRO_REMOTE_PASSWORD"] == "synthetic-long-passphrase"
    assert env["SIRO_REMOTE_ORIGINS"] == "https://siro.tail1234.ts.net"
    assert env["SIRO_TELEGRAM_BOT_TOKEN"] == "123456:synthetic-token"
    assert env["SIRO_TELEGRAM_ALLOWED_CHAT_IDS"] == "111222333"
