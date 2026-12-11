import os
import platform
import shutil
import subprocess
from pathlib import Path
from typing import Optional

from . import platform_compat

_PICKER_TITLE = "Choose the local destination folder"


def _picker_result(path: Path) -> dict:
    resolved = path.resolve(strict=False)
    return {
        "ok": resolved.is_dir(),
        "path": str(resolved),
        "error": "" if resolved.is_dir() else f"Selected path is not a directory: {resolved}",
    }


def _choose_with_tkinter() -> dict:
    try:
        import tkinter as tk
        from tkinter import filedialog
    except Exception as exc:
        return {"ok": False, "path": "", "error": f"Native folder picker is not available: {exc}"}

    try:
        root = tk.Tk()
        root.withdraw()
        root.attributes("-topmost", True)
        selected = filedialog.askdirectory(title=_PICKER_TITLE)
        root.destroy()
    except Exception as exc:
        return {"ok": False, "path": "", "error": f"Could not open local folder picker: {exc}"}

    if not selected:
        return {"ok": False, "path": "", "canceled": True, "error": "Folder selection canceled."}
    return _picker_result(Path(selected))


def _choose_with_linux_dialog() -> Optional[dict]:
    """zenity (GNOME) or kdialog (KDE); None when neither is installed."""
    commands = []
    if shutil.which("zenity"):
        commands.append(["zenity", "--file-selection", "--directory", f"--title={_PICKER_TITLE}"])
    if shutil.which("kdialog"):
        commands.append(["kdialog", "--getexistingdirectory", str(Path.home()), "--title", _PICKER_TITLE])
    for command in commands:
        try:
            result = platform_compat.run_cmd(command, timeout=300)
        except subprocess.TimeoutExpired:
            return {"ok": False, "path": "", "error": "Folder selection timed out."}
        except Exception:
            continue
        selected = (result.stdout or "").strip()
        if result.returncode == 0 and selected:
            return _picker_result(Path(selected))
        if result.returncode == 1:
            return {"ok": False, "path": "", "canceled": True, "error": "Folder selection canceled."}
    return None


def _choose_local_folder() -> dict:
    mocked = os.environ.get("APUANA_LOCAL_PICKER_RESPONSE", "").strip()
    if mocked:
        return _picker_result(Path(os.path.expanduser(os.path.expandvars(mocked))))

    if platform.system() == "Darwin":
        script = f'POSIX path of (choose folder with prompt "{_PICKER_TITLE}")'
        try:
            result = platform_compat.run_cmd(["osascript", "-e", script], timeout=120)
        except subprocess.TimeoutExpired:
            return {"ok": False, "path": "", "error": "Folder selection timed out."}
        except Exception:
            result = None

        if result is not None and result.returncode == 0:
            return _picker_result(Path(result.stdout.strip()))
        if result is not None:
            stderr = (result.stderr or "").strip()
            canceled = "User canceled" in stderr or "(-128)" in stderr
            if canceled:
                return {"ok": False, "path": "", "canceled": True, "error": "Folder selection canceled."}

    if platform_compat.IS_LINUX:
        result = _choose_with_linux_dialog()
        if result is not None:
            return result

    return _choose_with_tkinter()
