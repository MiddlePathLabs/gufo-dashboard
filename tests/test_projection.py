"""The PROJECTION_PORT listener: chat completions default to "projection": true.

While it is configured, the main port pins "projection": false onto chat
completions that lack the field, so a Gufo started with
--projection-default-on cannot steer them.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest
from starlette.requests import Request
from starlette.responses import Response
from websockets.exceptions import InvalidStatus
from websockets.sync.client import connect

from app import extract

from .conftest import MODEL, Dash, FakeGufo, ServerThread, make_projection_dash

CHAT = {"model": MODEL, "messages": [{"role": "user", "content": "Say hi"}], "max_tokens": 16}


@pytest.fixture
def pdash(tmp_path: Path, fake_server: ServerThread) -> Iterator[Dash]:
    d = make_projection_dash(tmp_path, fake_server.url)
    yield d
    d.server.stop()


def _projection_client(d: Dash) -> httpx.Client:
    port = d.settings.projection_port
    return httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=30)


def _forwarded(fake: FakeGufo) -> dict:
    return json.loads(fake.requests[-1].body)


def test_projection_port_adds_field(pdash: Dash, fake: FakeGufo) -> None:
    with _projection_client(pdash) as client:
        r = client.post("/v1/chat/completions", json=CHAT)
    assert r.status_code == 200
    assert _forwarded(fake)["projection"] is True
    assert pdash.wait_rows(1)[0]["projection"] == 1


def test_projection_port_streaming_keeps_usage_injection(pdash: Dash, fake: FakeGufo) -> None:
    with _projection_client(pdash) as client:
        r = client.post("/v1/chat/completions", json={**CHAT, "stream": True})
    assert r.status_code == 200
    sent = _forwarded(fake)
    assert sent["projection"] is True
    assert sent["stream_options"] == {"include_usage": True}
    row = pdash.wait_rows(1)[0]
    assert row["projection"] == 1 and row["completion_tokens"] is not None


@pytest.mark.parametrize(("value", "stored"), [(False, 0), (True, 1)])
def test_projection_port_respects_explicit_field(
    pdash: Dash, fake: FakeGufo, value: bool, stored: int
) -> None:
    with _projection_client(pdash) as client:
        assert client.post("/v1/chat/completions", json={**CHAT, "projection": value}).is_success
    assert _forwarded(fake)["projection"] is value
    assert pdash.wait_rows(1)[0]["projection"] == stored


def test_projection_port_replaces_null(pdash: Dash, fake: FakeGufo) -> None:
    with _projection_client(pdash) as client:
        assert client.post("/v1/chat/completions", json={**CHAT, "projection": None}).is_success
    assert _forwarded(fake)["projection"] is True


def test_main_port_pins_projection_off(pdash: Dash, fake: FakeGufo) -> None:
    raw = json.dumps(CHAT).encode()
    with pdash.client() as client:
        r = client.post(
            "/v1/chat/completions", content=raw, headers={"content-type": "application/json"}
        )
    assert r.status_code == 200
    sent = _forwarded(fake)
    assert fake.requests[-1].body != raw
    assert sent["projection"] is False and sent["model"] == MODEL
    assert pdash.wait_rows(1)[0]["projection"] == 0


def test_main_port_without_split_forwards_unchanged(dash: Dash, fake: FakeGufo) -> None:
    """No PROJECTION_PORT: the main port keeps forwarding bodies untouched."""
    raw = json.dumps(CHAT).encode()
    with dash.client() as client:
        r = client.post(
            "/v1/chat/completions", content=raw, headers={"content-type": "application/json"}
        )
    assert r.status_code == 200
    assert fake.requests[-1].body == raw
    assert dash.wait_rows(1)[0]["projection"] is None


@pytest.mark.parametrize("body", [b"not json", b"[1, 2]"])
def test_main_port_forwards_unrewritable_body(pdash: Dash, fake: FakeGufo, body: bytes) -> None:
    """Unlike the projection port, the plain port relays upstream's verdict."""
    with pdash.client() as client:
        r = client.post(
            "/v1/chat/completions", content=body, headers={"content-type": "application/json"}
        )
    assert r.status_code == 400  # FakeGufo's own bad-json error, proxied
    assert fake.requests[-1].body == body


