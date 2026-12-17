"""Settings read from the environment (see .env.example)."""

from __future__ import annotations

import math
import os
from dataclasses import dataclass
from typing import overload
from urllib.parse import urlsplit

from .lora import LoraAlias, parse_aliases


def _optional_int_env(name: str) -> int | None:
    value = os.environ.get(name, "").strip()
    if not value:
        return None
    try:
        return int(value)
    except ValueError:
        raise ValueError(f"{name} must be an integer") from None


def _int_env(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, str(default)))
    except ValueError:
        raise ValueError(f"{name} must be an integer") from None


@overload
def _float_env(name: str, default: float) -> float: ...


@overload
def _float_env(name: str, default: None) -> float | None: ...


def _float_env(name: str, default: float | None) -> float | None:
    value = os.environ.get(name)
    if value is None:
        return default
    if not value.strip() and default is None:
        return None
    try:
        result = float(value)
    except ValueError:
        raise ValueError(f"{name} must be a number") from None
    if not math.isfinite(result):
        raise ValueError(f"{name} must be finite")
    return result


@dataclass(frozen=True)
class Settings:
    gufo_base_url: str = "http://127.0.0.1:8080"
    # Further Gufo servers (one model each), routed by the request's model id
    # (app/backends.py). Empty: GUFO_BASE_URL alone.
    gufo_extra_backends: tuple[str, ...] = ()
    gufo_api_key: str = ""
    gufo_control_url: str = ""
    gufo_cache_state_path: str = ""
    database_path: str = "./data/gufo-dashboard.sqlite"
    dashboard_host: str = "0.0.0.0"
    dashboard_port: int = 8081
    # Second listener whose chat completions default to "projection": true.
    projection_port: int | None = None
    # Appended to model ids listed on the projection port, and stripped from
    # requests there, so clients show the two ports as different models.
    projection_model_suffix: str = "-projection"
    # Served model ids that are uncensored in their weights and load no
    # projection vector. The projection port sends them "projection": false
    # instead of true (Gufo refuses true without a vector), so clients of
    # that port keep working when such a model is served.
    projection_native_models: tuple[str, ...] = ()
    # Extra model ids on the main port, each a served model plus a text adapter
    # selection, for clients that can pick a model but not send "lora".
    lora_aliases: tuple[LoraAlias, ...] = ()
    dashboard_allowed_hosts: tuple[str, ...] = ("localhost",)
    capture_content: bool = False
    content_retention_days: int = 7
    content_max_bytes: int = 64 * 1024
    retention_days: int = 90
    poll_interval_seconds: float = 5.0
    upstream_connect_timeout: float = 10.0
    upstream_read_timeout: float | None = None
    stats_queue_size: int = 10_000
    shutdown_drain_timeout: float = 5.0
    unattributed_threshold: int = 64
    max_inspect_body_bytes: int = 64 * 1024 * 1024
    enable_poller: bool = True

    @property
    def gufo_backends(self) -> tuple[str, ...]:
        """Every backend, GUFO_BASE_URL first (the primary while it answers)."""
        return (
            self.gufo_base_url,
            *(u for u in self.gufo_extra_backends if u != self.gufo_base_url),
        )

    def __post_init__(self) -> None:
        try:
            upstream = urlsplit(self.gufo_base_url)
            if upstream.scheme not in ("http", "https") or not upstream.hostname:
                raise ValueError
        except ValueError:
            raise ValueError("GUFO_BASE_URL must be an http:// or https:// URL") from None
        for url in self.gufo_extra_backends:
            extra = urlsplit(url)
            if extra.scheme not in ("http", "https") or not extra.hostname:
                raise ValueError("GUFO_EXTRA_BACKENDS must list http:// or https:// URLs")
        if self.gufo_control_url:
            control = urlsplit(self.gufo_control_url)
            if control.scheme != "http" or control.hostname not in {"127.0.0.1", "localhost"}:
                raise ValueError("GUFO_CONTROL_URL must be a loopback http:// URL")
        if not 1 <= self.dashboard_port <= 65535:
            raise ValueError("DASHBOARD_PORT must be between 1 and 65535")
        if self.projection_port is not None:
            if not 1 <= self.projection_port <= 65535:
                raise ValueError("PROJECTION_PORT must be between 1 and 65535")
            if self.projection_port == self.dashboard_port:
                raise ValueError("PROJECTION_PORT must differ from DASHBOARD_PORT")
        if len(self.projection_model_suffix) > 64 or any(
            c in self.projection_model_suffix for c in "/?# \t\r\n"
        ):
            raise ValueError(
                "PROJECTION_MODEL_SUFFIX must be at most 64 characters without spaces, /, ? or #"
            )
        for name, value in (
            ("RETENTION_DAYS", self.retention_days),
            ("CONTENT_RETENTION_DAYS", self.content_retention_days),
            ("STATS_QUEUE_SIZE", self.stats_queue_size),
            ("MAX_INSPECT_BODY_BYTES", self.max_inspect_body_bytes),
        ):
            if value < 1:
                raise ValueError(f"{name} must be positive")
        if not 1 <= self.content_max_bytes <= 1024 * 1024:
            raise ValueError("CONTENT_MAX_BYTES must be between 1 and 1048576")
        for name, seconds in (
            ("POLL_INTERVAL_SECONDS", self.poll_interval_seconds),
            ("UPSTREAM_CONNECT_TIMEOUT", self.upstream_connect_timeout),
            ("UPSTREAM_READ_TIMEOUT", self.upstream_read_timeout),
            ("SHUTDOWN_DRAIN_TIMEOUT", self.shutdown_drain_timeout),
        ):
            if seconds is not None and (not math.isfinite(seconds) or seconds <= 0):
                raise ValueError(f"{name} must be finite and positive")
        if self.unattributed_threshold < 0:
            raise ValueError("UNATTRIBUTED_THRESHOLD must be nonnegative")
        for host in self.dashboard_allowed_hosts:
            if not host or any(c in host for c in "*/:?#@ \t\r\n"):
                raise ValueError(
                    "DASHBOARD_ALLOWED_HOSTS must contain exact hostnames without ports"
                )

    @classmethod
    def from_env(cls) -> Settings:
        env = os.environ
        return cls(
            gufo_base_url=env.get("GUFO_BASE_URL", cls.gufo_base_url).rstrip("/"),
            gufo_extra_backends=tuple(
                url.strip().rstrip("/")
                for url in env.get("GUFO_EXTRA_BACKENDS", "").split(",")
                if url.strip()
            ),
            gufo_api_key=env.get("GUFO_API_KEY", ""),
            gufo_control_url=env.get("GUFO_CONTROL_URL", "").rstrip("/"),
            gufo_cache_state_path=env.get("GUFO_CACHE_STATE_PATH", ""),
            database_path=env.get("DATABASE_PATH", cls.database_path),
            dashboard_host=env.get("DASHBOARD_HOST", cls.dashboard_host),
            dashboard_port=_int_env("DASHBOARD_PORT", cls.dashboard_port),
            projection_port=_optional_int_env("PROJECTION_PORT"),
            projection_model_suffix=env.get(
                "PROJECTION_MODEL_SUFFIX", cls.projection_model_suffix
            ).strip(),
            projection_native_models=tuple(
                m.strip() for m in env.get("PROJECTION_NATIVE_MODELS", "").split(",") if m.strip()
            ),
            lora_aliases=parse_aliases(env.get("LORA_MODEL_ALIASES", "")),
            dashboard_allowed_hosts=tuple(
                host.strip().lower().rstrip(".")
                for host in env.get("DASHBOARD_ALLOWED_HOSTS", "localhost").split(",")
            ),
            capture_content=env.get("CAPTURE_CONTENT", "false").lower() in ("true", "1", "yes"),
            content_retention_days=_int_env("CONTENT_RETENTION_DAYS", cls.content_retention_days),
            content_max_bytes=_int_env("CONTENT_MAX_BYTES", cls.content_max_bytes),
            retention_days=_int_env("RETENTION_DAYS", cls.retention_days),
            poll_interval_seconds=_float_env("POLL_INTERVAL_SECONDS", cls.poll_interval_seconds),
            upstream_connect_timeout=_float_env(
                "UPSTREAM_CONNECT_TIMEOUT", cls.upstream_connect_timeout
            ),
            upstream_read_timeout=_float_env("UPSTREAM_READ_TIMEOUT", None),
            stats_queue_size=_int_env("STATS_QUEUE_SIZE", cls.stats_queue_size),
            shutdown_drain_timeout=_float_env("SHUTDOWN_DRAIN_TIMEOUT", cls.shutdown_drain_timeout),
            unattributed_threshold=_int_env("UNATTRIBUTED_THRESHOLD", cls.unattributed_threshold),
        )
