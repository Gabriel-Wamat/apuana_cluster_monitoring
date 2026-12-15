import os
import shutil
import stat
import subprocess
import tempfile
import threading
import time
import uuid
from pathlib import Path, PurePosixPath

from . import platform_compat
from .config import TRANSFER_HOST
from .runtime import _session_client, _session_public, _session_ssh_client

_transfer_task_lock = threading.Lock()
_transfer_tasks: dict[str, dict] = {}

def _user_path(raw: str) -> Path:
    raw = (raw or "~").strip() or "~"
    expanded = os.path.expandvars(os.path.expanduser(raw))
    p = Path(expanded)
    if not p.is_absolute():
        p = Path.home() / p
    return p.resolve(strict=False)


def _within_home(path: Path, home: Path) -> bool:
    try:
        path.relative_to(home)
        return True
    except ValueError:
        return False


def _normalize_remote_path(raw_path: str, remote_home: str, include_contents: bool) -> tuple[str, str]:
    value = (raw_path or "").strip()
    if not value:
        return "", "Remote path is required."
    wants_directory = value.endswith("/")

    home = PurePosixPath(remote_home or "/")
    if value == "~":
        path = home
    elif value.startswith("~/"):
        path = home / value[2:]
    elif value.startswith("/"):
        path = PurePosixPath(value)
    else:
        path = home / value

    try:
        path.relative_to(home)
    except ValueError:
        return "", "Access denied: only paths inside your home directory are allowed."

    normalized = path.as_posix()
    if (include_contents or wants_directory) and not normalized.endswith("/"):
        normalized += "/"
    return normalized, ""


def _normalize_local_path(raw_path: str, include_contents: bool) -> tuple[str, str]:
    value = (raw_path or "").strip()
    if not value:
        return "", "Local path is required."
    expanded = os.path.expandvars(os.path.expanduser(value))
    local_path = Path(expanded)
    if not local_path.is_absolute():
        local_path = Path.home() / local_path
    normalized = str(local_path.resolve(strict=False))
    if include_contents and not normalized.endswith("/"):
        normalized += "/"
    return normalized, ""


def _ensure_session_ssh_client():
    session = _session_client()
    if not session.get("token"):
        raise RuntimeError("SSH login required before executing transfers.")
    return _session_ssh_client(session), session


class _OpenSshSftpChannel:
    """Socket-like pipe pair for Paramiko's SFTP client over ``ssh -s <target> sftp``.

    Used when the session was authenticated by the system OpenSSH client only
    (ssh config aliases, ProxyJump, agent keys Paramiko cannot use) and rsync is
    unavailable, which is always the case on Windows.
    """

    def __init__(self, target: str) -> None:
        command = [
            "ssh",
            "-o", "BatchMode=yes",
            "-o", "ConnectTimeout=10",
            "-o", "ServerAliveInterval=30",
            "-s", target, "sftp",
        ]
        self.proc = subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
            **platform_compat.no_window_kwargs(),
        )
        self._stderr = bytearray()
        threading.Thread(target=self._drain_stderr, daemon=True).start()

    def _drain_stderr(self) -> None:
        try:
            while True:
                chunk = self.proc.stderr.read(4096)
                if not chunk:
                    return
                if len(self._stderr) < 16384:
                    self._stderr.extend(chunk)
        except Exception:
            return

    def stderr_text(self) -> str:
        return bytes(self._stderr).decode("utf-8", errors="replace").strip()

    def send(self, data: bytes) -> int:
        self.proc.stdin.write(data)
        self.proc.stdin.flush()
        return len(data)

    def recv(self, size: int) -> bytes:
        return self.proc.stdout.read(size) or b""

    def close(self) -> None:
        try:
            self.proc.stdin.close()
        except Exception:
            pass
        try:
            self.proc.wait(timeout=3)
        except Exception:
            try:
                self.proc.kill()
            except Exception:
                pass


