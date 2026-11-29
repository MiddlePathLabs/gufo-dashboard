#!/usr/bin/env python3
"""Optional loopback controller for Gufo context profiles.

The configured driver owns the process manager. It must implement ``state``
(print the configured context token count) and ``switch N`` (restart Gufo).
The operator lists the context sizes the served model supports with
``--profiles``; nothing else is accepted.

Session counts are optional. With ``--session-profiles`` the driver's ``state``
prints ``CONTEXT SESSIONS``, ``switch`` takes ``N S``, and ``memory`` prints
what the last Gufo start reported as JSON (``outcome`` loaded or refused,
``context_tokens``, ``sessions``, ``per_session_bytes``, ``capacity_bytes``;
``{}`` while unknown). The controller keeps those measurements in
``--memory-file`` and grades every context and session pair the way Gufo
admits them: ``fits`` (each session holds its full context), ``shared`` (the
sessions share their K/V memory, so long requests may wait), ``refused`` (Gufo
would not start) or ``unknown`` (nothing measured yet). Refused pairs are
rejected.

Model configs are optional too. With ``--configs`` the driver also answers
``configs`` (``NAME<TAB>LABEL`` per line), ``config`` (the running config's
name, empty when none) and ``load NAME`` (stop the running servers, start that
config's). ``/state`` then reports ``config`` and ``configs`` and ``POST
/load`` with ``{"config": NAME}`` switches; a load and a context switch never
run at once. The optional ``capabilities`` action returns the active config's
``{"context": bool, "sessions": bool}``; legacy drivers fall back to ``state``.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

# Sanity bounds for operator-supplied sizes, not a statement of model support.
MIN_CONTEXT = 512
MAX_CONTEXT = 16_777_216
MAX_PROFILES = 32
MAX_SESSIONS = 64
# How often to ask the driver for memory figures when nothing changed.
MEMORY_REFRESH_SECONDS = 30.0
VERDICTS = ("fits", "shared", "refused", "unknown")


def parse_profiles(text: str) -> tuple[int, ...]:
    """Parse ``--profiles``: distinct token counts, returned in ascending order."""
    try:
        profiles = tuple(int(value) for value in text.split(","))
    except ValueError:
        raise ValueError("--profiles must be a comma-separated list of token counts") from None
    if not 1 <= len(profiles) <= MAX_PROFILES or len(set(profiles)) != len(profiles):
        raise ValueError(f"--profiles must list 1 to {MAX_PROFILES} distinct token counts")
    if any(not MIN_CONTEXT <= p <= MAX_CONTEXT for p in profiles):
        raise ValueError(f"--profiles values must be between {MIN_CONTEXT} and {MAX_CONTEXT}")
    return tuple(sorted(profiles))


def parse_session_profiles(text: str) -> tuple[int, ...]:
    """Parse ``--session-profiles``: distinct session counts, ascending."""
    try:
        counts = tuple(int(value) for value in text.split(","))
    except ValueError:
        raise ValueError("--session-profiles must be a comma-separated list of counts") from None
    if not counts or len(set(counts)) != len(counts):
        raise ValueError("--session-profiles must list distinct session counts")
    if any(not 1 <= n <= MAX_SESSIONS for n in counts):
        raise ValueError(f"--session-profiles values must be between 1 and {MAX_SESSIONS}")
    return tuple(sorted(counts))


def current_state(driver: Path) -> tuple[int | None, int | None]:
    """The running (context, sessions); sessions is None when not reported."""
    try:
        result = subprocess.run(
            [str(driver), "state"], capture_output=True, text=True, timeout=5, check=False
        )
        fields = [int(f) for f in result.stdout.split()] if result.returncode == 0 else []
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None, None
    # Report whatever the process was started with, even if it is not one of
    # the advertised profiles, so the dashboard can show the real value.
    context = fields[0] if fields and fields[0] > 0 else None
    sessions = fields[1] if context and len(fields) > 1 and fields[1] > 0 else None
    return context, sessions


def list_configs(driver: Path) -> tuple[dict[str, Any], ...]:
    """The driver's configs as ``{"name", "label"}``, in its order."""
    try:
        result = subprocess.run(
            [str(driver), "configs"], capture_output=True, text=True, timeout=10, check=False
        )
    except (OSError, subprocess.TimeoutExpired):
        return ()
    if result.returncode:
        return ()
    out = []
    for line in result.stdout.splitlines():
        fields = line.split("\t", 2)
        name = fields[0]
        label = fields[1] if len(fields) > 1 else name
        name = name.strip()
        if name and len(name) <= 64 and all(c.isalnum() or c in "-_" for c in name):
            item: dict[str, Any] = {"name": name, "label": (label.strip() or name)[:120]}
            if len(fields) > 2:
                models = [m.strip() for m in fields[2].split(",") if m.strip()]
                if models and all(
                    len(m) <= 128 and all(c.isalnum() or c in "_.:/-" for c in m) for m in models
                ):
                    item["models"] = models
            out.append(item)
    return tuple(out)