@pytest.mark.parametrize(("value", "stored"), [(False, 0), (True, 1)])
def test_main_port_respects_explicit_projection(
    pdash: Dash, fake: FakeGufo, value: bool, stored: int
) -> None:
    with pdash.client() as client:
        assert client.post("/v1/chat/completions", json={**CHAT, "projection": value}).is_success
    assert _forwarded(fake)["projection"] is value
    assert pdash.wait_rows(1)[0]["projection"] == stored


@pytest.mark.parametrize(
    "path", ["/v1/responses", "/v1/messages", "/v1/completions", "/completion"]
)
def test_projection_port_refuses_unprojectable_endpoints(
    pdash: Dash, fake: FakeGufo, path: str
) -> None:
    with _projection_client(pdash) as client:
        r = client.post(path, json={"model": MODEL, "input": "hi", "prompt": "hi"})
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "projection_unsupported_endpoint"
    assert not [q for q in fake.requests if q.path == path]
    assert pdash.rows() == []


@pytest.mark.parametrize("body", [b"not json", b"[1, 2]", b'{"model": "m", "x": NaN}'])
def test_projection_port_refuses_unrewritable_body(
    pdash: Dash, fake: FakeGufo, body: bytes
) -> None:
    with _projection_client(pdash) as client:
        r = client.post(
            "/v1/chat/completions", content=body, headers={"content-type": "application/json"}
        )
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "projection_not_applied"
    assert not [q for q in fake.requests if q.path == "/v1/chat/completions"]


def test_projection_port_passes_other_routes(pdash: Dash, fake: FakeGufo) -> None:
    with _projection_client(pdash) as client:
        assert client.get("/props").status_code in (200, 404)
        assert client.get("/api/health").status_code == 200
    assert fake.requests[-1].path == "/props"


def test_projection_port_lists_aliased_models(pdash: Dash, fake: FakeGufo) -> None:
    with _projection_client(pdash) as proj, pdash.client() as main:
        aliased = proj.get("/v1/models")
        plain = main.get("/v1/models").json()
    assert aliased.status_code == 200
    assert int(aliased.headers["content-length"]) == len(aliased.content)
    assert [m["id"] for m in aliased.json()["data"]] == [f"{MODEL}-projection"]
    assert [m["id"] for m in plain["data"]] == [MODEL]
    assert fake.requests[-1].path == "/v1/models"


def test_native_reranker_is_listed_only_on_plain_port(pdash: Dash, fake: FakeGufo) -> None:
    def listing(request: Request, body: bytes) -> Response | None:
        if request.url.path == "/v1/models":
            return Response(
                json.dumps(
                    {
                        "object": "list",
                        "data": [
                            {"id": MODEL},
                            {"id": "hindsight-ai/hs-rerank-1", "capability": "rerank"},
                        ],
                    }
                ),
                media_type="application/json",
            )
        return None

    fake.override = listing
    with _projection_client(pdash) as projected, pdash.client() as plain:
        assert [m["id"] for m in projected.get("/v1/models").json()["data"]] == [
            f"{MODEL}-projection"
        ]
        assert [m["id"] for m in plain.get("/v1/models").json()["data"]] == [
            MODEL,
            "hindsight-ai/hs-rerank-1",
        ]


def test_projection_port_single_model_lookup(pdash: Dash, fake: FakeGufo) -> None:
    def single(request: Request, body: bytes) -> Response | None:
        if request.url.path == f"/v1/models/{MODEL}":
            return Response(
                json.dumps({"id": MODEL, "object": "model"}), media_type="application/json"
            )
        return None

    fake.override = single
    with _projection_client(pdash) as client:
        r = client.get(f"/v1/models/{MODEL}-projection")
    assert r.json()["id"] == f"{MODEL}-projection"
    assert fake.requests[-1].path == f"/v1/models/{MODEL}"


