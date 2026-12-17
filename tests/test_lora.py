"""Text adapters (LoRA and steering vectors): recording, aliases and defaults."""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from app import db, extract, lora
from app.config import Settings

from .conftest import MODEL, Dash, FakeGufo, ServerThread, make_dash, make_projection_dash

CHAT = {"model": MODEL, "messages": [{"role": "user", "content": "Say hi"}], "max_tokens": 16}
ADAPTERS: list[dict[str, Any]] = [
    {"id": 0, "path": "/secret-dir/style.gguf", "scale": 0.0, "task_name": "", "prompt_prefix": ""},
    {"id": 1, "path": "/secret-dir/edit.gguf", "scale": 1.5, "steering": "ablation"},
]
ALIASES = (lora.LoraAlias("styled", MODEL, ((0, 0.5),)),)


def _wait(check: Callable[[], Any]) -> Any:
    deadline = time.time() + 10
    while not (value := check()):
        assert time.time() < deadline, "timed out"
        time.sleep(0.02)
    return value


@pytest.fixture
def ldash(tmp_path: Path, fake: FakeGufo, fake_server: ServerThread) -> Iterator[Dash]:
    fake.lora = [dict(a) for a in ADAPTERS]
    d = make_dash(tmp_path, fake_server.url, enable_poller=True, lora_aliases=ALIASES)
    _wait(lambda: d.ctx.poller.lora_adapters)
    yield d
    d.server.stop()


def _sent(fake: FakeGufo, path: str = "/v1/chat/completions") -> dict[str, Any]:
    return json.loads([r for r in fake.requests if r.path == path][-1].body)


def _adapted(client: httpx.Client) -> list[dict[str, Any]]:
    items = client.get("/api/activity?filter=lora").json()["items"]
    return [i for i in items if i["type"] == "request"]


def _used(row: dict[str, Any]) -> list[tuple[int, float, str | None]]:
    return [(a["id"], a["scale"], a["name"]) for a in lora.decode(row["lora"]) or []]


def test_request_selection_is_forwarded_untouched_and_recorded(ldash: Dash, fake: FakeGufo) -> None:
    body = json.dumps({**CHAT, "lora": [{"id": 1, "scale": 0}, {"id": 0, "scale": 2}]}).encode()
    with ldash.client() as client:
        client.post("/v1/chat/completions", content=body).raise_for_status()
    assert [r.body for r in fake.requests if r.method == "POST"] == [body]
    row = ldash.wait_rows(1)[0]
    assert _used(row) == [(0, 2.0, "style.gguf")] and row["lora_source"] == "request"
    assert "secret-dir" not in json.dumps(row)


@pytest.mark.parametrize("value", [None, [], "absent"])
def test_requests_without_a_selection_record_the_defaults(ldash: Dash, value: Any) -> None:
    body = CHAT if value == "absent" else {**CHAT, "lora": value}
    with ldash.client() as client:
        client.post("/v1/chat/completions", json=body).raise_for_status()
    row = ldash.wait_rows(1)[0]
    assert _used(row) == [(1, 1.5, "edit.gguf")] and row["lora_source"] == "default"


def test_messages_ignores_the_field_so_the_defaults_are_recorded(ldash: Dash) -> None:
    with ldash.client() as client:
        client.post("/v1/messages", json={**CHAT, "lora": [{"id": 0, "scale": 1}]})
    row = ldash.wait_rows(1)[0]
    assert _used(row) == [(1, 1.5, "edit.gguf")] and row["lora_source"] == "default"


def test_stock_selection_is_recorded_as_off(ldash: Dash) -> None:
    with ldash.client() as client:
        client.post("/v1/chat/completions", json={**CHAT, "lora": [{"id": 1, "scale": 0}]})
        row = ldash.wait_rows(1)[0]
        assert row["lora"] == "[]" and row["lora_source"] == "request"
        assert _adapted(client) == []
        assert client.get(f"/api/requests/{row['id']}").json()["lora"] == []


