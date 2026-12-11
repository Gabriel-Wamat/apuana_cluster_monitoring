"""End-to-end check of the launcher/server contract on the current OS.

Starts the real server the way the desktop launcher does (detached, hidden
console on Windows) and verifies: /api/health, reuse of a server running the
same code, replacement of a server running other code, and idle exit.

Run: python tests/smoke_launcher.py
"""

from __future__ import annotations

import socket
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DASHBOARD_DIR = ROOT / "apuana" / "dashboard"
sys.path.insert(0, str(DASHBOARD_DIR))

from server import platform_compat as pc  # noqa: E402


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def start(port: int, data_dir: str, idle: int = 0):
    env = pc.utf8_env()
    env["SLURM_MONITOR_PORT"] = str(port)
    env["APUANA_MONITOR_DATA_DIR"] = data_dir
    if idle:
        env[pc.IDLE_EXIT_ENV] = str(idle)
    else:
        env.pop(pc.IDLE_EXIT_ENV, None)
    process = pc.spawn_detached([sys.executable, "-m", "server"], cwd=str(DASHBOARD_DIR), env=env)
    if not pc.wait_for_local_port(port, 20):
        process.kill()
        raise SystemExit(f"server did not open port {port}")
    return process


def check(condition: bool, message: str) -> None:
    print(("ok   " if condition else "FAIL ") + message, flush=True)
    if not condition:
        raise SystemExit(1)


def main() -> int:
    fingerprint = pc.code_fingerprint(DASHBOARD_DIR / "server")
    with tempfile.TemporaryDirectory() as data_dir:
        port = free_port()
        process = start(port, data_dir)
        try:
            health = pc.fetch_health(port)
            check(bool(health) and health.get("app") == pc.APP_ID, "/api/health answers without login")
            check(health.get("version") == fingerprint, "server reports the current code fingerprint")
            check(health.get("session") is False, "no SSH session before login")
            check(pc.resolve_server_port(port, fingerprint) == (port, True), "same code is reused")
            check(pc.resolve_server_port(port, "other-code") == (port, False), "outdated server is replaced on its port")
            check(process.wait(timeout=15) == 0, "replaced server exits cleanly")
        finally:
            if process.poll() is None:
                process.kill()

        process = start(port, data_dir, idle=3)
        started = time.monotonic()
        try:
            code = process.wait(timeout=60)
        finally:
            if process.poll() is None:
                process.kill()
        check(code == 0, f"idle server exits by itself ({time.monotonic() - started:.1f}s)")
        check(not pc.local_port_is_open(port), "port is released after exit")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