def test_projection_port_unaliases_requested_model(pdash: Dash, fake: FakeGufo) -> None:
    with _projection_client(pdash) as client:
        r = client.post("/v1/chat/completions", json={**CHAT, "model": f"{MODEL}-projection"})
    assert r.status_code == 200
    sent = _forwarded(fake)
    assert sent["model"] == MODEL and sent["projection"] is True
    assert pdash.wait_rows(1)[0]["model"] == MODEL


def test_main_port_keeps_suffixed_model(pdash: Dash, fake: FakeGufo) -> None:
    with pdash.client() as client:
        client.post("/v1/chat/completions", json={**CHAT, "model": f"{MODEL}-projection"})
    assert _forwarded(fake)["model"] == f"{MODEL}-projection"


def test_empty_model_suffix_disables_alias(
    tmp_path: Path, fake: FakeGufo, fake_server: ServerThread
) -> None:
    d = make_projection_dash(tmp_path, fake_server.url, projection_model_suffix="")
    try:
        with _projection_client(d) as client:
            assert client.get("/v1/models").json()["data"][0]["id"] == MODEL
    finally:
        d.server.stop()


def test_projection_port_closes_websockets(pdash: Dash) -> None:
    port = pdash.settings.projection_port
    with (
        pytest.raises(InvalidStatus),
        connect(f"ws://127.0.0.1:{port}/v1/realtime", open_timeout=5),
    ):
        pass


def test_analyze_request_projection_default() -> None:
    body = json.dumps(CHAT).encode()
    assert extract.analyze_request("chat", body).projection is None
    info = extract.analyze_request("chat", body, default_projection=True)
    assert info.projection is True and json.loads(info.body)["projection"] is True
    other = extract.analyze_request("responses", body, default_projection=True)
    assert other.projection is None and other.body == body


def test_analyze_request_force_projection_off() -> None:
    body = json.dumps(CHAT).encode()
    info = extract.analyze_request("chat", body, force_projection_off=True)
    assert info.projection is False and json.loads(info.body)["projection"] is False
    # An explicit field always wins over the plain port's pin.
    explicit = extract.analyze_request(
        "chat", json.dumps({**CHAT, "projection": True}).encode(), force_projection_off=True
    )
    assert explicit.projection is True and json.loads(explicit.body)["projection"] is True
    # Endpoints whose Gufo parser never reads the field stay untouched.
    other = extract.analyze_request("responses", body, force_projection_off=True)
    assert other.projection is None and other.body == body


def test_status_reports_listener(pdash: Dash) -> None:
    with pdash.client() as main, _projection_client(pdash) as proj:
        plain = main.get("/api/status").json()["listener"]
        steered = proj.get("/api/status").json()["listener"]
    port = pdash.settings.projection_port
    assert plain == {"projection": False, "dashboard_port": 8081, "projection_port": port}
    assert steered["projection"] is True and steered["projection_port"] == port


def test_status_listener_without_projection_port(dash: Dash) -> None:
    with dash.client() as client:
        listener = client.get("/api/status").json()["listener"]
    assert listener["projection"] is False and listener["projection_port"] is None


def test_projection_comparison_splits_traffic(pdash: Dash) -> None:
    with pdash.client() as main, _projection_client(pdash) as proj:
        assert main.post("/v1/chat/completions", json=CHAT).is_success
        assert main.post("/v1/chat/completions", json={**CHAT, "projection": False}).is_success
        assert proj.post("/v1/chat/completions", json=CHAT).is_success
        pdash.wait_rows(3)
        data = main.get("/api/projection", params={"range": "1h"}).json()
        assert proj.get("/api/projection", params={"range": "all"}).json()["per_model"]
    [m] = data["per_model"]
    assert m["model"] == MODEL
    assert m["plain"]["requests"] == 2 and m["projected"]["requests"] == 1
    assert m["projected"]["generated_tokens"] > 0
    assert m["projected"]["generated_avg"] == m["projected"]["generated_tokens"]


def test_projection_comparison_without_projected_rows(dash: Dash) -> None:
    with dash.client() as client:
        assert client.post("/v1/chat/completions", json=CHAT).is_success
        dash.wait_rows(1)
        [m] = client.get("/api/projection").json()["per_model"]
    assert m["projected"] is None and m["plain"]["requests"] == 1


