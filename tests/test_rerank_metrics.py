"""Known counter totals, attribution, restarts and the history boundary."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx
import pytest

from app import db, prom, rerank
from app.db import StatsWriter
from app.poller import Poller

MODEL = "hindsight-ai/hs-rerank-1"


def counters(ok=10, error=0, cancelled=0, documents=20, tokens=100, seconds=1.0):
    count = ok + error + cancelled
    text = "\n".join(
        f'gufo_rerank_requests_total{{status="{s}"}} {v}'
        for s, v in (
            ("ok", ok),
            ("error", error),
            ("cancelled", cancelled),
            ("invalid", 0),
            ("device_lost", 0),
        )
    )
    return prom.parse_prometheus(
        text
        + f"""
gufo_rerank_documents_total {documents}
gufo_rerank_input_tokens_total {tokens}
gufo_rerank_request_seconds_sum {seconds}
gufo_rerank_request_seconds_count {count}
gufo_rerank_requests_in_flight 2
gufo_rerank_request_seconds_bucket{{le="0.1"}} {ok}
gufo_rerank_request_seconds_bucket{{le="+Inf"}} {count}
"""
    )


def test_missing_and_invalid_counters_remain_unknown():
    assert rerank.read({}) is None
    bad = counters()
    bad["gufo_rerank_documents_total"] = -1
    assert rerank.read(bad) is None
    bad["gufo_rerank_documents_total"] = float("nan")
    assert rerank.read(bad) is None


def test_polling_known_totals_resets_and_gaps(tmp_path: Path):
    path = str(tmp_path / "stats.sqlite")
    db.init_db(path)

    async def run():
        writer = StatsWriter(path, 100, 90)
        writer.start()
        async with httpx.AsyncClient() as client:
            poller = Poller("http://engine-a", client, writer, lambda: 0, 3)
            poller.rerank_model = MODEL
            poller.online = True
            poller._on_metrics(counters(), 1000)
            assert poller.status()["rerankers"][0]["requests"] == 10
            poller._on_metrics(
                counters(ok=12, error=1, cancelled=1, documents=29, tokens=220, seconds=1.8), 2000
            )
            await writer.flush()
            conn = db.connect(path)
            totals = rerank.summary(conn, 0, 3000)["per_model"][0]
            assert totals["requests"] == 4
            assert totals["ok"] == 2 and totals["error"] == 1 and totals["cancelled"] == 1
            assert totals["documents"] == 9 and totals["input_tokens"] == 120
            assert totals["mean_ms"] == pytest.approx(200)
            assert totals["seconds_count"] == 4 and totals["buckets"]["+Inf"] == 4
            assert rerank.summary(conn, 1500, 3000)["per_model"] == []
            # A restart is a fresh baseline, never a negative delta or a
            # backdated count of all requests served before the first poll.
            poller._on_metrics(counters(ok=1, documents=2, tokens=10, seconds=0.1), 3000)
            poller._on_metrics(counters(ok=3, documents=6, tokens=30, seconds=0.3), 4000)
            await writer.flush()
            assert rerank.summary(conn, 0, 5000)["per_model"][0]["requests"] == 6
            poller._on_metrics({}, 5000)
            assert poller.status()["rerankers"] == []
            poller._on_metrics(counters(ok=100), 6000)
            await writer.flush()
            assert rerank.summary(conn, 0, 7000)["per_model"][0]["requests"] == 6
            poller.reset_baseline()
            assert poller._rerank_previous is None
            conn.close()
        await writer.stop(5)

    asyncio.run(run())


def test_migration_retention_and_clear(tmp_path: Path):
    path = str(tmp_path / "v3.sqlite")
    db.init_db(path)
    conn = db.connect(path)
    conn.execute("DROP TABLE rerank_intervals")
    conn.execute("UPDATE schema_version SET version=3")
    conn.execute("INSERT INTO events(ts,kind) VALUES (123,'existing')")
    conn.commit()
    conn.close()
    db.init_db(path)
    conn = db.connect(path)
    assert conn.execute("SELECT version FROM schema_version").fetchone()[0] == db.SCHEMA_VERSION
    assert conn.execute("SELECT kind FROM events").fetchone()[0] == "existing"
    values = rerank.difference(rerank.read(counters(ok=12)), rerank.read(counters()))
    conn.execute(
        "INSERT INTO rerank_intervals VALUES (?,?,?,?,?)",
        (1000, 2000, "a", MODEL, json.dumps(values)),
    )
    conn.commit()
    assert rerank.summary(conn, 0, 3000)["per_model"][0]["requests"] == 2
    db.prune(conn, 1, 200_000_000)
    assert conn.execute("SELECT count(*) FROM rerank_intervals").fetchone()[0] == 0
    conn.execute(
        "INSERT INTO rerank_intervals VALUES (?,?,?,?,?)",
        (1000, 2000, "a", MODEL, json.dumps(values)),
    )
    db.clear_all(conn)
    assert conn.execute("SELECT count(*) FROM rerank_intervals").fetchone()[0] == 0
    conn.close()


def test_two_engines_do_not_duplicate_a_shared_rerank_service(tmp_path: Path):
    path = str(tmp_path / "multi.sqlite")
    db.init_db(path)

    async def run():
        writer = StatsWriter(path, 100, 90)
        writer.start()

        async def endpoint(request):
            if request.url.path == "/ready":
                return httpx.Response(200, json={"status": "ready", "model": request.url.host})
            if request.url.path == "/v1/models":
                models = [{"id": request.url.host}]
                if request.url.host == "a":
                    models.append({"id": MODEL, "capability": "rerank"})
                return httpx.Response(200, json={"data": models})
            return httpx.Response(
                200,
                text="\n".join(f"{k} {v}" for k, v in counters().items())
                if request.url.host == "a"
                else "",
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(endpoint)) as client:
            poller = Poller(
                "http://a", client, writer, lambda: 0, 3, backend_urls=("http://a", "http://b")
            )
            await poller.poll_once()
            rows = poller.status()["rerankers"]
            assert len(rows) == 1 and rows[0]["model"] == MODEL and rows[0]["requests"] == 10
        await writer.stop(5)

    asyncio.run(run())


def test_history_api_is_shared_by_both_dashboard_ports(tmp_path, fake_server):
    from .conftest import make_projection_dash

    dash = make_projection_dash(tmp_path, fake_server.url)
    try:
        conn = db.connect(dash.db_path)
        values = rerank.difference(
            rerank.read(
                counters(ok=12, error=1, cancelled=1, documents=29, tokens=220, seconds=1.8)
            ),
            rerank.read(counters()),
        )
        conn.execute(
            "INSERT INTO rerank_intervals VALUES (?,?,?,?,?)",
            (1000, 2000, "one-engine", MODEL, json.dumps(values)),
        )
        conn.commit()
        conn.close()
        with (
            dash.client() as plain,
            httpx.Client(base_url=f"http://127.0.0.1:{dash.settings.projection_port}") as projected,
        ):
            path = "/api/rerank?start_ms=0&end_ms=3000"
            a, b = plain.get(path), projected.get(path)
            assert a.status_code == b.status_code == 200
            assert a.json() == b.json()
            result = a.json()["per_model"][0]
            assert result["requests"] == 4 and result["mean_ms"] == pytest.approx(200)
            assert plain.get(path + "&model=unrelated-llm").json() == a.json()
            assert plain.get("/api/rerank?start_ms=1000").status_code == 422
    finally:
        dash.server.stop()
