"""GPU context losses, the Server-Timing TTFT, and which server the observer follows."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
from starlette.responses import JSONResponse

from app import db, extract
from app.cache_pressure import CacheLogSummary, read_cache_pressure
from app.db import StatsWriter
from app.poller import Poller
from scripts import observe_gufo_cache as observer

from .conftest import MODEL, Dash, FakeGufo, ServerThread, make_dash

STAMP = "2026-11-29T07:46:46.000000000Z 2026-11-29 07:46:46 "
CACHE = STAMP + "[INFO] [cache] schema=component-cache-v1 "
STALL = (
    STAMP + "[ERROR] [scheduler] event=device_lost remedy=restart "
    "reason=scheduler made no progress for 120000 ms"
)
LOST = {"status": "device_lost", "error": {"code": "device_lost", "message": "x"}}


# -- Server-Timing ----------------------------------------------------------- #


@pytest.mark.parametrize(
    ("header", "value"),
    [
        ("ttft;dur=41.009, inter_token;dur=17.299, max_inter_token;dur=19.032", 41.009),
        ("inter_token;dur=17.2, ttft;dur=3", 3.0),
        ("ttft;dur=0.000, inter_token;dur=0.000", None),  # no token was produced
        ("not_ttft;dur=5", None),
        ("ttft;dur=abc", None),
        ("", None),
        (None, None),
    ],
)
def test_server_timing_ttft(header: str | None, value: float | None) -> None:
    assert extract.server_timing_ttft(header) == value


# -- component-cache-v1 events ----------------------------------------------- #


def test_component_cache_pressure_is_counted() -> None:
    s = CacheLogSummary("0.43.0", "info")
    for line in (
        "event=configured sessions=4 snapshot_entries=128 capacity_bytes=4294967296",
        "event=retention action=0 reason=0 tokens=5 unique_bytes_freed=0 ledger_bytes=900",
        "event=retention action=2 reason=1 tokens=5 unique_bytes_freed=70 ledger_bytes=800",
        "event=retention action=2 reason=2 tokens=5 unique_bytes_freed=60 ledger_bytes=750",
        # Replaced by a newer copy and shut down: not pressure.
        "event=retention action=2 reason=3 tokens=5 unique_bytes_freed=1 ledger_bytes=740",
        "event=retention action=2 reason=9 tokens=5 unique_bytes_freed=1 ledger_bytes=730",
        "event=retention action=1 reason=1 tokens=5 unique_bytes_freed=0 ledger_bytes=720",
        "event=snapshot_skipped reason=1 tokens=5 bytes=9",
        "event=disk_entry_evicted reason=admission tokens=7 checkpoint_id=3 payload_bytes=55",
        "event=persistence_skipped reason=CANARY tokens=7 source=demotion",
    ):
        s.feed(CACHE + line)
    state = s.state
    assert (state["ram_entry_evictions"], state["ram_skipped"]) == (2, 2)
    assert (state["disk_lru_evictions"], state["disk_skipped"]) == (1, 1)
    assert state["ram_last_retained_bytes"] == 720
    assert [(e["tier"], e["action"], e["reason"], e["bytes"]) for e in state["events"]] == [
        ("ram", "removed", "byte_capacity", 70),
        ("ram", "removed", "entry_capacity", 60),
        ("ram", "skipped", "byte_capacity", None),
        ("ram", "skipped", "capture_failure", 9),
        ("disk", "removed", "admission", 55),
        ("disk", "skipped", "other", None),
    ]
    assert "CANARY" not in json.dumps(state)


def test_losses_in_the_log_keep_only_their_kind(tmp_path: Path) -> None:
    s = CacheLogSummary("0.43.0", "info")
    s.feed(STALL)
    s.feed(STAMP + "[ERROR] [server] event=device_lost_shutdown exit_status=75 timeout_s=10")
    s.feed(STAMP + "[ERROR] [scheduler] event=device_lost remedy=restart reason=CANARY /path")
    s.feed(STAMP + "[INFO] [http] prompt=event=device_lost remedy=restart")
    assert [loss["reason"] for loss in s.state["device_losses"]] == ["stalled", "context_lost"]
    assert "CANARY" not in json.dumps(s.state)
    s.state["device_losses"].append({"ts_ms": 5, "reason": "CANARY", "ports": ["x", 8088, 0]})
    path = tmp_path / "state.json"
    path.write_text(json.dumps(s.state))
    assert read_cache_pressure(str(path), 1)["device_losses"][-1] == {
        "ts_ms": 5,
        "reason": None,
        "ports": [8088],
    }


# -- observer ---------------------------------------------------------------- #


def container(name: str, started: str, port: str, **extra: Any) -> dict[str, Any]:
    return {
        "id": name,
        "running": True,
        "started": f"2026-12-17T{started}.583518310Z",
        "version": "1",
        "args": ["/src/build/gufo", "serve", "--port", port, "llm"],
        "entrypoint": None,
        "network": "bridge",
        "ports": {f"{port}/tcp": [{"HostIp": "", "HostPort": port}]},
        **extra,
    }


def test_only_gufo_servers_are_followed(monkeypatch: pytest.MonkeyPatch) -> None:
    found = [
        container("old", "01:00:00", "8085"),
        container("db", "09:00:00", "1", args=["postgres"]),
        container("shell", "09:00:00", "1", args=["gufo", "chat"]),
        container("image", "02:00:00", "8086", entrypoint=["gufo"], args=["serve", "--port=8086"]),
        container("down", "09:00:00", "8087", running=False),
    ]
    monkeypatch.setattr(observer, "inspect", lambda *ids: found)
    monkeypatch.setattr(observer.subprocess, "check_output", lambda *a, **k: "a b")
    assert [m["id"] for m in observer.running_servers()] == ["image", "old"]


def test_host_ports() -> None:
    published = {"8080/tcp": [{"HostPort": "9000"}, {"HostPort": "9000"}, {"HostPort": "8094"}]}
    assert observer.host_ports({"args": ["serve"], "ports": published}) == [8094, 9000]
    assert observer.host_ports({"args": ["serve", "--port=81"], "network": "host"}) == [81]
    assert observer.host_ports({"args": ["serve"], "ports": None}) == []


def test_auto_reads_the_newest_server_and_every_loss(monkeypatch: pytest.MonkeyPatch) -> None:
    new, old = container("new", "02:00:00", "8086"), container("old", "01:00:00", "8085")
    calls: list[tuple[str, ...]] = []

    def replay(meta: dict[str, Any], *window: str) -> tuple[CacheLogSummary, bool]:
        calls.append((meta["id"], *window))
        s = CacheLogSummary("1", "info")
        if "--since" in window:
            s.feed(CACHE + "event=configured sessions=2 capacity_bytes=100")
        if meta["id"] == "old":
            s.feed(STALL)
        return s, True

    monkeypatch.setattr(observer, "running_servers", lambda: [new, old])
    monkeypatch.setattr(observer, "replay", replay)
    state = observer.observe("auto", 50)
    # The startup line scrolled out of the tail: read back, then carried.
    assert state["ram_capacity_bytes"] == 100 and state["ram_entry_evictions"] == 0
    assert state["ports"] == [8086]
    assert [(loss["reason"], loss["ports"]) for loss in state["device_losses"]] == [
        ("stalled", [8085])
    ]
    assert len(calls) == 3
    calls.clear()
    assert observer.observe("auto", 50, state)["ram_capacity_bytes"] == 100
    assert len(calls) == 2
    # A restart is a new run, so nothing is carried over.
    new["started"] = "2026-12-17T03:00:00.5Z"
    calls.clear()
    observer.observe("auto", 50, state)
    assert len(calls) == 3


def test_auto_without_a_server_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(observer, "running_servers", list)
    with pytest.raises(ValueError):
        observer.observe("auto", 50)


# -- recording --------------------------------------------------------------- #


def losses(path: str) -> list[tuple[Any, ...]]:
    conn = sqlite3.connect(path)
    try:
        return conn.execute(
            "SELECT ts, model, detail FROM events WHERE kind = 'device_lost' ORDER BY ts"
        ).fetchall()
    finally:
        conn.close()


def test_one_loss_is_recorded_once(tmp_path: Path) -> None:
    path = str(tmp_path / "d.sqlite")
    db.init_db(path)
    conn = db.connect(path)
    t = 1_000_000
    db.insert_device_lost(conn, t, MODEL, None, 0)
    db.insert_device_lost(conn, t - 4_000, MODEL, "stalled", 0)  # the log adds the reason
    db.insert_device_lost(conn, t + 5_000, MODEL, None, 0)
    db.insert_device_lost(conn, t, "other", None, 0)
    db.insert_device_lost(conn, t + 60_000, MODEL, None, 0)
    db.insert_device_lost(conn, t - 500_000, MODEL, None, t - 400_000)  # past retention
    db.insert_event(conn, t + 90_000, "stats_cleared", None, None)
    db.insert_device_lost(conn, t + 80_000, "cleared", None, 0)
    conn.commit()
    conn.close()
    assert sorted(losses(path), key=str) == [
        (t, MODEL, "stalled"),
        (t, "other", None),
        (t + 60_000, MODEL, None),
    ]


def test_readiness_and_the_log_report_one_loss(
    tmp_path: Path, fake_server: ServerThread, fake: FakeGufo
) -> None:
    path = str(tmp_path / "d.sqlite")
    db.init_db(path)
    logged: list[dict[str, Any]] = []

    async def override(request: Any, body: bytes) -> Any:
        return JSONResponse(LOST, 503) if lost and request.url.path == "/ready" else None

    lost = False
    fake.override = override

    async def run() -> None:
        nonlocal lost
        writer = StatsWriter(path, 100, 90)
        writer.start()
        async with httpx.AsyncClient() as client:
            poller = Poller(
                fake_server.url, client, writer, lambda: 0, 5, logged_losses=lambda: logged
            )
            await poller.poll_once()
            lost = True
            await poller.poll_once()
            await poller.poll_once()
            assert poller.online is False and poller.last_error == "device_lost"
            port = int(fake_server.url.rsplit(":", 1)[1])
            now = db.now_ms()
            logged.append({"ts_ms": now - 2_000, "reason": "stalled", "ports": [port]})
            logged.append({"ts_ms": now - 90_000, "reason": "stalled", "ports": [1]})
            poller.record_logged_losses()
            poller.record_logged_losses()
        await writer.stop(5)

    asyncio.run(run())
    assert [(m, d) for _, m, d in losses(path)] == [(MODEL, "stalled")]


def test_a_failing_request_reports_the_loss(
    tmp_path: Path, fake_server: ServerThread, fake: FakeGufo
) -> None:
    state = tmp_path / "state.json"
    summary = CacheLogSummary("1", "info")
    summary.feed(CACHE + "event=configured sessions=2 capacity_bytes=100")
    port = int(fake_server.url.rsplit(":", 1)[1])
    summary.state.update(observer_ok=True, updated_at_ms=int(time.time() * 1000), ports=[port])
    state.write_text(json.dumps(summary.state))

    async def override(request: Any, body: bytes) -> Any:
        return JSONResponse(LOST, 503) if request.url.path == "/v1/chat/completions" else None

    fake.override = override
    d: Dash = make_dash(
        tmp_path, fake_server.url, enable_poller=True, gufo_cache_state_path=str(state)
    )
    try:
        with d.client() as client:
            deadline = time.time() + 5
            while client.get("/api/status").json()["model"] is None and time.time() < deadline:
                time.sleep(0.05)
            chat = {"model": MODEL, "messages": [{"role": "user", "content": "x"}]}
            for _ in range(2):
                assert client.post("/v1/chat/completions", json=chat).status_code == 503
            assert [r["error_code"] for r in d.wait_rows(2)] == ["device_lost"] * 2
            status = client.get("/api/status").json()
            assert [(x["model"], x["detail"]) for x in status["device_losses"]] == [(MODEL, None)]
            assert status["cache_pressure"]["model"] == MODEL
            kinds = [e["kind"] for e in client.get("/api/events").json()["events"]]
            assert kinds.count("device_lost") == 1
    finally:
        d.server.stop()
