import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from apuana.dashboard.server import platform_compat as pc
from apuana.dashboard.server.http import Handler, _Server


class SafeLocalFilenameTests(unittest.TestCase):
    def test_windows_rejects_reserved_characters_and_names(self):
        self.assertEqual("a_b_.txt", pc.safe_local_filename("a:b?.txt", windows=True))
        self.assertEqual("_CON", pc.safe_local_filename("CON", windows=True))
        self.assertEqual("_nul.txt", pc.safe_local_filename("nul.txt", windows=True))
        self.assertEqual("report", pc.safe_local_filename("report. ", windows=True))
        self.assertEqual("_", pc.safe_local_filename("...", windows=True))
        self.assertEqual("análise.csv", pc.safe_local_filename("análise.csv", windows=True))

    def test_posix_keeps_names(self):
        self.assertEqual("a:b?.txt", pc.safe_local_filename("a:b?.txt", windows=False))
        self.assertEqual("CON", pc.safe_local_filename("CON", windows=False))


class SubprocessTests(unittest.TestCase):
    def test_run_cmd_decodes_utf8_regardless_of_locale(self):
        # cp1252 has no mapping for the second byte of "Á"/"Í" (0x81, 0x8D):
        # text=True raised UnicodeDecodeError on Windows for these job names.
        script = "import sys; sys.stdout.buffer.write('ANÁLISE Í'.encode('utf-8'))"
        result = pc.run_cmd([sys.executable, "-c", script], timeout=20)
        self.assertEqual(0, result.returncode)
        self.assertEqual("ANÁLISE Í", result.stdout)

    def test_no_window_flag_only_on_windows(self):
        with patch.object(pc, "IS_WINDOWS", True):
            self.assertIn("creationflags", pc.no_window_kwargs())
        with patch.object(pc, "IS_WINDOWS", False):
            self.assertEqual({}, pc.no_window_kwargs())

    def test_detached_server_gets_hidden_console_on_windows(self):
        with patch.object(pc, "IS_WINDOWS", True):
            flags = pc.detached_kwargs()["creationflags"]
        self.assertTrue(flags & 0x08000000)  # CREATE_NO_WINDOW
        self.assertFalse(flags & 0x00000008)  # not DETACHED_PROCESS


class HashTests(unittest.TestCase):
    def test_requirements_hash_ignores_line_endings(self):
        with tempfile.TemporaryDirectory() as tmp:
            lf = Path(tmp) / "a" / "requirements.txt"
            crlf = Path(tmp) / "b" / "requirements.txt"
            lf.parent.mkdir()
            crlf.parent.mkdir()
            lf.write_bytes(b"paramiko\nkeyring\n")
            crlf.write_bytes(b"paramiko\r\nkeyring\r\n")
            self.assertEqual(pc.requirements_hash([lf]), pc.requirements_hash([crlf]))

    def test_code_fingerprint_tracks_python_sources(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "a.py").write_text("x = 1\n", encoding="utf-8")
            first = pc.code_fingerprint(root)
            (root / "a.py").write_text("x = 2\n", encoding="utf-8")
            self.assertNotEqual(first, pc.code_fingerprint(root))


class ResolvePortTests(unittest.TestCase):
    def _resolve(self, open_ports, health, shutdown_ok=True):
        closed_after_shutdown = set()

        def port_open(port, timeout=0.25):
            return port in open_ports and port not in closed_after_shutdown

        def shutdown(port, timeout=2.0):
            if shutdown_ok:
                closed_after_shutdown.add(port)
            return shutdown_ok

        with patch.object(pc, "local_port_is_open", side_effect=port_open), \
             patch.object(pc, "fetch_health", side_effect=lambda port, timeout=1.0: health.get(port)), \
             patch.object(pc, "request_shutdown", side_effect=shutdown), \
             patch.object(pc, "wait_for_port_closed", side_effect=lambda port, timeout: not port_open(port)):
            return pc.resolve_server_port(8501, "abc")

    def test_free_preferred_port(self):
        self.assertEqual((8501, False), self._resolve(set(), {}))

    def test_reuses_server_with_same_code(self):
        health = {8501: {"app": pc.APP_ID, "version": "abc"}}
        self.assertEqual((8501, True), self._resolve({8501}, health))

    def test_replaces_outdated_server_on_same_port(self):
        health = {8501: {"app": pc.APP_ID, "version": "old"}}
        self.assertEqual((8501, False), self._resolve({8501}, health))

    def test_skips_foreign_service_and_legacy_server(self):
        health = {8520: {"app": pc.APP_ID, "version": "", "legacy": True}}
        self.assertEqual((8502, False), self._resolve({8501, 8520}, health))


class LocalHealthTests(unittest.TestCase):
    def test_health_check_bypasses_system_proxy(self):
        server = _Server(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            port = server.server_address[1]
            with patch.dict(os.environ, {"HTTP_PROXY": "http://127.0.0.1:9", "http_proxy": "http://127.0.0.1:9"}):
                health = pc.fetch_health(port)
            self.assertEqual(pc.APP_ID, health["app"])
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
