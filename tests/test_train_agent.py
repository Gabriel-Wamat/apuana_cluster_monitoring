import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from apuana.agents.train_monitor import agent


def snapshot(job_id="14433", name="train", work_dir="/home/CIN/gwam/SAGS", state="RUNNING"):
    project = agent.project_fields(work_dir, name)
    return {
        "queue": {
            "job_id": job_id,
            "name": name,
            "state": state,
            "elapsed": "00:10:00",
            "time_limit": "02:00:00",
            "partition": "short-complex",
        },
        "project": project,
        "fields": {
            "JobId": job_id,
            "JobName": name,
            "JobState": state,
            "WorkDir": work_dir,
            "StdOut": f"{work_dir}/logs/{name}_{job_id}.out",
            "StdErr": f"{work_dir}/logs/{name}_{job_id}.err",
            "Partition": "short-complex",
            "RunTime": "00:10:00",
            "ExitCode": "0:0",
        },
        "stdout": {"path": f"{work_dir}/logs/{name}_{job_id}.out", "mtime": int(time.time()), "size": 10},
        "stderr": {"path": f"{work_dir}/logs/{name}_{job_id}.err", "mtime": int(time.time()), "size": 0},
        "interesting": {"errors": [], "metrics": [], "progress": []},
        "checkpoints": [],
    }


class TrainAgentTests(unittest.TestCase):
    def test_parse_slurm_outputs(self):
        queue = agent.parse_squeue("14433|train|RUNNING|00:01|02:00|1|cluster-node8|short-complex\n")
        self.assertEqual(queue[0]["job_id"], "14433")
        self.assertEqual(queue[0]["state"], "RUNNING")

        acct = agent.parse_sacct("14433|train|COMPLETED|0:0|00:02|start|end|short-complex\n")
        self.assertEqual(acct[0]["exit_code"], "0:0")

        fields = agent.parse_scontrol("JobId=14433 JobName=train WorkDir=/home/CIN/gwam/SAGS StdOut=logs/%x_%j.out")
        self.assertEqual(fields["WorkDir"], "/home/CIN/gwam/SAGS")
        self.assertEqual(fields["StdOut"], "logs/%x_%j.out")

    def test_completed_and_failed_terminal_events(self):
        prev = {"jobs": {"14433": snapshot("14433"), "14434": snapshot("14434")}, "emitted_event_ids": []}
        accounting = [
            {"job_id": "14433", "state": "COMPLETED", "exit_code": "0:0", "elapsed": "00:02"},
            {"job_id": "14434", "state": "FAILED", "exit_code": "1:0", "elapsed": "00:03"},
        ]

        events = agent.detect_events(prev, {}, accounting, agent.DEFAULT_CONFIG)

        self.assertEqual([event["kind"] for event in events], ["job_completed", "job_failed"])
        self.assertEqual(events[0]["severity"], "success")
        self.assertEqual(events[1]["severity"], "error")

    def test_multiple_projects_have_distinct_project_keys(self):
        active = {
            "1": snapshot("1", "train", "/home/CIN/gwam/SAGS"),
            "2": snapshot("2", "train", "/home/CIN/gwam/RegionInterfaceVision"),
        }

        events = agent.detect_events({"jobs": {}, "emitted_event_ids": []}, active, [], agent.DEFAULT_CONFIG)

        self.assertEqual(len(events), 2)
        self.assertNotEqual(events[0]["project_key"], events[1]["project_key"])
        self.assertEqual({event["project_name"] for event in events}, {"SAGS", "RegionInterfaceVision"})

    def test_does_not_duplicate_emitted_event(self):
        active = {"14433": snapshot("14433")}
        first = agent.detect_events({"jobs": {}, "emitted_event_ids": []}, active, [], agent.DEFAULT_CONFIG)
        second = agent.detect_events({"jobs": {}, "emitted_event_ids": [first[0]["id"]]}, active, [], agent.DEFAULT_CONFIG)

        self.assertEqual(len(first), 1)
        self.assertEqual(second, [])

    def test_log_error_checkpoint_and_stale_events(self):
        now = int(time.time())
        prev = snapshot("14433")
        current = snapshot("14433")
        current["interesting"]["errors"] = ["RuntimeError: CUDA out of memory"]
        current["checkpoints"] = [{"path": "/home/CIN/gwam/SAGS/checkpoints/latest.pt", "mtime": now, "size": 123}]
        current["stdout"]["mtime"] = now - 7200
        current["stderr"]["mtime"] = now - 7200
        current["checkpoints"][0]["mtime"] = now - 7200
        config = {**agent.DEFAULT_CONFIG, "stale_minutes": 30}

        events = agent.detect_events({"jobs": {"14433": prev}, "emitted_event_ids": []}, {"14433": current}, [], config)
        kinds = {event["kind"] for event in events}

        self.assertIn("log_error", kinds)
        self.assertIn("checkpoint_created", kinds)
        self.assertIn("stale_job", kinds)

    def test_read_events_ignores_invalid_json_and_sorts(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "events.jsonl"
            path.write_text(
                '{"id":"old","ts":"2026-01-01T00:00:00","message":"old"}\n'
                'not-json\n'
                '{"id":"new","ts":"2026-01-02T00:00:00","message":"new"}\n',
                encoding="utf-8",
            )

            events = agent.read_events(path, limit=10)

        self.assertEqual([event["id"] for event in events], ["new", "old"])

    @patch.object(agent, "_run")
    def test_poll_once_writes_events_jsonl(self, run):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            work = root / "SAGS"
            logs = work / "logs"
            logs.mkdir(parents=True)
            (logs / "train_14433.out").write_text("epoch=1 loss=0.5\n", encoding="utf-8")
            with patch.object(agent, "APP_DIR", root / ".agent"), \
                patch.object(agent, "STATE_PATH", root / ".agent" / "state.json"), \
                patch.object(agent, "EVENTS_PATH", root / ".agent" / "events.jsonl"), \
                patch.object(agent, "REPORT_PATH", root / ".agent" / "latest-report.md"), \
                patch.dict("os.environ", {"USER": "gwam"}):
                run.side_effect = [
                    (0, "slurm 23", ""),
                    (0, "14433|train|RUNNING|00:01|02:00|1|cluster-node8|short-complex\n", ""),
                    (0, f"JobId=14433 JobName=train JobState=RUNNING WorkDir={work} StdOut=logs/train_14433.out StdErr=logs/train_14433.err Partition=short-complex RunTime=00:01 ExitCode=0:0", ""),
                    (0, "", ""),
                ]

                state, events = agent.poll_once(agent.DEFAULT_CONFIG)

                self.assertTrue(state["ok"])
                self.assertEqual(events[0]["kind"], "job_detected")
                self.assertTrue((root / ".agent" / "events.jsonl").exists())


if __name__ == "__main__":
    unittest.main()
