"""Public controller protocol works with a stock-Gufo process-manager driver."""

from __future__ import annotations

import os
import subprocess
import threading
import time
from http.server import ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest

from scripts.context_controller import (
    MemoryModel,
    create_handler,
    current_context,
    current_state,
    parse_profiles,
    parse_session_profiles,
)


def _wait_idle(client: httpx.Client) -> dict[str, object]:
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        state: dict[str, object] = client.get("/state").json()
        if not state["switching"]:
            return state
        time.sleep(0.02)
    raise AssertionError("switch did not finish")


def _serve(driver: Path, **kwargs: object) -> tuple[ThreadingHTTPServer, threading.Thread]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), create_handler(driver, **kwargs))  # type: ignore[arg-type]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


def test_slow_switch_holds_lock_and_reports_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = tmp_path / "gate"
    driver = tmp_path / "driver"
    driver.write_text(
        "#!/usr/bin/env python3\n"
        "import os, pathlib, sys, time\n"
        "if sys.argv[1] == 'state': print(131072)\n"
        "else:\n"
        "    gate = pathlib.Path(os.environ['GUFO_TEST_GATE'])\n"
        "    while not gate.exists(): time.sleep(0.01)\n"
        "    print('restart at 65536 failed; restored 131072', file=sys.stderr)\n"
        "    sys.exit(1)\n"
    )
    driver.chmod(0o755)
    monkeypatch.setenv("GUFO_TEST_GATE", str(gate))
    server, thread = _serve(driver, profiles=(65536, 131072, 262144), state_ttl=0)
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{server.server_port}") as client:
            assert client.post("/switch", json={"context_tokens": 65536}).status_code == 202
            assert client.get("/state").json()["switching"] is True
            assert client.post("/switch", json={"context_tokens": 262144}).status_code == 409
            gate.touch()
            final = _wait_idle(client)
            assert final["last_error"] == (
                "Gufo restart failed: restart at 65536 failed; restored 131072"
            )
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


@pytest.mark.parametrize("yarn_profile", [None, 409600])
def test_controller_uses_driver_and_advertised_profiles(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, yarn_profile: int | None
) -> None:
    state = tmp_path / "context"
    state.write_text("131072\n")
    driver = tmp_path / "driver"
    driver.write_text(
        "#!/usr/bin/env python3\n"
        "import os, pathlib, sys\n"
        "state = pathlib.Path(os.environ['GUFO_TEST_CONTEXT'])\n"
        "if sys.argv[1] == 'state': print(state.read_text().strip())\n"
        "elif sys.argv[1] == 'switch': state.write_text(sys.argv[2] + '\\n')\n"
    )
    driver.chmod(0o755)
    monkeypatch.setenv("GUFO_TEST_CONTEXT", str(state))
    assert current_context(driver) == 131072

    profiles = (65536, 131072) if yarn_profile is None else (65536, 131072, yarn_profile)
    server, thread = _serve(driver, profiles=profiles, yarn_profile=yarn_profile)
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{server.server_port}") as client:
            assert client.get("/state").json() == {
                "context_tokens": 131072,
                "profiles": list(profiles),
                **({"yarn_profile": yarn_profile} if yarn_profile is not None else {}),
                "switching": False,
                "last_error": None,
            }
            assert client.post("/switch", json={"context_tokens": 262144}).status_code == 422
            target = yarn_profile or 65536
            result = client.post("/switch", json={"context_tokens": target})
            assert result.status_code == 202
            assert result.json() == {"context_tokens": target, "switching": True}
            final = _wait_idle(client)
            assert final["context_tokens"] == target
            assert final["last_error"] is None
            unchanged = client.post("/switch", json={"context_tokens": target})
            assert unchanged.json() == {"context_tokens": target, "restarted": False}
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


DRIVER = Path(__file__).parents[1] / "scripts/systemd/gufo_context_driver.sh"


def _driver_env(tmp_path: Path, env_file: Path, systemctl: str) -> dict[str, str]:
    mock_systemctl = tmp_path / "systemctl"
    mock_systemctl.write_text(systemctl)
    mock_systemctl.chmod(0o755)
    return {
        **os.environ,
        "GUFO_CONTEXT_ENV": str(env_file),
        "GUFO_CONTEXT_UNIT": "gufo.service",
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
    }


