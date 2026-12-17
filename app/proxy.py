"""Transparent reverse proxy to Gufo with side-channel stats extraction."""

from __future__ import annotations

import contextlib
import itertools
import json
import logging
import re
import time
from collections.abc import AsyncGenerator, AsyncIterator, Callable, Iterable
from dataclasses import dataclass
from typing import Any

import anyio
import httpx
from starlette.requests import Request
from starlette.types import Receive, Scope, Send

from . import extract, lora
from .backends import Backends, ModelRoutingError
from .content import ContentCapture
from .db import StatsWriter, now_ms
from .sse import SSEParser, parse_remainder

log = logging.getLogger("gufo_dashboard.proxy")

HOP_BY_HOP = {
    "connection",
    "keep-alive",
    "transfer-encoding",
    "te",
    "trailer",
    "upgrade",
    "proxy-authenticate",
    "proxy-authorization",
}
# Paths logged verbatim; everything else is logged as "(proxy)".
KNOWN_ROUTES = {
    *extract.RECORDED_ENDPOINTS,
    "/v1/models",
    "/health",
    "/ready",
    "/metrics",
    "/slots",
    "/props",
    "/lora-adapters",
}


def _connection_tokens(values: Iterable[str]) -> set[str]:
    out: set[str] = set()
    for v in values:
        out.update(t.strip().lower() for t in v.split(",") if t.strip())
    return out


def filter_headers(
    items: list[tuple[str, str]], extra_drop: Iterable[str] = ()
) -> list[tuple[str, str]]:
    """Drop hop-by-hop headers and every header named in `Connection`."""
    drop = HOP_BY_HOP | _connection_tokens(v for k, v in items if k.lower() == "connection")
    drop |= {h.lower() for h in extra_drop}
    return [(k, v) for k, v in items if k.lower() not in drop]


# --------------------------------------------------------------------------- #
# In-flight tracking
# --------------------------------------------------------------------------- #


@dataclass(slots=True)
class InFlight:
    endpoint: str
    model: str | None
    is_streaming: bool
    started_at_ms: int
    phase: str = "waiting"
    prompt_progress: dict[str, int] | None = None
    id: int = 0
    question: str | None = None
    question_truncated: bool = False


class InFlightTracker:
    def __init__(self) -> None:
        self._items: dict[int, InFlight] = {}
        self._ids = itertools.count(1)

    def add(self, item: InFlight) -> int:
        key = next(self._ids)
        item.id = key
        self._items[key] = item
        return key

    def update_progress(self, key: int, inspector: extract.StreamInspector) -> None:
        item = self._items.get(key)
        if item is not None:
            item.prompt_progress = inspector.prompt_progress
            if inspector.first_token_seen:
                item.phase = "generating"
            elif inspector.prompt_progress is not None:
                item.phase = "prefill"

    def remove(self, key: int) -> None:
        self._items.pop(key, None)

    def clear_content(self) -> None:
        for item in self._items.values():
            item.question = None
            item.question_truncated = False

    def __len__(self) -> int:
        return len(self._items)

    def snapshot(self) -> list[InFlight]:
        return list(self._items.values())


# --------------------------------------------------------------------------- #
# Response streaming with disconnect detection
# --------------------------------------------------------------------------- #


class ProxiedResponse:
    """ASGI response that streams chunks and reports client disconnects.

    `on_close(disconnected)` always runs (shielded) after the body ends, the
    client goes away, or an error occurs.
    """

    def __init__(
        self,
        status: int,
        raw_headers: list[tuple[bytes, bytes]],
        chunks: AsyncIterator[bytes],
        on_close: Callable[[bool], Any],
    ) -> None:
        self.status = status
        self.raw_headers = raw_headers
        self.chunks = chunks
        self.on_close = on_close

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        disconnected = False
        try:
            async with anyio.create_task_group() as tg:

                async def watch() -> None:
                    nonlocal disconnected
                    while True:
                        msg = await receive()
                        if msg["type"] == "http.disconnect":
                            disconnected = True
                            tg.cancel_scope.cancel()
                            return

                tg.start_soon(watch)
                try:
                    await send(
                        {
                            "type": "http.response.start",
                            "status": self.status,
                            "headers": self.raw_headers,
                        }
                    )
                    if scope.get("method") != "HEAD":
                        async for chunk in self.chunks:
                            if chunk:
                                await send(
                                    {"type": "http.response.body", "body": chunk, "more_body": True}
                                )
                    await send({"type": "http.response.body", "body": b"", "more_body": False})
                except OSError:
                    disconnected = True
                tg.cancel_scope.cancel()
        finally:
            with anyio.CancelScope(shield=True):
                await self.on_close(disconnected)


