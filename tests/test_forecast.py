"""Offline forecasts and authenticated progress. No production Slurm calls."""

import datetime
import json
import os
from pathlib import Path
import runpy
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / 'source'))
import lab_forecast as f
from lab_failure import batch_member

with patch.dict(sys.modules, lab_billing_identity=types.SimpleNamespace()):
    import lab_pending as pending

NOW = 1900000000


class Forecast(unittest.TestCase):
    def test_filter_accounting_and_hide_names(self):
        begin = datetime.datetime.fromtimestamp(NOW - 120).isoformat()
        end = datetime.datetime.fromtimestamp(NOW).isoformat()
        tag = '--comment=ok;LAB_KEY=' + 'a' * 32 + ';LAB_VRAM=12;LAB_MPS=1;'
        row = f'1|COMPLETED|{begin}|{end}|120|gpua|99|0|_labdispatch|2|60|private-name|{tag}'
        data = [
            row,
            row,
            '2' + row[1:].replace('COMPLETED', 'RUNNING'),
            '3' + row[1:].replace('COMPLETED', 'TIMEOUT'),
            '4' + row[1:].replace('COMPLETED', 'FAILED'),
            '5' + row[1:].replace('|99|', '|98|'),
            '6' + row[1:].replace('|0|', '|1|'),
        ]
        got = f.samples(data, NOW, lambda text: 'ok', '99', {'gpua'}, lambda *args: [])
        self.assertEqual([x[3] for x in got], [True, False, False])
        self.assertNotIn('private-name', json.dumps(got))
        self.assertNotIn('--comment', json.dumps(got))

    def test_conditional_survival(self):
        values = [
            (50, True, 'old', 0),
            (60, True, 'self', 0),
            (70, False, '1', 0),
            (70, True, '2', 0),
            (90, True, '3', 0),
            (100, False, '4', 0),
        ]
        self.assertEqual(f.conditional(values, 50, ('self', 0)), (4, 2, [(20, 0.25), (40, 0.625)]))

    def test_fallback_tail_and_deadline(self):
        groups = ['exact:x', 'family:y']
        pool = {
            'exact:x': [(70, True, '1', 0)],
            'family:y': [(8000, True, str(i+10), 0) for i in range(6)],
        }
        got = f.forecast('1', 0, 50, 2000, groups, pool)
        self.assertEqual((got['method'], got['eta'], got['prob'][:2]), ('family', 2000, [0.0, 1.0]))
        self.assertIsNone(f.forecast('1', 0, 8001, 9000, groups, pool))

    def test_progress_and_fallback(self):
        points = [[100, 1, 100], [160, 2, 100], [220, 3, 100]]
        self.assertEqual(f.progress(points, 0, 220), 5820)
        for seq in (
            points[::-1],
            points + [[230, 1, 100]],
            points + [[230, 4, 200]],
            [[0, True, 1]],
        ):
            self.assertIsNone(f.progress(seq, 0, 240))
        self.assertIsNone(f.progress(points, 101, 220))
        self.assertIsNone(f.progress(points, 0, 341))
        got = f.forecast('1', 0, 220, 9999, [], {}, points, (1.8, [600] * 3))
        self.assertEqual((got['eta'], got['slowdown']), (6040, 1.0))

    def test_co_location_needs_independent_evidence(self):
        solo = [dict(perf='x', perf_group=['x'], end=i * 3000, seconds=1000) for i in range(3)]
        pair = [
            dict(perf='x', perf_group=['x', 'y'], end=i * 3000, seconds=1500) for i in range(3, 6)
        ]
        self.assertFalse(f.sharing(solo + pair[:2] * 3))
        matched = f.sharing(solo + pair)['x', 2]
        self.assertEqual(f.forecast('1', 0, 500, 9999, [], {}, matched=matched)['eta'], 1500)
        self.assertIsNone(f.forecast('1', 0, 1600, 9999, [], {}, matched=matched))

    def test_display_quality_is_not_a_scheduling_override(self):
        def estimate(key, times, deadline=2000):
            pool = {key: [(x, True, str(i), 0) for i, x in enumerate(times)]}
            return f.forecast('a', 0, 100, deadline, [key], pool)

        self.assertTrue(estimate('node:x', [500] * 8)['low_confidence'])
        self.assertTrue(estimate('exact:x', [500] * 3)['low_confidence'])
        self.assertTrue(estimate('repeat:x', [200] * 4 + [800] * 4)['low_confidence'])
        exact = estimate('exact:x', [500] * 6)
        self.assertFalse(exact['low_confidence'])
        self.assertFalse(exact['capped'])
        self.assertEqual(exact['eta'], 500)
        self.assertTrue(estimate('exact:x', [500] * 6, 450)['capped'])
        points = [[60 * i, i, 20] for i in range(6)]
        self.assertTrue(f._progress_rows([[50, 1, 100]], 50, 200))
        self.assertFalse(f._progress_rows([[49, 1, 100]], 50, 200))
        self.assertFalse(f._progress_rows([[50, 1, 100]], 50, 1900))
        self.assertTrue(f.forecast('a', 0, 120, 2000, [], {}, points[:3])['has_progress'])
        self.assertTrue(f.forecast('a', 0, 120, 2000, [], {}, points[:3])['low_confidence'])
        self.assertFalse(f.forecast('a', 0, 300, 2000, [], {}, points)['low_confidence'])

    def test_pipeline(self):
        live = {
            '1': dict(
                st='R',
                node='gpua',
                start=100,
                limit='01:00:00',
                key='a',
                perf='a',
                mps=1,
                cpus=2,
                vram=12,
            )
        }
        alloc = {('gpua', 0): dict(user_jobs=[dict(id=1)])}
        points = [[100, 1, 12], [160, 2, 12], [220, 3, 12]]
        ram = {'gpua': dict(items={'_progress': {'1': points}}, ts=220)}
        past = {'old': dict(end=100)}

        def tick(now):
            return f.prepare(live, alloc, ram, past, now, [], pending.seconds, lambda *a: 'a')

        self.assertEqual(tick(220)['1']['eta'], 760)
        self.assertFalse(tick(320))
        live['1']['st'] = 'ST'
        self.assertFalse(tick(220))

    def test_gaps_and_resumes(self):
        rows = [[100,500,1000],[160,560,1000],[220,620,1000]]
        self.assertEqual(f.progress(rows,100,220),380)
        live = {'7':dict(st='R',node='x',start=100)}
        old = {'7':dict(node='x',start=100,points=rows)}
        merged = f.track(old,live,{'x':dict(ts=460,items={'_progress':{'7':[[460,680,1000]]}})},460)
        current = merged['7']['points']
        self.assertEqual(current[:-1],rows)
        self.assertTrue(f._progress_signal(current,100,460)[1])
        self.assertGreater(f.progress(current,100,460),320)
        self.assertIsNone(f.progress(current,100,581))
        self.assertFalse(f.track(old,{'7':dict(st='R',node='x',start=401)}, {}, 500))
        self.assertEqual(f.merge_points(rows,[[250,10,1000]],100,250),[[250,10,1000]])
        self.assertEqual(f.merge_points(rows,[[250,650,1200]],100,250),[[250,650,1200]])

    def test_window_weights_and_retention(self):
        rows = [[i,500+i,30000] for i in range(0,14401,60)]
        points = f.merge_points([],rows,0,14400)
        self.assertEqual(len(points),122)
        self.assertEqual(points[0],rows[0])
        self.assertEqual(f.progress(points,0,14400),15100)
        points[-1][1] += 60
        costs = [w/(w+60) for w in (300,900,1800,7200,14400)]
        expected = sum(a*b for a,b in zip(costs,[.10,.20,.25,.25,.20]))
        self.assertEqual(f.progress(points,0,14400),f.math.ceil(15040*expected))

    def test_accuracy(self):
        import sqlite3
        with tempfile.TemporaryDirectory() as d:
            db = Path(d)/'test.db'
            live = {'1':dict(st='R',start=100,node='a',perf='opaque')}
            entry = dict(start=100,node='a',eta=220,capped=False,method='progress',low_confidence=False)
            f.record_accuracy(db,live,{},{},110)
            f.record_accuracy(db,live,{'1':entry},{},120)
            f.record_accuracy(db,live,{'1':dict(entry,eta=200)},{},125)
            f.record_accuracy(db,{}, {},{'1.100':dict(state='COMPLETED',finished_at=200)},210)
            live['1']['start'] = 300
            f.record_accuracy(db,live,{'1':dict(entry,start=300,eta=480)},{},330)
            f.record_accuracy(db,{}, {},{'1.300':dict(state='FAILED')},500)
            from contextlib import closing
            with closing(sqlite3.connect(db)) as conn:
                self.assertEqual(conn.execute('SELECT count(*) FROM samples').fetchone(),(1,))
                self.assertEqual(conn.execute('SELECT over_pct,under_pct FROM run_summary').fetchone(),(100,0))
                self.assertEqual(conn.execute('SELECT mae_s,mape_pct,over,under FROM summary').fetchone(),
                                 (20,25,1,0))

    def test_shard_dependence_and_grants(self):
        p = [0.5] * len(f.HORIZONS)
        curve = f.release_curve(8, [(4, p), (4, p)], [], NOW)
        self.assertEqual(
            (curve[1][0], curve[4][0], curve[5][0], curve[8][0]), (0.75, 0.75, 0.25, 0.25)
        )
        self.assertEqual(f.release_curve(8, [(4, p)], [(NOW + 2000, 1)], NOW)[8][:2], [0, 0.5])

    def test_ranking(self):
        job = dict(
            id='1', start=NOW - 9000, priority=5, reason='Resources', nodes=['gpua'], width=0
        )
        cards = {}
        for i, p in enumerate((0.2, 0.9)):
            cards['gpua', i] = dict(
                physical=i,
                count=1,
                capacity=8,
                used=8,
                modes={0},
                release=NOW + 3500 + i,
                ready=[NOW + 3500 + i] * 8,
                retry_until=0,
                curves=f.release_curve(8, [(8, [p] * 6)], [], NOW),
            )
        self.assertEqual(pending.choose_whole([job], NOW, cards)['gpua']['index'], 0)
        cards['gpua', 1].update(release=NOW + 3500, ready=[NOW + 3500] * 8)
        self.assertEqual(pending.choose_whole([job], NOW, cards)['gpua']['index'], 1)
        job['width'] = 3
        self.assertEqual(pending.shard_targets([job], NOW, cards, {})['1']['index'], 1)
        cards['gpua', 0]['ready'][:3] = [NOW] * 3
        self.assertEqual(pending.shard_targets([job], NOW, cards, {})['1']['index'], 0)

    def test_local_peer_and_reset(self):
        update = runpy.run_path(str(HERE / 'src/commands/lab-progress'))['update']
        cg = '0::/system.slice/slurmstepd.scope/job_9/step_batch/user/task_0'
        state = {}
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / 'points.json'
            update.__globals__['STATE'] = dest

            def report(body, at):
                return update(state, body, os.getpid(), at, lambda j, _: batch_member(j, cg))

            for raw in (b'99 1 10', b'9 11 10', b'9 0 0', b'9 0 10\n'):
                self.assertFalse(report(raw, 0))
            self.assertFalse(dest.exists())
            self.assertTrue(report(b'9 1 10', 50))
            self.assertTrue(report(b'9 2 10', 51))
            self.assertTrue(report(b'9 0 10', 100))
            self.assertEqual(json.loads(dest.read_bytes()), {'9': [[100, 0, 10]]})
