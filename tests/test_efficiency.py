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
import lab_dram as dram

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
        for cost, expected in [(105, 2), (115, 2), (160, 2), (180, 1), (200, -1)]:
            for k in 'ab':
                data[k, ('a', 'b')] = [cost, cost]
            self.assertEqual(e.grade(e.predict(data, ['a'], 'b')), expected)
        data['b', ('a', 'b')] = [80, 120]
        self.assertIsNone(e.predict(data, ['a'], 'b'))

    def test_sum_of_normalized_rates(self):
        # Original task at 60%, incoming at 75% of its own solo baseline.
        history = {('a', ('a',)): [60]*2, ('b', ('b',)): [150]*2,
                   ('a', ('a','b')): [100]*2, ('b', ('a','b')): [200]*2}
        for fn in (e.predict, e.auto.predict):
            pred = fn(history, ['a'], 'b')
            self.assertAlmostEqual(pred['gain'], .35)
            self.assertAlmostEqual(pred['loss'], .40)
            self.assertEqual(e.grade(pred), 2)
        self.assertTrue(pred['allow'])
        self.assertEqual(e.grade({'gain': float('nan')}), -1)

    def test_gpm_named_columns_and_partial_driver_support(self):
        rows = list(dram.samples(['# gpu sm mem smutil smocc mmaact dram',
                                  '0 100 2 25 4 0 1', '1 98 1 - - - 12',
                                  '2 99 4 8 2 0 -', '# gpu sm mem dram', '3 100 1 5']))
        self.assertEqual([k for k, _ in rows], ['0','1','3'])
        self.assertEqual(rows[0][1]['smutil'], 25)
        for _, v in rows[1:]:
            self.assertNotIn('gpm', dram.summary([(t,v) for t in range(60)]))
        seq = [(t,rows[0][1]) for t in range(60)]
        self.assertTrue(feed.sm_headroom(dram.summary(seq), 60))
        self.assertNotIn('gpm', dram.summary(seq[:40]))
        self.assertNotIn('gpm', dram.summary(seq[:20] + seq[28:]))
        self.assertFalse(feed.sm_headroom(dram.summary(seq), 73))

    def test_spare_sm_needs_continuous_fresh_proof(self):
        good = dict(smutil=25,smocc=4,mmaact=0,dram=2)
        def step(old,t,metrics=good,cpu=20,count=1,watts=144):
            g = dict(uuid='u',slurm_idx=1,mem_used_mib=36000,mem_total_mib=97887,
                     util_gpu=98,gpm=dict(ts=t,n=58,p95=metrics))
            d = dict(gpus=[g],host_metrics=dict(sampled_at=t,interval_s=15,cpu_pct=cpu),
                     mem_total_gib=250, mem_avail_gib=150)
            row=(1,12,count,1,61082,watts,300,98,777,144,98)
            rows, state=feed.qualify(d,[row],t,t,old,(4096,24,{}))
            self.assertEqual(rows[0][-1], 0)
            return state, next(iter(state.values()))['status']
        state={}
        for t in range(1000,1300,15):
            state,status=step(state,t)
            self.assertNotEqual(status,7)
        self.assertEqual(step(copy.deepcopy(state),1300)[1],7)
        # One CPU spike is not an 80% time-weighted window.
        self.assertEqual(step(copy.deepcopy(state),1300,cpu=81)[1],7)
        busy = {}
        for t in range(1000,1301,15):
            busy,status = step(busy,t,cpu=81)
        self.assertEqual(status,3)
        self.assertEqual(step(copy.deepcopy(state),1300,count=2)[1],2)
        self.assertEqual(step(copy.deepcopy(state),1300,watts=195)[1],4)
        for key,limit in [('smutil',45),('smocc',20),('mmaact',20),('dram',25)]:
            self.assertEqual(step(copy.deepcopy(state),1300,{**good,key:limit})[1],4)
        state,status=step(state,1300,{})
        self.assertEqual(status,4)
        self.assertEqual(step(state,1315)[1],4)

    def test_repeated_pair_evidence_and_cleanup(self):
        live = {'1': dict(node='a', st='R', mps=1, start=10, key='x', perf='first'),
                '2': dict(st='PD', mps=1, key='y', perf='second', auto=True,
                          candidates=['a'], submitted=50)}
        gpu = {'a': dict(timestamp=400, data_timestamp=400, probe_ok=True, apps_query_ok=True,
                         gpus=[dict(slurm_idx=0, slurm_pids=[dict(type='M+C', job_id='1')])])}
        alloc = {('a',0): dict(user_jobs=[dict(id=1)])}
        def history(x,y):
            return {(x,(x,)): [60]*2,(y,(y,)): [150]*2, (x,(x,y)): [100]*2,(y,(x,y)): [200]*2}
        with tempfile.TemporaryDirectory() as tmp:
            state = {}
            def publish(past):
                e.publish(400, live, gpu, alloc, {}, past, state, Path(tmp),
                          lambda path, text, public: path.write_text(text), lambda *_: False)
                return Path(tmp)/'eff-2.a'
            self.assertIn(':2:35', publish(history('x.a.1','y.a.1')).read_text())
            self.assertIn(':1:35', publish(history('first.a.1','second.a.1')).read_text())
            self.assertFalse(publish({}).exists())
            self.assertEqual(state['cards_with_baselines'],0)
            self.assertEqual(len(state['cards']),1)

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


