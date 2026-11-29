"""Several Gufo servers behind one dashboard: model-id routing and config loads."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import pytest

from app import extract
from app.backends import Backends, ModelRoutingError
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
                "received": body,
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
            # Explicit model IDs must never silently fall back to another model.
            rejected = c.post("/v1/chat/completions", json={"model": "nope", "messages": []})
            assert rejected.status_code == 404
            assert rejected.json()["error"]["code"] == "model_not_found"
            assert rejected.json()["error"]["type"] == "invalid_request_error"
            assert c.post("/v1/embeddings", json={"model": "nope"}).status_code == 404
            assert c.get("/v1/models/nope").status_code == 404
            assert _chat(c, "inkling")["projection"] is False
        port = dash.settings.projection_port
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=30) as p:
            ids = [m["id"] for m in p.get("/v1/models").json()["data"]]
            assert ids == ["qwen-projection", "inkling-projection"]
            detail_error = p.get("/v1/models/nope-projection")
            assert detail_error.status_code == 404
            assert detail_error.json()["error"]["type"] == "invalid_request_error"
            assert (
                p.post(
                    "/v1/chat/completions", json={"model": "nope-projection", "messages": []}
                ).status_code
                == 404
            )
            steered = _chat(p, "inkling-projection")
            assert steered["server"] == "inkling"
            assert steered["model"] == "inkling"
            assert steered["projection"] is True
            # Simulate the registry dropping an overloaded Inkling listing.
            # Polling is disabled in this fixture, so the snapshot stays fixed.
            registry = dash.ctx.proxy.backends
            assert registry is not None
            registry.routes.pop("inkling")
            with dash.client() as plain:
                unavailable = plain.post(
                    "/v1/chat/completions", json={"model": "inkling", "messages": []}
                )
                assert unavailable.status_code == 503
                assert unavailable.json()["error"]["code"] == "model_unavailable"
                assert unavailable.json()["error"]["type"] == "upstream_error"
            projected = p.post(
                "/v1/chat/completions", json={"model": "inkling-projection", "messages": []}
            )
            assert projected.status_code == 503
            assert projected.json()["error"]["code"] == "model_unavailable"
            assert p.get("/v1/models/inkling-projection").status_code == 503
            rows = dash.wait_rows(8)
            assert sum(row["error_code"] == "model_unavailable" for row in rows) == 2
            registry.routes["inkling"] = url_b
            assert _chat(p, "inkling-projection")["server"] == "inkling"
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
            assert _chat(c, "only")["projection"] is None
            assert c.get("/api/context-profile").json() == {"available": False}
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
        "elif a == 'capabilities': print('{\"context\":true}' if cur.read_text() == 'first' else '{\"context\":false}')\n"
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
            assert state["context_control"] is False
    finally:
        server.shutdown()


def test_projection_suffix_is_normalized_once_and_other_json_routes_by_model(
    tmp_path: Path,
) -> None:
    a, url_a = _model_server("primary")
    b, url_b = _model_server("custom-projection")
    dash = make_projection_dash(tmp_path, url_a, gufo_extra_backends=(url_b,))
    try:
        port = dash.settings.projection_port
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=30) as p:
            assert [m["id"] for m in p.get("/v1/models").json()["data"]] == [
                "primary-projection",
                "custom-projection-projection",
            ]
            steered = _chat(p, "custom-projection-projection")
            assert steered["server"] == "custom-projection"
            assert steered["model"] == "custom-projection"
            assert steered["projection"] is True
        with dash.client() as c:
            # Unrecorded JSON endpoints still route, without adding stats rows.
            for path in ("/v1/embeddings", "/tokenize", "/custom/api"):
                payload = {"model": "custom-projection", "input": "hi", "dimensions": 256}
                response = c.post(path, json=payload)
                assert response.status_code == 200
                assert response.json()["server"] == "custom-projection"
                assert response.json()["model"] == "custom-projection"
                assert response.json()["projection"] is None
                assert response.json()["received"] == payload
            assert _chat(c, "custom-projection")["server"] == "custom-projection"
        rows = dash.wait_rows(2)
        assert len(rows) == 2
        assert all(r["model"] == "custom-projection" for r in rows)
    finally:
        dash.server.stop()
        a.shutdown()
        b.shutdown()


def test_uninspectable_bodies_pass_through_without_a_dashboard_500(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    received: list[bytes] = []

    class Raw(_Model):
        model = "primary"

        def do_POST(self) -> None:
            received.append(self.rfile.read(int(self.headers["Content-Length"])))
            self._send({"server": self.model})

    a = ThreadingHTTPServer(("127.0.0.1", 0), Raw)
    threading.Thread(target=a.serve_forever, daemon=True).start()
    b, url_b = _model_server("other")
    dash = make_projection_dash(
        tmp_path, f"http://127.0.0.1:{a.server_port}", gufo_extra_backends=(url_b,)
    )
    try:
        with dash.client() as c:
            # Deep enough that json.loads raises RecursionError on every supported
            # Python: 3.14 parses 20,000 levels, which would make the body inspectable.
            depth = 200_000
            deep = b'{"nest":' + b"[" * depth + b"0" + b"]" * depth + b"}"
            for endpoint in ("/v1/embeddings", "/v1/chat/completions"):
                assert (
                    c.post(
                        endpoint, content=deep, headers={"Content-Type": "application/json"}
                    ).status_code
                    == 200
                )
                assert received[-1] == deep
            binary = b"--multipart-boundary\r\n" + b"x" * 1024 * 1024
            parse = extract.loads_strict

            def reject_binary_decode(data: bytes | str) -> object:
                if isinstance(data, bytes) and data.startswith(b"--multipart-boundary"):
                    raise AssertionError("binary upload must not enter the JSON decoder")
                return parse(data)

            monkeypatch.setattr(extract, "loads_strict", reject_binary_decode)
            assert (
                c.post(
                    "/v1/audio/transcriptions",
                    content=binary,
                    headers={"Content-Type": "multipart/form-data; boundary=multipart-boundary"},
                ).status_code
                == 200
            )
            assert received[-1] == binary
    finally:
        dash.server.stop()
        a.shutdown()
        a.server_close()
        b.shutdown()
        b.server_close()


def test_model_disappearance_never_routes_to_another_backend() -> None:
    unavailable: set[str] = set()

    def respond(request: httpx.Request) -> httpx.Response:
        model = request.url.host
        if model in unavailable:
            return httpx.Response(503)
        return httpx.Response(200, json={"data": [{"id": model}]})

    async def run() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            backends = Backends(("http://qwen", "http://inkling"), client)
            await backends.refresh()
            assert backends.route("inkling") == "http://inkling"
            unavailable.add("inkling")
            await backends.refresh()
            assert backends.primary() == "http://qwen"
            with pytest.raises(ModelRoutingError) as rejected:
                backends.route("inkling")
            assert rejected.value.status == 503
            assert rejected.value.code == "model_unavailable"
            with pytest.raises(ModelRoutingError) as unknown:
                backends.route("never-seen")
            assert unknown.value.status == 404
            assert backends.route(None) == "http://qwen"
            unavailable.clear()
            await backends.refresh()
            assert backends.route("inkling") == "http://inkling"
            # A backend advertising a different model must not receive its old model's traffic.
            backends.routes.pop("inkling")
            with pytest.raises(ModelRoutingError):
                backends.route("inkling")

    asyncio.run(run())


def test_models_serving_filter_tracks_readiness_with_poller_enabled(tmp_path: Path) -> None:
    unavailable = threading.Event()

    class ReadinessModel(_Model):
        model = "inkling"

        def do_GET(self) -> None:
            if self.path == "/ready" and unavailable.is_set():
                self.send_response(503)
                self.end_headers()
                self.wfile.write(b'{"status":"loading"}')
                return
            super().do_GET()

    a, url_a = _model_server("qwen")
    b = ThreadingHTTPServer(("127.0.0.1", 0), ReadinessModel)
    threading.Thread(target=b.serve_forever, daemon=True).start()
    url_b = f"http://127.0.0.1:{b.server_address[1]}"
    dash = make_dash(tmp_path, url_a, gufo_extra_backends=(url_b,), enable_poller=True)
    try:
        with dash.client() as client:

            def wait_serving(expected: set[str]) -> dict[str, Any]:
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    data = client.get("/api/models").json()
                    if set(data["serving"]) == expected:
                        return data
                    time.sleep(0.02)
                raise AssertionError(f"serving models did not become {expected}")

            wait_serving({"qwen", "inkling"})
            unavailable.set()
            data = wait_serving({"qwen"})
            assert "inkling" in data["models"]
            # The registry still lists Inkling; readiness alone excludes it.
            assert "inkling" in dash.ctx.proxy.backends.routes
            unavailable.clear()
            wait_serving({"qwen", "inkling"})
    finally:
        dash.server.stop()
        a.shutdown()
        a.server_close()
        b.shutdown()
        b.server_close()
