#!/usr/bin/env python3
"""Fast desktop entrypoint for Apuana Monitor."""

from __future__ import annotations

import html
import json
import os
import platform
import subprocess
import sys
import threading
import traceback
from pathlib import Path


FROZEN = bool(getattr(sys, "frozen", False))
BUNDLE_ROOT = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parents[2]))
ROOT = BUNDLE_ROOT if FROZEN else Path(__file__).resolve().parents[2]
DASHBOARD_DIR = ROOT / "apuana" / "dashboard"
SERVER_DIR = DASHBOARD_DIR / "server"
APP_ICON_PNG = ROOT / "apuana" / "dashboard" / "static" / "assets" / "apuana-app-icon.png"
REQUIREMENTS_FILES = (ROOT / "requirements.txt", ROOT / "requirements-desktop.txt")
VENV_DIR = ROOT / ".venv"
MARKER = VENV_DIR / ".apuana-monitor-deps.json"
if str(DASHBOARD_DIR) not in sys.path:
    sys.path.insert(0, str(DASHBOARD_DIR))

from server import platform_compat as pc  # noqa: E402  (stdlib only)


def log_file() -> Path:
    return pc.log_dir() / "desktop-launch.log"


def log(message: str) -> None:
    try:
        import time

        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        with log_file().open("a", encoding="utf-8") as file:
            file.write(f"[{stamp}] {message}\n")
    except Exception:
        pass


def venv_python(windowed: bool = False) -> Path:
    return pc.venv_python(VENV_DIR, windowed=windowed)


def requirements_hash() -> str:
    return pc.requirements_hash(REQUIREMENTS_FILES)


def deps_are_ready() -> bool:
    if FROZEN:
        return True
    python = venv_python()
    if not python.is_file():
        return False
    try:
        if pc.run_cmd([str(python), "-c", "import sys"], timeout=8).returncode != 0:
            return False
    except (OSError, subprocess.SubprocessError):
        return False
    try:
        marker = json.loads(MARKER.read_text(encoding="utf-8"))
    except Exception:
        return False
    return marker.get("requirements_sha256") == requirements_hash()


def loading_page_html(status: str = "Preparando o servidor local.") -> str:
    logo = APP_ICON_PNG.resolve().as_uri() if APP_ICON_PNG.exists() else ""
    image = f'<img src="{logo}" alt="">' if logo else ""
    return f"""<!doctype html>
<html lang="pt-BR">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Apuana Monitor</title>
<style>
body{{margin:0;min-height:100vh;display:grid;place-items:center;background:#080d0a;color:#eef4ff;font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif}}
main{{width:min(420px,calc(100vw - 32px));padding:36px 30px;border:1px solid rgba(148,163,184,.22);border-radius:20px;background:#101416;text-align:center;box-shadow:0 24px 90px rgba(0,0,0,.45)}}
img{{width:86px;height:86px;object-fit:contain;margin-bottom:18px}}
h1{{margin:0;font-size:24px;line-height:1.2}}
p{{margin:10px 0 22px;color:#9aa7b3;line-height:1.45}}
.spinner{{width:34px;height:34px;margin:0 auto;border-radius:999px;border:3px solid rgba(20,199,123,.18);border-top-color:#14c77b;animation:spin .8s linear infinite}}
@keyframes spin{{to{{transform:rotate(360deg)}}}}
</style>
</head>
<body>
<main>{image}<h1>Carregando Apuana Monitor</h1><p>{status}</p><div class="spinner"></div></main>
</body>
</html>
"""


def error_page_html(message: str) -> str:
    safe_message = html.escape(message, quote=True)
    return loading_page_html(safe_message).replace('<div class="spinner"></div>', "")


def server_env(port: int) -> dict:
    env = pc.utf8_env()
    env["SLURM_MONITOR_PORT"] = str(port)
    # Launcher-started servers exit once every window/tab has been closed for a while.
    env.setdefault(pc.IDLE_EXIT_ENV, str(pc.DEFAULT_IDLE_EXIT_SECONDS))
    return env


