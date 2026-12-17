import json
import threading
import unittest
from urllib.error import HTTPError
from urllib.request import urlopen
from unittest.mock import patch

from apuana.dashboard.server import train_agent
from apuana.dashboard.server.http import Handler, _Server


class TrainAgentEndpointPayloadTests(unittest.TestCase):
    @patch.object(train_agent, "_run", return_value=(0, "__APUANA_AGENT_NOT_INSTALLED__", ""))
    def test_missing_agent_is_not_an_error(self, _run):
        payload = train_agent.train_agent_events_payload("100")

        self.assertTrue(payload["ok"])
        self.assertFalse(payload["installed"])
        self.assertEqual(payload["events"], [])

    @patch.object(train_agent, "_run")
    def test_reads_valid_jsonl_and_ignores_bad_lines(self, run):
        run.return_value = (
            0,
            "\n".join(
                [
                    '{"id":"old","ts":"2026-01-01T00:00:00","message":"old"}',
                    "bad-json",
                    '{"id":"new","ts":"2026-01-02T00:00:00","message":"new"}',
                ]
            ),
            "",
        )

        payload = train_agent.train_agent_events_payload("50")

        self.assertTrue(payload["installed"])
        self.assertEqual([event["id"] for event in payload["events"]], ["new", "old"])


class TrainAgentEndpointAuthTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = _Server(("127.0.0.1", 0), Handler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base_url = f"http://127.0.0.1:{cls.server.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=2)

    def test_endpoint_requires_authentication(self):
        with self.assertRaises(HTTPError) as ctx:
            urlopen(f"{self.base_url}/api/train-agent/events", timeout=3)

        self.assertEqual(ctx.exception.code, 401)
        payload = json.loads(ctx.exception.read().decode("utf-8"))
        self.assertFalse(payload["ok"])


if __name__ == "__main__":
    unittest.main()
