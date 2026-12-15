import importlib.util
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

if importlib.util.find_spec("mcp") is None:
    raise unittest.SkipTest("Install requirements-mcp.txt for MCP tests")

import apuana_mcp as app
from mcp.server.fastmcp.exceptions import ToolError


class ApuanaMcpTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        public = {"token": "private", "login": "user", "host": "cluster", "home": "/home/user"}
        remote_session = patch.object(app.remote_files, "_session_public", return_value=public)
        remote_session.start()
        self.addCleanup(remote_session.stop)
        for name, value in [("_session_token", "private"), ("_session_public", public)]:
            mock = patch.object(app.runtime, name, return_value=value)
            mock.start()
            self.addCleanup(mock.stop)

    @patch.object(app.runtime, "_run", return_value=(0, "ok", ""))
    async def test_status_is_structured_and_private(self, run):
        _, result = await app.server.call_tool("cluster_status", {})
        self.assertEqual(result["login"], "user")
        self.assertNotIn("token", result)

    @patch.object(app.runtime, "_run", return_value=(0, "123", ""))
    async def test_submit_once(self, run):
        _, result = await app.server.call_tool("submit_job", {"script": "work/train.sh"})
        self.assertEqual(result["job_id"], "123")
        run.assert_called_with(["sbatch", "--parsable", "--chdir", "/home/user/work",
                                "/home/user/work/train.sh"], timeout=30, retry_after_send=False)

    @patch.object(app.runtime, "_run", return_value=(0, "", ""))
    async def test_cancel_only_one_job(self, run):
        await app.server.call_tool("cancel_job", {"job_id": "12_3"})
        run.assert_called_with(["scancel", "--user", "user", "12_3"], timeout=30,
                               retry_after_send=False)
        run.reset_mock()
        with self.assertRaises(ToolError):
            await app.server.call_tool("cancel_job", {"job_id": "12 13"})
        run.assert_not_called()

    @patch.object(app.runtime, "_run", return_value=(1, "", "offline"))
    @patch.object(app.runtime, "_clear_session")
    @patch.object(app.runtime, "_auto_login_session", return_value={"ok": False, "error": "VPN"})
    def test_disconnected_session_fails_before_submission(self, login, clear, run):
        app.runtime._session_token.side_effect = ["private", ""]
        with self.assertRaisesRegex(RuntimeError, "VPN"):
            app.submit_job("train.sh")
        clear.assert_called_once()
        login.assert_called_once()
        run.assert_called_once_with(["true"])

    @patch.object(app, "connect", return_value={"login": "user"})
    @patch.object(app, "command")
    def test_history_marks_fallback_and_filters_owner(self, command, connect):
        command.side_effect = [
            RuntimeError("sacct unavailable"),
            "JobId=12 UserId=user(123) JobState=RUNNING\nJobId=13 UserId=other(456)",
        ]
        result = app.job_history()
        self.assertTrue(result["partial"])
        self.assertEqual(result["total"], 1)
        self.assertEqual(result["items"][0]["JobID"], "12")

    @patch.object(app, "connect")
    @patch.object(app.transfers, "_execute_rsync_upload", return_value={"ok": True})
    def test_upload_resolves_home_and_updates_existing_files(self, upload, connect):
        # "/tmp/..." is not absolute on Windows (no drive letter).
        local = str(Path(tempfile.gettempdir()).resolve() / "my project")
        app.upload_files(local, "~/experiments")
        upload.assert_called_once_with(local, "/home/user/experiments",
                                      False, append=False)
        with self.assertRaises(ValueError):
            app.upload_files(local, "../outside")

