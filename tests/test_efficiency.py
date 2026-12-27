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

    def test_quota_uses_allocated_slots_but_only_running_shares_for_reuse(self):
        live = {str(i): dict(st='R',node='a',acct='u_a') for i in range(1,7)}
        live['2'].update(acct='lab',owner_account='u_a')
        live['3']['st']='CG'
        live['4']['node']='b'
        live['6']['acct']='u_b'
        alloc = {('a',0):dict(user_jobs=[dict(id='1',shards=2),dict(id='5',shards=1)]),
                 ('a',1):dict(user_jobs=[dict(id='2',shards=3)]),
                 ('a',2):dict(user_jobs=[dict(id='3',shards=1)]),
                 ('b',1):dict(exclusive=True,user_jobs=[dict(id='4',exclusive=True)]),
                 ('a',3):dict(user_jobs=[dict(id='6',shards=1)])}
        shared={}
        used=e.footprint(live,alloc,running_shares=shared)
        self.assertEqual(len(used['u_a']),4)
        self.assertEqual(shared['u_a'],{('a',0),('a',1)})
        cards = {loc:slot() for loc in alloc}
        cards['c',0]=slot(0,0)
        def candidates(**kw):
            j=dict(nodes=['a','b','c'],width=2,gpus=1,billing_owner='u_a')
            j.update(kw)
            return next(e.reservation_candidates([j],cards,used,shared))
        self.assertEqual(candidates()['nodes'],['a'])
        self.assertEqual(candidates()['reuse_only']['a'],(0,1))
        self.assertEqual(candidates(gpus=2)['nodes'],['a'])
        self.assertEqual(candidates(gpus=3)['nodes'],[])
        self.assertEqual(candidates(width=0)['nodes'],[])
        self.assertEqual(candidates(quota_account='u_b')['reuse_only'],{})
        cards['c',1]=slot(0,0)
        self.assertEqual(candidates()['nodes'],['a','b','c'])
        self.assertEqual(candidates()['reuse_only'],{'a':(0,1)})
        self.assertEqual(candidates(width=0)['nodes'],['b','c'])

    def test_capped_multicard_hints_do_not_invent_an_extra_device(self):
        cards={('a',i):dict(slot(2,1), physical=2-i,modes={2}) for i in range(3)}
        job=dict(id='1', nodes=['a'], width=2, gpus=2, reuse_only={'a':(1,2)})
        def evaluate():
            return e.placement(10,[job],cards,{}, {},{}, {},{},lambda *a,**kw:2)['multi'][0]
        self.assertEqual(sorted(evaluate()['physical']),[0,1])
        job['reuse_only']['a']=(2,)
        self.assertEqual(evaluate()['physical'],[])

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

    def test_gpu_holds_matches_feed(self):
        import lab_ram
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as tmp, patch.object(lab_ram,'GPU_HOLDS',Path(tmp)):
            self.assertEqual(feed.gpu_holds('gpua'),set())
            file=Path(tmp)/'gpua.json'
            file.write_text('{"ts": 1, "held": ["card-a"]}')
            self.assertEqual(feed.gpu_holds('gpua'),{'card-a'})
            self.assertFalse(feed.gpu_holds('gpub'))
            g=dict(uuid='card-a',slurm_idx=0,legacy_pids=[],slurm_pids=[],mem_free_mib=32000,
                   mem_total_mib=32600,util_gpu=0,power_w=30,power_limit_w=500)
            self.assertEqual(feed.card(g,{},False,feed.gpu_holds('gpua'))[3],-1)
            file.write_text('{"ts":2, "held":[]}')
            self.assertEqual(feed.card(g,{},False,feed.gpu_holds('gpua'))[3],0)
            for bad in ('invalid','{}','null','{"held":"card-a"}','{"held":[3]}'):
                file.write_text(bad)
                with self.assertRaises(ValueError):
                    feed.gpu_holds('gpua')

    def test_accounting_outage_keeps_planning_and_recovery(self):
        from unittest.mock import patch,Mock
        import subprocess, datetime, json
        spec = importlib.util.spec_from_file_location('learn', SRC/'lab-auto-learn.py')
        learn = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(learn)
        now = 1700002000
        submitted=now-500
        prior=dict(start=submitted,acct='u_a',first=submitted,last=now,key='key',peak=2,req=4,
                   ram_n=10,ram_ts=now,solo=[],groups={},samples=0)
        iso=lambda t: datetime.datetime.fromtimestamp(t).isoformat()
        done=f'7|COMPLETED|{iso(submitted)}|500|u_a|{iso(now)}'
        pending,obs,forecast = Mock(),Mock(),Mock()
        pending.pending.return_value=[]
        forecast.track.return_value={}
        forecast.prepare.return_value={}
        obs.collect.return_value={}
        obs.durations.return_value={'profiles':{}}
        import lab_vram_loan
        with tempfile.TemporaryDirectory() as tmp, patch.dict(sys.modules,lab_pending=pending,
                lab_observations=obs,lab_forecast=forecast,lab_efficiency=Mock()), \
                patch.object(lab_vram_loan,'dispatch') as dispatch, \
                patch.object(learn,'ROOT',Path(tmp)),patch.object(learn,'OFFERS',Path(tmp)), \
                patch.object(learn,'NODES',[]),patch.object(learn,'queue_snapshot',return_value=({}, {}, '')), \
                patch.object(learn,'query_slurm_gres_allocations',return_value={}), \
                patch.object(learn,'call',side_effect=[subprocess.TimeoutExpired('sacct',3),
                    subprocess.CalledProcessError(1,'sacct'), [done]]) as call, \
                patch.object(learn.time,'time') as clock:
            learn.save(Path(tmp)/'history.json',{'active':{'7':prior}})
            learn.save(Path(tmp)/'eta-calibration.json',{'ts':now})
            for count,offset in enumerate((0,12,24,36),start=1):
                clock.return_value=now+offset
                learn.main()
                data=json.loads((Path(tmp)/'history.json').read_bytes())
                self.assertEqual(pending.tick.call_count,count)
                self.assertEqual(dispatch.call_count,count)
                self.assertEqual(call.call_count, (1,2,2,3)[count-1])
                if offset<36:
                    self.assertIn(f'7.{submitted}',data['retiring'])
                    self.assertFalse(data['past'])
                    obs.durations.assert_not_called()
            self.assertEqual(list(data['past']),[f'7_{submitted}'])
            self.assertFalse(data['retiring'])
            self.assertNotIn('accounting_retry',data)
            obs.durations.assert_called_once()