def _open_sftp():
    """Return (sftp, session, extra_closer) using Paramiko or, if needed, system OpenSSH."""
    session = _session_client()
    if not session.get("token"):
        raise RuntimeError("SSH login required before executing transfers.")
    paramiko_error: Exception | None = None
    if not (session.get("auth_mode") == "openssh" and session.get("client") is None):
        try:
            client, session = _ensure_session_ssh_client()
            return client.open_sftp(), session, None
        except Exception as exc:
            paramiko_error = exc
    if not _uses_external_ssh_session(session):
        raise paramiko_error or RuntimeError("SSH login required before executing transfers.")

    import paramiko

    channel = _OpenSshSftpChannel(session["ssh_target"])
    try:
        return paramiko.SFTPClient(channel), session, channel
    except Exception as exc:
        channel.close()
        detail = channel.stderr_text() or str(exc) or exc.__class__.__name__
        raise RuntimeError(f"OpenSSH SFTP failed: {detail}") from exc


def _sftp_is_dir(sftp, remote_path: str) -> bool:
    try:
        mode = sftp.stat(remote_path).st_mode
        return stat.S_ISDIR(mode)
    except Exception:
        return False


def _sftp_mkdirs(sftp, remote_dir: str, home_root: str) -> None:
    target = PurePosixPath(remote_dir)
    home = PurePosixPath(home_root)
    try:
        target.relative_to(home)
    except ValueError:
        raise RuntimeError("Access denied: remote destination must stay inside your home.")

    current = PurePosixPath(home)
    sftp.stat(current.as_posix())
    for part in PurePosixPath(target).parts[len(PurePosixPath(home).parts):]:
        current = current / part
        try:
            sftp.stat(current.as_posix())
        except IOError:
            sftp.mkdir(current.as_posix())


def _download_remote_tree(sftp, remote_path: str, local_path: Path) -> tuple[int, int]:
    files = 0
    dirs = 0
    local_path.mkdir(parents=True, exist_ok=True)
    dirs += 1
    for entry in sftp.listdir_attr(remote_path):
        child_remote = f"{remote_path.rstrip('/')}/{entry.filename}"
        child_local = local_path / platform_compat.safe_local_filename(entry.filename)
        if stat.S_ISDIR(entry.st_mode):
            c_files, c_dirs = _download_remote_tree(sftp, child_remote, child_local)
            files += c_files
            dirs += c_dirs
        else:
            child_local.parent.mkdir(parents=True, exist_ok=True)
            sftp.get(child_remote, str(child_local))
            files += 1
    return files, dirs


def _upload_local_tree(sftp, local_path: Path, remote_path: str, home_root: str) -> tuple[int, int]:
    files = 0
    dirs = 0
    _sftp_mkdirs(sftp, remote_path, home_root)
    dirs += 1
    for child in local_path.iterdir():
        child_remote = f"{remote_path.rstrip('/')}/{child.name}"
        if child.is_dir():
            c_files, c_dirs = _upload_local_tree(sftp, child, child_remote, home_root)
            files += c_files
            dirs += c_dirs
        else:
            sftp.put(str(child), child_remote)
            files += 1
    return files, dirs


