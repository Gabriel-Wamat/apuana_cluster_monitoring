import json
import os
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import platform_compat

CONFIG_FILENAME = "apuana.config.json"
# Hosts do Apuana (CIn/UFPE). Um apuana.config.json só precisa existir para
# apontar o Monitor para outro cluster.
DEFAULT_SSH_HOST = "slurm-client2.cin.ufpe.br"
DEFAULT_TRANSFER_HOST = "slurm-client1.cin.ufpe.br"


def _find_project_root() -> Path:
    """Encontra a raiz do projeto procurando por apuana.config.json subindo a árvore."""
    candidate = Path(__file__).resolve().parent
    for _ in range(8):
        if (candidate / CONFIG_FILENAME).exists():
            return candidate
        if candidate == candidate.parent:
            break
        candidate = candidate.parent
    # fallback: config.py → server/ → dashboard/ → apuana/ → project root (4 levels)
    return Path(__file__).resolve().parent.parent.parent.parent


def _config_candidates() -> List[Path]:
    """Ordem: variável de ambiente, raiz do projeto, diretório de dados do usuário."""
    candidates: List[Path] = []
    explicit = os.environ.get("APUANA_MONITOR_CONFIG", "").strip()
    if explicit:
        candidates.append(Path(explicit).expanduser())
    candidates.append(_find_project_root() / CONFIG_FILENAME)
    try:
        candidates.append(platform_compat.app_data_dir() / CONFIG_FILENAME)
    except Exception:
        pass
    return candidates


def _config_file() -> Optional[Path]:
    for candidate in _config_candidates():
        if candidate.is_file():
            return candidate
    return None


def _load_config() -> Dict[str, Any]:
    """Carrega configuração do arquivo apuana.config.json."""
    config_file = _config_file()

    defaults = {
        "server": {"port": 8501, "host": "127.0.0.1"},
        "cluster": {
            "ssh_host": DEFAULT_SSH_HOST,
            "transfer_host": DEFAULT_TRANSFER_HOST,
            "default_user": None,
        },
        "paths": {
            "research_templates": "apuana/research_templates",
            "dashboard_root": "apuana/dashboard",
        },
        "features": {
            "auto_login": True,
            "keychain_integration": True,
            "browser_auto_open": True,
        },
    }

    if config_file is None:
        return defaults

    try:
        with config_file.open("r", encoding="utf-8-sig") as f:
            user_config = json.load(f)

        config = defaults.copy()
        for key in ["server", "cluster", "paths", "features"]:
            if isinstance(user_config.get(key), dict):
                # Valores vazios ("" ou null) não apagam os padrões.
                overrides = {k: v for k, v in user_config[key].items() if v not in ("", None)}
                config[key] = {**defaults.get(key, {}), **overrides}

        return config
    except json.JSONDecodeError as exc:
        print(f"[apuana] AVISO: {config_file} inválido ({exc}), usando defaults.", file=sys.stderr)
        return defaults
    except Exception as exc:
        print(f"[apuana] AVISO: erro ao ler {config_file} ({exc}), usando defaults.", file=sys.stderr)
        return defaults


_CONFIG = _load_config()
_PROJECT_ROOT = _find_project_root()

# Server config
PORT = int(os.environ.get("SLURM_MONITOR_PORT") or _CONFIG["server"]["port"])
HOST = os.environ.get("SLURM_MONITOR_HOST") or _CONFIG["server"]["host"]

# Cluster config
SSH_HOST = (
    os.environ.get("SLURM_MONITOR_SSH_HOST", "").strip()
    or str(_CONFIG["cluster"].get("ssh_host") or "").strip()
    or DEFAULT_SSH_HOST
)
TRANSFER_HOST = (
    os.environ.get("SLURM_MONITOR_TRANSFER_HOST", "").strip()
    or str(_CONFIG["cluster"].get("transfer_host") or "").strip()
    or SSH_HOST
)
DEFAULT_USER = _CONFIG["cluster"].get("default_user")

# Features
AUTO_LOGIN = _CONFIG["features"]["auto_login"]
KEYCHAIN_INTEGRATION = _CONFIG["features"]["keychain_integration"]
BROWSER_AUTO_OPEN = _CONFIG["features"]["browser_auto_open"]

# Paths
_DASHBOARD_ROOT_OVERRIDE = os.environ.get("APUANA_MONITOR_DASHBOARD_ROOT", "").strip()
DASHBOARD_ROOT = (
    Path(_DASHBOARD_ROOT_OVERRIDE)
    if _DASHBOARD_ROOT_OVERRIDE
    else _PROJECT_ROOT / _CONFIG["paths"]["dashboard_root"]
)
RESEARCH_TEMPLATES_ROOT = _PROJECT_ROOT / _CONFIG["paths"]["research_templates"]

# Constants
AUTH_HEADER = "X-SSH-Token"
JOB_ID_RE = re.compile(r"^\d+(?:_(?:\d+|\[\d+(?:-\d+)?\]))?(?:\.(?:batch|\d+))?$")
HTML = DASHBOARD_ROOT / "static" / "index.html"
STATIC_ROOT = DASHBOARD_ROOT / "static"
PARTIAL_ROOT = STATIC_ROOT / "partials"
STATIC_TYPES = {
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".html": "text/html; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".ttf": "font/ttf",
    ".ico": "image/x-icon",
    ".json": "application/json; charset=utf-8",
    ".mjs": "application/javascript; charset=utf-8",
    ".woff2": "font/woff2",
}
