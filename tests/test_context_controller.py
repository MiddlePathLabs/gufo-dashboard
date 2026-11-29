"""Public controller protocol works with a stock-Gufo process-manager driver."""

from __future__ import annotations

import json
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
    current_capabilities,
    current_context,
    current_state,
    list_configs,
    parse_profiles,
    parse_session_profiles,
    read_memory,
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
    assert again.capacity == 30 * GiB
    assert again.points == {131072: 4 * GiB, 65536: int(2.5 * GiB)}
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


def test_memory_measurements_reset_for_capacity_runtime_and_config(tmp_path: Path) -> None:
    path = tmp_path / "memory.json"
    model = MemoryModel(path)
    model.select_namespace("small")
    model.ingest({**_loaded(4096, 4, 8, 16), "outcome": "refused", "identity": "runtime-a"})
    assert model.verdict(4096, 4) == "refused"
    model.ingest({**_loaded(4096, 1, 8, 128), "identity": "runtime-a"})
    assert model.verdict(4096, 4) == "fits"
    model.ingest({**_loaded(4096, 1, 64, 128), "identity": "runtime-b"})
    assert model.verdict(4096, 4) != "fits"
    restored = MemoryModel(path)
    assert restored.namespace == "small" and restored.identity == "runtime-b"
    assert restored.per_session(4096) == 64
    restored.select_namespace("other")
    assert restored.verdict(4096, 4) == "unknown"
    assert MemoryModel(path).namespace == "other"
    assert MemoryModel(path).capacity is None


def test_second_config_context_control_uses_driver_capabilities(tmp_path: Path) -> None:
    state = tmp_path / "state"
    state.write_text("4096 1")
    caps = tmp_path / "capabilities"
    caps.write_text('{"context":true,"sessions":false}')
    driver = tmp_path / "driver"
    driver.write_text(
        "#!/usr/bin/env python3\n"
        "import pathlib,sys\n"
        f"state=pathlib.Path({str(state)!r})\n"
        f"caps=pathlib.Path({str(caps)!r})\n"
        "a=sys.argv[1]\n"
        "if a=='config': print('second')\n"
        "elif a=='capabilities': print(caps.read_text())\n"
        "elif a=='state': print(state.read_text())\n"
        "elif a=='switch':\n"
        "    assert len(sys.argv)==4\n"
        "    state.write_text(sys.argv[2]+' '+sys.argv[3])\n"
        "elif a=='memory': print('{}')\n"
    )
    driver.chmod(0o755)
    server, thread = _serve(
        driver,
        profiles=(4096, 8192),
        session_profiles=(1, 2),
        state_ttl=0,
        configs=({"name": "first", "label": "First"}, {"name": "second", "label": "Second"}),
    )
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{server.server_port}") as client:
            body = client.get("/state").json()
            assert body["context_control"] is True
            assert body["session_control"] is False
            assert (
                client.post("/switch", json={"context_tokens": 8192, "sessions": 2}).status_code
                == 422
            )
            assert client.post("/switch", json={"context_tokens": 8192}).status_code == 202
            assert _wait_idle(client)["context_tokens"] == 8192
            caps.write_text('{"context":false,"sessions":false}')
            assert client.get("/state").json()["context_control"] is False
            assert client.post("/switch", json={"context_tokens": 4096}).status_code == 409
            # Existing config drivers need no new command when state is known.
            caps.write_text("not JSON")
            assert client.get("/state").json()["context_control"] is True
            assert client.post("/switch", json={"context_tokens": 4096}).status_code == 202
            assert _wait_idle(client)["context_tokens"] == 4096
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()


@pytest.mark.parametrize("identity", ["", 123, "x" * 129])
def test_invalid_optional_identity_keeps_memory_figures(tmp_path: Path, identity: object) -> None:
    driver = tmp_path / "driver"
    report = {**_loaded(4096, 1, 4, 16), "identity": identity}
    driver.write_text("#!/usr/bin/env python3\nprint(" + repr(json.dumps(report)) + ")\n")
    driver.chmod(0o755)
    result = read_memory(driver)
    assert result == _loaded(4096, 1, 4, 16)
    model = MemoryModel()
    model.ingest({**_loaded(4096, 1, 4, 16), "identity": "known-runtime"})
    model.ingest(result)
    assert model.identity == "known-runtime"
    assert model.verdict(4096, 2) == "fits"


