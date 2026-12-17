"""Dashboard JSON API (`/api/*`). Same-origin only; no CORS."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING, Annotated, Any

import httpx
from fastapi import APIRouter, Body, HTTPException, Query, Request
from fastapi.responses import JSONResponse, Response

from . import lora, rerank, stats
from .cache_pressure import read_cache_pressure
from .db import connect, now_ms
from .poller import compute_unattributed
from .version import dashboard_version

if TYPE_CHECKING:
    from .main import AppContext

router = APIRouter(prefix="/api")

ClearBody = Annotated[Any, Body()]
RangeQ = Query("24h", pattern="^(1h|24h|7d|30d|all)$")
ModelQ = Query(None, max_length=128)
WindowTimestamp = Annotated[int | None, Query(ge=0, le=253_402_300_799_999)]


def _ctx(request: Request) -> AppContext:
    ctx: AppContext = request.app.state.ctx
    return ctx


@contextmanager
def _read(request: Request) -> Iterator[sqlite3.Connection]:
    conn = connect(_ctx(request).settings.database_path, readonly=True)
    try:
        yield conn
    finally:
        conn.close()


def _model(model: str | None) -> str | None:
    return model or None


def _window(start_ms: int | None, end_ms: int | None) -> tuple[int, int] | None:
    if start_ms is None and end_ms is None:
        return None
    if start_ms is None or end_ms is None or end_ms <= start_ms:
        raise HTTPException(422, "provide start_ms and end_ms with start_ms < end_ms")
    return start_ms, end_ms


@router.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@router.get("/host-status")
def host_status(request: Request) -> dict[str, Any]:
    return _ctx(request).host_telemetry.snapshot()


# Sanity bounds only. Which sizes are allowed is the controller's decision:
# it advertises its list in /state and rejects anything else with 422.
CONTEXT_MIN = 512
CONTEXT_MAX = 16_777_216
SESSIONS_MAX = 64
# Controller statuses that describe the request; anything else is a gateway fault.
_CONTROLLER_PASSTHROUGH = frozenset({409, 422})


def _controller_detail(response: httpx.Response, fallback: str) -> str:
    try:
        body = response.json()
    except ValueError:
        return fallback
    detail = body.get("detail") if isinstance(body, dict) else None
    return detail if isinstance(detail, str) and detail else fallback


@router.get("/context-profile")
async def context_profile(request: Request) -> dict[str, Any]:
    ctx = _ctx(request)
    if not ctx.settings.gufo_control_url:
        return {"available": False}
    try:
        response = await ctx.client.get(ctx.settings.gufo_control_url + "/state", timeout=3.0)
        response.raise_for_status()
        state = response.json()
    except (httpx.HTTPError, ValueError):
        return {"available": False}
    if not isinstance(state, dict):
        return {"available": False}
    return {**state, "available": True}


@router.post("/context-profile")
async def switch_context_profile(request: Request, payload: ClearBody) -> dict[str, Any]:
    ctx = _ctx(request)
    if not ctx.settings.gufo_control_url:
        raise HTTPException(404, "context control is not configured")
    value = payload.get("context_tokens") if isinstance(payload, dict) else None
    if type(value) is not int or not CONTEXT_MIN <= value <= CONTEXT_MAX:
        raise HTTPException(422, "context_tokens must be one of the controller's profiles")
    body: dict[str, int] = {"context_tokens": value}
    sessions = payload.get("sessions") if isinstance(payload, dict) else None
    if sessions is not None:
        if type(sessions) is not int or not 1 <= sessions <= SESSIONS_MAX:
            raise HTTPException(422, "sessions must be one of the controller's session counts")
        body["sessions"] = sessions
    try:
        response = await ctx.client.post(
            ctx.settings.gufo_control_url + "/switch",
            json=body,
            timeout=10.0,
        )
    except httpx.HTTPError:
        raise HTTPException(503, "context controller is unavailable") from None
    if not response.is_success:
        detail = _controller_detail(response, "context switch failed")
        code = response.status_code if response.status_code in _CONTROLLER_PASSTHROUGH else 502
        raise HTTPException(code, detail)
    try:
        result = response.json()
    except ValueError:
        result = None
    return result if isinstance(result, dict) else {"context_tokens": value}


@router.post("/model-config")
async def load_model_config(request: Request, payload: ClearBody) -> dict[str, Any]:
    """Load another model config (which Gufo servers are resident)."""
    ctx = _ctx(request)
    if not ctx.settings.gufo_control_url:
        raise HTTPException(404, "context control is not configured")
    name = payload.get("config") if isinstance(payload, dict) else None
    if not isinstance(name, str) or not 0 < len(name) <= 64:
        raise HTTPException(422, "config must be one of the controller's configs")
    try:
        response = await ctx.client.post(
            ctx.settings.gufo_control_url + "/load", json={"config": name}, timeout=10.0
        )
    except httpx.HTTPError:
        raise HTTPException(503, "context controller is unavailable") from None
    if not response.is_success:
        detail = _controller_detail(response, "config load failed")
        code = response.status_code if response.status_code in _CONTROLLER_PASSTHROUGH else 502
        raise HTTPException(code, detail)
    try:
        result = response.json()
    except ValueError:
        result = None
    return result if isinstance(result, dict) else {"config": name}


DEVICE_LOSS_WINDOW_MS = 7 * 86_400_000


@router.get("/status")
def status(request: Request, response: Response) -> dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    ctx = _ctx(request)
    poller = ctx.poller
    inflight = ctx.inflight.snapshot()
    now = now_ms()
    per_model: dict[str, int] = {}
    for f in inflight:
        per_model[f.model or ""] = per_model.get(f.model or "", 0) + 1
    recorded = None
    if poller.baseline is not None:
        with _read(request) as conn:
            recorded = stats.unattributed_window(
                conn,
                poller.baseline.ts,
                poller.baseline.window_end,
                prompt_excludes_cached=poller.baseline.prompt_excludes_cached,
            )
    with _read(request) as conn:
        losses = stats.device_losses(conn, now - DEVICE_LOSS_WINDOW_MS)
    writer = ctx.writer
    pressure = read_cache_pressure(ctx.settings.gufo_cache_state_path, now)
    if pressure.pop("device_losses", None) is not None:
        # Which server these diagnostics describe; null when it is not watched.
        engine = poller.engine_on(pressure["ports"])
        pressure["model"] = engine.model if engine else None
    return {
        "version": dashboard_version(),
        # Gufo publishes no version over HTTP; the observer's state file is
        # the only source, so the header readout survives a stale file.
        "gufo_version": pressure.get("gufo_version"),
        **poller.status(),
        "cache_pressure": pressure,
        "device_losses": losses,
        "capabilities": {
            "live_requests": poller.requests_processing is not None
            and poller.requests_deferred is not None,
            "cache_pressure": pressure["available"]
            and (pressure.get("ram_configured") or pressure.get("disk_configured")),
        },
        "in_flight": {
            "count": len(inflight),
            "per_model": per_model,
            "items": [
                {
                    "id": f.id,
                    "question": f.question,
                    "question_truncated": f.question_truncated,
                    "endpoint": f.endpoint,
                    "model": f.model,
                    "is_streaming": f.is_streaming,
                    "started_at_ms": f.started_at_ms,
                    "elapsed_ms": now - f.started_at_ms,
                    "phase": f.phase,
                    "prompt_progress": f.prompt_progress,
                }
                for f in sorted(inflight, key=lambda f: f.started_at_ms)
            ],
        },
        "unattributed": compute_unattributed(
            poller.baseline,
            recorded,
            len(inflight) + writer.queue.qsize() + int(poller.upstream_busy),
            ctx.settings.unattributed_threshold,
        ),
        "pipeline": {
            "stats_written": writer.counters.stats_written,
            "stats_dropped_queue_full": writer.counters.stats_dropped_queue_full,
            "stats_extraction_errors": writer.counters.stats_extraction_errors,
            "stats_write_errors": writer.counters.stats_write_errors,
            "queue_size": writer.queue.qsize(),
        },
        "content_capture": {
            "enabled": ctx.settings.capture_content,
            "retention_days": ctx.settings.content_retention_days,
            "max_bytes": ctx.settings.content_max_bytes,
        },
        "listener": {
            # Which socket served this request: the page shows it so the two
            # ports never look alike.
            "projection": bool(request.scope.get("state", {}).get("projection_port")),
            "dashboard_port": ctx.settings.dashboard_port,
            "projection_port": ctx.settings.projection_port,
        },
        "lora_aliases": [
            {"id": a.id, "model": a.model, "lora": a.entries()} for a in ctx.settings.lora_aliases
        ],
        "retention_days": ctx.settings.retention_days,
        "poll_interval_seconds": ctx.settings.poll_interval_seconds,
        "now_ms": now,
    }


@router.get("/models")
def models(request: Request) -> dict[str, Any]:
    with _read(request) as conn:
        seen = stats.models(conn)
    current = _ctx(request).poller.model
    if current and current not in seen:
        seen.append(current)
    backends = _ctx(request).proxy.backends
    serving = (
        [m["id"] for m in backends.merged_models()["data"]]
        if backends is not None
        else ([current] if current else [])
    )
    known = sorted(set(seen) | set(serving))
    poller = _ctx(request).poller
    if _ctx(request).settings.enable_poller and poller.last_poll_ms is not None:
        ready = (
            set(poller.status()["per_model"])
            if poller.backend_pollers
            else ({current} if poller.online else set())
        )
        serving = [model for model in serving if model in ready]
    return {"models": known, "current": current, "serving": serving}


@router.get("/summary")
def summary(request: Request, range: str = RangeQ, model: str | None = ModelQ) -> dict[str, Any]:
    with _read(request) as conn:
        return stats.summary(conn, range, _model(model), now_ms())


@router.get("/timeseries")
def timeseries(
    request: Request,
    range: str = RangeQ,
    bucket: str = Query("auto", pattern=r"^(auto|[0-9]{4,12})$"),
    model: str | None = ModelQ,
    start_ms: WindowTimestamp = None,
    end_ms: WindowTimestamp = None,
) -> dict[str, Any]:
    if bucket != "auto" and int(bucket) < 1000:
        raise HTTPException(422, "bucket must be at least 1000 milliseconds")
    with _read(request) as conn:
        try:
            return stats.timeseries(
                conn, range, _model(model), now_ms(), bucket, window=_window(start_ms, end_ms)
            )
        except stats.TooManyBuckets as exc:
            raise HTTPException(422, str(exc)) from None


@router.get("/diagnostic-requests")
def diagnostic_requests(
    request: Request,
    start_ms: int = Query(ge=0, le=253_402_300_799_999),
    end_ms: int = Query(ge=0, le=253_402_300_799_999),
    model: str | None = ModelQ,
    limit: int = Query(1500, ge=2, le=2000),
) -> dict[str, Any]:
    _window(start_ms, end_ms)
    with _read(request) as conn:
        return stats.diagnostic_requests(conn, start_ms, end_ms, _model(model), limit)


@router.get("/activity")
def activity(
    request: Request,
    limit: int = Query(100, ge=1, le=500),
    before: str | None = Query(None, pattern=r"^\d+:(request|event):\d+$"),
    after: str | None = Query(None, pattern=r"^\d+:(request|event):\d+$"),
    model: str | None = ModelQ,
    start_ms: WindowTimestamp = None,
    end_ms: WindowTimestamp = None,
    contributor: str | None = Query(None, max_length=64),
    series_model: str | None = Query(None, max_length=128),
    request_id: int | None = Query(None, ge=1, le=2**63 - 1),
    ttft_over_ms: float | None = Query(None, ge=0, allow_inf_nan=False),
    filter: str = Query(
        "all", pattern="^(all|errors|vision|streaming|projection|lora|cancelled|content|partial)$"
    ),
) -> dict[str, Any]:
    if before and after:
        raise HTTPException(400, "use either before or after")
    if contributor is not None and contributor not in stats.ACTIVITY_CONTRIBUTORS:
        raise HTTPException(422, "unknown chart contributor metric")
    with _read(request) as conn:
        return stats.activity(
            conn,
            limit=limit,
            before=before,
            after=after,
            model=_model(model),
            filter_=filter,
            content_cutoff_ms=now_ms() - _ctx(request).settings.content_retention_days * 86_400_000,
            window=_window(start_ms, end_ms),
            contributor=contributor,
            series_model=series_model,
            request_id=request_id,
            ttft_over_ms=ttft_over_ms,
        )


@router.get("/requests/{ident}")
def request_detail(request: Request, ident: int) -> dict[str, Any]:
    with _read(request) as conn:
        row = stats.request_detail(conn, ident)
    if row is None:
        raise HTTPException(404, "not found")
    return row


@router.get("/requests/{ident}/content")
def request_content(request: Request, ident: int) -> JSONResponse:
    cutoff = now_ms() - _ctx(request).settings.content_retention_days * 86_400_000
    with _read(request) as conn:
        if conn.execute("SELECT 1 FROM request_stats WHERE id=?", (ident,)).fetchone() is None:
            return JSONResponse(
                {"detail": "not found"}, status_code=404, headers={"Cache-Control": "no-store"}
            )
        row = conn.execute("SELECT * FROM request_content WHERE request_id=?", (ident,)).fetchone()
    data = dict(row) if row else {"status": "unavailable", "question": None, "answer": None}
    if (
        row
        and row["captured_at_ms"] < cutoff
        and row["status"] not in ("disabled", "deleted", "expired")
    ):
        data.update(status="expired", question=None, answer=None)
    return JSONResponse(data, headers={"Cache-Control": "no-store"})


@router.delete("/requests/{ident}/content")
async def delete_request_content(request: Request, ident: int) -> JSONResponse:
    with _read(request) as conn:
        if conn.execute("SELECT 1 FROM request_stats WHERE id=?", (ident,)).fetchone() is None:
            return JSONResponse(
                {"detail": "not found"}, status_code=404, headers={"Cache-Control": "no-store"}
            )
    await _ctx(request).writer.delete_content(ident)
    return JSONResponse({"status": "deleted"}, headers={"Cache-Control": "no-store"})


@router.post("/content/clear")
async def clear_content(request: Request, payload: ClearBody) -> JSONResponse:
    if not isinstance(payload, dict) or payload.get("confirm") != "clear":
        raise HTTPException(400, 'body must be {"confirm": "clear"}')
    _ctx(request).inflight.clear_content()
    await _ctx(request).writer.delete_content()
    return JSONResponse({"status": "cleared"}, headers={"Cache-Control": "no-store"})


@router.get("/speculative")
def speculative(
    request: Request, range: str = RangeQ, model: str | None = ModelQ
) -> dict[str, Any]:
    with _read(request) as conn:
        return stats.speculative(conn, range, _model(model), now_ms())


@router.get("/cache")
def cache(request: Request, range: str = RangeQ, model: str | None = ModelQ) -> dict[str, Any]:
    with _read(request) as conn:
        return stats.cache(conn, range, _model(model), now_ms())


@router.get("/projection")
def projection(request: Request, range: str = RangeQ, model: str | None = ModelQ) -> dict[str, Any]:
    with _read(request) as conn:
        return stats.projection(conn, range, _model(model), now_ms())


@router.get("/sessions")
async def live_sessions(request: Request, response: Response) -> dict[str, Any]:
    """What each Gufo session is doing now; null where a server cannot say."""
    response.headers["Cache-Control"] = "no-store"
    return {"engines": await _ctx(request).poller.live_sessions()}


@router.get("/lora")
def lora_stats(request: Request, range: str = RangeQ, model: str | None = ModelQ) -> dict[str, Any]:
    with _read(request) as conn:
        return stats.lora_variants(conn, range, _model(model), now_ms())


@router.post("/lora-adapters")
async def set_lora_defaults(request: Request, payload: ClearBody) -> dict[str, Any]:
    """Replace a served model's default adapter scales (Gufo: POST /lora-adapters).

    Takes every registered adapter's scale: Gufo sets the ones left out to
    zero, which a partial list should not do unnoticed.
    """
    ctx = _ctx(request)
    model = payload.get("model") if isinstance(payload, dict) else None
    entries = lora.parse_entries(payload.get("adapters")) if isinstance(payload, dict) else None
    if not isinstance(model, str) or entries is None:
        raise HTTPException(422, "send a model and its adapters as [{id, scale}, ...]")
    engine = ctx.poller.serving(model=model)
    if engine is None or not engine.lora_adapters:
        raise HTTPException(409, "that model is not serving with text adapters")
    if {e["id"] for e in entries} != {a["id"] for a in engine.lora_adapters}:
        raise HTTPException(409, "the registered adapters changed; reload and try again")
    try:
        response = await ctx.client.post(
            engine.base_url + "/lora-adapters", json=entries, headers=engine.headers, timeout=10.0
        )
    except httpx.HTTPError:
        raise HTTPException(503, "Gufo is unavailable") from None
    if not response.is_success:
        raise HTTPException(502, f"Gufo refused the new defaults (HTTP {response.status_code})")
    await engine.refresh_lora()
    return {"model": model, "lora_adapters": engine.lora_adapters}


@router.get("/events")
def events(request: Request, limit: int = Query(50, ge=1, le=500)) -> dict[str, Any]:
    with _read(request) as conn:
        return {"events": stats.events(conn, limit)}


@router.post("/stats/clear")
async def clear(request: Request, payload: ClearBody) -> dict[str, str]:
    if not isinstance(payload, dict) or payload.get("confirm") != "clear":
        raise HTTPException(400, 'body must be {"confirm": "clear"}')
    ctx = _ctx(request)
    ctx.inflight.clear_content()
    await ctx.writer.clear()
    ctx.poller.reset_baseline()
    return {"status": "cleared"}


@router.get("/rerank")
def rerank_stats(
    request: Request,
    range: str = RangeQ,
    start_ms: WindowTimestamp = None,
    end_ms: WindowTimestamp = None,
) -> dict[str, Any]:
    now = now_ms()
    window = _window(start_ms, end_ms)
    duration = stats.RANGES_MS[range]
    start, end = window if window else (now - duration if duration is not None else 0, now)
    with _read(request) as conn:
        result = rerank.summary(conn, start, end)
    result["retention_days"] = _ctx(request).settings.retention_days
    return result