def current_config(driver: Path) -> str | None:
    try:
        result = subprocess.run(
            [str(driver), "config"], capture_output=True, text=True, timeout=10, check=False
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    name = result.stdout.strip() if result.returncode == 0 else ""
    return name or None


def current_context(driver: Path) -> int | None:
    return current_state(driver)[0]


def current_capabilities(driver: Path, state: tuple[int | None, int | None]) -> dict[str, Any]:
    """Optional per-config driver capabilities, with a legacy state fallback."""
    # Missing state can mean the server is stopped, not that switching is
    # unsupported. Only an explicit capability disables context control.
    fallback = {"context": True, "sessions": state[1] is not None}
    try:
        result = subprocess.run(
            [str(driver), "capabilities"], capture_output=True, text=True, timeout=5, check=False
        )
        body = json.loads(result.stdout) if result.returncode == 0 else None
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return fallback
    if not isinstance(body, dict):
        return fallback
    capabilities: dict[str, Any] = {
        key: body[key] if type(body.get(key)) is bool else value for key, value in fallback.items()
    }
    for key, minimum, maximum in (
        ("model_sessions", 1, MAX_SESSIONS),
        ("model_contexts", MIN_CONTEXT, MAX_CONTEXT),
    ):
        values = body.get(key)
        if (
            isinstance(values, dict)
            and values
            and all(
                isinstance(model, str)
                and 0 < len(model) <= 128
                and all(c.isalnum() or c in "_.:/-" for c in model)
                and type(value) is int
                and minimum <= value <= maximum
                for model, value in values.items()
            )
        ):
            capabilities[key] = values
    return capabilities


def read_memory(driver: Path) -> dict[str, Any] | None:
    """The driver's last-start memory report, or None when it has none."""
    try:
        result = subprocess.run(
            [str(driver), "memory"], capture_output=True, text=True, timeout=10, check=False
        )
        report = json.loads(result.stdout) if result.returncode == 0 else None
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None
    if not isinstance(report, dict) or report.get("outcome") not in ("loaded", "refused"):
        return None
    keys = ("context_tokens", "sessions", "per_session_bytes", "capacity_bytes")
    if any(type(report.get(k)) is not int or report[k] <= 0 for k in keys):
        return None
    identity = report.get("identity")
    if identity is not None and (not isinstance(identity, str) or not 0 < len(identity) <= 128):
        report.pop("identity", None)
    return report


class MemoryModel:
    """What Gufo reported about state memory, and the fit it implies.

    Mirrors Gufo's mem::FitSessions: ``full`` sessions fit at full context
    when ``full * per_session <= capacity``. More sessions than that share
    their context-sized (K/V) state when every session's fixed state still
    fits beside one full session; otherwise Gufo refuses to start.
    """

    def __init__(self, path: Path | None = None) -> None:
        self.path = path
        self.capacity: int | None = None
        self.points: dict[int, int] = {}  # context -> per-session bytes
        self.loaded: set[tuple[int, int]] = set()
        self.refused: set[tuple[int, int]] = set()
        self.namespace: str | None = None
        self.identity: str | None = None
        self._legacy_namespace = False
        if path is not None and path.is_file():
            # A damaged file only costs the measurements: start over.
            with contextlib.suppress(OSError, ValueError, TypeError, KeyError):
                self._load(json.loads(path.read_text()))

    def _load(self, data: dict[str, Any]) -> None:
        self._legacy_namespace = "namespace" not in data
        self.namespace = data.get("namespace")
        self.identity = data.get("identity")
        capacity = data.get("capacity_bytes")
        self.capacity = capacity if type(capacity) is int and capacity > 0 else None
        self.points = {int(k): int(v) for k, v in data.get("per_session_bytes", {}).items()}
        self.loaded = {(int(c), int(n)) for c, n in data.get("loaded", [])}
        self.refused = {(int(c), int(n)) for c, n in data.get("refused", [])}

    def _save(self) -> None:
        if self.path is None:
            return
        data = {
            "namespace": self.namespace,
            "identity": self.identity,
            "capacity_bytes": self.capacity,
            "per_session_bytes": {str(k): v for k, v in sorted(self.points.items())},
            "loaded": sorted(self.loaded),
            "refused": sorted(self.refused),
        }
        try:
            temp = self.path.with_suffix(self.path.suffix + ".tmp")
            temp.write_text(json.dumps(data, indent=1) + "\n")
            temp.replace(self.path)
        except OSError:
            pass

    def _reset(self) -> None:
        self.capacity = None
        self.points.clear()
        self.loaded.clear()
        self.refused.clear()
        self.identity = None

    def select_namespace(self, namespace: str | None) -> None:
        if namespace != self.namespace:
            # Adopt the first known config for pre-namespace persisted files.
            # Later actual config changes still invalidate the measurements.
            if not (self._legacy_namespace and self.namespace is None and namespace is not None):
                self._reset()
            self._legacy_namespace = False
            self.namespace = namespace
            self._save()

    def ingest(self, report: dict[str, Any]) -> None:
        pair = (report["context_tokens"], report["sessions"])
        identity = report.get("identity") or self.identity
        loaded = report["outcome"] == "loaded"
        if (
            identity != self.identity
            or (loaded and self.capacity is not None and self.capacity != report["capacity_bytes"])
            or (
                loaded
                and pair[0] in self.points
                and self.points[pair[0]] != report["per_session_bytes"]
            )
        ):
            self._reset()
        self.identity = identity
        # Refusal figures describe a failed attempt, not a new loaded memory
        # budget. Preserve successful measurements when those figures drift.
        if loaded or self.capacity is None:
            self.points[pair[0]] = report["per_session_bytes"]
            self.capacity = report["capacity_bytes"]
        elif report["capacity_bytes"] == self.capacity:
            self.points.setdefault(pair[0], report["per_session_bytes"])
        if loaded:
            self.loaded.add(pair)
            self.refused.discard(pair)
        else:
            self.refused.add(pair)
            self.loaded.discard(pair)
        self._save()

    def _line(self) -> tuple[float, float] | None:
        """(fixed bytes, bytes per token) from the measured contexts."""
        if not self.points:
            return None
        if len(self.points) == 1:
            ((context, size),) = self.points.items()
            # One measurement cannot split fixed state from K/V: scale it,
            # which overstates larger contexts (the safe side).
            return 0.0, size / context
        xs, ys = list(self.points), list(self.points.values())
        mx, my = sum(xs) / len(xs), sum(ys) / len(ys)
        slope = sum((x - mx) * (y - my) for x, y in zip(xs, ys, strict=True)) / sum(
            (x - mx) ** 2 for x in xs
        )
        fixed = my - slope * mx
        if slope <= 0 or fixed < 0:
            return 0.0, max(y / x for x, y in self.points.items())
        return fixed, slope

    def per_session(self, context: int) -> int | None:
        if context in self.points:
            return self.points[context]
        line = self._line()
        return None if line is None else round(line[0] + line[1] * context)

    def verdict(self, context: int, sessions: int) -> str:
        if (context, sessions) in self.refused:
            return "refused"
        size, line = self.per_session(context), self._line()
        if size is None or line is None or self.capacity is None:
            return "fits" if (context, sessions) in self.loaded else "unknown"
        full = self.capacity // size
        if sessions <= full:
            return "fits"
        fixed = min(round(line[0]), size)
        held, fixed_all = full * size, sessions * fixed
        computed = (
            "refused"
            if full == 0 or fixed_all > held or held - fixed_all < size - fixed
            else "shared"
        )
        # Gufo started with it: trust that over the estimate.
        if computed == "refused" and (context, sessions) in self.loaded:
            return "shared"
        return computed

    def describe(self, profiles: tuple[int, ...], sessions: tuple[int, ...]) -> dict[str, Any]:
        return {
            "fit": {str(c): {str(n): self.verdict(c, n) for n in sessions} for c in profiles},
            "memory": {
                "capacity_bytes": self.capacity,
                "per_session_bytes": {
                    str(c): size for c in profiles if (size := self.per_session(c)) is not None
                },
                "measured": sorted(self.points),
            },
        }


def create_handler(
    driver: Path,
    profiles: tuple[int, ...],
    switch_timeout: float = 1200.0,
    state_ttl: float = 2.0,
    yarn_profile: int | None = None,
    session_profiles: tuple[int, ...] = (),
    memory: MemoryModel | None = None,
    configs: tuple[dict[str, Any], ...] = (),
) -> type[BaseHTTPRequestHandler]:
    switch_lock = threading.Lock()
    cache_lock = threading.Lock()
    cache: dict[str, Any] = {
        "at": None,
        "value": (None, None),
        "config": None,
        "capabilities": {"context": True, "sessions": bool(session_profiles)},
    }
    config_names = {c["name"] for c in configs}
    status: dict[str, str | None] = {"last_error": None}
    model = memory if memory is not None else MemoryModel()
    if not configs:
        model.select_namespace(None)
    memory_seen: dict[str, Any] = {"at": None, "key": None}

    def refresh_memory(state: tuple[int | None, int | None]) -> None:
        # Called with cache_lock held, at most every few seconds: ask the
        # driver again when the running pair changes, or now and then.
        now = time.monotonic()
        stale = memory_seen["at"] is None or now - memory_seen["at"] >= MEMORY_REFRESH_SECONDS
        if memory_seen["key"] == state and not stale:
            return
        report = read_memory(driver)
        memory_seen["at"] = now
        if report is None:
            # Gufo is still loading: try again on the next refresh.
            memory_seen["key"] = None
            return
        memory_seen["key"] = state
        model.ingest(report)

    def cached_state() -> tuple[int | None, int | None]:
        # Every open dashboard polls /state; share one driver call per TTL.
        with cache_lock:
            now = time.monotonic()
            if cache["at"] is None or now - cache["at"] >= state_ttl:
                cache["value"] = current_state(driver)
                if configs:
                    cache["config"] = current_config(driver)
                    cache["capabilities"] = current_capabilities(driver, cache["value"])
                    if (
                        cache["config"] is not None
                        and cache["config"] != model.namespace
                        and cache["capabilities"]["context"]
                        and not switch_lock.locked()
                    ):
                        model.select_namespace(cache["config"])
                        memory_seen.update(at=None, key=None)
                cache["at"] = now
                if (
                    session_profiles
                    and not switch_lock.locked()
                    and (not configs or cache["capabilities"]["context"])
                    and (not configs or cache["config"] is not None)
                ):
                    refresh_memory(cache["value"])
            value: tuple[int | None, int | None] = cache["value"]
            return value

    def invalidate() -> None:
        with cache_lock:
            cache["at"] = None

    def run_switch(value: int, sessions: int | None, load: str | None = None) -> None:
        # Runs with switch_lock held. The driver is not killed early: a slow
        # model load must finish (or fail and roll back) before another switch.
        if load is not None:
            args = [str(driver), "load", load]
        else:
            args = [str(driver), "switch", str(value)]
            if sessions is not None:
                args.append(str(sessions))
        try:
            result = subprocess.run(
                args,
                capture_output=True,
                text=True,
                timeout=switch_timeout,
                check=False,
            )
            if result.returncode:
                print(result.stderr[-2000:], flush=True)
                lines = result.stderr.strip().splitlines()
                reason = lines[-1][:200] if lines else "check controller logs"
                what = "Config load" if load is not None else "Gufo restart"
                status["last_error"] = f"{what} failed: {reason}"
        except (OSError, subprocess.TimeoutExpired) as exc:
            print(type(exc).__name__, flush=True)
            status["last_error"] = "Gufo restart failed; check controller logs"
        finally:
            invalidate()
            switch_lock.release()

    def label(tokens: int) -> str:
        return f"{tokens // 1024}K" if tokens % 1024 == 0 else f"{tokens} tokens"

    class Handler(BaseHTTPRequestHandler):
        def _json(self, status_code: int, body: dict[str, Any]) -> None:
            data = json.dumps(body, separators=(",", ":")).encode()
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:
            if self.path != "/state":
                self._json(404, {"detail": "not found"})
                return
            switching = switch_lock.locked()
            context, sessions = cached_state()
            body: dict[str, Any] = {
                "context_tokens": context,
                "profiles": profiles,
                **({"yarn_profile": yarn_profile} if yarn_profile is not None else {}),
                "switching": switching,
                "last_error": None if switching else status["last_error"],
            }
            with cache_lock:
                if session_profiles:
                    body["sessions"] = sessions
                    body["session_profiles"] = session_profiles
                    if not configs or cache["capabilities"]["context"]:
                        body.update(model.describe(profiles, session_profiles))
                if configs:
                    body["config"] = cache["config"]
                    body["configs"] = list(configs)
                    for key in ("model_sessions", "model_contexts"):
                        if key in cache["capabilities"]:
                            body[key] = cache["capabilities"][key]
                    body["context_control"] = cache["capabilities"]["context"]
                    body["session_control"] = (
                        bool(session_profiles)
                        and cache["capabilities"]["sessions"]
                        and (cache["capabilities"]["context"] or context is not None)
                    )
            self._json(200, body)

        def _load(self, payload: dict[str, Any]) -> None:
            name = payload.get("config")
            if not isinstance(name, str) or name not in config_names:
                self._json(422, {"detail": "unknown config"})
                return
            if not switch_lock.acquire(blocking=False):
                self._json(409, {"detail": "a switch is already running"})
                return
            if current_config(driver) == name:
                switch_lock.release()
                self._json(200, {"config": name, "restarted": False})
                return
            status["last_error"] = None
            invalidate()
            threading.Thread(target=run_switch, args=(0, None, name), daemon=True).start()
            self._json(202, {"config": name, "switching": True})

        def do_POST(self) -> None:
            if self.path not in ("/switch", "/load") or (self.path == "/load" and not configs):
                self._json(404, {"detail": "not found"})
                return
            if self.headers.get("Content-Type", "").split(";", 1)[0] != "application/json":
                self._json(415, {"detail": "JSON required"})
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= 256:
                    raise ValueError
                payload = json.loads(self.rfile.read(length))
            except ValueError:
                self._json(400, {"detail": "invalid request"})
                return
            if not isinstance(payload, dict):
                payload = {}
            if self.path == "/load":
                self._load(payload)
                return
            state = cached_state()
            with cache_lock:
                capabilities = cache["capabilities"].copy()
            value = payload.get("context_tokens")
            if (
                configs
                and not capabilities["context"]
                and (not capabilities["sessions"] or value != state[0])
            ):
                self._json(409, {"detail": "the running config does not support context switching"})
                return
            session_only = bool(configs) and not capabilities["context"] and value == state[0]
            if type(value) is not int or (value not in profiles and not session_only):
                self._json(422, {"detail": "unsupported context profile"})
                return
            sessions = payload.get("sessions")
            supports_sessions = bool(session_profiles) and (not configs or capabilities["sessions"])
            if not supports_sessions:
                if sessions is not None:
                    self._json(422, {"detail": "session control is not configured"})
                    return
            elif sessions is None:
                sessions = state[1] or session_profiles[0]
            if supports_sessions and (
                type(sessions) is not int or sessions not in session_profiles
            ):
                self._json(422, {"detail": "unsupported session count"})
                return
            if session_profiles and sessions is None:
                # Hiding session changes does not change the driver's N S
                # protocol: retain the running count (or configured default).
                sessions = state[1] or session_profiles[0]
            with cache_lock:
                refused = (
                    (not configs or capabilities["context"])
                    and type(sessions) is int
                    and model.verdict(value, sessions) == "refused"
                )
            if session_profiles and refused:
                what = "1 session does" if sessions == 1 else f"{sessions} sessions do"
                detail = what.replace(" do", f" at {label(value)} do", 1)
                self._json(422, {"detail": f"{detail} not fit in GPU memory"})
                return
            if not switch_lock.acquire(blocking=False):
                self._json(409, {"detail": "context switch already running"})
                return
            running_context, running_sessions = current_state(driver)
            if running_context == value and (not supports_sessions or running_sessions == sessions):
                switch_lock.release()
                self._json(
                    200,
                    {
                        "context_tokens": value,
                        **({"sessions": sessions} if supports_sessions else {}),
                        "restarted": False,
                    },
                )
                return
            status["last_error"] = None
            invalidate()
            threading.Thread(target=run_switch, args=(value, sessions), daemon=True).start()
            self._json(
                202,
                {
                    "context_tokens": value,
                    **({"sessions": sessions} if supports_sessions else {}),
                    "switching": True,
                },
            )

    return Handler


def main() -> None:
    parser = argparse.ArgumentParser(description="Gufo context controller")
    parser.add_argument(
        "--driver", type=Path, required=True, help="executable with state/switch actions"
    )
    parser.add_argument("--port", type=int, default=8093)
    parser.add_argument(
        "--profiles",
        required=True,
        help="comma-separated context sizes the served model supports, e.g. 32768,65536",
    )
    parser.add_argument(
        "--yarn-profile", type=int, help="profile token count that the driver launches with YaRN"
    )
    parser.add_argument(
        "--session-profiles",
        help="comma-separated session counts to offer, e.g. 1,2,3,4 (driver must support them)",
    )
    parser.add_argument(
        "--memory-file",
        type=Path,
        help="where to keep Gufo's measured memory figures between restarts",
    )
    parser.add_argument(
        "--configs",
        action="store_true",
        help="the driver also answers configs/config/load NAME (model configs)",
    )
    parser.add_argument(
        "--switch-timeout",
        type=float,
        default=1200.0,
        help="seconds to wait for the driver's switch action, including model load",
    )
    args = parser.parse_args()
    if not args.driver.is_absolute() or not args.driver.is_file():
        parser.error("--driver must be an absolute path to an executable file")
    if not 1 <= args.port <= 65535:
        parser.error("--port must be between 1 and 65535")
    if args.switch_timeout <= 0:
        parser.error("--switch-timeout must be positive")
    try:
        profiles = parse_profiles(args.profiles)
        sessions = parse_session_profiles(args.session_profiles) if args.session_profiles else ()
    except ValueError as exc:
        parser.error(str(exc))
    if args.yarn_profile is not None and args.yarn_profile not in profiles:
        parser.error("--yarn-profile must be one of --profiles")
    ThreadingHTTPServer(
        ("127.0.0.1", args.port),
        create_handler(
            args.driver,
            profiles,
            args.switch_timeout,
            yarn_profile=args.yarn_profile,
            session_profiles=sessions,
            memory=MemoryModel(args.memory_file),
            configs=list_configs(args.driver) if args.configs else (),
        ),
    ).serve_forever()


if __name__ == "__main__":
    main()
