"""Several Gufo servers behind one dashboard: model-id routing and config loads."""

from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx

from scripts.context_controller import create_handler, list_configs

from .conftest import make_dash, make_projection_dash


class _Model(BaseHTTPRequestHandler):
    """A minimal Gufo serving one model id; echoes which server answered."""

    model = ""

    def log_message(self, *args: Any) -> None:
        pass

    def _send(self, body: dict[str, Any]) -> None:
        data = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:
        path = self.path.split("?", 1)[0]
        if path == "/v1/models":
            self._send({"object": "list", "data": [{"id": self.model, "context_length": 4096}]})
        elif path == "/ready":
            self._send({"status": "ready", "model": self.model})
        else:
            self._send({"server": self.model})

    def do_POST(self) -> None:
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self._send(
            {
                "server": self.model,
                "model": body.get("model"),
                "projection": body.get("projection"),
                "choices": [{"message": {"role": "assistant", "content": "ok"}}],
            }
        )


def _model_server(model: str) -> tuple[ThreadingHTTPServer, str]:
    handler = type("H", (_Model,), {"model": model})
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_address[1]}"


def _chat(client: httpx.Client, model: str) -> dict[str, Any]:
    r = client.post(
        "/v1/chat/completions",
        json={"model": model, "messages": [{"role": "user", "content": "hi"}]},
    )
    assert r.status_code == 200, r.text
    body: dict[str, Any] = r.json()
    return body


def test_requests_route_by_model_and_listing_merges(tmp_path: Path) -> None:
    a, url_a = _model_server("qwen")
    b, url_b = _model_server("inkling")
    down = "http://127.0.0.1:9"  # nothing listens: skipped, never routed to
    dash = make_projection_dash(tmp_path, down, gufo_extra_backends=(url_a, url_b))
    try:
        with dash.client() as c:
            ids = [m["id"] for m in c.get("/v1/models").json()["data"]]
            assert ids == ["qwen", "inkling"]
            filters = c.get("/api/models").json()
            assert filters["serving"] == ["qwen", "inkling"]
            assert set(filters["models"]) == {"qwen", "inkling"}
            assert _chat(c, "inkling")["server"] == "inkling"
            assert _chat(c, "qwen")["server"] == "qwen"
            # Unknown model: the primary, the first backend that answers.
            assert _chat(c, "nope")["server"] == "qwen"
            assert _chat(c, "inkling")["projection"] is False
        port = dash.settings.projection_port
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=30) as p:
            ids = [m["id"] for m in p.get("/v1/models").json()["data"]]
            assert ids == ["qwen-projection", "inkling-projection"]
            steered = _chat(p, "inkling-projection")
            assert steered["server"] == "inkling"
            assert steered["model"] == "inkling"
            assert steered["projection"] is True
    finally:
        dash.server.stop()
        a.shutdown()
        b.shutdown()


def test_single_backend_does_not_merge(tmp_path: Path) -> None:
    a, url_a = _model_server("only")
    dash = make_dash(tmp_path, url_a)
    try:
        assert dash.ctx.proxy.backends is None
        with dash.client() as c:
            assert [m["id"] for m in c.get("/v1/models").json()["data"]] == ["only"]
    finally:
        dash.server.stop()
        a.shutdown()


def test_controller_loads_configs_and_guards_context(tmp_path: Path) -> None:
    current = tmp_path / "current"
    current.write_text("first")
    driver = tmp_path / "driver"
    driver.write_text(
        "#!/usr/bin/env python3\n"
        "import pathlib, sys\n"
        f"cur = pathlib.Path({str(current)!r})\n"
        "a = sys.argv[1]\n"
        "if a == 'state': print(131072, 1) if cur.read_text() == 'first' else sys.exit(1)\n"
        "elif a == 'configs': print('first\\tFirst model'); print('dual\\tTwo models')\n"
        "elif a == 'config': print(cur.read_text())\n"
        "elif a == 'load': cur.write_text(sys.argv[2])\n"
        "elif a == 'memory': print('{}')\n"
    )
    driver.chmod(0o755)
    configs = list_configs(driver)
    assert [c["name"] for c in configs] == ["first", "dual"]
    server = ThreadingHTTPServer(
        ("127.0.0.1", 0),
        create_handler(
            driver,
            (65536, 131072),
            state_ttl=0,
            session_profiles=(1, 4),
            configs=configs,
        ),
    )
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{server.server_address[1]}") as c:
            state = c.get("/state").json()
            assert state["config"] == "first"
            assert state["configs"][1] == {"name": "dual", "label": "Two models"}
            assert c.post("/load", json={"config": "bogus"}).status_code == 422
            assert c.post("/load", json={"config": "first"}).json()["restarted"] is False
            assert c.post("/load", json={"config": "dual"}).status_code == 202
            deadline = time.monotonic() + 10
            while c.get("/state").json()["switching"]:
                assert time.monotonic() < deadline
                time.sleep(0.02)
            state = c.get("/state").json()
            assert state["config"] == "dual"
            assert state["context_tokens"] is None
            r = c.post("/switch", json={"context_tokens": 65536, "sessions": 1})
            assert r.status_code == 409
    finally:
        server.shutdown()
