"""Gufo's live sessions: parsing, totals and the endpoint."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import pytest

from app import sessions

from .conftest import MODEL, Dash, FakeGufo, ServerThread, fixture_bytes, make_dash


def slot(ident: int, **fields: Any) -> dict[str, Any]:
    decoded = fields.pop("decoded", 0)
    return {
        "id": ident,
        "n_ctx": 1000,
        "is_processing": False,
        "id_task": 77,
        "prompt": "CANARY",
        "next_token": [{"n_decoded": decoded}],
        **fields,
    }


METRICS = (
    b'gufo_slot_prompt_tokens_total{slot="0"} 16802\n'
    b'gufo_slot_prefill_seconds_total{slot="0"} 4\n'
    b'gufo_slot_generated_tokens_total{slot="0"} 1990\n'
    b'gufo_slot_decode_seconds_total{slot="0"} 10\n'
    b'gufo_slot_prompt_tokens_total{slot="1"} 0\n'
    b'gufo_slot_prefill_seconds_total{slot="1"} 0\n'
)


def test_phases_count_cached_tokens_once() -> None:
    prefill = slot(
        0,
        is_processing=True,
        n_prompt_tokens=800,
        n_prompt_tokens_cache=300,
        n_prompt_tokens_processed=200,
        prompt_ms=100,
    )
    generating = {**prefill, "id": 1, "n_prompt_tokens_processed": 500, "predicted_ms": 500}
    generating["next_token"] = [{"n_decoded": 50}]
    found = sessions.describe([prefill, generating, slot(2)], {})
    assert found is not None
    first, second, idle = (s["current"] for s in found)
    assert (first["phase"], first["prompt_done_tokens"], first["cached_tokens"]) == (
        "prefill",
        500,
        300,
    )
    assert first["prefill_tps"] == 2000 and first["decode_tps"] is None
    assert first["context_used_pct"] == 50
    assert (second["phase"], second["decode_tps"], second["context_used_pct"]) == (
        "generating",
        100,
        85,
    )
    assert idle is None and found[2]["since_start"] is None
    assert "CANARY" not in json.dumps(found) and "77" not in json.dumps(found)


@pytest.mark.parametrize("body", [None, {}, [], [{"id": 0, "prompt": ""}], ["x"]])
def test_servers_without_live_sessions(body: Any) -> None:
    assert sessions.describe(body, {}) is None


def test_sessions_endpoint(tmp_path: Path, fake_server: ServerThread, fake: FakeGufo) -> None:
    fake.slots = json.dumps([slot(0), slot(1)]).encode()
    fake.metrics_text = fixture_bytes("metrics_before") + b"\n" + METRICS
    d: Dash = make_dash(tmp_path, fake_server.url, enable_poller=True)
    try:
        with d.client() as client:
            engines: list[dict[str, Any]] = []
            deadline = time.time() + 5
            while time.time() < deadline:
                r = client.get("/api/sessions")
                engines = r.json()["engines"]
                if engines and (engines[0]["sessions"] or [{}])[0].get("since_start"):
                    break
                time.sleep(0.05)
            assert r.headers["cache-control"] == "no-store"
            assert engines[0]["model"] == MODEL
            first, second = engines[0]["sessions"]
            assert first["since_start"] == {
                "prompt_tokens": 16802,
                "generated_tokens": 1990,
                "prefill_tps": 4200.5,
                "decode_tps": 199,
            }
            assert second["since_start"]["prefill_tps"] is None
            fake.slots = b"not json"
            assert client.get("/api/sessions").json()["engines"][0]["sessions"] is None
    finally:
        d.server.stop()
