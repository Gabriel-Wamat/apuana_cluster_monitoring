import json
import socket
import threading
import unittest
import urllib.error
import urllib.request

from apuana.dashboard.server import platform_compat as pc
from apuana.dashboard.server.http import SERVER_VERSION, Handler, _login_failure_payload, _Server
from apuana.dashboard.server.runtime import SshHostNotConfigured

try:
    import paramiko
except Exception:  # pragma: no cover
    paramiko = None

_NO_PROXY = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class HealthEndpointTests(unittest.TestCase):
    def setUp(self):
        self.server = _Server(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def _post_shutdown(self, headers):
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{pc.SHUTDOWN_PATH}", data=b"{}", method="POST", headers=headers
        )
        try:
            with _NO_PROXY.open(request, timeout=5) as response:
                return response.status
        except urllib.error.HTTPError as exc:
            exc.close()
            return exc.code

    def test_health_is_public_and_reports_code_version(self):
        with _NO_PROXY.open(f"http://127.0.0.1:{self.port}{pc.HEALTH_PATH}", timeout=5) as response:
            payload = json.loads(response.read())
        self.assertEqual(pc.APP_ID, payload["app"])
        self.assertEqual(SERVER_VERSION, payload["version"])
        self.assertNotIn("login", payload)

    def test_shutdown_requires_launcher_header(self):
        self.assertEqual(403, self._post_shutdown({}))

    def test_shutdown_refuses_browser_requests(self):
        status = self._post_shutdown({pc.LAUNCHER_HEADER: "1", "Origin": "http://evil.example"})
        self.assertEqual(403, status)

    def test_server_binds_exclusively(self):
        # A second bind on the same port must fail on every OS (on Windows the
        # default SO_REUSEADDR would let two servers share it).
        with self.assertRaises(OSError):
            second = _Server(("127.0.0.1", self.port), Handler)
            second.server_close()


class LoginFailureClassificationTests(unittest.TestCase):
    def test_missing_host_is_a_configuration_error_not_vpn(self):
        code, payload = _login_failure_payload(SshHostNotConfigured("Host SSH do Apuana não configurado."))
        self.assertEqual("ssh_host_missing", payload["code"])
        self.assertNotEqual(503, code)

    def test_localized_windows_timeout_is_network(self):
        exc = OSError(10060, "Uma tentativa de conexão falhou porque o componente conectado não respondeu")
        self.assertEqual("vpn_unreachable", _login_failure_payload(exc)[1]["code"])

    def test_dns_failure_is_network(self):
        exc = socket.gaierror(11001, "getaddrinfo failed")
        self.assertEqual("vpn_unreachable", _login_failure_payload(exc)[1]["code"])

    def test_windows_message_without_errno_is_network(self):
        exc = Exception("[WinError 10061] Nenhuma conexão pôde ser feita porque a máquina de destino as recusou")
        self.assertEqual("vpn_unreachable", _login_failure_payload(exc)[1]["code"])

    @unittest.skipIf(paramiko is None, "paramiko not installed")
    def test_paramiko_errors(self):
        auth = paramiko.AuthenticationException("Authentication failed.")
        self.assertEqual("ssh_auth_failed", _login_failure_payload(auth)[1]["code"])
        refused = paramiko.ssh_exception.NoValidConnectionsError({("10.0.0.1", 22): ConnectionRefusedError()})
        self.assertEqual("vpn_unreachable", _login_failure_payload(refused)[1]["code"])

    def test_unknown_error_is_generic_login_failure(self):
        self.assertEqual("ssh_login_failed", _login_failure_payload(Exception("weird"))[1]["code"])


if __name__ == "__main__":
    unittest.main()