@pytest.mark.parametrize(
    "value",
    [
        "x",
        {"id": 0},
        [{"id": 0}],
        [{"id": -1, "scale": 1}],
        [{"id": True, "scale": 1}],
        [{"id": 0, "scale": True}],
        [{"id": 0, "scale": 10**400}],
        [{"id": 0, "scale": 1}, {"id": 0, "scale": 2}],
        [1],
    ],
)
def test_malformed_selection_is_forwarded_but_never_recorded(value: Any) -> None:
    body = json.dumps({**CHAT, "lora": value}).encode()
    info = extract.analyze_request("chat", body)
    assert info.body == body and info.lora is None
    assert lora.effective(info.lora, info.lora_source, lora.parse_adapters(ADAPTERS)) == (None,) * 2


def test_refused_requests_did_not_run_with_an_adapter(ldash: Dash) -> None:
    body = {**CHAT, "model": "nope", "lora": [{"id": 0, "scale": 1}]}
    with ldash.client() as client:
        assert client.post("/v1/chat/completions", json=body).status_code >= 400
        row = ldash.wait_rows(1)[0]
        assert row["lora"] is None and row["lora_source"] is None
        assert client.get("/api/lora").json()["per_model"] == []


def test_32_bit_scales_match_the_ones_clients_send() -> None:
    listed = lora.parse_adapters([{"id": 0, "path": "a.gguf", "scale": 0.800000011920929}])
    assert listed and listed[0]["scale"] == 0.8


def test_servers_without_adapters_record_nothing(dash: Dash) -> None:
    with dash.client() as client:
        client.post("/v1/chat/completions", json=CHAT).raise_for_status()
        assert client.get("/api/lora").json()["per_model"] == []
    row = dash.wait_rows(1)[0]
    assert row["lora"] is None and row["lora_source"] is None


@pytest.mark.parametrize("path", ["/v1/chat/completions", "/v1/completions", "/v1/responses"])
def test_alias_forwards_the_served_model_with_its_adapters(
    ldash: Dash, fake: FakeGufo, path: str
) -> None:
    with ldash.client() as client:
        client.post(path, json={**CHAT, "model": "styled"}).raise_for_status()
    sent = _sent(fake, path)
    assert sent["model"] == MODEL and sent["lora"] == [{"id": 0, "scale": 0.5}]
    row = ldash.wait_rows(1)[0]
    assert _used(row) == [(0, 0.5, "style.gguf")] and row["lora_source"] == "alias"


def test_alias_yields_to_the_requests_own_selection(ldash: Dash, fake: FakeGufo) -> None:
    own = [{"id": 1, "scale": 3}]
    with ldash.client() as client:
        client.post("/v1/chat/completions", json={**CHAT, "model": "styled", "lora": own})
    assert _sent(fake)["lora"] == own and _sent(fake)["model"] == MODEL
    assert ldash.wait_rows(1)[0]["lora_source"] == "request"


def test_alias_is_refused_where_gufo_ignores_the_field(ldash: Dash, fake: FakeGufo) -> None:
    with ldash.client() as client:
        r = client.post("/v1/messages", json={**CHAT, "model": "styled"})
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "lora_alias_unsupported_endpoint"
    assert not [x for x in fake.requests if x.path == "/v1/messages"]


def test_aliases_are_listed_beside_the_served_models(ldash: Dash) -> None:
    with ldash.client() as client:
        listed = client.get("/v1/models").json()["data"]
        one = client.get("/v1/models/styled")
    ids = [m["id"] for m in listed]
    assert MODEL in ids and ids[-1] == "styled"
    served = next(m for m in listed if m["id"] == MODEL)
    assert {**served, "id": "styled"} == listed[-1]
    assert one.status_code != 200 or one.json()["id"] == "styled"


