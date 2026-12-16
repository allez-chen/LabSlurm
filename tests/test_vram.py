"""Pure telemetry/replay fixtures. Never access CUDA or the live controller."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / 'source'))
import lab_vram as v
import lab_vram_probe as probe


class MemoryTests(unittest.TestCase):
    def test_clients_deduplicated_before_sum(self):
        rows = [(1, 6), (1, 8), (2, 5), (2, 5), (3, 20)]
        self.assertEqual(probe.aggregate([(p, m * probe.MIB) for p, m in rows],
                                         {1: '42', 2: '42'}.get), {'42': [13, 2]})
        with self.assertRaises(ValueError):
            probe.aggregate([(1, 2**64-1)], lambda _: '42')

    def test_trends_and_coverage(self):
        r = dict(start=1)
        for ts in range(1, 7351):
            v.ingest(r, ts, ts+500, 1)
        v.ingest(r, 7350, 99999, 1)
        row = v.finish(r, 7351, 'COMPLETED')
        self.assertEqual(row['peak'], 7850)
        self.assertEqual(row['startup'], 800)
        self.assertEqual(row['samples'], 7350)
        self.assertTrue(row['rising'])
        self.assertEqual(len(row['growth_mib_h']), 3)
        self.assertTrue(row['complete'])
        self.assertFalse(v.finish(r, 7351, 'FAILED')['complete'])
        self.assertFalse(v.finish(dict(r, first=600), 7351, 'COMPLETED')['complete'])
        self.assertFalse(v.finish(dict(r, gap=90), 7351, 'COMPLETED')['complete'])
        self.assertEqual(v.predict([row]*4)['evidence'], 'risk')
        self.assertEqual(v.predict([])['predicted_mib'], None)

    def test_archive_and_oom(self):
        state = {}
        live = {'5': dict(st='R', start=10, acct='u_x', node='n', vram=8, key='h', mps=1)}
        ram = {'n': dict(ts=60, items={'_vram': [[55, {'g': [32000, 7000, {'5': [5000, 2]}]}]],
                                       '_job_events': [['5', 56, 'diag:10:gpu_oom']]})}
        v.advance(state, live, ram, {}, 60)
        v.advance(state, live, ram, {}, 61)
        self.assertEqual(state['active']['5.10']['samples'], 1)
        report = v.advance(state, {}, ram, {'5.10': dict(account='u_x', end=65, state='FAILED')}, 66)
        self.assertEqual(report['archived'], 1)
        self.assertEqual(report['profiles']['h.n.1']['evidence'], 'risk')
        self.assertFalse(report['active'])

    def test_replay(self):
        self.assertIsNone(v.replay([], 96, 16, 4))
        self.assertEqual(v.replay([76], 96, 16, 4)['unsafe_samples'], 0)
        row = v.replay([76, 77, 81], 96, 16, 4)
        self.assertEqual(row['unsafe_samples'], 2)
        self.assertEqual(row['exceeds_physical'], 1)

    def test_wrong_group_stale_and_protected_cards(self):
        report = dict(active={'3': dict(start=1, clients=1)}, profiles={})
        card = dict(uuid='u', index=1, slurm_idx=2, mem_total_mib=32600, slurm_pids=[dict(type='M')])
        gpu = {'n': dict(probe_ok=True, apps_query_ok=True, data_timestamp=400, gpus=[card])}
        queue = [dict(id='8', width=3, priority=1, mps=1, nodes=['n'])]
        slot = dict(user_jobs=[dict(id='3')], used_shards=6)
        def run(points):
            return v.shadow(400, report, {'u': points}, queue, gpu, {('n', 2): slot})['rows']
        self.assertFalse(run([[310, 12000, ['3']]]))
        self.assertFalse(run([[400, 12000, ['4']]]))
        points = [[399, 12000, ['1']], [400, 12000, ['3']]]
        row = run(points)[0]
        self.assertEqual(row['samples'], 1)
        self.assertIn('limited_history', row['reasons'])
        self.assertIn('candidate_history', row['reasons'])
        slot['hold_jids'] = ['1']
        self.assertFalse(run(points))