def json_error(
    status: int, message: str, code: str, error_type: str = "upstream_error"
) -> tuple[int, list[tuple[bytes, bytes]], bytes]:
    body = json.dumps({"error": {"message": message, "type": error_type, "code": code}}).encode()
    headers = [
        (b"content-type", b"application/json"),
        (b"content-length", str(len(body)).encode()),
    ]
    return status, headers, body


# --------------------------------------------------------------------------- #
# The proxy
# --------------------------------------------------------------------------- #


class Proxy:
    def __init__(
        self,
        base_url: str,
        client: httpx.AsyncClient,
        writer: StatsWriter,
        inflight: InFlightTracker,
        context_lengths: Callable[[], dict[str, int]],
        max_inspect_body_bytes: int = 64 * 1024 * 1024,
        *,
        capture_content: bool = False,
        content_max_bytes: int = 64 * 1024,
        projection_model_suffix: str = "",
        force_plain_projection_off: bool = False,
        backends: Backends | None = None,
        projection_native_models: tuple[str, ...] = (),
        default_model: Callable[[], str | None] = lambda: None,
        lora_aliases: tuple[lora.LoraAlias, ...] = (),
        lora_adapters: Callable[[str], list[dict[str, Any]] | None] = lambda _url: None,
        on_device_lost: Callable[[str], None] = lambda _url: None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.backends = backends if backends is not None and backends.multi else None
        self.client = client
        self.writer = writer
        self.inflight = inflight
        self.context_lengths = context_lengths
        self.max_inspect = max_inspect_body_bytes
        self.capture_content = capture_content
        self.content_max_bytes = content_max_bytes
        self.model_suffix = projection_model_suffix
        self.force_plain_projection_off = force_plain_projection_off
        self.native_models = frozenset(projection_native_models)
        # The model Gufo serves for a request naming none (the primary's).
        self.default_model = default_model
        self.lora_aliases = {a.id: a for a in lora_aliases}
        # The adapters a backend URL has registered, as last polled.
        self.lora_adapters = lora_adapters
        # Told the URL of a request that failed because the GPU context died.
        self.on_device_lost = on_device_lost

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        request = Request(scope, receive)
        t0 = time.monotonic()
        started = now_ms()
        path = request.url.path
        kind = extract.RECORDED_ENDPOINTS.get(path) if request.method == "POST" else None
        body = await request.body()
        projection_port = scope.get("state", {}).get("projection_port", False)
        if (
            projection_port
            and self.model_suffix
            and request.method == "GET"
            and (path == "/v1/models" or path.startswith("/v1/models/"))
        ):
            await self._aliased_models(request, scope, send, self.model_suffix)
            return
        if (
            self.lora_aliases
            and not projection_port
            and request.method == "GET"
            and (path == "/v1/models" or path[len("/v1/models/") :] in self.lora_aliases)
        ):
            await self._aliased_models(request, scope, send, "")
            return
        if self.backends is not None and request.method == "GET" and path == "/v1/models":
            await self._merged_models(scope, send, "")
            return
        if projection_port and kind is not None and kind not in extract.PROJECTABLE:
            # Gufo ignores the field here: refuse rather than run unsteered.
            await _send_simple(
                send,
                *json_error(
                    400,
                    f"The projection port only steers /v1/chat/completions; {path} "
                    "has no per-request projection. Use the main dashboard port for it.",
                    "projection_unsupported_endpoint",
                    "invalid_request_error",
                ),
            )
            return

        info: extract.RequestInfo | None = None
        if kind is not None:
            try:
                info = extract.analyze_request(
                    kind,
                    body,
                    default_projection=projection_port,
                    # Keep the plain port unsteered even under a Gufo started
                    # with --projection-default-on: pin the field to false.
                    force_projection_off=self.force_plain_projection_off and not projection_port,
                    model_suffix=self.model_suffix if projection_port else "",
                    native_models=self.native_models if projection_port else (),
                    default_model=(
                        self.default_model() if projection_port and self.native_models else None
                    ),
                    # Main port only: the projection port keeps its one meaning.
                    lora_aliases=None if projection_port else self.lora_aliases,
                )
            except Exception as exc:
                self._extraction_error(exc)
                info = extract.RequestInfo(kind=kind, body=body)
        if projection_port and info is not None and info.projection is None:
            # Not a JSON object, or it could not be re-serialized with the field.
            await _send_simple(
                send,
                *json_error(
                    400,
                    'Could not add "projection": true to this request body; '
                    "send a JSON object or set the field yourself.",
                    "projection_not_applied",
                    "invalid_request_error",
                ),
            )
            return
        if (
            not projection_port
            and info is not None
            and kind not in extract.LORA_SELECTABLE
            and info.model in self.lora_aliases
        ):
            # Gufo ignores the field here: refuse rather than run without it.
            await _send_simple(
                send,
                *json_error(
                    400,
                    f"{path} cannot select text adapters per request, so the model alias "
                    "does not work here. Name the served model instead.",
                    "lora_alias_unsupported_endpoint",
                    "invalid_request_error",
                ),
            )
            return
        capture = (
            ContentCapture(kind, body, self.capture_content, self.content_max_bytes)
            if kind
            else None
        )
        generation = self.writer.content_generation
        forward_body = info.body if info is not None else body

        req_headers = filter_headers(
            [(k.decode("latin-1"), v.decode("latin-1")) for k, v in request.headers.raw],
            extra_drop=("host", "content-length", "accept-encoding"),
        )
        req_headers.append(("accept-encoding", "identity"))
        try:
            base = self._base_for(path, info, projection_port, forward_body)
        except ModelRoutingError as exc:
            if info is not None:
                self._record(
                    {"error_code": exc.code},
                    path=path,
                    info=info,
                    status=exc.status,
                    request_id=None,
                    started=started,
                    t0=t0,
                    ttfb=None,
                    first_token=None,
                    cancelled=False,
                    content=capture.record(complete=False, failed=True) if capture else None,
                    generation=generation,
                )
            scope.setdefault("state", {})["gufo_log"] = {"status": exc.status, "route": path}
            await _send_simple(
                send,
                *json_error(
                    exc.status,
                    str(exc),
                    exc.code,
                    "invalid_request_error" if exc.status == 404 else "upstream_error",
                ),
            )
            return
        # Resolve now: the defaults in force when the request is admitted.
        adapters = self.lora_adapters(base) if info is not None else None
        url = httpx.URL(base + path, query=request.url.query.encode("latin-1"))
        upstream_req = self.client.build_request(
            request.method, url, headers=req_headers, content=forward_body
        )

        flight_key = None
        if info is not None:
            flight_key = self.inflight.add(
                InFlight(
                    path,
                    info.model,
                    info.is_streaming,
                    started,
                    question=capture.question.text() if capture else None,
                    question_truncated=capture.question.truncated if capture else False,
                )
            )

        try:
            resp = await self.client.send(upstream_req, stream=True)
        except httpx.HTTPError as exc:
            code = (
                "upstream_unreachable"
                if isinstance(exc, httpx.ConnectError | httpx.ConnectTimeout)
                else "upstream_error"
            )
            message = (
                "Gufo upstream unreachable"
                if code == "upstream_unreachable"
                else "Gufo upstream error"
            )
            status, headers, err_body = json_error(502, message, code)
            if flight_key is not None:
                self.inflight.remove(flight_key)
            if info is not None:
                self._record(
                    {"error_code": code},
                    path=path,
                    info=info,
                    status=status,
                    request_id=None,
                    started=started,
                    t0=t0,
                    ttfb=None,
                    first_token=None,
                    cancelled=False,
                    content=capture.record(complete=False, failed=True) if capture else None,
                    generation=generation,
                    adapters=adapters,
                )
            scope.setdefault("state", {})["gufo_log"] = {"status": status, "route": path}
            await _send_simple(send, status, headers, err_body)
            return

        exchange = _Exchange(self, resp, path, info, started, t0, flight_key)
        exchange.capture = capture
        exchange.generation = generation
        exchange.adapters = adapters
        scope.setdefault("state", {})["gufo_log"] = {
            "status": resp.status_code,
            "request_id": extract.as_str(resp.headers.get("x-request-id")),
        }
        response_headers = exchange.response_headers()
        if info is not None and info.native:
            response_headers.append((b"x-gufo-dashboard-projection", b"native"))
        await ProxiedResponse(resp.status_code, response_headers, exchange.chunks, exchange.close)(
            scope, receive, send
        )

    def _with_lora_aliases(self, models: list[Any]) -> list[Any]:
        """A listing plus one entry per LoRA alias of a model in it."""
        by_id = {m["id"]: m for m in models if isinstance(m, dict) and isinstance(m.get("id"), str)}
        return models + [
            {**by_id[a.model], "id": a.id}
            for a in self.lora_aliases.values()
            if a.model in by_id and a.id not in by_id
        ]

    async def _aliased_models(
        self, request: Request, scope: Scope, send: Send, suffix: str
    ) -> None:
        """Model listing with the dashboard's own ids.

        On the projection port every id gets `suffix`, so clients list that
        port as its own model. On the main port (no suffix) the LoRA aliases
        are added. Requests naming either are forwarded under the served id
        (analyze_request).
        """
        path = request.url.path
        base = self.base_url
        named = None
        if path.startswith("/v1/models/"):
            named = path[len("/v1/models/") :]
            served = (
                extract.strip_model_suffix(named, suffix)
                if suffix
                else self.lora_aliases[named].model
            )
            path = "/v1/models/" + served
            if self.backends is not None:
                try:
                    base = self.backends.route(served)
                except ModelRoutingError as exc:
                    scope.setdefault("state", {})["gufo_log"] = {
                        "status": exc.status,
                        "route": path,
                    }
                    await _send_simple(
                        send,
                        *json_error(
                            exc.status,
                            str(exc),
                            exc.code,
                            "invalid_request_error" if exc.status == 404 else "upstream_error",
                        ),
                    )
                    return
        elif self.backends is not None:
            await self._merged_models(scope, send, suffix)
            return
        req_headers = filter_headers(
            [(k.decode("latin-1"), v.decode("latin-1")) for k, v in request.headers.raw],
            extra_drop=("host", "content-length", "accept-encoding"),
        )
        req_headers.append(("accept-encoding", "identity"))
        url = httpx.URL(base + path, query=request.url.query.encode("latin-1"))
        try:
            resp = await self.client.get(url, headers=req_headers)
        except httpx.HTTPError:
            scope.setdefault("state", {})["gufo_log"] = {"status": 502, "route": path}
            await _send_simple(
                send, *json_error(502, "Gufo upstream unreachable", "upstream_unreachable")
            )
            return
        content = resp.content
        if resp.status_code == 200:
            with contextlib.suppress(ValueError, UnicodeDecodeError):
                obj = json.loads(content)
                listing = isinstance(obj, dict) and obj.get("object") == "list"
                models = obj.get("data") if listing else [obj]
                if not suffix:
                    if listing and isinstance(models, list):
                        obj["data"] = self._with_lora_aliases(models)
                    elif named is not None and isinstance(obj, dict):
                        obj["id"] = named
                else:
                    if listing and isinstance(models, list):
                        models = [
                            m
                            for m in models
                            if not isinstance(m, dict) or m.get("capability") != "rerank"
                        ]
                        obj["data"] = models
                    for item in models if isinstance(models, list) else []:
                        if isinstance(item, dict) and isinstance(item.get("id"), str):
                            item["id"] += suffix
                content = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode()
        items = filter_headers(
            list(resp.headers.multi_items()), extra_drop=("content-length", "content-encoding")
        )
        headers = [(k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in items]
        headers.append((b"content-length", str(len(content)).encode()))
        scope.setdefault("state", {})["gufo_log"] = {"status": resp.status_code, "route": path}
        await _send_simple(send, resp.status_code, headers, content)

    def _base_for(
        self, path: str, info: extract.RequestInfo | None, projection_port: bool, body: bytes = b""
    ) -> str:
        """The backend serving the request's model (the only one, usually)."""
        if self.backends is None:
            return self.base_url
        model = info.model if info is not None else None
        # Recorded requests have already been parsed; projection-port Chat
        # Completions aliases are normalized there. Inspect unrecorded objects here;
        # binary uploads and recorded parse failures stay on the primary.
        if (
            model is None
            and body
            and len(body) <= self.max_inspect
            and re.match(rb"[ \t\r\n]*\{", body)
        ):
            with contextlib.suppress(ValueError, RecursionError):
                obj = extract.loads_strict(body)
                if isinstance(obj, dict) and isinstance(obj.get("model"), str):
                    model = obj["model"]
        if model is None and path.startswith("/v1/models/"):
            model = path[len("/v1/models/") :]
            if projection_port:
                model = extract.strip_model_suffix(model, self.model_suffix)
        return self.backends.route(model)

    async def _merged_models(self, scope: Scope, send: Send, suffix: str) -> None:
        """/v1/models over every online backend (ids suffixed on the projection port)."""
        assert self.backends is not None
        listing = self.backends.merged_models()
        if suffix:
            listing["data"] = [m for m in listing["data"] if m.get("capability") != "rerank"]
            for item in listing["data"]:
                item["id"] += suffix
        else:
            listing["data"] = self._with_lora_aliases(listing["data"])
        status = 200 if listing["data"] or self.backends.online else 502
        if status == 502:
            await _send_simple(
                send, *json_error(502, "Gufo upstream unreachable", "upstream_unreachable")
            )
        else:
            content = json.dumps(listing, ensure_ascii=False, separators=(",", ":")).encode()
            await _send_simple(
                send,
                200,
                [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(content)).encode()),
                ],
                content,
            )
        scope.setdefault("state", {})["gufo_log"] = {"status": status, "route": "/v1/models"}

    def _extraction_error(self, exc: BaseException) -> None:
        self.writer.counters.stats_extraction_errors += 1
        log.warning("stats extraction failed: %s", type(exc).__name__)

    def _record(
        self,
        fields: dict[str, Any],
        *,
        path: str,
        info: extract.RequestInfo,
        status: int,
        request_id: str | None,
        started: int,
        t0: float,
        ttfb: float | None,
        first_token: float | None,
        cancelled: bool,
        content: dict[str, Any] | None = None,
        generation: int | None = None,
        adapters: list[dict[str, Any]] | None = None,
    ) -> None:
        try:
            # A refused request never ran, whatever it asked for.
            lora_used, lora_source = (
                lora.effective(info.lora, info.lora_source, adapters)
                if status < 400
                else (None, None)
            )
            rec = extract.finalize_record(
                fields,
                endpoint=path,
                request_model=info.model,
                is_streaming=info.is_streaming,
                image_count=info.image_count,
                # 2: the projection port left a native model unsteered.
                projection=2 if info.native else info.projection,
                lora=lora_used,
                lora_source=lora_source,
                http_status=status,
                gufo_request_id=request_id,
                started_at_ms=started,
                completed_at_ms=now_ms(),
                proxy_ttfb_ms=ttfb,
                proxy_first_token_ms=first_token,
                total_request_ms=(time.monotonic() - t0) * 1000.0,
                context_lengths=self.context_lengths(),
                cancelled=cancelled,
            )
        except Exception as exc:
            self._extraction_error(exc)
            return
        if content is not None:
            if generation != self.writer.content_generation:
                content = {**content, "question": None, "answer": None, "status": "deleted"}
            rec["_content"] = content
        self.writer.submit(rec)