def test_aliases_route_and_list_with_several_backends(
    tmp_path: Path, fake: FakeGufo, fake_server: ServerThread
) -> None:
    fake.lora = [dict(a) for a in ADAPTERS]
    d = make_dash(
        tmp_path,
        fake_server.url,
        gufo_extra_backends=("http://127.0.0.1:9",),
        lora_aliases=ALIASES,
        enable_poller=True,
    )
    try:
        _wait(lambda: (e := d.ctx.poller.serving(model=MODEL)) and e.lora_adapters)
        with d.client() as client:
            assert "styled" in [m["id"] for m in client.get("/v1/models").json()["data"]]
            client.post("/v1/chat/completions", json={**CHAT, "model": "styled"}).raise_for_status()
            status = client.get("/api/status").json()["per_model"][MODEL]["lora_adapters"]
        assert [a["name"] for a in status] == ["style.gguf", "edit.gguf"]
        assert _used(d.wait_rows(1)[0]) == [(0, 0.5, "style.gguf")]
    finally:
        d.server.stop()


def test_projection_port_is_unchanged_by_lora(
    tmp_path: Path, fake: FakeGufo, fake_server: ServerThread
) -> None:
    d = make_projection_dash(tmp_path, fake_server.url, lora_aliases=ALIASES)
    port = d.settings.projection_port
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=30) as projected:
            ids = [m["id"] for m in projected.get("/v1/models").json()["data"]]
            assert ids and all(i.endswith("-projection") for i in ids)
            # Aliases belong to the main port: the name goes on as an unknown model.
            projected.post("/v1/chat/completions", json={**CHAT, "model": "styled"})
            assert _sent(fake)["model"] == "styled" and "lora" not in _sent(fake)
            projected.post("/v1/chat/completions", json=CHAT).raise_for_status()
            assert _sent(fake)["projection"] is True and "lora" not in _sent(fake)
        with d.client() as plain:
            plain.post("/v1/chat/completions", json={**CHAT, "model": "styled"})
        assert _sent(fake)["projection"] is False and _sent(fake)["lora"]
    finally:
        d.server.stop()


def test_defaults_can_be_replaced(ldash: Dash, fake: FakeGufo) -> None:
    def post(body: Any) -> httpx.Response:
        return client.post("/api/lora-adapters", json=body)

    new = [{"id": 0, "scale": 1}, {"id": 1, "scale": 0}]
    with ldash.client() as client:
        ok = post({"model": MODEL, "adapters": new})
        assert ok.status_code == 200
        assert [a["scale"] for a in ok.json()["lora_adapters"]] == [1.0, 0.0]
        assert [a["scale"] for a in fake.lora or []] == [1.0, 0.0]
        # A partial list would zero the rest in Gufo without saying so.
        assert post({"model": MODEL, "adapters": new[:1]}).status_code == 409
        assert post({"model": "other", "adapters": new}).status_code == 409
        assert post({"model": MODEL, "adapters": []}).status_code == 422
        assert post([]).status_code == 422
        client.post("/v1/chat/completions", json=CHAT).raise_for_status()
    assert _used(ldash.wait_rows(1)[0]) == [(0, 1.0, "style.gguf")]


def test_defaults_failure_is_reported(ldash: Dash, fake: FakeGufo) -> None:
    from starlette.responses import Response

    fake.override = lambda req, _: (
        Response(status_code=400)
        if req.method == "POST" and req.url.path == "/lora-adapters"
        else None
    )
    body = {"model": MODEL, "adapters": [{"id": 0, "scale": 1}, {"id": 1, "scale": 1}]}
    with ldash.client() as client:
        assert client.post("/api/lora-adapters", json=body).status_code == 502


def test_adapters_are_forgotten_while_gufo_is_down(ldash: Dash, fake: FakeGufo) -> None:
    fake.ready = False
    _wait(lambda: ldash.ctx.poller.lora_adapters is None)