def _execute_transfer(mode: str, local_path: str, remote_path: str, include_contents: bool) -> dict:
    session = _session_public()
    login = session.get("login") or ""
    remote_home = session.get("home") or f"/home/{login}"
    if not login:
        return {"ok": False, "error": "SSH login required before executing transfers."}

    normalized_remote, remote_err = _normalize_remote_path(remote_path, remote_home, include_contents)
    if remote_err:
        return {"ok": False, "error": remote_err}
    normalized_local, local_err = _normalize_local_path(local_path, include_contents and mode == "upload")
    if local_err:
        return {"ok": False, "error": local_err}
    if mode not in {"upload", "download"}:
        return {"ok": False, "error": "Invalid transfer mode."}

    local_target = Path(os.path.expandvars(os.path.expanduser(normalized_local.rstrip("/")))).resolve(strict=False)

    try:
        sftp, active_session, extra_closer = _open_sftp()
    except Exception as exc:
        return {"ok": False, "error": f"Failed to open SFTP session: {exc}"}

    operation = f"sftp:{mode}"
    try:
        if mode == "download":
            if not _sftp_is_dir(sftp, normalized_remote):
                destination = local_target
                if destination.exists() and destination.is_dir():
                    destination = destination / platform_compat.safe_local_filename(
                        PurePosixPath(normalized_remote.rstrip("/")).name
                    )
                destination.parent.mkdir(parents=True, exist_ok=True)
                sftp.get(normalized_remote.rstrip("/"), str(destination))
                summary = f"Downloaded file to {destination}"
                files = 1
                dirs = 0
            else:
                remote_dir = normalized_remote.rstrip("/")
                if include_contents:
                    base_local = local_target
                    base_local.mkdir(parents=True, exist_ok=True)
                    files = 0
                    dirs = 0
                    for entry in sftp.listdir_attr(remote_dir):
                        child_remote = f"{remote_dir}/{entry.filename}"
                        child_local = base_local / platform_compat.safe_local_filename(entry.filename)
                        if stat.S_ISDIR(entry.st_mode):
                            c_files, c_dirs = _download_remote_tree(sftp, child_remote, child_local)
                            files += c_files
                            dirs += c_dirs
                        else:
                            child_local.parent.mkdir(parents=True, exist_ok=True)
                            sftp.get(child_remote, str(child_local))
                            files += 1
                    summary = f"Downloaded directory contents to {base_local}"
                else:
                    base_local = local_target / platform_compat.safe_local_filename(PurePosixPath(remote_dir).name)
                    files, dirs = _download_remote_tree(sftp, remote_dir, base_local)
                    summary = f"Downloaded directory to {base_local}"
        else:
            source = local_target
            if not source.exists():
                return {"ok": False, "error": f"Local path not found: {source}"}

            if source.is_file():
                if normalized_remote.endswith("/") or _sftp_is_dir(sftp, normalized_remote.rstrip("/")):
                    remote_file = f"{normalized_remote.rstrip('/')}/{source.name}"
                else:
                    remote_file = normalized_remote.rstrip("/")
                remote_parent = str(PurePosixPath(remote_file).parent)
                _sftp_mkdirs(sftp, remote_parent, active_session.get("home") or remote_home)
                sftp.put(str(source), remote_file)
                summary = f"Uploaded file to {remote_file}"
                files = 1
                dirs = 0
            else:
                if include_contents:
                    remote_base = normalized_remote.rstrip("/")
                    _sftp_mkdirs(sftp, remote_base, active_session.get("home") or remote_home)
                    files = 0
                    dirs = 0
                    for child in source.iterdir():
                        child_remote = f"{remote_base}/{child.name}"
                        if child.is_dir():
                            c_files, c_dirs = _upload_local_tree(
                                sftp, child, child_remote, active_session.get("home") or remote_home
                            )
                            files += c_files
                            dirs += c_dirs
                        else:
                            sftp.put(str(child), child_remote)
                            files += 1
                    summary = f"Uploaded directory contents to {remote_base}"
                else:
                    remote_base = f"{normalized_remote.rstrip('/')}/{source.name}" if normalized_remote.endswith("/") else normalized_remote.rstrip("/")
                    files, dirs = _upload_local_tree(
                        sftp, source, remote_base, active_session.get("home") or remote_home
                    )
                    summary = f"Uploaded directory to {remote_base}"

        return {
            "ok": True,
            "code": 0,
            "command": f"{operation} local={local_target} remote={normalized_remote}",
            "stdout": f"{summary}\nFiles: {files}, Dirs: {dirs}",
            "stderr": "",
            "error": "",
        }
    except Exception as exc:
        return {
            "ok": False,
            "code": 1,
            "command": f"{operation} local={local_target} remote={normalized_remote}",
            "stdout": "",
            "stderr": str(exc),
            "error": f"Transfer failed: {exc}",
        }
    finally:
        try:
            sftp.close()
        except Exception:
            pass
        if extra_closer is not None:
            extra_closer.close()


def _remote_spec(login: str, host: str, remote_path: str) -> str:
    return f"{login}@{host}:{remote_path}"


def _remote_spec_for_session(session: dict, login: str, host: str, remote_path: str) -> str:
    target = (session.get("ssh_target") or "").strip()
    password = session.get("password") or ""
    if target and not password and session.get("auth_mode") in {"openssh", "paramiko-agent"}:
        return f"{target}:{remote_path}"
    return _remote_spec(login, host, remote_path)


def _uses_external_ssh_session(session: dict) -> bool:
    return bool(
        session.get("token")
        and not session.get("password")
        and session.get("auth_mode") in {"openssh", "paramiko-agent"}
        and session.get("ssh_target")
    )