def start_server(port: int) -> subprocess.Popen:
    if FROZEN:
        raise RuntimeError("frozen app uses start_bundled_server")
    try:
        output = log_file().open("a", encoding="utf-8")
    except Exception:
        output = None
    # python.exe (not pythonw.exe) with a hidden console: ssh.exe children
    # inherit it instead of opening visible windows on Windows.
    return pc.spawn_detached(
        [str(venv_python()), "-m", "server"],
        cwd=str(DASHBOARD_DIR),
        env=server_env(port),
        output=output,
    )


class BundledServerProcess:
    def __init__(self, thread: threading.Thread) -> None:
        self.thread = thread
        self.returncode: int | None = None

    def poll(self) -> int | None:
        return None if self.thread.is_alive() else self.returncode or 0


def start_bundled_server(port: int) -> BundledServerProcess:
    os.environ["SLURM_MONITOR_PORT"] = str(port)
    os.environ["APUANA_MONITOR_DASHBOARD_ROOT"] = str(DASHBOARD_DIR)

    def run_server() -> None:
        try:
            from server.__main__ import main as server_main

            server_main()
        except Exception:
            log(traceback.format_exc())
            raise

    thread = threading.Thread(target=run_server, daemon=True)
    thread.start()
    return BundledServerProcess(thread)


def bootstrap_command() -> list[str]:
    run_py = ROOT / "run.py"
    if not FROZEN:
        return [sys.executable, str(run_py), "--prepare-only"]
    import shutil

    for name in ("python3", "python"):
        executable = shutil.which(name)
        if executable:
            return [executable, str(run_py), "--prepare-only"]
    return [str(venv_python()), str(run_py), "--prepare-only"]


def delegate_to_bootstrap() -> int:
    log("dependencies are not ready; delegating to bootstrap")
    try:
        output = log_file().open("a", encoding="utf-8")
    except Exception:
        output = subprocess.DEVNULL
    return subprocess.call(
        bootstrap_command(),
        stdin=subprocess.DEVNULL,
        stdout=output,
        stderr=output,
        env=pc.utf8_env(),
        **pc.no_window_kwargs(),
    )


def running_in_venv() -> bool:
    try:
        return Path(sys.prefix).resolve() == VENV_DIR.resolve()
    except Exception:
        return False


def relaunch_with_venv_python() -> None:
    if FROZEN or running_in_venv():
        return
    # pythonw.exe on Windows: the desktop app must not own a console window.
    python = venv_python(windowed=True)
    if not python.exists():
        python = venv_python()
    if not python.exists():
        return
    log(f"relaunching desktop app with virtualenv python: {python}")
    pc.relaunch(python, [Path(__file__).resolve()])


class DesktopApi:
    """Methods exposed to the page as window.pywebview.api.*"""

    def __init__(self) -> None:
        self._window = None

    def _attach(self, window) -> None:
        self._window = window

    def choose_folder(self) -> dict:
        import webview

        if self._window is None:
            return {"ok": False, "path": "", "error": "Native window is not ready."}
        dialog = getattr(getattr(webview, "FileDialog", None), "FOLDER", None)
        if dialog is None:
            dialog = webview.FOLDER_DIALOG
        try:
            selected = self._window.create_file_dialog(dialog)
        except Exception as exc:
            return {"ok": False, "path": "", "error": f"Could not open local folder picker: {exc}"}
        if not selected:
            return {"ok": False, "path": "", "canceled": True, "error": "Folder selection canceled."}
        raw = selected[0] if isinstance(selected, (list, tuple)) else selected
        path = Path(str(raw)).resolve()
        if not path.is_dir():
            return {"ok": False, "path": str(path), "error": f"Selected path is not a directory: {path}"}
        return {"ok": True, "path": str(path), "error": ""}


def keep_server_alive(port: int, closed: threading.Event) -> None:
    """WebKit can suspend JavaScript timers while the window is hidden."""
    try:
        limit = int(os.environ.get(pc.IDLE_EXIT_ENV, pc.DEFAULT_IDLE_EXIT_SECONDS))
    except ValueError:
        return
    if limit <= 0:
        return
    interval = min(60, limit / 3)
    while not closed.wait(interval):
        pc.fetch_health(port)


