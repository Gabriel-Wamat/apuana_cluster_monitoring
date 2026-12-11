import errno
import json
import os
import secrets
import shlex
import socket
import subprocess
import threading

from . import platform_compat
from .config import DEFAULT_USER, SSH_HOST, TRANSFER_HOST

try:
    import paramiko
except Exception:  # pragma: no cover - optional dependency check at runtime
    paramiko = None

try:
    import keyring
    from keyring.errors import KeyringError, PasswordDeleteError
except Exception:  # pragma: no cover - optional desktop integration
    keyring = None
    KeyringError = Exception
    PasswordDeleteError = Exception

KEYRING_SERVICE = "Apuana Monitor"
SSH_KEEPALIVE_SECONDS = 15
STATE_FILENAME = "state.json"
_session_lock = threading.Lock()
_session: dict = {
    "token": "",
    "login": "",
    "host": SSH_HOST,
    "home": "",
    "password": "",
    "client": None,
    "auth_mode": "",
    "ssh_target": "",
}
_ssh_exec_lock = threading.Lock()
_state_lock = threading.Lock()


class SshHostNotConfigured(RuntimeError):
    """Raised instead of letting an empty hostname resolve to this computer."""


# ---------------------------------------------------------------------------
# Error classification
# ---------------------------------------------------------------------------

# errno values (POSIX and WinSock) that mean "the cluster could not be reached".
_NETWORK_ERRNOS = {
    getattr(errno, name)
    for name in (
        "ETIMEDOUT",
        "ECONNREFUSED",
        "ECONNRESET",
        "ECONNABORTED",
        "EHOSTUNREACH",
        "ENETUNREACH",
        "ENETDOWN",
        "EHOSTDOWN",
        "EPIPE",
    )
    if hasattr(errno, name)
} | {
    10050,  # WSAENETDOWN
    10051,  # WSAENETUNREACH
    10053,  # WSAECONNABORTED
    10054,  # WSAECONNRESET
    10060,  # WSAETIMEDOUT
    10061,  # WSAECONNREFUSED
    10064,  # WSAEHOSTDOWN
    10065,  # WSAEHOSTUNREACH
    11001,  # WSAHOST_NOT_FOUND
    11002,  # WSATRY_AGAIN
    11004,  # WSANO_DATA
}

_AUTH_MARKERS = (
    "authentication failed",
    "auth failed",
    "permission denied",
    "bad authentication type",
    "invalid password",
    "no authentication methods available",
)
_NETWORK_MARKERS = (
    "timed out",
    "timeout",
    "no route to host",
    "network is unreachable",
    "name or service not known",
    "temporary failure in name resolution",
    "connection refused",
    "connection reset",
    "connection aborted",
    "could not establish connection",
    "unable to connect",
    "nodename nor servname provided",
    "socket is closed",
    "getaddrinfo failed",
    "error reading ssh protocol banner",
    "connection closed by remote host",
    "winerror 10051",
    "winerror 10054",
    "winerror 10060",
    "winerror 10061",
    "winerror 10065",
    "errno 11001",
    "errno 11004",
)


def _exception_chain(exc: BaseException):
    seen = set()
    current = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        yield current
        current = current.__cause__ or current.__context__


def connection_error_kind(exc: BaseException) -> str:
    """Classify an SSH login error as "config", "auth", "network" or "other".

    Uses exception types and errno codes first: on Windows the messages are
    localized ("Uma tentativa de conexão falhou...") and never match English text.
    """
    for item in _exception_chain(exc):
        if isinstance(item, SshHostNotConfigured):
            return "config"
        if paramiko is not None:
            if isinstance(item, (paramiko.AuthenticationException, paramiko.PasswordRequiredException)):
                return "auth"
            if isinstance(item, paramiko.ssh_exception.NoValidConnectionsError):
                return "network"
        if isinstance(item, (socket.gaierror, socket.timeout, TimeoutError, ConnectionError, EOFError)):
            return "network"
        if isinstance(item, OSError):
            codes = {getattr(item, "errno", None), getattr(item, "winerror", None)}
            if codes & _NETWORK_ERRNOS:
                return "network"

    lower = " ".join(str(item) for item in _exception_chain(exc)).lower()
    if any(marker in lower for marker in _AUTH_MARKERS):
        return "auth"
    if any(marker in lower for marker in _NETWORK_MARKERS):
        return "network"
    return "other"