def _build_rsync_env(password: str, base_command: list, display: str) -> tuple[list, dict, str, str]:
    """Configura autenticação para rsync. Retorna (command, env, auth_method, askpass_path)."""
    env = os.environ.copy()
    askpass_path = ""
    auth_method = "SSH key from local machine"

    sshpass = shutil.which("sshpass")
    if sshpass and password:
        env["SSHPASS"] = password
        command = [sshpass, "-e"] + base_command
        auth_method = "active dashboard SSH password via sshpass"
    elif password:
        askpass = tempfile.NamedTemporaryFile("w", delete=False, prefix="apuana-askpass-", suffix=".sh")
        askpass.write("#!/bin/sh\nprintf '%s\\n' \"$APUANA_RSYNC_PASSWORD\"\n")
        askpass.close()
        askpass_path = askpass.name
        os.chmod(askpass_path, 0o700)
        env["APUANA_RSYNC_PASSWORD"] = password
        env["SSH_ASKPASS"] = askpass_path
        env["SSH_ASKPASS_REQUIRE"] = "force"
        env.setdefault("DISPLAY", "apuana-dashboard:0")
        auth_method = "active dashboard SSH password via SSH_ASKPASS"
        command = base_command
    else:
        command = list(base_command)
        command[3] = command[3] + " -o BatchMode=yes"

    return command, env, auth_method, askpass_path


def _rsync_binary() -> str:
    """rsync on macOS/Linux; never on Windows.

    Windows rsync builds (cwRsync, MSYS2, Cygwin) read "C:\\..." as a remote host
    "C", pair badly with Windows OpenSSH and cannot run the POSIX askpass
    script, so transfers there always use SFTP.
    """
    if platform_compat.IS_WINDOWS or os.environ.get("APUANA_MONITOR_FORCE_SFTP") == "1":
        return ""
    return shutil.which("rsync") or ""


def _run_rsync(command: list, display: str, env: dict, auth_method: str, askpass_path: str) -> dict:
    """Executa rsync e retorna payload padronizado."""
    try:
        result = platform_compat.run_cmd(command, timeout=60 * 60, env=env)
    except subprocess.TimeoutExpired:
        return {"ok": False, "command": display, "error": "rsync timed out.", "stdout": "", "stderr": ""}
    except Exception as exc:
        return {"ok": False, "command": display, "error": f"Failed to start rsync: {exc}", "stdout": "", "stderr": str(exc)}
    finally:
        if askpass_path:
            try:
                os.unlink(askpass_path)
            except OSError:
                pass

    if result.returncode != 0:
        stderr = result.stderr.strip()
        hint = f" Auth attempted with {auth_method}."
        if "Permission denied" in stderr or "password" in stderr.lower() or "askpass" in stderr.lower():
            hint += " The dashboard uses the login and password captured on the SSH screen; if this computer blocks non-interactive password prompts, install sshpass or configure an SSH key for this user."
        return {
            "ok": False,
            "code": result.returncode,
            "command": display,
            "stdout": result.stdout,
            "stderr": result.stderr,
            "error": (stderr or "rsync failed.") + hint,
            "auth": auth_method,
        }

    return {
        "ok": True,
        "code": 0,
        "command": display,
        "stdout": result.stdout,
        "stderr": result.stderr,
        "error": "",
        "auth": auth_method,
    }


_RSYNC_SSH_OPTIONS = [
    "ssh",
    "-o", "StrictHostKeyChecking=accept-new",
    "-o", "NumberOfPasswordPrompts=1",
    "-o", "ServerAliveInterval=15",
    "-o", "ServerAliveCountMax=20",
    "-o", "TCPKeepAlive=yes",
    "-o", "RekeyLimit=64G",
    "-o", "IPQoS=throughput",
]

_RSYNC_FLAGS = "-avP"
_RSYNC_UPLOAD_OPTIONS = ["--append"]


def _execute_rsync_download(local_path: str, remote_path: str, include_contents: bool) -> dict:
    session = _session_client()
    login = session.get("login") or ""
    host = TRANSFER_HOST or session.get("host") or ""
    remote_home = session.get("home") or f"/home/{login}"
    password = session.get("password") or ""
    if not login or not host:
        return {"ok": False, "error": "SSH login required before executing download."}

    normalized_remote, remote_err = _normalize_remote_path(remote_path, remote_home, include_contents)
    if remote_err:
        return {"ok": False, "error": remote_err}
    normalized_local, local_err = _normalize_local_path(local_path, False)
    if local_err:
        return {"ok": False, "error": local_err}

    rsync = _rsync_binary()
    if not rsync:
        return _execute_transfer("download", local_path, remote_path, include_contents)

    remote_spec = _remote_spec_for_session(session, login, host, normalized_remote)
    base_command = [
        rsync, _RSYNC_FLAGS, "-e", " ".join(_RSYNC_SSH_OPTIONS),
        remote_spec,
        normalized_local,
    ]
    display = f"rsync {_RSYNC_FLAGS} " + " ".join([remote_spec, normalized_local])
    command, env, auth_method, askpass_path = _build_rsync_env(password, base_command, display)
    return _run_rsync(command, display, env, auth_method, askpass_path)


