import os
import socket
import sys
import threading
import time

from . import platform_compat
from .config import PORT
from .http import SERVER_VERSION, Handler, _Server, idle_seconds, request_server_shutdown
from .slurm import _collect
from .transfers import _transfer_task_lock, _transfer_tasks


def _transfers_running() -> bool:
    with _transfer_task_lock:
        return any(task.get("status") == "running" for task in _transfer_tasks.values())


def _idle_exit_seconds() -> int:
    raw = os.environ.get(platform_compat.IDLE_EXIT_ENV, "").strip()
    try:
        return max(0, int(raw)) if raw else 0
    except ValueError:
        return 0


def _watch_idle(server, limit: int) -> None:
    """Stop a launcher-started server once no window or tab has used it for a while.

    Open pages send a heartbeat every minute, so this only fires after every
    window is closed, and never while an upload task is still running.
    """
    while True:
        time.sleep(min(30, max(1, limit // 4)))
        if idle_seconds() >= limit and not _transfers_running():
            print(f"[apuana] idle for {limit}s; shutting down", flush=True)
            request_server_shutdown(server)
            return


def main() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
        except Exception:
            pass
    node = socket.gethostname()
    server = _Server(("127.0.0.1", PORT), Handler)
    threading.Thread(target=_collect, daemon=True).start()
    limit = _idle_exit_seconds()
    if limit:
        threading.Thread(target=_watch_idle, args=(server, limit), daemon=True).start()
    print(f"[apuana] http://127.0.0.1:{PORT} (pid {os.getpid()}, code {SERVER_VERSION})", flush=True)
    print(f"[apuana] ssh -N -L {PORT}:localhost:{PORT} <apuana-user>@{node}", flush=True)
    try:
        server.serve_forever()
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
