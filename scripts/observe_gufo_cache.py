"""Export only allowlisted cache diagnostics from a local Docker Gufo container.

Run on the Docker host, once per timer tick. The dashboard reads the atomic JSON
snapshot and requires no Docker socket, raw logs, or elevated container access.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta
from pathlib import Path

# Allow running directly from a source checkout without installing the package.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app.cache_pressure import MAX_LOSSES, CacheLogSummary, carry_forward_config

AUTO = "auto"
INSPECT = (
    '{"id":{{json .Id}},"running":{{json .State.Running}},"started":{{json .State.StartedAt}},'
    '"version":{{json (index .Config.Labels "org.opencontainers.image.version")}},'
    '"args":{{json .Config.Cmd}},"entrypoint":{{json .Config.Entrypoint}},'
    '"network":{{json .HostConfig.NetworkMode}},"ports":{{json .NetworkSettings.Ports}}}'
)
# Where the cache configuration lines appear after a start.
STARTUP_WINDOW = timedelta(minutes=10)
OTHER_TAIL = 2000


def log_level(args: list[str]) -> str | None:
    level = "info" if "serve" in args else None
    for index, arg in enumerate(args):
        if arg in {"-v", "--verbose"}:
            level = "debug"
        elif arg == "--log-level" and index + 1 < len(args):
            level = args[index + 1]
        elif arg.startswith("--log-level="):
            level = arg.split("=", 1)[1]
    return level if level in {"debug", "info", "warn", "error"} else None


def command(meta: dict) -> list[str]:
    return (meta.get("entrypoint") or []) + (meta.get("args") or [])


def is_gufo_server(meta: dict) -> bool:
    args = command(meta)
    return any(a.rsplit("/", 1)[-1] == "gufo" for a in args[:3]) and "serve" in args


def host_ports(meta: dict) -> list[int]:
    """The host ports that reach the server's --port."""
    args = command(meta)
    port = "8080"
    for index, arg in enumerate(args):
        if arg == "--port" and index + 1 < len(args):
            port = args[index + 1]
        elif arg.startswith("--port="):
            port = arg.split("=", 1)[1]
    if not port.isdecimal():
        return []
    if meta.get("network") == "host":
        return [int(port)]
    published = (meta.get("ports") or {}).get(f"{port}/tcp") or []
    return sorted({int(p["HostPort"]) for p in published if p.get("HostPort", "").isdecimal()})


def inspect(*containers: str) -> list[dict]:
    output = subprocess.check_output(
        ["docker", "inspect", "--format", INSPECT, *containers],
        stderr=subprocess.DEVNULL,
        timeout=10,
        text=True,
    )
    return [json.loads(line) for line in output.splitlines() if line.strip()]


def running_servers() -> list[dict]:
    """Every running `gufo serve` container, most recently started first."""
    ids = subprocess.check_output(
        ["docker", "ps", "--quiet", "--no-trunc"],
        stderr=subprocess.DEVNULL,
        timeout=10,
        text=True,
    ).split()
    servers = [m for m in inspect(*ids) if m.get("running") and is_gufo_server(m)] if ids else []
    return sorted(servers, key=lambda m: m["started"], reverse=True)


def replay(meta: dict, *window: str) -> tuple[CacheLogSummary, bool]:
    summary = CacheLogSummary(meta.get("version"), log_level(command(meta)))
    # Pin to the inspected ID so a container replacement cannot mix generations.
    proc = subprocess.Popen(
        ["docker", "logs", "--timestamps", *window, meta["id"]],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        errors="replace",
    )
    assert proc.stdout is not None
    try:
        for line in proc.stdout:
            summary.feed(line)
        code = proc.wait(timeout=10)
    finally:
        proc.stdout.close()
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    return summary, code == 0


def startup_config(meta: dict) -> dict:
    """The configuration lines of this run, for logs that outgrew the tail."""
    started = datetime.fromisoformat(re.sub(r"(\.\d{6})\d*", r"\1", meta["started"]))
    summary, _ = replay(
        meta, "--since", meta["started"], "--until", (started + STARTUP_WINDOW).isoformat()
    )
    return summary.state


def observe(container: str, limit: int, previous: object = None) -> dict:
    servers = running_servers() if container == AUTO else inspect(container)
    if not servers:
        raise ValueError("no running Gufo server")
    meta = servers[0]
    summary, ok = replay(meta, "--tail", str(limit))
    state = summary.state
    # One run of one container: its cache budgets hold until it restarts.
    state["instance"] = hashlib.sha256(f"{meta['id']} {meta['started']}".encode()).hexdigest()[:12]
    state["ports"] = host_ports(meta)
    carry_forward_config(state, previous)
    if not state["ram_configured"] and not state["disk_configured"]:
        config = startup_config(meta)
        carry_forward_config(state, {**config, "instance": state["instance"]})
    # Configured, at a level that logs these events, and none in the window.
    for tier, removed in (("ram", "ram_entry_evictions"), ("disk", "disk_lru_evictions")):
        if state[f"{tier}_configured"] and state["log_level"] in ("info", "debug"):
            for key in (removed, f"{tier}_skipped"):
                state[key] = state[key] or 0
    losses = [{**loss, "ports": state["ports"]} for loss in state["device_losses"]]
    for other in servers[1:]:
        ports = host_ports(other)
        found = replay(other, "--tail", str(min(limit, OTHER_TAIL)))[0].state["device_losses"]
        losses += [{**loss, "ports": ports} for loss in found]
    state["device_losses"] = sorted(losses, key=lambda loss: loss["ts_ms"])[-MAX_LOSSES:]
    state.update(
        observer_ok=ok and meta.get("running") is True, updated_at_ms=int(time.time() * 1000)
    )
    return state


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--container",
        default="gufo",
        help=f"container name, or '{AUTO}' for the most recently started gufo serve container",
    )
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--tail", type=int, default=20000)
    args = parser.parse_args()
    if (
        not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", args.container)
        or not 1 <= args.tail <= 100000
    ):
        parser.error("invalid container name or tail limit")
    try:
        previous = json.loads(args.output.read_text())
    except (OSError, ValueError):
        previous = None
    try:
        state = observe(args.container, args.tail, previous)
    except (OSError, ValueError, subprocess.SubprocessError):
        state = {"schema": 2, "observer_ok": False, "updated_at_ms": int(time.time() * 1000)}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".gufo-cache-", dir=args.output.parent)
    try:
        with os.fdopen(fd, "w") as stream:
            json.dump(state, stream, allow_nan=False)
        os.replace(temporary, args.output)
    finally:
        Path(temporary).unlink(missing_ok=True)


if __name__ == "__main__":
    main()