def open_app_window(url: str, port: int, wait_for_ready: bool = True) -> bool:
    try:
        import webview
    except Exception as exc:
        log(f"pywebview import failed: {exc}")
        return False

    try:
        if platform.system().lower() == "darwin":
            try:
                import AppKit

                image = AppKit.NSImage.alloc().initWithContentsOfFile_(str(APP_ICON_PNG))
                if image:
                    AppKit.NSApplication.sharedApplication().setApplicationIconImage_(image)
            except Exception as exc:
                log(f"macOS app icon setup skipped: {exc}")

        api = DesktopApi()
        window_kwargs = {
            "title": "Apuana Monitor",
            "width": 1280,
            "height": 860,
            "min_size": (960, 640),
            "confirm_close": False,
            "background_color": "#080d0a",
            "js_api": api,
        }
        needs_wait = wait_for_ready and not pc.local_port_is_open(port)
        if needs_wait:
            window = webview.create_window(html=loading_page_html(), **window_kwargs)
        else:
            window = webview.create_window(url=url, **window_kwargs)
        api._attach(window)

        def load_when_ready() -> None:
            if not pc.wait_for_local_port(port, 20.0):
                window.load_html(error_page_html("Nao foi possivel iniciar o servidor local. Consulte o log do Apuana Monitor."))
                return
            window.load_url(url)

        storage = pc.app_data_dir() / "webview"
        storage.mkdir(parents=True, exist_ok=True)
        webview_kwargs = {
            "debug": False,
            # Keep localStorage (login hint, settings) between launches; the
            # pywebview default is a throwaway private profile.
            "private_mode": False,
            "storage_path": str(storage),
        }
        if APP_ICON_PNG.exists():
            webview_kwargs["icon"] = str(APP_ICON_PNG)
        if platform.system().lower() == "darwin":
            os.environ.pop("PYWEBVIEW_GUI", None)

        closed = threading.Event()
        threading.Thread(target=keep_server_alive, args=(port, closed), daemon=True).start()
        callback = load_when_ready if needs_wait else None
        try:
            try:
                webview.start(callback, **webview_kwargs)
            except TypeError:
                webview_kwargs.pop("icon", None)
                webview.start(callback, **webview_kwargs)
        finally:
            closed.set()
        return True
    except Exception as exc:
        log(f"pywebview window failed: {exc}")
        return False


def open_dashboard(url: str, port: int, wait_for_ready: bool = True) -> bool:
    if open_app_window(url, port, wait_for_ready):
        return True
    if os.environ.get("APUANA_MONITOR_DISABLE_BROWSER_FALLBACK") == "1":
        log("native app window failed and browser fallback is disabled")
        return False
    log("native app window could not be opened; falling back to browser")
    if wait_for_ready:
        pc.wait_for_local_port(port, 20.0)
    pc.open_url(url, log)
    return True


def main() -> int:
    requested_port = int(os.environ.get("SLURM_MONITOR_PORT", "8501"))
    log(f"desktop launcher started ({sys.executable})")

    if not deps_are_ready():
        code = delegate_to_bootstrap()
        if code != 0 or not deps_are_ready():
            log(f"bootstrap failed with code {code}")
            return code or 1
    relaunch_with_venv_python()

    fingerprint = pc.code_fingerprint(SERVER_DIR)
    port, reuse = pc.resolve_server_port(requested_port, fingerprint, log)
    url = f"http://127.0.0.1:{port}/"

    if reuse:
        log(f"server already running at {url}; opening dashboard")
        return 0 if open_dashboard(url, port, wait_for_ready=False) else 1

    log(f"starting local server at {url}")
    process = start_bundled_server(port) if FROZEN else start_server(port)
    opened = open_dashboard(url, port, wait_for_ready=True)
    code = 0 if process.poll() is None else process.returncode or 0
    if not opened and code == 0:
        code = 1
    log(f"desktop launcher finished with code {code}")
    return code


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except SystemExit:
        raise
    except Exception:
        log(traceback.format_exc())
        raise