def _execute_rsync_upload(local_path: str, remote_path: str, include_contents: bool, *, append: bool = True) -> dict:
    session = _session_client()
    login = session.get("login") or ""
    host = TRANSFER_HOST or session.get("host") or ""
    remote_home = session.get("home") or f"/home/{login}"
    password = session.get("password") or ""
    if not login or not host:
        return {"ok": False, "error": "SSH login required before executing upload."}

    normalized_remote, remote_err = _normalize_remote_path(remote_path, remote_home, True)
    if remote_err:
        return {"ok": False, "error": remote_err}
    normalized_local, local_err = _normalize_local_path(local_path, include_contents)
    if local_err:
        return {"ok": False, "error": local_err}

    local_target = Path(os.path.expandvars(os.path.expanduser(normalized_local.rstrip("/")))).resolve(strict=False)
    if not local_target.exists():
        return {"ok": False, "error": f"Local path not found: {local_target}"}

    rsync = _rsync_binary()
    if not rsync:
        # normalized_remote ends with "/", so a folder lands inside the
        # destination (exp/proj/...) exactly like the rsync command below.
        return _execute_transfer("upload", local_path, normalized_remote, include_contents)

    remote_spec = _remote_spec_for_session(session, login, host, normalized_remote)
    base_command = [
        rsync, _RSYNC_FLAGS, "-e", " ".join(_RSYNC_SSH_OPTIONS),
        *(_RSYNC_UPLOAD_OPTIONS if append else []),
        normalized_local,
        remote_spec,
    ]
    display = f"rsync {_RSYNC_FLAGS} " + " ".join([normalized_local, remote_spec])
    command, env, auth_method, askpass_path = _build_rsync_env(password, base_command, display)
    return _run_rsync(command, display, env, auth_method, askpass_path)


def _transfer_task_snapshot(task: dict) -> dict:
    result = task.get("result") if isinstance(task.get("result"), dict) else {}
    return {
        "ok": True,
        "task_id": task.get("id", ""),
        "status": task.get("status", "running"),
        "progress": int(task.get("progress") or 0),
        "local_path": task.get("local_path", ""),
        "remote_path": task.get("remote_path", ""),
        "name": task.get("name", ""),
        "error": task.get("error", ""),
        "result": result,
        "started_at": task.get("started_at", 0),
        "updated_at": task.get("updated_at", 0),
        "finished_at": task.get("finished_at", 0),
    }


_TASK_TTL = 3600  # 1 hora


def _purge_old_tasks() -> None:
    cutoff = time.time() - _TASK_TTL
    to_remove = [
        tid for tid, t in _transfer_tasks.items()
        if t.get("status") in ("done", "error") and t.get("finished_at", 0) < cutoff
    ]
    for tid in to_remove:
        del _transfer_tasks[tid]


def _update_transfer_task(task_id: str, **patch) -> None:
    with _transfer_task_lock:
        task = _transfer_tasks.get(task_id)
        if not task:
            return
        task.update(patch)
        task["updated_at"] = time.time()
        if patch.get("status") in ("done", "error"):
            _purge_old_tasks()


def _start_rsync_upload_task(local_path: str, remote_path: str, include_contents: bool) -> dict:
    normalized_local, local_err = _normalize_local_path(local_path, include_contents)
    if local_err:
        return {"ok": False, "error": local_err}
    local_target = Path(os.path.expandvars(os.path.expanduser(normalized_local.rstrip("/")))).resolve(strict=False)
    if not local_target.exists():
        return {"ok": False, "error": f"Local path not found: {local_target}"}

    task_id = uuid.uuid4().hex
    task = {
        "id": task_id,
        "status": "running",
        "progress": 5,
        "local_path": str(local_target),
        "remote_path": remote_path,
        "name": local_target.name or "Folder",
        "error": "",
        "result": {},
        "started_at": time.time(),
        "updated_at": time.time(),
        "finished_at": 0,
    }
    with _transfer_task_lock:
        _transfer_tasks[task_id] = task

    def worker() -> None:
        _update_transfer_task(task_id, progress=12)
        result = _execute_rsync_upload(local_path, remote_path, include_contents)
        now = time.time()
        if result.get("ok"):
            _update_transfer_task(task_id, status="done", progress=100, result=result, error="", finished_at=now)
        else:
            _update_transfer_task(
                task_id,
                status="error",
                progress=100,
                result=result,
                error=result.get("error") or "Upload failed.",
                finished_at=now,
            )

    threading.Thread(target=worker, name=f"apuana-upload-{task_id[:8]}", daemon=True).start()
    return _transfer_task_snapshot(task)


