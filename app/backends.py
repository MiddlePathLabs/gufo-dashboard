"""Several Gufo servers behind one dashboard, routed by model id.

Gufo serves one LLM per process. A configuration that keeps two models
resident runs two servers; ``GUFO_BASE_URL`` and ``GUFO_EXTRA_BACKENDS`` list
every server the dashboard may forward to, in priority order. The registry polls each one's
``/v1/models`` and routes a request naming a model to the server that serves
it. Requests without a model go to the primary: the first server that
answered, else the first listed. Explicit unknown or unavailable models are
rejected; they never fall back to another server. Each configured server is polled independently
for readiness and metrics.

With one backend (the default, ``GUFO_BASE_URL`` alone) nothing is polled and
every request goes to it, exactly as before.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from typing import Any

import httpx

log = logging.getLogger("gufo_dashboard.backends")


class ModelRoutingError(Exception):
    """An explicit model cannot be routed without substituting another model."""

    def __init__(self, known: bool) -> None:
        self.status = 503 if known else 404
        self.code = "model_unavailable" if known else "model_not_found"
        super().__init__(
            "The requested model is temporarily unavailable."
            if known
            else "The requested model is not advertised by any configured backend."
        )


class Backends:
    def __init__(
        self,
        urls: tuple[str, ...],
        client: httpx.AsyncClient,
        interval: float = 3.0,
        api_key: str = "",
    ) -> None:
        if not urls:
            raise ValueError("at least one backend is required")
        self.urls = tuple(u.rstrip("/") for u in urls)
        self.client = client
        self.interval = interval
        self.headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        # model id -> backend url, and each online backend's /v1/models items
        self.routes: dict[str, str] = {}
        self.known_models: set[str] = set()
        self.listings: dict[str, list[dict[str, Any]]] = {}
        self.online: tuple[str, ...] = ()
        self._task: asyncio.Task[None] | None = None

    @property
    def multi(self) -> bool:
        return len(self.urls) > 1

    def primary(self) -> str:
        return self.online[0] if self.online else self.urls[0]

    def route(self, model: str | None) -> str:
        if model is not None and self.multi:
            if (url := self.routes.get(model)) is not None:
                return url
            raise ModelRoutingError(model in self.known_models)
        return self.primary()

    def context_lengths(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for items in self.listings.values():
            for item in items:
                ctx = item.get("context_length")
                if isinstance(item.get("id"), str) and type(ctx) is int and ctx > 0:
                    out[item["id"]] = ctx
        return out

    def merged_models(self) -> dict[str, Any]:
        """One /v1/models listing over every online backend, primary first."""
        data: list[dict[str, Any]] = []
        seen: set[str] = set()
        for url in self.online:
            for item in self.listings.get(url, []):
                model = item.get("id")
                if isinstance(model, str) and model not in seen:
                    seen.add(model)
                    data.append(dict(item))
        return {"object": "list", "data": data}

    async def _models(self, url: str) -> list[dict[str, Any]] | None:
        try:
            r = await self.client.get(url + "/v1/models", headers=self.headers, timeout=3.0)
        except httpx.HTTPError:
            return None
        if r.status_code != 200:
            return None
        with contextlib.suppress(ValueError, UnicodeDecodeError, AttributeError):
            data = json.loads(r.content).get("data")
            if isinstance(data, list):
                return [m for m in data if isinstance(m, dict) and isinstance(m.get("id"), str)]
        return None

    async def refresh(self) -> None:
        results = await asyncio.gather(*(self._models(u) for u in self.urls))
        routes: dict[str, str] = {}
        listings: dict[str, list[dict[str, Any]]] = {}
        online: list[str] = []
        for url, items in zip(self.urls, results, strict=True):
            if items is None:
                continue
            online.append(url)
            listings[url] = items
            for item in items:
                routes.setdefault(item["id"], url)
        self.known_models.update(routes)
        self.routes, self.listings, self.online = routes, listings, tuple(online)

    def start(self) -> None:
        if self.multi:
            self._task = asyncio.create_task(self._run(), name="gufo-backends")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task

    async def _run(self) -> None:
        while True:
            try:
                await self.refresh()
            except Exception as exc:  # keep polling no matter what
                log.warning("backend refresh failed: %s", type(exc).__name__)
            await asyncio.sleep(self.interval)
