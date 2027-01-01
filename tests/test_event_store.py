import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch
from apuana.agents.train_monitor.event_store import EventStore
from apuana.dashboard.server import train_agent


def event(i, **fields):
    return {'id': f'{i:08}', 'job_id':str(i % 30), 'job_name': 'train_100%', 'ts':'2026-10-15T12:00:00Z', 'kind':'job_detected', 'state':'PENDING', **fields}


class EventStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = EventStore(self.temp.name)
        self.addCleanup(self.store.close)

    def test_stable_pages_equal_timestamps_and_late_insert(self):
        self.store.save([event(i) for i in range(80)], {'ok':True})
        first = self.store.query({'limit':25})
        self.store.save([event(999, ts='2026-10-14T00:00:00Z'),event(1000)], {})
        seen = [e['id'] for e in first['events']]
        page = first
        while page['after']:
            page = self.store.query({'limit':25,'max_seq':first['watermark'],'after':page['after']})
            seen.extend(e['id'] for e in page['events'])
        self.assertEqual(len(seen),80)
        self.assertEqual(len(set(seen)),80)
        self.assertEqual(self.store.query({'operation':'changes','watermark':first['watermark']})['count'],2)

    def test_migration_is_idempotent_and_preserves_ids(self):
        legacy = Path(self.temp.name)/'events.jsonl'
        legacy.write_text(json.dumps(event(1,kind='job_started'))+'\n')
        self.store.migrate()
        self.store.migrate()
        rows = self.store.query({})['events']
        self.assertEqual(len(rows),1)
        self.assertEqual(rows[0]['id'],'00000001')
        self.assertEqual(rows[0]['kind'],'job_detected')
        self.assertTrue(legacy.with_name('events.pre-v2.jsonl').exists())

    def test_atomic_state_and_replay(self):
        self.store.save([event(1)], {'marker':1})
        with self.assertRaises(TypeError):
            self.store.save([event(2)], {'invalid':object()})
        self.assertEqual(len(self.store.query({})['events']),1)
        self.assertEqual(self.store.state(),{'marker':1})
        self.store.save([event(1)], {'marker':2})
        self.assertEqual(len(self.store.query({})['events']),1)

    def test_literal_search_and_completed_not_checkpoint(self):
        self.store.save([event(1),event(2,job_name='unrelated'),event(3,kind='checkpoint_created',severity='success'),event(4,kind='job_completed',severity='success')],{})
        self.assertEqual(len(self.store.query({'filters':{'q':'100%'}})['events']),3)
        self.assertEqual(len(self.store.query({'filters':{'kind':'job_completed'}})['events']),1)

    def test_100k_bounded_payload_and_indexed_page(self):
        self.store.save((event(i) for i in range(100000)), {})
        timings = []
        for _ in range(20):
            start = time.perf_counter()
            result = self.store.query({'limit':25})
            timings.append((time.perf_counter()-start)*1000)
        self.assertEqual(len(result['events']),25)
        self.assertLess(len(json.dumps(result).encode()),64*1024)
        print('100k event page p95_ms=%.2f bytes=%d' % (sorted(timings)[18],len(json.dumps(result).encode())))


class EventApiTests(unittest.TestCase):
    def test_cursor_tamper_identity_and_expiry(self):
        token = train_agent._sign({'identity':'a','expires':time.time()+60})
        self.assertEqual(train_agent._verify(token,'a')['identity'],'a')
        for cursor, identity in [(token+'x','a'),(token,'b'),(train_agent._sign({'identity':'a','expires':0}),'a')]:
            with self.assertRaises(ValueError): train_agent._verify(cursor,identity)

    @patch.object(train_agent, '_run_with_stdin')
    @patch.object(train_agent, '_session_public', return_value={'host':'host','login':'user','token':'secret','home':'/home/user'})
    def test_invalid_filters_never_reach_remote(self, session, run):
        for params in [{'limit':'100'}, {'q':'x'*129}, {'from':'bad'}, {'kind':'arbitrary'}, {'from':'2026-01-01T00:00:00'}]:
            self.assertEqual(train_agent.train_agent_v2('events',params)[0],400)
        run.assert_not_called()
