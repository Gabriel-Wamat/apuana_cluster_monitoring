import unittest
from unittest.mock import patch

from apuana.dashboard.server import slurm


class QuotaTests(unittest.TestCase):
    def test_limits_only_include_active_uid_and_physical_ram(self):
        output = """QOS=simple(36)
    User Limits
      123
        MaxJobsPU=4(4) MaxJobsAccruePU=N(0)
        MaxTRESPU=cpu=48(38),mem=65536(0),vmem=N(0),gres/gpu=2(1)
      456
        MaxJobsPU=9(1)
QOS=complex(35)
      123
        MaxJobsPU=1(1)
        MaxTRESPU=cpu=96(10),mem=512000(0),gres/gpu=4(1)
"""
        limits = slurm._user_limits(output, "123")
        self.assertEqual(limits["simple"], dict(jobs=4, cpus=48, gpus=2, mem_mb=65536, accounted_mb=0))
        self.assertEqual(limits["complex"]["mem_mb"], 512000)
        self.assertEqual(slurm._user_limits(output, "999"), {})

    @patch.object(slurm, "_current_login", return_value="me")
    @patch.object(slurm, "_run")
    def test_usage_filters_owner_state_and_qos(self, run, login):
        run.return_value = (0, """1|me|debug|train|RUNNING|4|2Gc|gres:gpu:1|1|0:20|complex|node1
2|me|short-simple|train|PENDING|4|32G|gres:gpu:1|1|0:00|simple|(Resources)
3|other|debug|other|RUNNING|8|32G|N/A|1|0:10|complex|node2""", "")
        usage = slurm._quota_usage(slurm._resources_payload(), "me")
        self.assertEqual(usage["complex"]["mem_mb"], 8192)
        self.assertEqual(usage["complex"]["gpus"], 1)
        self.assertEqual(usage["simple"]["jobs"], 0)
        self.assertEqual(slurm._quota_usage({"ok": False}, "me"), {})

    @patch.object(slurm, "_run")
    def test_missing_and_reported_personal_disk_quota(self, run):
        run.return_value = (1, "", "unavailable")
        self.assertIsNone(slurm._quota_limits("/home")["disk"])
        run.side_effect = [(1, "", ""), (1, "nas:/home 120* 100 150 5days 2 0 0", "")]
        self.assertEqual(slurm._quota_limits("/home")["disk"],
                         dict(used_kib=120, soft_kib=100, hard_kib=150))

    def test_snapshot_belongs_to_one_session_even_when_login_is_reused(self):
        with patch.object(slurm, "_prev", {"token": "old"}), patch.object(slurm, "_cache", {"run": 2}):
            self.assertEqual(slurm._snapshot_for_session("new"), {})
            self.assertEqual(slurm._snapshot_for_session("old"), {"run": 2})