class Release090(unittest.TestCase):
    def test_surplus_demand_withdrawal(self):
        live = {'20':dict(st='PD',submitted=700,auto=True,mps=1,acct='u_a',key='a'*32)}
        req = dict(id='20',nodes=['node'],start=700,width=2,gpus=1,limit=5400,
                   priority=100,reason='Resources')
        loc = ('node',3)
        used = {'u_a':{('node',k) for k in range(3)}}
        card = dict(slot(0,0),modes=set(),clean=True,sig=1)

        def run(request=req, other=(), removed=(), c=card, fit=3):
            return e.surplus(800,[request,*other],live,{loc:c},used,set(removed),
                             lambda *a,**kw:fit)

        self.assertEqual(run(),{'node':'v1 800 20 700 3 2 1 u_a '+'a'*32+'\n'})
        for change in (dict(start=701),dict(limit=5401),dict(width=8),dict(gpus=2),
                       dict(reason='Dependency'),dict(priority=0)):
            self.assertFalse(run(dict(req,**change)))
        self.assertFalse(run(removed=[loc]))
        self.assertFalse(run(c=dict(card,clean=False)))
        self.assertFalse(run(c=dict(card,retry_until=801)))
        self.assertFalse(run(fit=0))
        live['30']=dict(live['20'],acct='u_b')
        self.assertFalse(run(other=[dict(req,id='30',priority=10)]))
        self.assertFalse(run(other=[dict(req,id='30',priority=120)]))
        used['u_a'].pop()
        self.assertFalse(run())

    def test_total_throughput_feedback(self):
        state=dict(cards={'n/1':dict(since=100,ids=[['2',20],['3',30]])},rates={})
        groups={('n',1):(['2','3'],['x','y'],[])}
        def step(t, a, b):
            for j,k,v in [('2.20','x',a),('3.30','y',b)]:
                state['rates'][j+':'+k]=[60,k,[k],1]
                state['rates'][j+':x,y']=[t,k,['x','y'],v]
            state['feedback']=e.feedback(t,state,groups,{})
            return state['feedback']['n/1']
        self.assertEqual(step(501,.4,.8)['bad'],0)
        self.assertEqual(step(862,.4,.4)['bad'],1)
        self.assertFalse(step(880,.4,.4)['until'])
        self.assertEqual(step(1223,.4,.4)['until'],2123)
        self.assertTrue(e.feedback(1300,state,{},{}))
        self.assertFalse(e.feedback(2123,state,{},{}))

    def test_shadow_solver(self):
        import lab_observations as obs
        self.assertEqual(set(obs.match([[.85,.82,.50],[.60,.55,.30],[.3,.1,.65]])),
                         {(0,1),(1,0),(2,2)})
        self.assertFalse(obs.match([[float('nan'),0],[-7,-3]]))
        self.assertEqual(obs.match([[0.1],[0.3]]),[(1,0)])
        j=dict(id='42',width=2,start=50,priority=5,gpus=1,nodes=['n'])
        live={'42':dict(auto=True,mps=1)}
        cards={('n',0):dict(slot(0,0),sig=1)}
        original=copy.deepcopy((j,live,cards))
        def run(block):
            return obs.global_shadow(300,[j],live,cards,block,lambda *a,**kw:3,{'n':(32,70)})
        self.assertFalse(run(set(cards))['selected'])
        self.assertEqual(run(set())['selected'][0]['job'],'42')
        self.assertEqual(original,(j,live,cards))
