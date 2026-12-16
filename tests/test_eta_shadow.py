import sys
import unittest
from pathlib import Path

here = Path(__file__).resolve().parent
sys.path.insert(0, str((here.parent if here.name == 'tests' else here) / 'tools'))
import eta_probe as probe
import eta_shadow as eta


class Shadow(unittest.TestCase):
    def test_no_ambiguous_progress(self):
        self.assertEqual(
            probe.extract(b'Learning iteration 30/100\rvalidation step 1/3'),
            ['iteration', 30, 100],
        )
        for data in (
            b'epoch 1/10 step 3/20',
            b'epoch 2/6\nepoch 1/6',
            b'step 1/10\nstep 2/8',
            b'validation step 1/2',
            b'step 42/0',
        ):
            self.assertIsNone(probe.extract(data))

    def test_counter_scope(self):
        r = {}
        for t in (100, 160, 220):
            eta.track(r, [100, t, 'step', t, 500], 100, t, ['a'])
        self.assertEqual(len(r['points']), 3)
        eta.track(r, [100, 280, 'step', 280, 500], 100, 280, ['a', 'b'])
        self.assertEqual(r['points'], [[280, 280, 500]])
        eta.track(r, [80, 340, 'step', 340, 500], 100, 340, ['a', 'b'])
        self.assertEqual(len(r['points']), 1)
        eta.track(r, [100, 341, 'step', 10, 50], 100, 341, ['a', 'b'])
        self.assertEqual(r['points'], [[341, 10, 50]])

    def test_mix_and_fallback(self):
        self.assertEqual(eta.blend(70, None, [], False), 70)
        self.assertEqual(eta.blend(None, 90, [], False), 90)
        self.assertTrue(70 < eta.blend(70, 90, [[1], [61]], False) < 90)

    def setUp(self):
        self.a = dict(width=2, left=900, cap=1800, profile='a', measured=True)
        self.b = dict(width=2, left=300, cap=600, profile='b', measured=False)
        self.history = {
            ('a', ('a',)): [600] * 3,
            ('a', ('a', 'b')): [900] * 3,
            ('a', ('a', 'c')): [1200] * 3,
        }

    def test_release_only_remaining_work(self):
        active = {'1': self.a, '2': self.b}
        end, changed, _, _ = eta.simulate(active, [], 4, self.history)
        self.assertEqual(end, {'1': 700, '2': 300})
        self.assertEqual(changed, {'1'})
        self.assertEqual(
            eta.simulate(active, [], 4, {})[:3], ({'1': 900, '2': 300}, set(), {'1'})
        )
        self.assertEqual(
            eta.simulate(
                {'1': dict(self.a, profile='a.1'), '2': dict(self.b, profile='b.1')},
                [],
                4,
                {},
                {('a.1', 2): (1.5, [])},
            )[0]['1'],
            700,
        )

    def test_simultaneous_and_delayed_arrival(self):
        q = dict(id='3', profile='c', width=2, left=5000, cap=6000, at=0)
        active = {'1': self.a, '2': self.b}
        self.assertEqual(eta.simulate(active, [q], 4, self.history)[0]['1'], 1100)
        self.assertEqual(
            eta.simulate({'1': self.a}, [q], 4, self.history)[0]['1'], 1800
        )
        self.assertEqual(
            eta.simulate(active, [dict(q, at=400)], 4, self.history)[0]['1'], 1000
        )
        self.assertEqual(
            eta.simulate(active, [dict(q, width=4)], 4, self.history)[0]['1'], 700
        )
        self.assertEqual(self.a['left'], 900)

    def test_paired_job_weighting(self):
        db = {
            '1_100': dict(snapshots=[[105, [121] * 6]] * 5),
            '2_100': dict(snapshots=[[105, [129] * 6]]),
            '3_100': dict(snapshots=[[105, [800] * 6]]),
        }
        rows = [(str(n), 100, 20, n != 3, []) for n in (1, 2, 3)]
        got = eta.score(db, rows)
        self.assertEqual(got['completed'], 2)
        self.assertEqual(got['planned']['mae_seconds'], 5)