# ---------------------------------------------------------------------------
# Credentials and persisted state
# ---------------------------------------------------------------------------

def _normalize_login(value: str) -> str:
    raw = (value or "").strip().lower()
    if not raw:
        return ""
    return raw.split("@", 1)[0]


def _credential_account(login: str, host: str) -> str:
    return f"{_normalize_login(login)}@{(host or SSH_HOST).strip()}"


def _state_path():
    return platform_compat.app_data_dir() / STATE_FILENAME


def _read_state() -> dict:
    try:
        data = json.loads(_state_path().read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _remember_login(login: str, host: str) -> None:
    """Persist the last login name (never the password) for automatic login.

    The webview runs in a fresh profile on some platforms, so the browser's
    localStorage alone cannot be trusted to remember who logged in.
    """
    login = _normalize_login(login)
    if not login:
        return
    with _state_lock:
        state = _read_state()
        state.update({"last_login": login, "last_host": (host or SSH_HOST).strip()})
        try:
            path = _state_path()
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
            os.replace(tmp, path)
        except Exception:
            pass


def _last_login() -> str:
    return _normalize_login(str(_read_state().get("last_login") or ""))


def _get_saved_password(login: str, host: str) -> tuple[str, str]:
    if keyring is None:
        return "", "keyring is not installed"
    login = _normalize_login(login)
    if not login:
        return "", "login is required for keyring lookup"
    try:
        password = keyring.get_password(KEYRING_SERVICE, _credential_account(login, host)) or ""
        return password, ""
    except KeyringError as exc:
        return "", str(exc)
    except Exception as exc:
        return "", str(exc)


def _save_password(login: str, host: str, password: str) -> tuple[bool, str]:
    if keyring is None:
        return False, "keyring is not installed"
    login = _normalize_login(login)
    if not login or not password:
        return False, "login and password are required"
    try:
        keyring.set_password(KEYRING_SERVICE, _credential_account(login, host), password)
        return True, ""
    except KeyringError as exc:
        return False, str(exc)
    except Exception as exc:
        return False, str(exc)


def _delete_saved_password(login: str, host: str) -> tuple[bool, str]:
    if keyring is None:
        return False, "keyring is not installed"
    login = _normalize_login(login)
    if not login:
        return False, "login is required"
    try:
        keyring.delete_password(KEYRING_SERVICE, _credential_account(login, host))
        return True, ""
    except PasswordDeleteError:
        return True, ""
    except KeyringError as exc:
        return False, str(exc)
    except Exception as exc:
        return False, str(exc)


# ---------------------------------------------------------------------------
# Session
# ---------------------------------------------------------------------------

def _session_public() -> dict:
    with _session_lock:
        return {
            "token": _session.get("token", ""),
            "login": _session.get("login", ""),
            "host": _session.get("host", SSH_HOST),
            "home": _session.get("home", ""),
            "auth_mode": _session.get("auth_mode", ""),
            "ssh_target": _session.get("ssh_target", ""),
        }


def _session_token() -> str:
    with _session_lock:
        return str(_session.get("token", ""))


def _session_client() -> dict:
    with _session_lock:
        return {
            "token": _session.get("token", ""),
            "login": _session.get("login", ""),
            "host": _session.get("host", SSH_HOST),
            "home": _session.get("home", ""),
            "password": _session.get("password", ""),
            "client": _session.get("client"),
            "auth_mode": _session.get("auth_mode", ""),
            "ssh_target": _session.get("ssh_target", ""),
        }


def _close_quietly(client) -> None:
    try:
        if client is not None:
            client.close()
    except Exception:
        pass


def _set_session(
    login: str,
    password: str,
    host: str,
    client,
    home: str,
    auth_mode: str = "paramiko",
    ssh_target: str = "",
) -> str:
    token = secrets.token_urlsafe(24)
    with _session_lock:
        previous = _session.get("client")
        _session.update(
            {
                "token": token,
                "login": login,
                "host": host,
                "home": home,
                "password": password,
                "client": client,
                "auth_mode": auth_mode,
                "ssh_target": ssh_target,
            }
        )
    if previous is not None and previous is not client:
        _close_quietly(previous)
    _remember_login(login, host)
    return token


def _clear_session() -> None:
    with _session_lock:
        client = _session.get("client")
        _session.update({
            "token": "",
            "login": "",
            "home": "",
            "password": "",
            "client": None,
            "auth_mode": "",
            "ssh_target": "",
        })
    _close_quietly(client)


def _connect_ssh(host: str, login: str, password: str = ""):
    if paramiko is None:
        raise RuntimeError("paramiko não está instalado no ambiente Python atual.")
    host = (host or "").strip()
    if not host:
        # An empty hostname resolves to this computer (getaddrinfo("")), which
        # used to surface as a bogus "VPN disconnected" error.
        raise SshHostNotConfigured(
            "Host SSH do Apuana não configurado. Defina cluster.ssh_host no apuana.config.json "
            "ou a variável SLURM_MONITOR_SSH_HOST."
        )
    has_password = bool(password)
    client = paramiko.SSHClient()
    try:
        client.load_system_host_keys()
    except Exception:
        pass
    client.set_missing_host_key_policy(paramiko.WarningPolicy())
    client.connect(
        hostname=host,
        username=login or None,
        password=password or None,
        look_for_keys=not has_password,
        allow_agent=not has_password,
        timeout=10,
        auth_timeout=10,
        banner_timeout=10,
    )
    transport = client.get_transport()
    if transport is not None:
        # Detects connections silently dropped by sleep/VPN reconnects.
        transport.set_keepalive(SSH_KEEPALIVE_SECONDS)
    return client


def _client_alive(client, timeout: float = 5.0) -> bool:
    """True when the SSH connection still answers (a dead TCP link stays "active")."""
    try:
        transport = client.get_transport() if client is not None else None
        if transport is None or not transport.is_active():
            return False
        channel = transport.open_session(timeout=timeout)
        channel.close()
        return True
    except Exception:
        return False


def _discard_client(client) -> None:
    """Forget a broken client so the next command reconnects."""
    with _session_lock:
        if _session.get("client") is client:
            _session["client"] = None
    _close_quietly(client)


def _forget_client_if_dead(client) -> None:
    if client is not None and not _client_alive(client):
        _discard_client(client)


def _transport_active(client) -> bool:
    try:
        transport = client.get_transport() if client is not None else None
        return transport is not None and transport.is_active()
    except Exception:
        return False


def _session_ssh_client(session: dict):
    """Active Paramiko client for the session, reconnecting when needed."""
    client = session.get("client")
    if _transport_active(client):
        return client
    if client is not None:
        _discard_client(client)
    fresh = _connect_ssh(session["host"], session["login"], session.get("password") or "")
    with _session_lock:
        current = _session.get("client")
        same_session = _session.get("token") == session.get("token")
        # Another thread may have reconnected meanwhile: keep a single client.
        winner = current if same_session and current is not None and _transport_active(current) else fresh
        if same_session and winner is fresh:
            _session["client"] = fresh
    if winner is not fresh:
        _close_quietly(fresh)
    return winner


# ---------------------------------------------------------------------------
# OpenSSH (system ssh client)
# ---------------------------------------------------------------------------

def _ssh_base_command(target: str) -> list[str]:
    return [
        "ssh",
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=10",
        "-o",
        "ServerAliveInterval=30",
        target,
    ]


def _parse_ssh_g(alias: str) -> dict:
    alias = (alias or "").strip()
    if not alias:
        return {}
    try:
        result = platform_compat.run_cmd(["ssh", "-G", alias], timeout=3)
    except Exception:
        return {}
    if result.returncode != 0:
        return {}
    parsed = {}
    for line in (result.stdout or "").splitlines():
        if not line.strip() or " " not in line:
            continue
        key, value = line.split(None, 1)
        parsed[key.lower()] = value.strip()
    return parsed


def _auto_ssh_candidates(preferred_login: str = "", preferred_host: str = "") -> list[tuple[str, str, str, str]]:
    candidates: list[tuple[str, str, str, str]] = []
    seen = set()

    def add(host: str, login: str, label: str, target: str = "") -> None:
        host = (host or "").strip()
        login = _normalize_login(login or "")
        if not host or not login:
            return
        key = (host, login, target or f"{login}@{host}")
        if key in seen:
            return
        seen.add(key)
        candidates.append((host, login, label, target or f"{login}@{host}"))

    env_login = (
        os.environ.get("SLURM_MONITOR_SSH_USER")
        or os.environ.get("APUANA_MONITOR_SSH_USER")
        or os.environ.get("APUANA_USER")
        or ""
    )
    login_hint = preferred_login or env_login or (DEFAULT_USER or "") or _last_login()
    host_hint = (preferred_host or SSH_HOST).strip()
    add(host_hint, login_hint, "configured host")

    raw_aliases = os.environ.get("SLURM_MONITOR_SSH_ALIAS") or os.environ.get("APUANA_MONITOR_SSH_ALIAS") or ""
    aliases = [item.strip() for item in raw_aliases.split(",") if item.strip()]
    aliases.extend([SSH_HOST, TRANSFER_HOST])

    for alias in aliases:
        if not alias:
            continue
        config = _parse_ssh_g(alias)
        host = config.get("hostname") or alias
        add(host, preferred_login or login_hint, alias, alias)
        if not preferred_login:
            add(host, config.get("user") or "", alias, alias)

    return candidates


def _target_is_direct(target: str, login: str, host: str) -> bool:
    """False when the ssh config routes this target through a proxy/jump host."""
    if not target or target == f"{login}@{host}":
        return True
    config = _parse_ssh_g(target)
    for key in ("proxyjump", "proxycommand"):
        if (config.get(key) or "none").strip().lower() != "none":
            return False
    return True


def _timeout_text(exc: subprocess.TimeoutExpired, timeout) -> tuple[str, str]:
    out = exc.stdout or ""
    err = exc.stderr or ""
    if isinstance(out, bytes):
        out = out.decode("utf-8", errors="replace")
    if isinstance(err, bytes):
        err = err.decode("utf-8", errors="replace")
    return out.strip(), (err.strip() or f"Command timed out after {timeout} seconds.")


def _run_openssh(target: str, cmd: list[str], timeout: int) -> tuple[int, str, str]:
    if not target:
        return 1, "", "OpenSSH target is not configured."
    ssh = [*_ssh_base_command(target), shlex.join(cmd)]
    try:
        result = platform_compat.run_cmd(ssh, timeout=timeout)
        return result.returncode, (result.stdout or "").strip(), (result.stderr or "").strip()
    except subprocess.TimeoutExpired as exc:
        out, err = _timeout_text(exc, timeout)
        return 124, out, err
    except Exception as exc:
        return 1, "", str(exc)


def _openssh_target_for_session(session: dict) -> str:
    target = (session.get("ssh_target") or "").strip()
    if target:
        return target
    login = (session.get("login") or "").strip()
    host = (session.get("host") or "").strip()
    if login and host:
        return f"{login}@{host}"
    return ""


def _can_run_via_openssh(session: dict) -> bool:
    if not session.get("token") or session.get("password"):
        return False
    auth_mode = session.get("auth_mode") or ""
    return auth_mode in {"openssh", "paramiko-agent"} and bool(_openssh_target_for_session(session))


def _run_openssh_bytes(target: str, cmd: list[str], data: bytes = b"", timeout: int = 120) -> tuple[int, bytes, bytes]:
    if not target:
        return 1, b"", b"OpenSSH target is not configured."
    ssh = [*_ssh_base_command(target), shlex.join(cmd)]
    try:
        result = platform_compat.run_cmd(ssh, input=data, timeout=timeout, binary=True)
        return result.returncode, result.stdout, result.stderr
    except subprocess.TimeoutExpired as exc:
        out = exc.stdout or b""
        err = exc.stderr or b""
        if isinstance(out, str):
            out = out.encode("utf-8", errors="replace")
        if isinstance(err, str):
            err = err.encode("utf-8", errors="replace")
        return 124, out, err or f"Command timed out after {timeout} seconds.".encode()
    except Exception as exc:
        return 1, b"", str(exc).encode("utf-8", errors="replace")


def _uses_openssh_only(session: dict) -> bool:
    return session.get("auth_mode") == "openssh" and session.get("client") is None and _can_run_via_openssh(session)


# ---------------------------------------------------------------------------
# Command execution
# ---------------------------------------------------------------------------

def _run_with_stdin(cmd: list[str], data: bytes, timeout: int = 12) -> tuple[int, str, str]:
    rc, out, err = _run_bytes(cmd, data=data, timeout=timeout, _always_send_stdin=True)
    return rc, out.decode("utf-8", errors="replace").strip(), err.decode("utf-8", errors="replace").strip()


def _run_bytes(
    cmd: list[str],
    data: bytes = b"",
    timeout: int = 120,
    *,
    _always_send_stdin: bool = False,
) -> tuple[int, bytes, bytes]:
    session = _session_client()
    if session.get("token"):
        if _uses_openssh_only(session):
            return _run_openssh_bytes(_openssh_target_for_session(session), cmd, data=data, timeout=timeout)

        with _ssh_exec_lock:
            client = None
            try:
                client = _session_ssh_client(session)
                stdin, stdout, stderr = client.exec_command(shlex.join(cmd), timeout=timeout)
                if data or _always_send_stdin:
                    stdin.write(data)
                stdin.channel.shutdown_write()
                out = stdout.read()
                err = stderr.read()
                rc = stdout.channel.recv_exit_status()
                return rc, out, err
            except Exception as exc:
                _forget_client_if_dead(client)
                if _can_run_via_openssh(session):
                    return _run_openssh_bytes(_openssh_target_for_session(session), cmd, data=data, timeout=timeout)
                return 1, b"", str(exc).encode("utf-8", errors="replace")

    try:
        result = platform_compat.run_cmd(cmd, input=data, timeout=timeout, binary=True)
        return result.returncode, result.stdout, result.stderr
    except Exception as exc:
        return 1, b"", str(exc).encode("utf-8", errors="replace")


def _auth_success(login: str, host: str, home: str, label: str, token: str, **extra) -> dict:
    payload = {
        "ok": True,
        "token": token,
        "login": login,
        "username": login,
        "host": host,
        "home": home,
        "transfer_host": TRANSFER_HOST,
        "auth": label,
    }
    payload.update(extra)
    return payload


def _remote_home(client, login: str) -> str:
    stdin, stdout, stderr = client.exec_command("echo $HOME", timeout=6)
    _ = stdin, stderr
    return stdout.read().decode("utf-8", errors="replace").strip() or f"/home/{login}"


def _auto_login_session(preferred_login: str = "", preferred_host: str = "") -> dict:
    last_error = ""
    last_kind = ""
    tried_keyring = False
    attempted = 0
    unreachable: set[str] = set()
    candidates = _auto_ssh_candidates(preferred_login, preferred_host)
    for host, login, label, target in candidates:
        direct = _target_is_direct(target, login, host)
        if host in unreachable and direct:
            # Same host already failed at the network level: do not wait the
            # connect timeout again for each alias that points to it.
            continue
        attempted += 1
        client = None
        try:
            client = _connect_ssh(host, login, "")
            home = _remote_home(client, login)
            token = _set_session(
                login=login,
                password="",
                host=host,
                client=client,
                home=home,
                auth_mode="paramiko-agent",
                ssh_target=target,
            )
            return _auth_success(login, host, home, f"local SSH config ({label})", token)
        except Exception as exc:
            last_error = str(exc)
            last_kind = connection_error_kind(exc)
            _close_quietly(client)
            if last_kind == "network" and direct:
                # A direct target takes the same network path as Paramiko;
                # aliases with ProxyJump/ProxyCommand still get an OpenSSH try.
                unreachable.add(host)
                continue
        rc, out, err = _run_openssh(target, ["bash", "-lc", "printf '%s' \"$HOME\""], timeout=8)
        if rc == 0 and out.strip():
            home = out.strip()
            token = _set_session(
                login=login,
                password="",
                host=host,
                client=None,
                home=home,
                auth_mode="openssh",
                ssh_target=target,
            )
            return _auth_success(login, host, home, f"OpenSSH ({label})", token)
        if err:
            last_error = err

        if login:
            tried_keyring = True
            password, keyring_error = _get_saved_password(login, host)
            if password:
                client = None
                try:
                    client = _connect_ssh(host, login, password)
                    home = _remote_home(client, login)
                    token = _set_session(
                        login=login,
                        password=password,
                        host=host,
                        client=client,
                        home=home,
                        auth_mode="keyring",
                        ssh_target=target,
                    )
                    return _auth_success(
                        login, host, home, f"system keyring ({label})", token, credential_source="keyring"
                    )
                except Exception as exc:
                    last_error = str(exc)
                    last_kind = connection_error_kind(exc)
                    _close_quietly(client)
            elif keyring_error and "required for keyring" not in keyring_error:
                last_error = keyring_error
    if attempted and unreachable and unreachable >= {candidate[0] for candidate in candidates}:
        return {
            "ok": False,
            "code": "vpn_unreachable",
            "reason": "network",
            "error": "Não foi possível alcançar o Apuana. Verifique se a VPN do CIn está ligada e tente novamente.",
            "detail": last_error,
        }
    return {
        "ok": False,
        "code": "ssh_auto_unavailable",
        "reason": last_kind or "unavailable",
        "error": (
            "Não consegui autenticar automaticamente no Apuana. Verifique a VPN, configure seu SSH local "
            "ou entre uma vez marcando 'Lembrar neste computador'."
            if tried_keyring else
            "Não consegui autenticar automaticamente no Apuana. Informe seu login e senha SSH."
        ),
        "detail": last_error,
    }


def _run(cmd: list[str], timeout: int = 8, *, retry_after_send: bool = True) -> tuple[int, str, str]:
    session = _session_client()
    if session.get("token"):
        if _uses_openssh_only(session):
            return _run_openssh(_openssh_target_for_session(session), cmd, timeout)
        # Reconectar fora do exec_lock para não bloquear outros threads durante handshake
        try:
            client = _session_ssh_client(session)
        except Exception as e:
            if _can_run_via_openssh(session):
                return _run_openssh(_openssh_target_for_session(session), cmd, timeout)
            return 1, "", str(e)
        with _ssh_exec_lock:
            try:
                stdin, stdout, stderr = client.exec_command(shlex.join(cmd), timeout=timeout)
                _ = stdin
                out = stdout.read().decode("utf-8", errors="replace").strip()
                err = stderr.read().decode("utf-8", errors="replace").strip()
                rc = stdout.channel.recv_exit_status()
                return rc, out, err
            except Exception as e:
                _forget_client_if_dead(client)
                if retry_after_send and _can_run_via_openssh(session):
                    return _run_openssh(_openssh_target_for_session(session), cmd, timeout)
                return 1, "", str(e)
    try:
        r = platform_compat.run_cmd(cmd, timeout=timeout)
        return r.returncode, (r.stdout or "").strip(), (r.stderr or "").strip()
    except subprocess.TimeoutExpired as e:
        out, err = _timeout_text(e, timeout)
        return 124, out, err
    except Exception as e:
        return 1, "", str(e)
