"""Polls Gufo's /ready, /v1/models and /metrics.

Tracks online state, the current model and context length, the "observed
ready duration" (Gufo exposes no uptime), counter resets, and the
reset-aware /metrics counter deltas used for the unattributed-token estimate.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

import httpx

from . import lora, prom, rerank, sessions
from .db import StatsWriter, now_ms
from .extract import as_float, as_int, as_str, loads_strict

log = logging.getLogger("gufo_dashboard.poller")


@dataclass
class Baseline:
    ts: int
    window_end: int
    prompt: float = 0.0
    predicted: float = 0.0
    prompt_excludes_cached: bool = False


class Poller:
    def __init__(
        self,
        base_url: str,
        client: httpx.AsyncClient,
        writer: StatsWriter,
        inflight_count: Callable[[], int],
        interval: float,
        api_key: str = "",
        base_url_fn: Callable[[], str] | None = None,
        backend_urls: tuple[str, ...] = (),
        logged_losses: Callable[[], list[dict[str, Any]]] = list,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        # Several backends: follow the primary (Backends.primary).
        self.base_url_fn = base_url_fn
        self.client = client
        self.writer = writer
        self.inflight_count = inflight_count
        self.interval = interval
        self.headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}

        # GPU context losses the host observer found in Gufo's logs.
        self.logged_losses = logged_losses
        self._losses_seen: set[tuple[int, int]] = set()
        self._device_lost = False

        self.online: bool | None = None
        self.model: str | None = None
        self.context_lengths: dict[str, int] = {}
        self.ready_since_ms: int | None = None
        self.last_poll_ms: int | None = None
        self.last_error: str | None = None
        self.counters: dict[str, float] | None = None  # last seen totals
        self.gauges: dict[str, float | None] = {"prompt": None, "predicted": None}
        self.requests_processing: int | None = None
        self.requests_deferred: int | None = None
        self._rerank_last_recorded_ms = 0
        self._rerank_recorded = False
        self.rerank_model: str | None = None
        self.rerank_live: dict[str, Any] | None = None
        self._rerank_previous: tuple[int, str, dict[str, Any]] | None = None
        self.prompt_excludes_cached = False
        # Registered text adapters with their default scales; None = unknown
        # (offline, or a Gufo without /lora-adapters).
        self.lora_adapters: list[dict[str, Any]] | None = None
        self.session_totals: dict[int, dict[str, float]] = {}
        self.baseline: Baseline | None = None
        self._last_snapshot: tuple[Any, ...] | None = None
        self._task: asyncio.Task[None] | None = None
        self.backend_pollers = (
            {
                url: Poller(url, client, writer, inflight_count, interval, api_key)
                for url in backend_urls
            }
            if len(backend_urls) > 1
            else {}
        )

    # -- lifecycle ---------------------------------------------------------- #

    def restore_model(self, conn: sqlite3.Connection) -> None:
        """Remember the last known model so a change across restarts is noticed."""
        row = conn.execute(
            "SELECT model FROM (SELECT model, ts FROM events WHERE model IS NOT NULL "
            "UNION ALL SELECT model, completed_at_ms FROM request_stats WHERE model IS NOT NULL) "
            "ORDER BY ts DESC LIMIT 1"
        ).fetchone()
        if row:
            self.model = row[0]

    def start(self) -> None:
        self._task = asyncio.create_task(self._run(), name="gufo-poller")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task

    async def _run(self) -> None:
        while True:
            try:
                await self.poll_once()
                self.record_logged_losses()
            except Exception as exc:  # keep polling no matter what
                log.warning("poll failed: %s", type(exc).__name__)
            await asyncio.sleep(self.interval)

    def reset_baseline(self) -> None:
        self.baseline = None
        self._rerank_previous = None
        self._rerank_recorded = False
        for poller in self.backend_pollers.values():
            poller.reset_baseline()

    # -- polling ------------------------------------------------------------ #

    async def _get(self, path: str) -> httpx.Response | None:
        try:
            base = self.base_url_fn() if self.base_url_fn is not None else self.base_url
            return await self.client.get(base + path, headers=self.headers, timeout=5.0)
        except httpx.HTTPError as exc:
            self.last_error = type(exc).__name__
            return None

    async def poll_once(self) -> None:
        if self.backend_pollers:
            await self._poll_backends()
            return
        now = now_ms()
        self.last_poll_ms = now
        ready_model: str | None = None
        online = False
        r = await self._get("/ready")
        if r is not None:
            try:
                body = loads_strict(r.content)
            except ValueError:
                body = None
            if r.status_code == 200 and isinstance(body, dict) and body.get("status") == "ready":
                online = True
                ready_model = as_str(body.get("model"), 128)
                self.last_error = None
                self._device_lost = False
            elif isinstance(body, dict) and body.get("status") == "device_lost":
                self.last_error = "device_lost"
                if not self._device_lost:
                    self._device_lost = True
                    self.writer.submit_device_lost(now, self.model, None)
            else:
                self.last_error = f"ready_http_{r.status_code}"
        self._set_online(online, ready_model, now)
        if not online:
            return

        self.rerank_model = None
        r = await self._get("/v1/models")
        if r is not None and r.status_code == 200:
            try:
                data = loads_strict(r.content).get("data")
            except (ValueError, AttributeError):
                data = None
            if isinstance(data, list):
                for m in data:
                    if not isinstance(m, dict):
                        continue
                    name = as_str(m.get("id"), 128)
                    if name and m.get("capability") == "rerank" and self.rerank_model is None:
                        self.rerank_model = name
                    ctx = as_int(m.get("context_length"))
                    if name and ctx:
                        self.context_lengths[name] = ctx
                    if name and ready_model is None:
                        ready_model = name
                        self._set_model(name)

        r = await self._get("/metrics")
        if r is not None and r.status_code == 200:
            self._on_metrics(
                prom.parse_prometheus(r.text),
                now,
                prompt_excludes_cached=prom.prompt_excludes_cached(r.text),
            )
        else:
            self.rerank_live = self._rerank_previous = None
        await self.refresh_lora()

    async def refresh_lora(self) -> None:
        r = await self._get("/lora-adapters")
        adapters = None
        if r is not None and r.status_code == 200:
            with contextlib.suppress(ValueError, RecursionError):
                adapters = lora.parse_adapters(loads_strict(r.content))
        self.lora_adapters = adapters

    async def live_sessions(self) -> list[dict[str, Any]]:
        """Each serving engine's sessions, read now rather than at the last poll."""

        async def read(engine: Poller) -> dict[str, Any]:
            found = None
            with contextlib.suppress(httpx.HTTPError, ValueError, RecursionError):
                r = await engine.client.get(
                    engine.base_url + "/slots", headers=engine.headers, timeout=2.0
                )
                if r.status_code == 200:
                    found = sessions.describe(loads_strict(r.content), engine.session_totals)
            return {"model": engine.model, "sessions": found}

        return await asyncio.gather(*(read(e) for e in self.engines() if e.online))

    def serving(self, *, url: str | None = None, model: str | None = None) -> Poller | None:
        """The online engine at `url`, or the one whose current model is `model`."""
        if not self.backend_pollers:
            return self if self.online and (url is not None or model == self.model) else None
        for poller in self.backend_pollers.values():
            if poller.online and (poller.base_url == url if url else poller.model == model):
                return poller
        return None

    def engines(self) -> list[Poller]:
        return list(self.backend_pollers.values()) or [self]

    def on_device_lost(self, url: str) -> None:
        """A proxied request to `url` failed with Gufo's device_lost."""
        for engine in self.engines():
            if url.startswith(engine.base_url + "/"):
                self.writer.submit_device_lost(now_ms(), engine.model, None)
                return

    def engine_on(self, ports: list[int]) -> Poller | None:
        """The engine behind one of these host ports."""
        engines = self.engines()
        for engine in engines:
            if urlsplit(engine.base_url).port in ports:
                return engine
        # A container network address says nothing about the host's ports.
        only = engines[0]
        local = urlsplit(only.base_url).hostname in ("localhost", "127.0.0.1", "::1")
        return only if len(engines) == 1 and not (ports and local) else None

    def record_logged_losses(self) -> None:
        """Gufo exits within seconds of a loss, so polling alone can miss it."""
        for loss in self.logged_losses():
            engine = self.engine_on(loss["ports"])
            if engine is None or engine.model is None:
                continue  # not watched, or its model is not known yet
            key = (loss["ts_ms"], urlsplit(engine.base_url).port or 0)
            if key not in self._losses_seen and self.writer.submit_device_lost(
                loss["ts_ms"], engine.model, loss["reason"]
            ):
                self._losses_seen.add(key)

    async def _poll_backends(self) -> None:
        # Keep counters and reset detection separate for each engine.
        await asyncio.gather(*(p.poll_once() for p in self.backend_pollers.values()))
        online = [p for p in self.backend_pollers.values() if p.online]
        primary_url = self.base_url_fn() if self.base_url_fn else self.base_url
        primary = self.backend_pollers.get(primary_url, next(iter(self.backend_pollers.values())))
        if online and not primary.online:
            primary = online[0]
        self.last_poll_ms = now_ms()
        self.last_error = None if online else primary.last_error
        self._set_online(bool(online), primary.model if online else None, self.last_poll_ms)
        self.context_lengths = {
            model: length for p in online for model, length in p.context_lengths.items()
        }
        for name in ("requests_processing", "requests_deferred"):
            values = [getattr(p, name) for p in online]
            setattr(
                self, name, sum(values) if values and all(v is not None for v in values) else None
            )
        units = {p.prompt_excludes_cached for p in online}
        self.prompt_excludes_cached = units == {True}
        self.counters = (
            {
                key: sum(p.counters[key] for p in online if p.counters)
                for key in ("prompt", "predicted")
            }
            if online and all(p.counters is not None for p in online) and len(units) == 1
            else None
        )
        # Rates cannot be combined meaningfully across different models.
        self.gauges = (
            online[0].gauges.copy() if len(online) == 1 else {"prompt": None, "predicted": None}
        )
        # A single baseline cannot reconcile independent engine resets.
        self.baseline = None

    def _set_online(self, online: bool, model: str | None, now: int) -> None:
        if online and self.online is not True:
            self.writer.submit_event("gufo_up", model, None)
            self.ready_since_ms = now
        elif not online and self.online is not False:
            self.writer.submit_event(
                "gufo_down", self.model, self.last_error and self.last_error[:64]
            )
            self.ready_since_ms = None
            self.rerank_live = self._rerank_previous = None
            self.gauges = {"prompt": None, "predicted": None}
            self.requests_processing = self.requests_deferred = None
            self.lora_adapters = None
            self.session_totals = {}
        self.online = online
        if online and model:
            self._set_model(model)

    def _set_model(self, model: str) -> None:
        if self.model is not None and model != self.model:
            self.writer.submit_event("model_changed", model, as_str(self.model, 128))
        self.model = model

    @property
    def upstream_busy(self) -> bool:
        return bool((self.requests_processing or 0) + (self.requests_deferred or 0))

    def _on_metrics(
        self,
        samples: dict[str, float],
        now: int,
        *,
        prompt_excludes_cached: bool | None = None,
    ) -> None:
        self._on_rerank(samples, now)
        self.session_totals = sessions.read_totals(samples)
        if (
            prompt_excludes_cached is not None
            and prompt_excludes_cached != self.prompt_excludes_cached
        ):
            # Never mix full-prompt and executed-prefill units across an upgrade.
            self.reset_baseline()
            self.prompt_excludes_cached = prompt_excludes_cached
        self.requests_processing = as_int(samples.get(prom.REQUESTS_PROCESSING))
        self.requests_deferred = as_int(samples.get(prom.REQUESTS_DEFERRED))
        cur_p = as_float(samples.get(prom.PROMPT_TOTAL))
        cur_d = as_float(samples.get(prom.PREDICTED_TOTAL))
        self.gauges = {
            "prompt": as_float(samples.get(prom.PROMPT_RATE)),
            "predicted": as_float(samples.get(prom.PREDICTED_RATE)),
        }
        if cur_p is None or cur_d is None:
            return
        prev = self.counters
        delta_p = delta_d = 0.0
        if prev is not None:
            reset = cur_p < prev["prompt"] or cur_d < prev["predicted"]
            if reset:
                self.writer.submit_event("counter_reset", self.model, None)
                self.ready_since_ms = now
                delta_p, delta_d = cur_p, cur_d  # counters restarted from zero
            else:
                delta_p, delta_d = cur_p - prev["prompt"], cur_d - prev["predicted"]
        self.counters = {"prompt": cur_p, "predicted": cur_d}

        if self.baseline is None:
            if self.inflight_count() == 0 and not self.upstream_busy:
                self.baseline = Baseline(
                    ts=now,
                    window_end=now,
                    prompt_excludes_cached=self.prompt_excludes_cached,
                )
        else:
            self.baseline.prompt += delta_p
            self.baseline.predicted += delta_d
            self.baseline.window_end = now

        snap = (self.model, cur_p, cur_d, self.gauges["prompt"], self.gauges["predicted"])
        if snap != self._last_snapshot:
            self._last_snapshot = snap
            self.writer.submit_snapshot((now, *snap))

    def _on_rerank(self, samples: dict[str, float], now: int) -> None:
        current = rerank.read(samples)
        self.rerank_live = None
        if current is None or self.rerank_model is None:
            self._rerank_previous = None
            self._rerank_recorded = False
            return
        self.rerank_live = {
            **rerank.describe(current),
            "model": self.rerank_model,
            "sampled_at_ms": now,
        }
        previous = self._rerank_previous
        if previous is not None and previous[1] == self.rerank_model and now > previous[0]:
            change = rerank.difference(current, previous[2])
            if change is None:
                self._rerank_recorded = False
            elif (
                any(change[k] for k in rerank.COUNTERS)
                or not self._rerank_recorded
                or now - self._rerank_last_recorded_ms >= 300_000
            ):
                # Keep the first idle observation, then changes only. A quiet
                # service must not create millions of identical database rows.
                backend = hashlib.sha256(self.base_url.encode()).hexdigest()
                if not self.writer.submit_rerank(
                    (
                        previous[0],
                        now,
                        backend,
                        self.rerank_model,
                        json.dumps(change, separators=(",", ":")),
                    )
                ):
                    return
                self._rerank_recorded = True
                self._rerank_last_recorded_ms = now
        else:
            self._rerank_recorded = False
        self._rerank_previous = (now, self.rerank_model, current)

    # -- reporting ---------------------------------------------------------- #

    def status(self) -> dict[str, Any]:
        now = now_ms()
        return {
            "rerankers": [
                p.rerank_live
                for p in self.backend_pollers.values()
                if p.online and p.rerank_live is not None
            ]
            if self.backend_pollers
            else ([self.rerank_live] if self.rerank_live else []),
            "per_model": {
                p.model: p.status() for p in self.backend_pollers.values() if p.model and p.online
            },
            "backends": [
                {
                    "id": str(i),
                    "address": urlsplit(backend.base_url).netloc or backend.base_url,
                    "model": backend.model,
                    "online": backend.online,
                    "last_poll_ms": backend.last_poll_ms,
                    "last_error": backend.last_error,
                }
                for i, backend in enumerate(
                    self.backend_pollers.values() if self.backend_pollers else (self,), start=1
                )
            ],
            "online": bool(self.online),
            "model": self.model,
            "context_length": self.context_lengths.get(self.model or ""),
            "lora_adapters": self.lora_adapters,
            "ready_since_ms": self.ready_since_ms,
            "observed_ready_ms": (now - self.ready_since_ms) if self.ready_since_ms else None,
            "last_poll_ms": self.last_poll_ms,
            "last_error": self.last_error,
            "counters": self.counters,
            "prompt_counter_excludes_cached": self.prompt_excludes_cached,
            "upstream_requests": {
                "processing": self.requests_processing,
                "deferred": self.requests_deferred,
            },
            "gauges": {
                "last_request_prefill_tps": self.gauges["prompt"],
                "last_request_decode_tps": self.gauges["predicted"],
            },
        }


def compute_unattributed(
    baseline: Baseline | None,
    recorded: dict[str, int] | None,
    inflight: int,
    threshold: int,
) -> dict[str, Any]:
    """Counter deltas since the baseline minus tokens of recorded rows."""
    if baseline is None or recorded is None:
        return {"available": False, "visible": False}
    prompt = int(baseline.prompt) - recorded["prompt_tokens"]
    completion = int(baseline.predicted) - recorded["completion_tokens"]
    visible = inflight == 0 and max(prompt, completion) > threshold
    return {
        "available": True,
        "visible": visible,
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "counter_prompt_delta": int(baseline.prompt),
        "counter_completion_delta": int(baseline.predicted),
        "recorded_prompt_tokens": recorded["prompt_tokens"],
        "recorded_completion_tokens": recorded["completion_tokens"],
        "recorded_rows": recorded["rows"],
        "cancelled_in_window": recorded["cancelled"],
        "baseline_ms": baseline.ts,
        "window_end_ms": baseline.window_end,
    }