async def _send_simple(
    send: Send, status: int, headers: list[tuple[bytes, bytes]], body: bytes
) -> None:
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": body, "more_body": False})


class _Exchange:
    """State for one proxied request/response pair."""

    def __init__(
        self,
        proxy: Proxy,
        resp: httpx.Response,
        path: str,
        info: extract.RequestInfo | None,
        started: int,
        t0: float,
        flight_key: int | None,
    ) -> None:
        self.proxy = proxy
        self.resp = resp
        self.path = path
        self.info = info
        self.started = started
        self.t0 = t0
        self.flight_key = flight_key
        self.ttfb = (time.monotonic() - t0) * 1000.0
        self.first_token: float | None = None
        self.completed = False
        self.upstream_failed = False
        self.fields: dict[str, Any] = {}
        self.capture: ContentCapture | None = None
        self.generation = proxy.writer.content_generation
        self.adapters: list[dict[str, Any]] | None = None

        ctype = resp.headers.get("content-type", "").lower()
        encoding = resp.headers.get("content-encoding", "identity").lower().strip()
        self.is_sse = "text/event-stream" in ctype
        # Inspect only recorded endpoints with a plain (uncompressed) body.
        self.inspecting = info is not None and encoding in ("", "identity")
        self.strip = bool(self.inspecting and self.is_sse and info is not None and info.injected)
        self.parser = SSEParser() if self.inspecting and self.is_sse else None
        self.inspector = (
            extract.StreamInspector(info.kind, self.strip)
            if self.parser is not None and info is not None
            else None
        )
        self.body_buf: bytearray | None = (
            bytearray() if self.inspecting and not self.is_sse else None
        )
        self.chunks = self._iterate()

    def response_headers(self) -> list[tuple[bytes, bytes]]:
        extra = ["content-length"] if self.strip else []
        items = filter_headers(list(self.resp.headers.multi_items()), extra_drop=extra)
        return [(k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in items]

    def _fail_inspection(self, exc: BaseException) -> None:
        self.proxy._extraction_error(exc)
        self.inspecting = False
        self.inspector = None
        self.body_buf = None

    async def _iterate(self) -> AsyncGenerator[bytes]:
        try:
            async for chunk in self.resp.aiter_raw():
                if self.parser is not None:
                    out = self._on_sse_chunk(chunk)
                    if out:
                        yield out
                else:
                    if self.body_buf is not None:
                        if len(self.body_buf) + len(chunk) > self.proxy.max_inspect:
                            self.body_buf = None
                            if self.capture:
                                self.capture.failed = True
                        else:
                            self.body_buf += chunk
                    yield chunk
        except httpx.HTTPError:
            self.upstream_failed = True
            raise
        if self.parser is not None:
            rest = self.parser.take_remainder()
            if rest:
                if self.inspector is not None and not self.parser.overflowed:
                    ev = parse_remainder(rest)
                    if ev is not None and ev.data is not None:
                        self._inspect(ev.data)
                yield rest
        self.completed = True

    def _on_sse_chunk(self, chunk: bytes) -> bytes:
        parser = self.parser
        assert parser is not None
        if parser.overflowed:
            return chunk
        events = parser.feed(chunk)
        if parser.overflowed:
            # Giant event: give up on inspection, release held bytes.
            self.inspector = None
            if self.capture:
                self.capture.failed = True
            held = b"".join(e.raw for e in events) + parser.take_remainder()
            return held if self.strip else chunk
        out: list[bytes] = []
        for ev in events:
            drop = False
            if self.inspector is not None and ev.data is not None:
                drop = self._inspect(ev.data)
            if self.strip and not drop:
                out.append(ev.raw)
        return b"".join(out) if self.strip else chunk

    def _inspect(self, data: str) -> bool:
        if self.capture:
            self.capture.event(data)
        inspector = self.inspector
        if inspector is None:
            return False
        try:
            drop, first = inspector.on_data(data)
        except Exception as exc:
            self.proxy._extraction_error(exc)
            self.inspector = None
            return False
        if self.flight_key is not None:
            self.proxy.inflight.update_progress(self.flight_key, inspector)
        if first and self.first_token is None:
            self.first_token = (time.monotonic() - self.t0) * 1000.0
        return drop

    async def close(self, disconnected: bool) -> None:
        with contextlib.suppress(Exception):
            await self.chunks.aclose()
        with contextlib.suppress(Exception):
            await self.resp.aclose()  # stops Gufo generating on disconnect
        if self.flight_key is not None:
            self.proxy.inflight.remove(self.flight_key)
        if self.info is None:
            return
        cancelled = disconnected and not self.completed
        fields: dict[str, Any] = {}
        try:
            if self.inspector is not None:
                fields = self.inspector.fields
            elif self.body_buf is not None and self.completed and self.body_buf:
                fields = self._extract_body(bytes(self.body_buf))
        except Exception as exc:
            self._fail_inspection(exc)
            fields = {}
        finally:
            self.body_buf = None
        if self.upstream_failed and "error_code" not in fields:
            fields["error_code"] = "upstream_read_error"
        if fields.get("error_code") == "device_lost":
            self.proxy.on_device_lost(str(self.resp.request.url))
        if fields.get("ttft_ms") is None and self.resp.status_code < 400:
            ttft = extract.server_timing_ttft(self.resp.headers.get("server-timing"))
            if ttft is not None:
                fields["ttft_ms"] = ttft
        self.proxy._record(
            fields,
            path=self.path,
            info=self.info,
            status=self.resp.status_code,
            request_id=self.resp.headers.get("x-request-id"),
            started=self.started,
            t0=self.t0,
            ttfb=self.ttfb,
            first_token=self.first_token,
            cancelled=cancelled,
            content=self.capture.record(
                complete=self.completed and (self.inspecting or not self.capture.enabled),
                failed=self.upstream_failed or self.resp.status_code >= 400,
            )
            if self.capture
            else None,
            generation=self.generation,
            adapters=self.adapters,
        )

    def _extract_body(self, raw: bytes) -> dict[str, Any]:
        assert self.info is not None
        try:
            obj = extract.loads_strict(raw)
        except (ValueError, RecursionError):
            return {}
        if self.resp.status_code >= 400:
            code = extract.extract_error_code(obj)
            return {"error_code": code} if code else {}
        if self.capture:
            self.capture.body(obj)
        return extract.BODY_EXTRACTORS[self.info.kind](obj)