def _row(conn: sqlite3.Connection, n: int, used: Any, projection: int | None, tps: float) -> None:
    rec = dict.fromkeys(extract.RECORD_COLUMNS)
    rec |= {
        "completed_at_ms": db.now_ms() - n,
        "model": "m",
        "http_status": 200,
        "completion_tokens": 100,
        "decode_ms": 100_000 / tps,
        "completion_tokens_per_second": tps,
        "projection": projection,
        "lora": json.dumps(used) if used is not None else None,
    }
    db.insert_request(conn, rec)


def test_comparisons_keep_adapters_and_projection_apart(dash: Dash) -> None:
    edit = [{"id": 1, "scale": 1.5, "name": "edit.gguf", "kind": "ablation"}]
    conn = db.connect(dash.db_path)
    for n, (used, projected, tps) in enumerate(
        [(None, 0, 80), ([], None, 80), (None, 1, 70), (edit, 0, 60), (edit, 0, 60), (edit, 1, 50)]
    ):
        _row(conn, n, used, projected, tps)
    conn.commit()
    conn.close()
    with dash.client() as client:
        compared = client.get("/api/lora").json()["per_model"][0]
        pair = client.get("/api/projection").json()["per_model"][0]
        feed = _adapted(client)
    assert [
        (bool(v["lora"]), v["projected"], v["requests"], round(v["decode_tps_weighted"]))
        for v in compared["variants"]
    ] == [(False, False, 2, 80), (False, True, 1, 70), (True, False, 2, 60), (True, True, 1, 50)]
    assert (pair["plain"]["requests"], pair["projected"]["requests"]) == (2, 1)
    assert len(feed) == 3 and feed[0]["lora"] == edit


def test_native_projection_is_not_reported_as_steered(dash: Dash) -> None:
    conn = db.connect(dash.db_path)
    _row(conn, 0, None, 2, 80)
    conn.commit()
    conn.close()
    with dash.client() as client:
        detail = client.get("/api/requests/1").json()
    assert detail["projection"] is False and detail["projection_native"] is True


@pytest.mark.parametrize("old_version", [3, 4])
def test_upgrade_adds_lora_columns(tmp_path: Path, old_version: int) -> None:
    path = str(tmp_path / "db.sqlite")
    db.init_db(path)
    with sqlite3.connect(path) as conn:
        conn.execute("ALTER TABLE request_stats DROP COLUMN lora")
        conn.execute("ALTER TABLE request_stats DROP COLUMN lora_source")
        conn.execute("INSERT INTO request_stats (model, projection) VALUES ('kept', 1)")
        conn.execute("UPDATE schema_version SET version=?", (old_version,))
    db.init_db(path)
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT version FROM schema_version").fetchone()[0] == db.SCHEMA_VERSION
        row = conn.execute("SELECT model, projection, lora, lora_source FROM request_stats")
        assert row.fetchone() == ("kept", 1, None, None)


def test_aliases_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    spec = {"a": {"model": "served", "lora": [{"id": 0, "scale": 1.5}, {"id": 1, "scale": 1}]}}
    monkeypatch.setenv("LORA_MODEL_ALIASES", json.dumps(spec))
    assert Settings.from_env().lora_aliases == (
        lora.LoraAlias("a", "served", ((0, 1.5), (1, 1.0))),
    )
    monkeypatch.setenv("LORA_MODEL_ALIASES", " ")
    assert Settings.from_env().lora_aliases == ()


@pytest.mark.parametrize(
    "text",
    [
        "{",
        "[]",
        '{"a": 1}',
        '{"a": {"model": "m", "lora": []}}',
        '{"a b": {"model": "m", "lora": [{"id": 0, "scale": 1}]}}',
        '{"a": {"model": "a", "lora": [{"id": 0, "scale": 1}]}}',
    ],
)
def test_bad_aliases_stop_startup(text: str) -> None:
    with pytest.raises(ValueError, match="LORA_MODEL_ALIASES"):
        lora.parse_aliases(text)
