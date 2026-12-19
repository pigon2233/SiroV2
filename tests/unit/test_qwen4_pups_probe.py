"""Synthetic protocol and process tests. No weights, internet or actual tools."""

import hashlib
import json
import sys
from pathlib import Path

import httpx
import pytest

from scripts import probe_qwen4_pups as pups


@pytest.fixture
def model(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "dummy.gguf"
    data = b"synthetic weights"
    path.write_bytes(data)
    monkeypatch.setattr(pups, "SIZE", len(data))
    monkeypatch.setattr(pups, "SHA256", hashlib.sha256(data).hexdigest())
    return path


def test_verify_only_is_not_inference(
    model: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sys, "argv", ["probe", str(model)])
    assert pups.main() == 0
    assert json.loads(capsys.readouterr().out) == {
        "verified": True,
        "sha256": pups.SHA256,
        "inference": "not_run",
    }


@pytest.mark.parametrize("bad", [b"partial", b"x" * len(b"synthetic weights")])
def test_bad_artifact_never_starts_child(
    bad: bytes, model: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    model.write_bytes(bad)
    monkeypatch.setattr(sys, "argv", ["probe", str(model), "--server", sys.executable])
    monkeypatch.setattr(pups, "benchmark", lambda *_: pytest.fail("unexpected inference"))
    assert pups.main() == 1
    report = json.loads(capsys.readouterr().out)
    assert not report["verified"] and report["inference"] == "not_run"


def test_foreign_server_never_receives_prompt() -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET" and request.url.path == "/v1/models"
        return httpx.Response(200, json={"data": [{"id": "different"}]})

    with (
        httpx.Client(base_url="http://127.0.0.1", transport=httpx.MockTransport(respond)) as client,
        pytest.raises(ValueError, match="unexpected model"),
    ):
        pups.probe(client, "test")


@pytest.mark.parametrize(
    ("finish", "name", "note", "count", "passed"),
    [
        ("tool_calls", "read_note", "T-17", 1, True),
        ("stop", "read_note", "T-17", 0, False),
        ("length", "read_note", "T-17", 1, False),
        ("tool_calls", "write_note", "T-17", 1, False),
        ("tool_calls", "read_note", "T-71", 1, False),
        ("tool_calls", "read_note", "T-17", 2, False),
    ],
)
def test_requires_exact_call(finish: str, name: str, note: str, count: int, passed: bool) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        assert json.loads(request.content)["tools"] == [pups.TOOL]
        call = {
            "type": "function",
            "id": "one",
            "function": {"name": name, "arguments": json.dumps({"id": note})},
        }
        message = {"content": "已完成", "tool_calls": [call] * count}
        return httpx.Response(
            200, json={"choices": [{"finish_reason": finish, "message": message}]}
        )

    with httpx.Client(
        base_url="http://127.0.0.1", transport=httpx.MockTransport(respond)
    ) as client:
        assert pups.completion(client, "test", "synthetic", tool=True)["pass"] is passed


@pytest.mark.parametrize("finish", ["stop", "length"])
def test_chinese_requires_complete_output(finish: str) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        assert "tools" not in json.loads(request.content)
        choice = {"finish_reason": finish, "message": {"content": "測試電腦與軟體"}}
        return httpx.Response(200, json={"choices": [choice]})

    with httpx.Client(
        base_url="http://127.0.0.1", transport=httpx.MockTransport(respond)
    ) as client:
        assert pups.completion(client, "test", "synthetic", tool=False)["pass"] == (
            finish == "stop"
        )


def test_loopback_child_and_cleanup(model: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    server = model.with_name("fake-server")
    server.write_text(
        f"#!{sys.executable} -IB\n"
        """import json, os, sys
from http.server import BaseHTTPRequestHandler, HTTPServer
def option(name):
    return sys.argv[sys.argv.index(name) + 1]
assert option("-ngl") == "0" and option("--host") == "127.0.0.1"
assert "SIRO_OPENAI_API_KEY" not in os.environ
with open(option("-m") + ".pid", "w") as f:
    f.write(str(os.getpid()))
class Handler(BaseHTTPRequestHandler):
    def reply(self, data):
        assert self.headers["Authorization"] == "Bearer " + option("--api-key")
        self.send_response(200)
        self.end_headers()
        self.wfile.write(json.dumps(data).encode())
    def do_GET(self):
        self.reply({"data": [{"id": option("--alias")}]})
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        assert body["model"] == option("--alias") and self.path == "/v1/chat/completions"
        message = {"content": "已完成" if "tools" in body else "測試電腦與軟體"}
        self.reply({"choices": [{"message": message, "finish_reason": "stop"}]})
HTTPServer(("127.0.0.1", int(option("--port"))), Handler).serve_forever()
"""
    )
    server.chmod(0o700)
    monkeypatch.setenv("SIRO_OPENAI_API_KEY", "synthetic")
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    result = pups.benchmark(server, model)
    assert result["cases"]["traditional_chinese"]["pass"]
    assert not result["cases"]["tool_selection"]["pass"]
    assert not result["pass"]
    assert result["server_peak_rss_mib"] > 0
    pid = int(model.with_suffix(".gguf.pid").read_text())
    assert not Path(f"/proc/{pid}").exists()