def test_refusal_drift_keeps_loaded_history_and_size_change_alone_resets() -> None:
    model = MemoryModel()
    model.ingest(_loaded(4096, 1, 4, 32))
    model.ingest(_loaded(8192, 1, 8, 32))
    model.ingest({**_loaded(4096, 4, 20, 12), "outcome": "refused"})
    assert model.points == {4096: 4, 8192: 8}
    assert model.capacity == 32 and model.loaded == {(4096, 1), (8192, 1)}
    assert model.verdict(4096, 4) == "refused"
    # Same capacity and identity: only the successful measured size changes.
    model.ingest(_loaded(4096, 1, 12, 32))
    assert model.points == {4096: 12}
    assert model.loaded == {(4096, 1)} and not model.refused


def test_legacy_memory_file_adopts_first_known_namespace(tmp_path: Path) -> None:
    path = tmp_path / "memory.json"
    path.write_text(
        json.dumps(
            {
                "capacity_bytes": 16,
                "per_session_bytes": {"4096": 4},
                "loaded": [[4096, 1]],
                "refused": [[4096, 4]],
            }
        )
    )
    model = MemoryModel(path)
    model.select_namespace("alpha")
    assert model.verdict(4096, 4) == "refused"
    assert model.points == {4096: 4}
    restored = MemoryModel(path)
    assert restored.namespace == "alpha"
    restored.select_namespace("beta")
    assert restored.verdict(4096, 4) == "unknown"


def test_failed_config_polls_and_switch_in_progress_preserve_memory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import scripts.context_controller as cc

    path = tmp_path / "memory.json"
    model = MemoryModel(path)
    model.select_namespace("alpha")
    model.ingest(_loaded(4096, 1, 4, 32))
    model.ingest({**_loaded(4096, 4, 4, 32), "outcome": "refused"})
    before = path.read_bytes()
    config: list[str | None] = [None]
    monkeypatch.setattr(cc, "current_state", lambda _: (4096, 1))
    monkeypatch.setattr(cc, "current_config", lambda _: config[0])
    monkeypatch.setattr(cc, "current_capabilities", lambda *_: {"context": True, "sessions": True})
    monkeypatch.setattr(
        cc, "read_memory", lambda _: _loaded(4096, 1, 99, 999) if config[0] is None else None
    )
    gate = tmp_path / "gate"
    driver = tmp_path / "driver"
    driver.write_text(
        "#!/usr/bin/env python3\nimport pathlib,time\n"
        + f"while not pathlib.Path({str(gate)!r}).exists(): time.sleep(.01)\n"
    )
    driver.chmod(0o755)
    server, thread = _serve(
        driver,
        profiles=(4096, 8192),
        session_profiles=(1, 4),
        memory=model,
        state_ttl=0,
        configs=({"name": "alpha", "label": "A"}, {"name": "beta", "label": "B"}),
    )
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{server.server_port}") as client:
            for _ in range(2):
                assert client.get("/state").json()["config"] is None
                assert path.read_bytes() == before
            assert (
                client.post("/switch", json={"context_tokens": 8192, "sessions": 1}).status_code
                == 202
            )
            config[0] = "beta"
            assert client.get("/state").json()["switching"] is True
            assert model.namespace == "alpha" and path.read_bytes() == before
            gate.touch()
            _wait_idle(client)
            client.get("/state")
            assert model.namespace == "beta" and model.verdict(4096, 4) == "unknown"
    finally:
        gate.touch()
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()


