import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _load_hosts(config: dict) -> dict:
    """Import server.config in a fresh interpreter (it reads files at import time)."""
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "apuana.config.json"
        path.write_text(json.dumps(config), encoding="utf-8")
        env = {k: v for k, v in os.environ.items() if not k.startswith("SLURM_MONITOR_")}
        env.update({"APUANA_MONITOR_CONFIG": str(path), "APUANA_MONITOR_DATA_DIR": tmp, "PYTHONPATH": str(ROOT)})
        script = (
            "import json\n"
            "from apuana.dashboard.server import config\n"
            "print(json.dumps({'ssh': config.SSH_HOST, 'transfer': config.TRANSFER_HOST}))\n"
        )
        result = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, env=env, cwd=ROOT, timeout=60)
        if result.returncode != 0:
            raise AssertionError(result.stderr)
        return json.loads(result.stdout.strip().splitlines()[-1])


class ConfigDefaultsTests(unittest.TestCase):
    def test_empty_hosts_fall_back_to_apuana_defaults(self):
        hosts = _load_hosts({"cluster": {"ssh_host": "", "transfer_host": None}})
        self.assertEqual("slurm-client2.cin.ufpe.br", hosts["ssh"])
        self.assertEqual("slurm-client1.cin.ufpe.br", hosts["transfer"])

    def test_config_file_overrides_hosts(self):
        hosts = _load_hosts({"cluster": {"ssh_host": "login.example.org"}})
        self.assertEqual("login.example.org", hosts["ssh"])
        self.assertEqual("slurm-client1.cin.ufpe.br", hosts["transfer"])


if __name__ == "__main__":
    unittest.main()