def _transfer_task_payload(task_id: str) -> dict:
    task_id = (task_id or "").strip()
    if not task_id:
        return {"ok": False, "error": "Task id is required."}
    with _transfer_task_lock:
        task = _transfer_tasks.get(task_id)
        if not task:
            return {"ok": False, "error": "Transfer task not found."}
        return _transfer_task_snapshot(dict(task))


def _safe_upload_name(raw: str) -> PurePosixPath:
    cleaned = str(raw or "").replace("\\", "/").strip("/")
    parts = [part for part in PurePosixPath(cleaned or "upload.bin").parts if part not in ("", ".", "..")]
    return PurePosixPath(*parts) if parts else PurePosixPath("upload.bin")


def _upload_streams(files: list[tuple[str, object]], remote_path: str) -> dict:
    session = _session_client()
    login = session.get("login") or ""
    remote_home = session.get("home") or f"/home/{login}"
    if not login:
        return {"ok": False, "error": "SSH login required before executing upload."}
    if not files:
        return {"ok": False, "error": "Choose at least one local file before uploading."}

    normalized_remote, remote_err = _normalize_remote_path(remote_path, remote_home, True)
    if remote_err:
        return {"ok": False, "error": remote_err}
    remote_base = normalized_remote.rstrip("/")

    if _uses_external_ssh_session(session):
        uploaded = 0
        bytes_total = 0
        with tempfile.TemporaryDirectory(prefix="apuana-selected-upload-") as tmp:
            tmp_root = Path(tmp)
            for filename, stream in files:
                rel = _safe_upload_name(filename)
                local_file = tmp_root / Path(*rel.parts)
                local_file.parent.mkdir(parents=True, exist_ok=True)
                with local_file.open("wb") as out:
                    while True:
                        chunk = stream.read(1024 * 1024)
                        if not chunk:
                            break
                        out.write(chunk)
                        bytes_total += len(chunk)
                uploaded += 1
            result = _execute_rsync_upload(str(tmp_root) + "/", remote_base + "/", include_contents=True)
        if result.get("ok"):
            result.update({
                "files": uploaded,
                "bytes": bytes_total,
                "stdout": (result.get("stdout") or "") + f"\nUploaded {uploaded} selected file(s), {bytes_total} bytes.",
            })
        return result

    try:
        client, active_session = _ensure_session_ssh_client()
        sftp = client.open_sftp()
        _sftp_mkdirs(sftp, remote_base, active_session.get("home") or remote_home)
    except Exception as exc:
        return {"ok": False, "error": f"Failed to open SFTP session: {exc}"}

    uploaded = 0
    bytes_total = 0
    try:
        for filename, stream in files:
            rel = _safe_upload_name(filename)
            remote_file = PurePosixPath(remote_base) / rel
            _sftp_mkdirs(sftp, str(remote_file.parent), active_session.get("home") or remote_home)
            with sftp.file(remote_file.as_posix(), "wb") as out:
                while True:
                    chunk = stream.read(1024 * 1024)
                    if not chunk:
                        break
                    out.write(chunk)
                    bytes_total += len(chunk)
            uploaded += 1
        return {
            "ok": True,
            "command": f"sftp upload -> {remote_base}",
            "stdout": f"Uploaded {uploaded} file(s), {bytes_total} bytes.",
            "stderr": "",
            "error": "",
            "files": uploaded,
            "bytes": bytes_total,
        }
    except Exception as exc:
        return {"ok": False, "command": f"sftp upload -> {remote_base}", "stdout": "", "stderr": str(exc), "error": f"Upload failed: {exc}"}
    finally:
        try:
            sftp.close()
        except Exception:
            pass