def test_systemd_example_driver_updates_environment_file(tmp_path: Path) -> None:
    env_file = tmp_path / "context.env"
    env_file.write_text("GUFO_CONTEXT_TOKENS=131072\n")
    env = _driver_env(tmp_path, env_file, "#!/bin/sh\nexit 0\n")
    driver = DRIVER
    assert (
        subprocess.run(
            [str(driver), "state"], env=env, capture_output=True, text=True
        ).stdout.strip()
        == "131072"
    )
    assert subprocess.run([str(driver), "switch", "65536"], env=env).returncode == 0
    assert env_file.read_text() == "GUFO_CONTEXT_TOKENS=65536\n"


def test_systemd_driver_keeps_other_environment_lines(tmp_path: Path) -> None:
    env_file = tmp_path / "gufo.env"
    env_file.write_text("GUFO_MODEL=/m.gguf\nGUFO_CONTEXT_TOKENS=131072\nGUFO_API_KEY=k\n")
    env_file.chmod(0o640)
    env = _driver_env(tmp_path, env_file, "#!/bin/sh\nexit 0\n")
    assert subprocess.run([str(DRIVER), "switch", "262144"], env=env).returncode == 0
    assert env_file.read_text() == (
        "GUFO_MODEL=/m.gguf\nGUFO_API_KEY=k\nGUFO_CONTEXT_TOKENS=262144\n"
    )
    assert env_file.stat().st_mode & 0o777 == 0o640
    assert list(tmp_path.glob("gufo.env.*")) == []


@pytest.mark.parametrize(
    ("systemctl", "code", "final"),
    [
        # The new profile fails; restarting at the old one works.
        ('#!/bin/sh\ngrep -q 65536 "$GUFO_CONTEXT_ENV" && exit 1\nexit 0\n', 1, "131072"),
        # Both restarts fail: the unit is down and the driver says so.
        ("#!/bin/sh\nexit 1\n", 3, "131072"),
    ],
)
def test_systemd_driver_rollback(tmp_path: Path, systemctl: str, code: int, final: str) -> None:
    env_file = tmp_path / "context.env"
    env_file.write_text("GUFO_OTHER=1\nGUFO_CONTEXT_TOKENS=131072\n")
    env = _driver_env(tmp_path, env_file, systemctl)
    result = subprocess.run(
        [str(DRIVER), "switch", "65536"], env=env, capture_output=True, text=True
    )
    assert result.returncode == code
    assert "131072" in result.stderr
    assert env_file.read_text() == f"GUFO_OTHER=1\nGUFO_CONTEXT_TOKENS={final}\n"


def test_parse_profiles_accepts_any_sane_sizes() -> None:
    assert parse_profiles("100000,8192,1048576") == (8192, 100000, 1048576)
    assert parse_profiles("4096") == (4096,)


@pytest.mark.parametrize(
    "text", ["", "abc", "8192,8192", "256", "99999999", ",".join(["1024"] * 33)]
)
def test_parse_profiles_rejects_bad_lists(text: str) -> None:
    with pytest.raises(ValueError, match="--profiles"):
        parse_profiles(text)


def test_controller_reports_unlisted_running_size(tmp_path: Path) -> None:
    driver = tmp_path / "driver"
    driver.write_text("#!/bin/sh\necho 100000\n")
    driver.chmod(0o755)
    assert current_context(driver) == 100000


def test_systemd_driver_accepts_any_numeric_size(tmp_path: Path) -> None:
    env_file = tmp_path / "context.env"
    env_file.write_text("GUFO_CONTEXT_TOKENS=8192\n")
    env = _driver_env(tmp_path, env_file, "#!/bin/sh\nexit 0\n")
    assert subprocess.run([str(DRIVER), "switch", "100000"], env=env).returncode == 0
    state = subprocess.run([str(DRIVER), "state"], env=env, capture_output=True, text=True)
    assert state.stdout.strip() == "100000"
    for bad in ("", "0", "012", "1e5", "-1", "1;reboot"):
        assert subprocess.run([str(DRIVER), "switch", bad], env=env).returncode == 2


GiB = 1 << 30


def _loaded(context: int, sessions: int, each: int, capacity: int) -> dict[str, object]:
    return {
        "outcome": "loaded",
        "context_tokens": context,
        "sessions": sessions,
        "per_session_bytes": each,
        "capacity_bytes": capacity,
    }


