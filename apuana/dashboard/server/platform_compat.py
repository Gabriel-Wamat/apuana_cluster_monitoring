"""Cross-platform helpers shared by the launchers and the local server.

Standard library only: ``run.py`` imports this module with the system Python,
before the project virtualenv exists.
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Callable, Iterable, Optional

IS_WINDOWS = os.name == "nt"
IS_MACOS = sys.platform == "darwin"
IS_LINUX = sys.platform.startswith("linux")

APP_NAME = "Apuana Monitor"
APP_ID = "apuana-monitor"
HEALTH_PATH = "/api/health"
SHUTDOWN_PATH = "/api/admin/shutdown"
# Custom header: browsers cannot send it cross-origin without a CORS preflight,
# which the local server never approves, so web pages cannot stop the server.
LAUNCHER_HEADER = "X-Apuana-Launcher"
IDLE_EXIT_ENV = "APUANA_MONITOR_IDLE_EXIT_SECONDS"
DEFAULT_IDLE_EXIT_SECONDS = 900
FALLBACK_PORTS = (8520, *range(8502, 8520), *range(8521, 8600))


# ---------------------------------------------------------------------------
# Subprocesses
# ---------------------------------------------------------------------------

def no_window_kwargs() -> dict:
    """Keep console programs (ssh.exe, powershell) from flashing a window on Windows."""
    if IS_WINDOWS:
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)}
    return {}


def utf8_env(base: Optional[dict] = None) -> dict:
    env = dict(os.environ if base is None else base)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def run_cmd(
    cmd: list,
    *,
    input=None,
    timeout: Optional[float] = None,
    env: Optional[dict] = None,
    cwd=None,
    binary: bool = False,
) -> subprocess.CompletedProcess:
    """subprocess.run that decodes UTF-8 everywhere and never opens a console window.

    ``text=True`` would decode with the locale code page (cp1252 on Windows),
    which raises on valid UTF-8 such as "Á" or "Í" coming from the cluster.
    """
    kwargs = {
        "capture_output": True,
        "timeout": timeout,
        "check": False,
        "env": env,
        "cwd": cwd,
        **no_window_kwargs(),
    }
    if not binary:
        kwargs.update({"encoding": "utf-8", "errors": "replace"})
    return subprocess.run(cmd, input=input, **kwargs)


def detached_kwargs() -> dict:
    """Popen kwargs for a background process that outlives the launcher."""
    if IS_WINDOWS:
        # CREATE_NO_WINDOW (not DETACHED_PROCESS) gives the child a hidden
        # console, which its own console children (ssh.exe) inherit instead of
        # each opening a new visible window.
        flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
        flags |= getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        return {"creationflags": flags}
    return {"start_new_session": True}


def spawn_detached(cmd: list, *, cwd=None, env: Optional[dict] = None, output=None) -> subprocess.Popen:
    stream = output if output is not None else subprocess.DEVNULL
    return subprocess.Popen(
        cmd,
        cwd=cwd,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=stream,
        stderr=stream,
        **detached_kwargs(),
    )


def relaunch(python: Path, args: list) -> None:
    """Replace the current process with ``python args``.

    ``os.execv`` on Windows does not quote arguments, so any path with a space
    ("C:\\Users\\Maria Silva\\...") is split apart. Spawn and exit instead.
    """
    if IS_WINDOWS:
        subprocess.Popen([str(python), *[str(a) for a in args]], close_fds=True, **no_window_kwargs())
        sys.exit(0)
    os.execv(str(python), [str(python), *[str(a) for a in args]])


# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------

def _ensure_dir(path: Path) -> Path:
    try:
        path.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    return path


def app_data_dir() -> Path:
    """Persistent per-user state (last login, webview storage)."""
    override = os.environ.get("APUANA_MONITOR_DATA_DIR")
    if override:
        return _ensure_dir(Path(override).expanduser())
    if IS_WINDOWS:
        base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local")) / APP_NAME
    elif IS_MACOS:
        base = Path.home() / "Library" / "Application Support" / APP_NAME
    else:
        base = Path(os.environ.get("XDG_DATA_HOME") or (Path.home() / ".local" / "share")) / APP_ID
    return _ensure_dir(base)


def log_dir() -> Path:
    if IS_MACOS:
        base = Path.home() / "Library" / "Logs" / APP_NAME
    elif IS_WINDOWS:
        base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local")) / APP_NAME / "logs"
    else:
        base = Path(os.environ.get("XDG_CACHE_HOME") or (Path.home() / ".cache")) / APP_ID
    return _ensure_dir(base)


def _windows_desktop() -> Optional[Path]:
    """Real desktop folder, including OneDrive redirection and localized names."""
    try:
        import ctypes
        from ctypes import wintypes

        buf = ctypes.create_unicode_buffer(wintypes.MAX_PATH)
        csidl_desktopdirectory = 0x0010
        if ctypes.windll.shell32.SHGetFolderPathW(None, csidl_desktopdirectory, None, 0, buf) == 0 and buf.value:
            return Path(buf.value)
    except Exception:
        pass
    return None


def desktop_dir() -> Path:
    if IS_WINDOWS:
        found = _windows_desktop()
        if found:
            return found
        return Path(os.environ.get("USERPROFILE", str(Path.home()))) / "Desktop"

    if not IS_MACOS:
        if shutil.which("xdg-user-dir"):
            try:
                result = run_cmd(["xdg-user-dir", "DESKTOP"], timeout=3)
                value = (result.stdout or "").strip()
                if result.returncode == 0 and value and Path(value) != Path.home():
                    return Path(value)
            except Exception:
                pass
        config = Path.home() / ".config" / "user-dirs.dirs"
        if config.exists():
            for line in config.read_text(encoding="utf-8", errors="ignore").splitlines():
                if line.startswith("XDG_DESKTOP_DIR="):
                    raw = line.split("=", 1)[1].strip().strip('"')
                    return Path(raw.replace("$HOME", str(Path.home()))).expanduser()

    return Path.home() / "Desktop"


_WINDOWS_RESERVED = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}
_WINDOWS_BAD_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def safe_local_filename(name: str, *, windows: Optional[bool] = None) -> str:
    """Make a remote file name valid on the local filesystem.

    POSIX keeps names untouched except for "/". Windows rejects reserved
    device names, trailing dots/spaces and the characters <>:"/\\|?*.
    """
    windows = IS_WINDOWS if windows is None else windows
    value = str(name or "")
    if not windows:
        value = value.replace("/", "_")
        return value if value not in ("", ".", "..") else "_"
    value = _WINDOWS_BAD_CHARS.sub("_", value).rstrip(" .")
    if not value:
        return "_"
    if value.split(".", 1)[0].upper() in _WINDOWS_RESERVED:
        value = f"_{value}"
    return value


# ---------------------------------------------------------------------------
# Virtualenv / dependencies
# ---------------------------------------------------------------------------

def venv_python(venv_dir: Path, *, windowed: bool = False) -> Path:
    if IS_WINDOWS:
        return venv_dir / "Scripts" / ("pythonw.exe" if windowed else "python.exe")
    return venv_dir / "bin" / "python"


def requirements_hash(files: Iterable[Path]) -> str:
    digest = hashlib.sha256()
    for path in files:
        digest.update(path.name.encode("utf-8"))
        try:
            # Normalize line endings so a CRLF checkout hashes like LF.
            digest.update(path.read_bytes().replace(b"\r\n", b"\n"))
        except OSError:
            digest.update(b"<missing>")
    return digest.hexdigest()


def code_fingerprint(server_dir: Path) -> str:
    """Identifies the server code; a launcher replaces a server with another one."""
    digest = hashlib.sha256()
    for path in sorted(server_dir.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        digest.update(path.relative_to(server_dir).as_posix().encode("utf-8"))
        try:
            digest.update(path.read_bytes().replace(b"\r\n", b"\n"))
        except OSError:
            pass
    return digest.hexdigest()[:16]


# ---------------------------------------------------------------------------
# Local server discovery
# ---------------------------------------------------------------------------

# System proxies (often set by VPN clients on Windows) must not see loopback checks.
_LOCAL_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def local_port_is_open(port: int, timeout: float = 0.25) -> bool:
    try:
        port = int(port)
    except (TypeError, ValueError):
        return False
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout)
        return sock.connect_ex(("127.0.0.1", port)) == 0


def wait_for_local_port(port: int, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if local_port_is_open(port):
            return True
        time.sleep(0.05)
    return local_port_is_open(port)


def wait_for_port_closed(port: int, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not local_port_is_open(port):
            return True
        time.sleep(0.1)
    return not local_port_is_open(port)


def fetch_health(port: int, timeout: float = 1.0) -> Optional[dict]:
    """Return the Apuana health payload, or None when the port is another service."""
    try:
        with _LOCAL_OPENER.open(f"http://127.0.0.1:{int(port)}{HEALTH_PATH}", timeout=timeout) as response:
            payload = json.loads(response.read(4096).decode("utf-8", errors="replace") or "{}")
        if isinstance(payload, dict) and payload.get("app") == APP_ID:
            return payload
    except Exception:
        pass
    # Servers older than /api/health still answer the index page.
    try:
        with _LOCAL_OPENER.open(f"http://127.0.0.1:{int(port)}/", timeout=timeout) as response:
            body = response.read(4096).decode("utf-8", errors="ignore")
        if APP_NAME in body:
            return {"app": APP_ID, "version": "", "legacy": True}
    except Exception:
        pass
    return None


def request_shutdown(port: int, timeout: float = 2.0) -> bool:
    request = urllib.request.Request(
        f"http://127.0.0.1:{int(port)}{SHUTDOWN_PATH}",
        data=b"{}",
        method="POST",
        headers={LAUNCHER_HEADER: "1", "Content-Type": "application/json"},
    )
    try:
        with _LOCAL_OPENER.open(request, timeout=timeout) as response:
            return 200 <= response.status < 300
    except (urllib.error.URLError, OSError, ValueError):
        return False


def resolve_server_port(
    preferred: int,
    fingerprint: str,
    log: Callable[[str], None] = lambda _msg: None,
) -> tuple[int, bool]:
    """Pick the port for this launch. Returns (port, reuse_running_server).

    - a free port is used for a new server;
    - an Apuana server running the same code is reused;
    - an Apuana server running other code is asked to exit, and its port reused
      (the browser keeps its saved login per port);
    - any other service is skipped.
    """
    seen: set[int] = set()
    for port in (int(preferred), *FALLBACK_PORTS):
        if port in seen:
            continue
        seen.add(port)
        if not local_port_is_open(port):
            return port, False
        health = fetch_health(port)
        if health is None:
            log(f"port {port} is used by another service")
            continue
        if fingerprint and health.get("version") == fingerprint:
            return port, True
        if health.get("legacy"):
            log(f"port {port} runs an older Apuana Monitor without /api/health; skipping it")
            continue
        log(f"port {port} runs outdated Apuana Monitor code; asking it to exit")
        if request_shutdown(port) and wait_for_port_closed(port, 6.0):
            return port, False
    raise RuntimeError("no available local port for Apuana Monitor")


# ---------------------------------------------------------------------------
# Browser
# ---------------------------------------------------------------------------

def open_url(url: str, log: Callable[[str], None] = lambda _msg: None) -> None:
    import webbrowser

    system = platform.system().lower()
    if IS_WINDOWS:
        try:
            os.startfile(url)  # type: ignore[attr-defined]
            return
        except Exception as exc:
            log(f"os.startfile failed: {exc}")
        commands = [["cmd", "/c", "start", "", url]]
    elif system == "darwin":
        commands = [["open", url]]
    else:
        commands = [
            ["xdg-open", url],
            ["gio", "open", url],
            ["kde-open", url],
            ["sensible-browser", url],
            ["x-www-browser", url],
        ]

    for command in commands:
        if command[0] != "cmd" and not shutil.which(command[0]):
            continue
        try:
            subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **no_window_kwargs())
            return
        except Exception as exc:
            log(f"browser opener failed {' '.join(command)}: {exc}")

    webbrowser.open(url)
