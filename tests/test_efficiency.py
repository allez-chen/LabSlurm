"""Recovery windows, throughput, reservations and read-only replay."""

import copy
import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path

SRC = Path(__file__).resolve().parent / 'source'
sys.path.insert(0, str(SRC))
import lab_efficiency as e

spec = importlib.util.spec_from_file_location('feed75', SRC / 'lab-dispatch-feed.py')
feed = importlib.util.module_from_spec(spec)
spec.loader.exec_module(feed)


def slot(used=5, count=1):
    return dict(capacity=8, used=used, count=count, modes={1}, physical=0, retry_until=0)


class Efficiency(unittest.TestCase):
    def test_residents(self):
        with tempfile.TemporaryDirectory() as d:
            feed.BASE = Path(d)

            def sample(t, ids, legacy=None):
                g = dict(
                    uuid='card',
                    slurm_idx=0,
                    legacy_pids=legacy or [],
                    slurm_pids=[dict(job_id=j, pid=p) for j, p in ids],
                )
                return feed.returning('a', dict(gpus=[g]), [(0, len(ids) * 2, len(ids), 1)], t, t)

            for t in range(1000, 1150, 15):
                self.assertFalse(sample(t, [(1, 10), (2, 20)]))
            self.assertEqual(sample(1150, [(1, 10)]), {'card'})
            self.assertTrue(sample(1165, [(1, 10)]))
            self.assertFalse(sample(1180, [(1, 11)]))
            self.assertFalse(sample(1195, [(1, 11), (2, 20)]))
            self.assertFalse(sample(1210, [(1, 11)]))
            self.assertFalse(sample(1290, [(1, 11)], [dict(pid=83)]))

    def test_short_window(self):
        series = [[x, 30, 56, 30, 70] for x in (0, 15, 30)]
        self.assertIsNone(feed.return_admission(series[:2]))
        self.assertTrue(feed.return_admission(series))
        self.assertEqual(feed.admission(series)[0], 2)
        for i, x in [(0, 80), (1, 85)]:
            self.assertIsNone(
                feed.return_admission([[t, x if i == 0 else 10, x, 10, 20] for t in (0, 15, 30)])
            )

    def test_rate(self):
        pts = [[50, 10, 100], [80, 16, 100], [110, 22, 100]]
        self.assertAlmostEqual(e.speed(pts, 30, 120), 0.002)
        self.assertIsNone(e.speed(pts, 51, 120))
        self.assertIsNone(e.speed(pts, 30, 210))
        self.assertIsNone(e.speed(pts + [[120, 23, 200]], 30, 125))

    def test_votes(self):
        data = {}
        group = {('a', 0): (['1'], ['k'], ['p'])}
        live = {'1': dict(start=1)}
        for t in range(10, 141, 10):
            tracked = {'1': dict(start=1, node='a', points=[[q, q, 1000] for q in range(1, t, 10)])}
            index = e.observe(data, live, group, tracked, t)
        self.assertEqual(len(index['k', ('k',)]), 1)
        self.assertNotIn('points', str(data))

    def test_score(self):
        data = {(k, (k,)): [100, 100] for k in 'ab'}
        self.assertIsNone(e.predict(data, ['a'], 'b'))
        for cost, expected in [(105, 2), (115, 1), (160, -1)]:
            for k in 'ab':
                data[k, ('a', 'b')] = [cost, cost]
            self.assertEqual(e.grade(e.predict(data, ['a'], 'b')), expected)
        data['b', ('a', 'b')] = [80, 120]
        self.assertIsNone(e.predict(data, ['a'], 'b'))

    def test_nonrenewable(self):
        c = slot()
        state = {}
        for t in range(7200, 8701, 15):
            r = dict(submitted=0, index=0, node='a', width=4, whole=False)
            state = e.permits(t, state, {'41': r}, {('a', 0): c})
            self.assertEqual(r.get('until'), 8700 if 7500 <= t < 8700 else None)
        c['used'] = 4
        r.pop('until', None)
        self.assertFalse(e.permits(9000, {}, {'41': r}, {('a', 0): c}))

    def test_physical_cap(self):
        jobs = [dict(billing_owner='u_x', nodes=['a', 'b'])]
        used = {'u_x': {('a', 1), ('a', 2), ('a', 3), ('b', 0)}}
        self.assertEqual(list(e.reservation_candidates(jobs, {}, used))[0]['nodes'], [])
        self.assertEqual(
            list(e.reservation_candidates(jobs, {i: slot(0, 0) for i in range(2)}, used))[0][
                'nodes'
            ],
            ['b'],
        )
        self.assertEqual(jobs[0]['nodes'], ['a', 'b'])

    def test_replay(self):
        cards = {('a', i): dict(slot(2,1) if i==0 else slot(0,0), physical=i,modes={2} if i==0 else set()) for i in range(2)}
        j = dict(id='4', nodes=['a'], gpus=2, limit=90, width=2, tag='', priority=1, start=5)
        jobs = [j, dict(id='3', nodes=['a'], limit=120, width=2, tag='LAB_MPS=1;', priority=2,start=16,reason='Resources')]
        group = {'a': dict(id='2', submitted=3, indices=[0, 1], phase=2)}
        live = {'4':dict(vram=7),'3':dict(auto=True), '1': dict(start=1,node='a',st='R')}
        alloc = {('a', 0): dict(user_jobs=[dict(id='1')])}
        forecast = {'1': dict(start=1, eta=6000, node='a', low_confidence=False)}
        original = copy.deepcopy((cards, jobs, group))

        def replay():
            return e.placement(200, jobs, cards, group, {}, live, alloc, forecast, lambda *a, **kw: 1)

        self.assertEqual(replay()['multi'][0]['physical'], [])
        free=e.placement(200,jobs,cards,{},{},live,alloc,forecast,lambda *a,**kw:1)
        self.assertEqual(sorted(free['multi'][0]['physical']),[0,1])
        self.assertIn('2 3 3 1 3 16 2 1 1 0',e.directives(replay(),'a'))
        self.assertEqual(replay()['backfill'][0]['card'], 1)
        self.assertEqual(original, (cards, jobs, group))
        forecast['1']['low_confidence'] = True
        self.assertFalse(replay()['backfill'])
        cards['a', 1]['physical'] = 0
        self.assertFalse(replay()['multi'][0]['physical'])
