import os
import subprocess
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from apuana.dashboard.server import runtime


class RuntimeOpenSshFallbackTests(unittest.TestCase):
    def _agent_session(self) -> dict:
        return {
            "token": "tok",
            "login": "gwam",
            "host": "slurm-client2.cin.ufpe.br",
            "home": "/home/CIN/gwam",
            "password": "",
            "client": None,
            "auth_mode": "paramiko-agent",
            "ssh_target": "apuana",
        }

    @patch.object(runtime, "_run_openssh", return_value=(0, "ok", ""))
    @patch.object(runtime, "_connect_ssh", side_effect=RuntimeError("No authentication methods available"))
    @patch.object(runtime, "_session_client")
    def test_run_falls_back_to_openssh_when_agent_reconnect_fails(self, session_client, connect, run_openssh):
        session_client.return_value = self._agent_session()

        result = runtime._run(["bash", "-lc", "echo ok"])

        self.assertEqual((0, "ok", ""), result)
        connect.assert_called_once()
        run_openssh.assert_called_once_with("apuana", ["bash", "-lc", "echo ok"], 8)

    @patch.object(runtime, "_run_openssh_bytes", return_value=(0, b"raw", b""))
    @patch.object(runtime, "_connect_ssh", side_effect=RuntimeError("No authentication methods available"))
    @patch.object(runtime, "_session_client")
    def test_run_bytes_falls_back_to_openssh_when_agent_reconnect_fails(self, session_client, connect, run_openssh):
        session_client.return_value = self._agent_session()

        result = runtime._run_bytes(["bash", "-lc", "cat image.jpg"], timeout=45)

        self.assertEqual((0, b"raw", b""), result)
        connect.assert_called_once()
        run_openssh.assert_called_once_with("apuana", ["bash", "-lc", "cat image.jpg"], data=b"", timeout=45)

    @patch.object(runtime, "_run_openssh_bytes", return_value=(0, b"saved", b""))
    @patch.object(runtime, "_connect_ssh", side_effect=RuntimeError("No authentication methods available"))
    @patch.object(runtime, "_session_client")
    def test_run_with_stdin_falls_back_to_openssh_when_agent_reconnect_fails(
        self,
        session_client,
        connect,
        run_openssh,
    ):
        session_client.return_value = self._agent_session()

        result = runtime._run_with_stdin(["bash", "-lc", "cat > file.txt"], b"payload", timeout=15)

        self.assertEqual((0, "saved", ""), result)
        connect.assert_called_once()
        run_openssh.assert_called_once_with("apuana", ["bash", "-lc", "cat > file.txt"], data=b"payload", timeout=15)

    def test_password_session_does_not_use_openssh_fallback(self):
        session = self._agent_session()
        session["password"] = "secret"
        self.assertFalse(runtime._can_run_via_openssh(session))

    @patch.object(subprocess, "run", side_effect=subprocess.TimeoutExpired(["ssh", "secret-command"], 12, output="partial"))
    def test_openssh_timeout_is_sanitized_and_preserves_output(self, run):
        rc, out, err = runtime._run_openssh("apuana", ["srun", "secret-command"], 12)
        self.assertEqual(rc, 124)
        self.assertEqual(out, "partial")
        self.assertEqual(err, "Command timed out after 12 seconds.")
        self.assertNotIn("secret-command", err)


class RuntimeConnectionTests(unittest.TestCase):
    def test_empty_host_never_resolves_to_this_computer(self):
        # getaddrinfo("") returns the local machine's addresses; the login used
        # to try port 22 on the user's own PC and report a VPN failure.
        with self.assertRaises(runtime.SshHostNotConfigured):
            runtime._connect_ssh("", "user", "secret")

    def test_dead_client_is_discarded_after_command_failure(self):
        client = MagicMock()
        client.get_transport.return_value.is_active.return_value = True
        client.exec_command.side_effect = EOFError("connection lost")
        session = {
            "token": "tok",
            "login": "user",
            "host": "cluster",
            "home": "/home/user",
            "password": "secret",
            "client": client,
            "auth_mode": "paramiko",
            "ssh_target": "",
        }
        original = dict(runtime._session)
        try:
            runtime._session.update(session)
            with patch.object(runtime, "_client_alive", return_value=False):
                rc, _, err = runtime._run(["squeue"])
            self.assertEqual(1, rc)
            self.assertIn("connection lost", err)
            self.assertIsNone(runtime._session["client"])
            client.close.assert_called()
        finally:
            runtime._session.clear()
            runtime._session.update(original)

    def test_healthy_client_survives_a_failed_command(self):
        client = MagicMock()
        client.get_transport.return_value.is_active.return_value = True
        client.exec_command.side_effect = TimeoutError("timed out")
        original = dict(runtime._session)
        try:
            runtime._session.update({"token": "tok", "login": "u", "host": "h", "password": "p",
                                     "client": client, "auth_mode": "paramiko", "ssh_target": ""})
            with patch.object(runtime, "_client_alive", return_value=True):
                runtime._run(["sleep", "100"])
            self.assertIs(client, runtime._session["client"])
        finally:
            runtime._session.clear()
            runtime._session.update(original)


class RuntimeLoginMemoryTests(unittest.TestCase):
    def test_last_login_roundtrip_and_candidate_order(self):
        with tempfile.TemporaryDirectory() as tmp, \
             patch.dict(os.environ, {"APUANA_MONITOR_DATA_DIR": tmp}, clear=False), \
             patch.object(runtime, "DEFAULT_USER", None), \
             patch.object(runtime, "_parse_ssh_g", return_value={"user": "windows-user"}):
            for name in ("SLURM_MONITOR_SSH_USER", "APUANA_MONITOR_SSH_USER", "APUANA_USER"):
                os.environ.pop(name, None)
            runtime._remember_login("Fulano@cin.ufpe.br", "slurm-client2.cin.ufpe.br")
            self.assertEqual("fulano", runtime._last_login())
            candidates = runtime._auto_ssh_candidates()
        self.assertEqual("fulano", candidates[0][1])
        self.assertIn("windows-user", [login for _, login, _, _ in candidates])

    def test_unreachable_host_is_reported_as_vpn_once(self):
        calls = []

        def connect(host, login, password=""):
            calls.append(host)
            raise TimeoutError("timed out")

        with patch.object(runtime, "_auto_ssh_candidates", return_value=[
            ("cluster", "user", "configured host", "user@cluster"),
            ("cluster", "user", "cluster", "cluster"),
        ]), patch.object(runtime, "_connect_ssh", side_effect=connect), \
             patch.object(runtime, "_target_is_direct", return_value=True), \
             patch.object(runtime, "_run_openssh") as run_openssh, \
             patch.object(runtime, "_get_saved_password") as saved:
            result = runtime._auto_login_session("user")
        self.assertEqual("vpn_unreachable", result["code"])
        self.assertEqual(["cluster"], calls)
        run_openssh.assert_not_called()
        saved.assert_not_called()


class ErrorKindTests(unittest.TestCase):
    def test_chained_network_error(self):
        try:
            try:
                raise ConnectionResetError(10054, "Uma conexão existente foi forçada a fechar")
            except ConnectionResetError as inner:
                raise RuntimeError("wrapped") from inner
        except RuntimeError as exc:
            self.assertEqual("network", runtime.connection_error_kind(exc))

    def test_auth_marker(self):
        self.assertEqual("auth", runtime.connection_error_kind(Exception("Permission denied (publickey)")))


if __name__ == "__main__":
    unittest.main()
