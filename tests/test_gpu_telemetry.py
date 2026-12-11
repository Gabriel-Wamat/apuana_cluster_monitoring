import unittest
from unittest.mock import patch
from apuana.dashboard.server import slurm


class GpuTelemetryTests(unittest.TestCase):
    @patch.object(slurm, '_job_info_payload', return_value={})
    @patch.object(slurm, '_job_gpu_access', return_value=(True, ''))
    @patch.object(slurm, '_run', return_value=(124, '', 'Communication connection failure'))
    def test_transport_failure_does_not_launch_a_second_step(self, run, access, info):
        result = slurm._job_gpu_payload('17109')
        self.assertFalse(result['ok'])
        self.assertEqual(run.call_count, 1)
        self.assertEqual(result['reason_code'], 'transport_timeout')
        self.assertNotIn('ssh', result['error'])
        self.assertIn('--overlap', run.call_args.args[0])

    @patch.object(slurm, '_job_info_payload', return_value={})
    @patch.object(slurm, '_job_gpu_access', return_value=(True, ''))
    @patch.object(slurm, '_run')
    def test_old_driver_can_use_basic_query(self, run, access, info):
        run.side_effect = [(1, '', 'unsupported field'), (0, '0, RTX 3090, 25, 1024, 24576, 50', '')]
        result = slurm._job_gpu_payload('17110')
        self.assertTrue(result['ok'])
        self.assertEqual(result['gpus'][0]['util'], 25)
        self.assertEqual(run.call_count, 2)