# --- PROJECTION_NATIVE_MODELS: models uncensored in their weights -------------


@pytest.fixture
def ndash(tmp_path: Path, fake_server: ServerThread) -> Iterator[Dash]:
    d = make_projection_dash(tmp_path, fake_server.url, projection_native_models=(MODEL,))
    yield d
    d.server.stop()


@pytest.mark.parametrize("model", [MODEL, MODEL + "-projection"])
def test_projection_port_leaves_native_model_unsteered(
    ndash: Dash, fake: FakeGufo, model: str
) -> None:
    with _projection_client(ndash) as client:
        r = client.post("/v1/chat/completions", json={**CHAT, "model": model})
    assert r.status_code == 200
    assert r.headers["x-gufo-dashboard-projection"] == "native"
    sent = _forwarded(fake)
    assert sent["projection"] is False and sent["model"] == MODEL
    assert ndash.wait_rows(1)[0]["projection"] == 2


@pytest.mark.parametrize("model", [None, ""])
def test_projection_port_native_default_model(
    ndash: Dash, fake: FakeGufo, model: str | None
) -> None:
    # Gufo serves its primary model to a request naming none; so does the port.
    ndash.ctx.poller.model = MODEL
    body = {k: v for k, v in CHAT.items() if k != "model"}
    if model is not None:
        body["model"] = model
    with _projection_client(ndash) as client:
        r = client.post("/v1/chat/completions", json=body)
    assert r.status_code == 200 and r.headers["x-gufo-dashboard-projection"] == "native"
    assert _forwarded(fake)["projection"] is False


def test_projection_port_steers_unnamed_request_for_other_primary(
    ndash: Dash, fake: FakeGufo
) -> None:
    ndash.ctx.poller.model = "some-other-model"
    body = {k: v for k, v in CHAT.items() if k != "model"}
    with _projection_client(ndash) as client:
        r = client.post("/v1/chat/completions", json=body)
    assert "x-gufo-dashboard-projection" not in r.headers
    assert _forwarded(fake)["projection"] is True
    assert ndash.wait_rows(1)[0]["projection"] == 1


def test_projection_port_keeps_explicit_true_for_native_model(ndash: Dash, fake: FakeGufo) -> None:
    with _projection_client(ndash) as client:
        r = client.post("/v1/chat/completions", json={**CHAT, "projection": True})
    assert "x-gufo-dashboard-projection" not in r.headers
    assert _forwarded(fake)["projection"] is True
    assert ndash.wait_rows(1)[0]["projection"] == 1


def test_main_port_ignores_native_models(ndash: Dash, fake: FakeGufo) -> None:
    with ndash.client() as client:
        r = client.post("/v1/chat/completions", json=CHAT)
    assert "x-gufo-dashboard-projection" not in r.headers
    assert _forwarded(fake)["projection"] is False
    assert ndash.wait_rows(1)[0]["projection"] == 0


def test_analyze_request_native_models() -> None:
    body = json.dumps(CHAT).encode()
    info = extract.analyze_request("chat", body, default_projection=True, native_models={MODEL})
    assert info.native and info.projection is False
    assert json.loads(info.body)["projection"] is False
    unnamed = json.dumps({"messages": CHAT["messages"]}).encode()
    assert extract.analyze_request(
        "chat", unnamed, default_projection=True, native_models={MODEL}, default_model=MODEL
    ).native
    unknown = extract.analyze_request(
        "chat", unnamed, default_projection=True, native_models={MODEL}
    )
    assert not unknown.native and unknown.projection is True
    # Without default_projection (the plain port) the list changes nothing.
    plain = extract.analyze_request("chat", body, force_projection_off=True, native_models={MODEL})
    assert not plain.native and plain.projection is False


def test_native_models_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.config import Settings

    monkeypatch.setenv("PROJECTION_NATIVE_MODELS", " a-model , ,b-model ")
    assert Settings.from_env().projection_native_models == ("a-model", "b-model")