def test_stopped_legacy_driver_keeps_context_switch_available(tmp_path: Path) -> None:
    driver = tmp_path / "driver"
    marker = tmp_path / "switched"
    driver.write_text(
        "#!/usr/bin/env python3\nimport pathlib,sys\n"
        "if sys.argv[1]=='config': print('second')\n"
        f"elif sys.argv[1]=='switch': pathlib.Path({str(marker)!r}).write_text(' '.join(sys.argv[2:]))\n"
        "else: sys.exit(1)\n"
    )
    driver.chmod(0o755)
    assert current_capabilities(driver, (None, None)) == {"context": True, "sessions": False}
    server, thread = _serve(
        driver,
        profiles=(4096, 8192),
        session_profiles=(1, 2),
        state_ttl=0,
        configs=({"name": "first", "label": "F"}, {"name": "second", "label": "S"}),
    )
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{server.server_port}") as client:
            assert client.get("/state").json()["context_control"] is True
            assert client.post("/switch", json={"context_tokens": 8192}).status_code == 202
            assert _wait_idle(client)["last_error"] is None
            assert marker.read_text() == "8192 1"
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()


def test_memory_snapshot_and_config_reset_are_serialized(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import scripts.context_controller as cc

    reading = threading.Event()
    release = threading.Event()
    second_entered = threading.Event()
    reset_during_read = threading.Event()
    config = ["alpha"]

    class BlockingMemory(MemoryModel):
        def describe(
            self, profiles: tuple[int, ...], sessions: tuple[int, ...]
        ) -> dict[str, object]:
            reading.set()
            assert release.wait(5)
            try:
                return super().describe(profiles, sessions)
            finally:
                reading.clear()

        def _reset(self) -> None:
            if reading.is_set():
                reset_during_read.set()
            super()._reset()

    model = BlockingMemory()
    model.select_namespace("alpha")
    model.ingest(_loaded(4096, 1, 4, 16))
    monkeypatch.setattr(cc, "current_state", lambda _: (4096, 1))
    monkeypatch.setattr(cc, "current_config", lambda _: config[0])
    monkeypatch.setattr(cc, "current_capabilities", lambda *_: {"context": True, "sessions": True})
    monkeypatch.setattr(cc, "read_memory", lambda _: None)
    handler = create_handler(
        tmp_path / "unused",
        (4096,),
        session_profiles=(1,),
        memory=model,
        state_ttl=0,
        configs=({"name": "alpha", "label": "A"}, {"name": "beta", "label": "B"}),
    )
    original_get = handler.do_GET

    def get(self: cc.BaseHTTPRequestHandler) -> None:
        if self.headers.get("X-Test-Request") == "second":
            second_entered.set()
        original_get(self)

    handler.do_GET = get
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    results: list[int] = []

    def request(tag: str) -> None:
        with httpx.Client() as client:
            results.append(
                client.get(
                    f"http://127.0.0.1:{server.server_port}/state",
                    headers={"X-Test-Request": tag},
                    timeout=10,
                ).status_code
            )

    first = threading.Thread(target=request, args=("first",))
    second = threading.Thread(target=request, args=("second",))
    try:
        first.start()
        assert reading.wait(5)
        config[0] = "beta"
        second.start()
        assert second_entered.wait(5)
        assert not reset_during_read.wait(0.15)
    finally:
        release.set()
        first.join(timeout=10)
        if second.ident is not None:
            second.join(timeout=10)
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()
    assert results == [200, 200]
    assert not reset_during_read.is_set()
    assert model.namespace == "beta"


@pytest.mark.parametrize("running_context", [131072, 100000])
def test_session_only_config_keeps_context_and_hides_other_memory(
    tmp_path: Path, running_context: int
) -> None:
    state = tmp_path / "state"
    state.write_text(f"{running_context} 1")
    driver = tmp_path / "driver"
    driver.write_text(
        "#!/usr/bin/env python3\nimport pathlib,sys\n"
        f"state=pathlib.Path({str(state)!r})\n"
        "a=sys.argv[1]\n"
        "if a=='config': print('dual')\n"
        "elif a=='capabilities': print('{\"context\":false,\"sessions\":true}')\n"
        "elif a=='state': print(state.read_text())\n"
        "elif a=='switch': state.write_text(sys.argv[2]+' '+sys.argv[3])\n"
        "elif a=='memory': state.with_name('memory-called').touch()\n"
        f"if a=='memory': print({json.dumps(_loaded(131072, 1, 999, 1000))!r})\n"
    )
    driver.chmod(0o755)
    memory = MemoryModel()
    memory.select_namespace("flash")
    memory.ingest(_loaded(131072, 1, 100, 100))
    memory.refused.add((running_context, 4))
    server, thread = _serve(
        driver,
        profiles=(65536, 131072),
        session_profiles=(1, 4),
        state_ttl=0,
        memory=memory,
        configs=({"name": "dual", "label": "Dual"},),
    )
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{server.server_port}") as client:
            body = client.get("/state").json()
            assert body["context_control"] is False and body["session_control"] is True
            assert "fit" not in body and "memory" not in body
            assert memory.namespace == "flash"
            assert memory.capacity == 100
            assert not state.with_name("memory-called").exists()
            assert (
                client.post("/switch", json={"context_tokens": 65536, "sessions": 4}).status_code
                == 409
            )
            assert (
                client.post(
                    "/switch", json={"context_tokens": running_context, "sessions": 4}
                ).status_code
                == 202
            )
            assert _wait_idle(client)["sessions"] == 4
            assert memory.namespace == "flash"
            assert (running_context, 4) in memory.refused
            assert not state.with_name("memory-called").exists()
            state.write_text("")
            stopped = client.get("/state").json()
            assert stopped["context_tokens"] is None
            assert stopped["session_control"] is False
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()


def test_config_listing_preserves_optional_expected_models(tmp_path: Path) -> None:
    driver = tmp_path / "driver"
    driver.write_text(
        "#!/usr/bin/env python3\n"
        "print('dual\\tDual models\\tqwen,inkling')\n"
        "print('legacy\\tLegacy')\n"
        "print('invalid\\tInvalid\\tunsafe model')\n"
    )
    driver.chmod(0o755)
    configs = list_configs(driver)
    assert configs[0] == {"name": "dual", "label": "Dual models", "models": ["qwen", "inkling"]}
    assert configs[1] == {"name": "legacy", "label": "Legacy"}
    assert configs[2] == {"name": "invalid", "label": "Invalid"}


def test_per_model_session_counts_are_reported_without_shared_control(tmp_path: Path) -> None:
    state = tmp_path / "state"
    state.write_text("131072 4")
    driver = tmp_path / "driver"
    counts = {"qwen": 4, "inkling": 8}
    capabilities = json.dumps({"context": True, "sessions": False, "model_sessions": counts})
    driver.write_text(
        "#!/usr/bin/env python3\nimport pathlib,sys\n"
        f"state=pathlib.Path({str(state)!r})\n"
        "action=sys.argv[1]\n"
        "if action=='config': print('dual')\n"
        f"elif action=='capabilities': print({capabilities!r})\n"
        "elif action=='state': print(state.read_text())\n"
        "elif action=='switch': state.write_text(sys.argv[2]+' '+sys.argv[3])\n"
        "elif action=='memory': print('{}')\n"
    )
    driver.chmod(0o755)
    server, thread = _serve(
        driver,
        profiles=(65536, 131072),
        session_profiles=(1, 4, 8),
        state_ttl=0,
        configs=({"name": "dual", "label": "Dual"},),
    )
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{server.server_port}") as client:
            body = client.get("/state").json()
            assert body["model_sessions"] == counts
            assert body["session_control"] is False
            assert (
                client.post("/switch", json={"context_tokens": 65536, "sessions": 8}).status_code
                == 422
            )
            assert client.post("/switch", json={"context_tokens": 65536}).status_code == 202
            assert _wait_idle(client)["model_sessions"] == counts
            assert state.read_text() == "65536 4"
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()


def test_per_model_context_capabilities_are_validated(tmp_path: Path) -> None:
    driver = tmp_path / "driver"
    caps = {
        "context": False,
        "sessions": True,
        "model_contexts": {"qwen": 131072, "inkling": 65536},
        "model_sessions": {"qwen": 4, "inkling": 4},
    }
    driver.write_text("#!/usr/bin/env python3\n" + f"print({json.dumps(caps)!r})\n")
    driver.chmod(0o755)
    assert current_capabilities(driver, (131072, 4)) == caps
    caps["model_contexts"] = {"qwen": -1}
    driver.write_text("#!/usr/bin/env python3\n" + f"print({json.dumps(caps)!r})\n")
    assert "model_contexts" not in current_capabilities(driver, (131072, 4))
