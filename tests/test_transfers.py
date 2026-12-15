import io
import stat
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from apuana.dashboard.server import transfers


class TransferAuthTests(unittest.TestCase):
    def test_passwordless_openssh_session_uses_configured_target_for_rsync(self):
        session = {"auth_mode": "openssh", "ssh_target": "apuana", "password": ""}

        spec = transfers._remote_spec_for_session(session, "gwam", "slurm-client2.cin.ufpe.br", "/home/CIN/gwam/")

        self.assertEqual("apuana:/home/CIN/gwam/", spec)

    def test_passwordless_paramiko_agent_session_uses_external_ssh_path(self):
        session = {
            "token": "tok",
            "auth_mode": "paramiko-agent",
            "ssh_target": "apuana",
            "password": "",
            "client": object(),
        }

        self.assertTrue(transfers._uses_external_ssh_session(session))

    @patch.object(transfers, "_execute_rsync_upload")
    @patch.object(transfers, "_session_client")
    def test_selected_upload_falls_back_to_rsync_for_openssh_only_session(self, session_client, rsync_upload):
        session_client.return_value = {
            "token": "tok",
            "login": "gwam",
            "host": "slurm-client2.cin.ufpe.br",
            "home": "/home/CIN/gwam",
            "password": "",
            "client": None,
            "auth_mode": "openssh",
            "ssh_target": "apuana",
        }
        rsync_upload.return_value = {
            "ok": True,
            "stdout": "rsync ok",
            "stderr": "",
            "error": "",
        }

        result = transfers._upload_streams([("nested/example.txt", io.BytesIO(b"hello"))], "/home/CIN/gwam/uploads/")

        self.assertTrue(result["ok"])
        self.assertEqual(1, result["files"])
        self.assertEqual(5, result["bytes"])
        local_path, remote_path = rsync_upload.call_args.args[:2]
        self.assertTrue(local_path.endswith("/"))
        self.assertEqual("/home/CIN/gwam/uploads/", remote_path)



class TransferPortabilityTests(unittest.TestCase):
    def test_windows_never_uses_rsync(self):
        with patch.object(transfers.platform_compat, "IS_WINDOWS", True), \
             patch.object(transfers.shutil, "which", return_value="C:/cwrsync/rsync.exe"):
            self.assertEqual("", transfers._rsync_binary())

    def test_download_tree_uses_names_valid_on_windows(self):
        sftp = MagicMock()
        sftp.listdir_attr.return_value = [
            SimpleNamespace(filename="run:01?.log", st_mode=stat.S_IFREG | 0o644),
            SimpleNamespace(filename="CON", st_mode=stat.S_IFREG | 0o644),
        ]
        with tempfile.TemporaryDirectory() as tmp, \
             patch.object(transfers.platform_compat, "IS_WINDOWS", True):
            transfers._download_remote_tree(sftp, "/home/u/out", Path(tmp) / "out")
        targets = [Path(call.args[1]).name for call in sftp.get.call_args_list]
        self.assertEqual(["run_01_.log", "_CON"], targets)

    def test_folder_upload_without_rsync_keeps_the_folder_name(self):
        session = {"token": "tok", "login": "user", "host": "cluster", "home": "/home/user"}
        for include_contents, expected in (
            (False, "/home/user/exp/proj/a.txt"),
            (True, "/home/user/exp/a.txt"),
        ):
            sftp = MagicMock()
            with self.subTest(include_contents=include_contents), \
                 tempfile.TemporaryDirectory() as tmp, \
                 patch.object(transfers, "_session_client", return_value=session), \
                 patch.object(transfers, "_session_public", return_value=session), \
                 patch.object(transfers, "_open_sftp", return_value=(sftp, session, None)), \
                 patch.object(transfers, "_rsync_binary", return_value=""):
                folder = Path(tmp) / "proj"
                folder.mkdir()
                (folder / "a.txt").write_text("x", encoding="utf-8")
                result = transfers._execute_rsync_upload(str(folder), "/home/user/exp", include_contents)
                self.assertTrue(result["ok"], result["error"])
                self.assertEqual([expected], [call.args[1] for call in sftp.put.call_args_list])

    def test_openssh_only_session_uses_ssh_sftp_subsystem(self):
        session = {
            "token": "tok",
            "login": "user",
            "host": "cluster",
            "home": "/home/user",
            "password": "",
            "client": None,
            "auth_mode": "openssh",
            "ssh_target": "apuana",
        }
        channel = MagicMock()
        fake_paramiko = SimpleNamespace(SFTPClient=MagicMock(return_value="sftp"))
        with patch.object(transfers, "_session_client", return_value=session), \
             patch.object(transfers, "_ensure_session_ssh_client") as paramiko_client, \
             patch.object(transfers, "_OpenSshSftpChannel", return_value=channel) as factory, \
             patch.dict("sys.modules", {"paramiko": fake_paramiko}):
            sftp, _, closer = transfers._open_sftp()
        self.assertEqual("sftp", sftp)
        self.assertIs(channel, closer)
        factory.assert_called_once_with("apuana")
        paramiko_client.assert_not_called()


if __name__ == "__main__":
    unittest.main()