def test_memory_model_grades_pairs_like_gufo(tmp_path: Path) -> None:
    path = tmp_path / "memory.json"
    model = MemoryModel(path)
    assert model.verdict(131072, 1) == "unknown"
    model.ingest(_loaded(131072, 1, 4 * GiB, 30 * GiB))
    assert [model.verdict(131072, n) for n in (1, 7, 8)] == ["fits", "fits", "shared"]
    # One measurement scales with context: 400K needs 12.5 GiB a session.
    assert [model.verdict(409600, n) for n in (1, 2, 3, 4)] == ["fits", "fits", "shared", "shared"]
    # A second context splits fixed state (1 GiB) from K/V; too much fixed
    # state for every session beside one full session is refused.
    model.ingest(_loaded(65536, 1, int(2.5 * GiB), 30 * GiB))
    assert model.per_session(409600) == round(GiB + 1.5 * GiB * 409600 / 65536)
    assert model.verdict(409600, 4) == "shared"
    assert model.verdict(409600, 40) == "refused"
    # Gufo's own refusal wins over the estimate, and it is remembered.
    model.ingest({**_loaded(262144, 4, 7 * GiB, 27 * GiB), "outcome": "refused"})
    assert model.verdict(262144, 4) == "refused"
    again = MemoryModel(path)
    assert again.verdict(262144, 4) == "refused"
    assert again.capacity == 27 * GiB
    assert again.describe((131072,), (1, 2))["fit"] == {"131072": {"1": "fits", "2": "fits"}}


def test_parse_session_profiles() -> None:
    assert parse_session_profiles("4,1,2") == (1, 2, 4)
    for bad in ("", "0", "1,1", "x", "65"):
        with pytest.raises(ValueError, match="--session-profiles"):
            parse_session_profiles(bad)


def test_controller_switches_sessions_and_refuses_what_does_not_fit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = tmp_path / "state"
    state.write_text("131072 1\n")
    driver = tmp_path / "driver"
    driver.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, pathlib, sys\n"
        "state = pathlib.Path(os.environ['GUFO_TEST_STATE'])\n"
        "if sys.argv[1] == 'state': print(state.read_text().strip())\n"
        "elif sys.argv[1] == 'switch': state.write_text(' '.join(sys.argv[2:]) + '\\n')\n"
        "elif sys.argv[1] == 'memory':\n"
        "    c, n = map(int, state.read_text().split())\n"
        "    print(json.dumps({'outcome': 'loaded', 'context_tokens': c, 'sessions': n,\n"
        "                      'per_session_bytes': 4 * 2**30 * c // 131072,\n"
        "                      'capacity_bytes': 15 * 2**29}))\n"
    )
    driver.chmod(0o755)
    monkeypatch.setenv("GUFO_TEST_STATE", str(state))
    assert current_state(driver) == (131072, 1)
    server, thread = _serve(
        driver, profiles=(131072, 262144), session_profiles=(1, 2, 4), state_ttl=0
    )
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{server.server_port}") as client:
            body = client.get("/state").json()
            assert body["sessions"] == 1
            assert body["session_profiles"] == [1, 2, 4]
            # 7.5 GiB free: one 128K session (4 GiB) fits, none at 256K (8 GiB).
            assert body["fit"] == {
                "131072": {"1": "fits", "2": "shared", "4": "shared"},
                "262144": {"1": "refused", "2": "refused", "4": "refused"},
            }
            assert body["memory"]["capacity_bytes"] == 15 * GiB // 2
            refused = client.post("/switch", json={"context_tokens": 262144, "sessions": 1})
            assert refused.status_code == 422
            assert refused.json() == {"detail": "1 session at 256K does not fit in GPU memory"}
            bad = client.post("/switch", json={"context_tokens": 131072, "sessions": 3})
            assert bad.status_code == 422
            result = client.post("/switch", json={"context_tokens": 131072, "sessions": 2})
            assert result.json() == {"context_tokens": 131072, "sessions": 2, "switching": True}
            assert _wait_idle(client)["sessions"] == 2
            # Context alone keeps the running session count.
            alone = client.post("/switch", json={"context_tokens": 262144})
            assert alone.json() == {"detail": "2 sessions at 256K do not fit in GPU memory"}
            assert state.read_text() == "131072 2\n"
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
