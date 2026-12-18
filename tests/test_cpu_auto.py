"""CPU Auto contract. Mock scheduler and counters; never launch an application."""

from pathlib import Path
import sys, json, unittest, tempfile, contextlib
from unittest.mock import patch

root = Path(__file__).resolve().parent
sys.path[:0] = [str(root / 'source')]
import lab_cpu as c, lab_cpu_agent as a, lab_auto
from test_plan import dry, broker


class CPUPolicy(unittest.TestCase):
    def test_dashboard_cpu_contract(self):
        with patch.object(c, 'read', return_value={'capacity':32, 'jobs':{'private':1}}):
            self.assertEqual(c.host_info('gpua', 10), {'capacity':32})
        self.assertIn('Auto', c.render_info(dict(mode='auto',base=2,mean=1.2,p95=1.5)))
        self.assertEqual(c.render_info(dict(mean=1.2)), '')


    def test_auto_manual(self):
        for args, auto, n in (
            ([], True, 2),
            (['--cpus', 'auto'], True, 2),
            (['--cpus', '12'], False, 12),
            (['--cpus', '1'], False, 1),
        ):
            q = dry('source', *args)
            self.assertTrue(q['cpu_auto'] == auto and q['cpus'] == n)
            rc, submit = broker('source', q)
            self.assertEqual(rc, 0)
            argv = submit.call_args.args[0]
            self.assertIn('--cpus-per-task=' + str(n), argv)
            self.assertTrue(argv[-1].startswith('--comment=LAB_OWNER='))
            tag = next(v.split('=', 1)[1] for v in argv if v.startswith('--extra='))
            self.assertEqual(
                c.verify(tag, b'test-key', 'u_test', q['profile_key'], n), (auto, q['cpu_key'])
            )
            self.assertEqual(c.verify(tag, b'test-key', 'u_other', q['profile_key'], n), (False, ''))
            self.assertEqual(c.verify(tag, b'test-key', 'u_test', q['profile_key'], n + 1), (False, ''))
            self.assertEqual(c.verify('', b'test-key', 'u_test', q['profile_key'], n), (False, ''))
        for flag in ['0', '-1', '2.5', 'yes']:
            self.assertRaises(SystemExit, dry, 'source', '--cpus', flag)

    def test_historical(self):
        self.assertEqual(c.quantile({'10': 18, '80': 1, '120': 1}), 8)
        self.assertEqual(c.suggestion({}, 'key'), (2, 0))
        self.assertEqual(c.recommend(8), 10)
        self.assertEqual(c.recommend(8.8), 12)
        data = dict(start=1000, cpu=dict(ts=2200, n=233, first=1002, p95=8, key='k'))
        self.assertFalse(c.completed(data, 1200, 2200, False))
        self.assertFalse(c.completed(data, 300, 1300, True))
        ok = c.completed(data, 1200, 2200, True)
        self.assertEqual(ok['p95'], 8)
        index = c.learn(dict(past={'1': dict(cpu_done=ok, end=2200)}, active={}), {}, {}, 2201)
        self.assertEqual(c.suggestion(index, 'k'), (10, 1))
        old = dict(ts=1, rows=index)
        self.assertEqual(lab_auto.merge_advice(old, old)['rows'], index)

    def test_pressure(self):
        self.assertEqual(a.headroom(48, 30, 3, 0.6, 0.6, 0, False)[1], 'open')
        self.assertEqual(a.headroom(48, 48, 0, 0.6, 0.6, 0, False), (0, 'full'))
        for kw in [
            dict(avg=None),
            dict(current=0.9),
            dict(avg=0.71),
            dict(psi=6),
            dict(blocked=True),
            dict(loans=24),
        ]:
            args = dict(n=48, used=30, loans=3, avg=0.60, current=0.62, psi=0.3, blocked=False)
            self.assertEqual(a.headroom(**dict(args, **kw))[0], 0)

    def test_priority(self):
        self.assertEqual(
            a.ranking(
                {1, 2, 3},
                {0},
                {0: 0.7, 1: 0.1, 2: 0.45, 3: 0},
                {0: 0, 1: 0, 2: 0, 3: 1},
                {1: {0, 1}, 2: {2}, 3: {3}},
                {0},
            ),
            [2, 1, 3],
        )

    def test_time_thresholds(self):
        r = dict(base=2, cap=2, cold=0)
        self.assertEqual(a.gauge(r, 0.9, 5, None), 0)
        self.assertEqual(a.gauge(r, 0.9, 5, [.9, .9, .9]), 1)
        r['cap'] += 1
        self.assertEqual([a.gauge(r, 0.49, 5, None) for _ in range(60)], [0] * 59 + [-1])
        r['cap'] = 2
        self.assertEqual(a.gauge(r, 0.1, 5, None), 0)

    def test_all_cpu_means(self):
        for samples, expected in [
            ([[.95,.55,.75]]*6, 0),
            ([[.9,.7,.8]]*6, 0),
            ([[.85,.85,.67]]*6, 0),
            ([[.71,.71,.71]]*6, 1),
            ([[.50,.95,.725],[.96,.51,.735]]*3, 1),
            ([[.9,.9,.65,.82]]*6, 0),
        ]:
            series = [(5*i,5,x) for i,x in enumerate(samples,1)]
            self.assertIsNone(a.window_mean(series[:-1],25))
            values = a.window_mean(series,30)
            self.assertEqual(a.gauge(dict(base=2,cap=2,cold=0),values[-1],5,values),expected)

    def test_exact_clipped_window(self):
        samples = [(9,9,[.2]),(19,10,[.9]),(30,11,[.9]),(35,5,[.9])]
        self.assertAlmostEqual(a.window_mean(samples,35)[0],(.2*4+.9*26)/30)
        self.assertIsNone(a.window_mean(samples[1:],35))
        self.assertIsNone(a.window_mean(samples[:1]+samples[2:],35))
        self.assertIsNone(a.window_mean([(15,15,[.9]),(30,15,[.9])],30))

    def test_per_job_counter_and_reset(self):
        prev = dict(ts=100,ids=[0,32],core_raw=[0,0])
        for i in range(1,7):
            row = dict(ts=100+5*i,ids=[0,32],core_raw=[4*i,3*i])
            means = a.job_window(row,prev,.7,5,{0:1,32:1})
            prev = row
        self.assertEqual(row['core30'],[.8,.6])
        self.assertEqual(a.gauge(dict(base=2,cap=2,cold=0),.7,5,means),0)
        self.assertIsNone(a.job_window(dict(row,ts=135,ids=[0,33]),prev,.8,5,{}))
        self.assertIsNone(a.job_window(dict(row,ts=135,core_raw=[1,1]),prev,.8,5,{}))

    def test_pressure_reserves_whole_idle_core(self):
        siblings = {k:{k%4,k%4+4} for k in range(8)}
        free = {1,2,3,5,7}
        loads = [.9,.03,.01,.01,.9,.01,.9,.2]
        idle = a.idle_cores(free,siblings,loads,loads)
        self.assertEqual(idle,{1,5})
        self.assertFalse(a.idle_cores(free,siblings,None,loads))
        self.assertEqual(a.decision({},8,.2,.2,24,True,free,idle)[1],'idle_only')
        self.assertEqual(a.decision({},8,.2,.2,24,True,free,set()),(0,'pressure'))
        self.assertEqual(a.decision({},8,.2,.2,24,False,free,idle)[0],0)
        self.assertEqual(a.decision({},8,.7,.2,24,True,free,idle)[0],0)
        self.assertEqual(a.decision({},8,.2,.2,24,True,set(),set())[0],0)

    def test_charge(self):
        base = dict(mode='auto', mean=3.5, peak_cap=5, base=2)

        def cost(x):
            return c.price(x, 2, dict(cpu=10), 30, [30, 20, 10])

        self.assertEqual(cost(base), (35, [30, 35, 10]))
        for kw in [dict(mean=0.0), dict(mode='fixed'), dict(mean=6), dict(base=5), dict(mean=None)]:
            self.assertEqual(cost(dict(base, **kw)), (30, [30, 20, 10]))
        self.assertEqual(c.price(base, 2, dict(cpu=10), 50, [30, 20, 50])[0], 50)
        self.assertEqual(c.record({'jobs': {'5': dict(account='u_me', start=4)}}, '5', 'u_me', 5), {})
        self.assertEqual(c.telemetry(dict(node='n', ts=5), 'n', 70), {})

    def test_pairs(self):
        def gen(pair):
            return [
                dict(
                    end=5000 * i,
                    cpu_done=dict(
                        key=k, base=2, node='n', seconds=1000 if mode == 'solo' else pair, group=mode
                    ),
                )
                for i in (1, 2, 3)
                for k, other in [('a', 'b'), ('b', 'a')]
                for mode in ('solo', other + '.2')
            ]

        k = c.pair_key('n', 'b.2', 'a.2')
        self.assertTrue(c.pair_advice(gen(900))[k]['allow'])
        self.assertFalse(c.pair_advice(gen(1400))[k]['allow'])
        self.assertFalse(c.pair_advice(gen(900)[:4]))

    def test_cgroups(self):
        self.assertEqual(a.cpulist('1,3-5,12'), {1, 3, 4, 5, 12})
        row = dict(total=2, ids=[1, 2, 4], inode=1, start=60, submit=2, key='abc', account='active')
        before = dict(row, base_ids=[1, 2])
        self.assertTrue(a.registered(row, before))
        for k in ['start', 'key', 'account', 'inode', 'submit', 'ids']:
            self.assertFalse(a.registered(row, dict(before, **{k: 9 if k != 'ids' else [1, 2]})))

    def test_legacy(self):
        for j in ('998', 'not_numeric'):
            self.assertFalse(c.follow_cpuset(j, 'no such host'))
        req = dry('source', '--cpus', '4')
        req.pop('cpu_auto')
        req.pop('cpu_key')
        rc, submit = broker('source', req)
        self.assertFalse(any(x.startswith('--extra') for x in submit.call_args.args[0]))

    def test_no_history_based_on_incomplete_samples(self):
        r = dict(start=0, cpu=dict(n=100, first=2, ts=1150, p95=8, key='key'))
        self.assertIsNone(c.completed(r, 1200, 1200, True))
        r['cpu']['n'] = 239
        r['cpu']['ts'] = 40
        self.assertIsNone(c.completed(r, 1200, 1200, True))

    def test_loan_lifecycle(self):
        self.loan_lifecycle(0)

    def test_high_pressure_with_spare_physical_cpu(self):
        self.loan_lifecycle(25)

    def test_slow_queue_does_not_break_windows(self):
        self.loan_lifecycle(25, slow=True)

    def loan_lifecycle(self, psi, slow=False):
        # Exercise the real time-window policy with synthetic scheduling and CPU counters.
        with tempfile.TemporaryDirectory() as td, contextlib.ExitStack() as ctx:
            d = Path(td)
            (d / 'secret').write_bytes(b'test-key')
            now = 1000
            ticks = 0
            q = {}
            dirs = {}
            masks = {}
            used = {}

            def add(j, mask, mode):
                folder = d / j
                folder.mkdir()
                dirs[j] = folder
                masks[folder] = set(mask)
                used[folder] = 0
                q[j] = dict(
                    total=len(mask),
                    state='R',
                    profile='p',
                    start=now,
                    submit=now,
                    account='u_test',
                    request=len(mask),
                    method=mode,
                )

            def apply(p, inode, base, old, new):
                self.assertEqual(p, dirs['1'])
                self.assertEqual(base, {0, 1})
                self.assertEqual(p.stat().st_ino, inode)
                self.assertEqual(old, masks[p])
                self.assertTrue(new >= base)
                masks[p] = new

            def slow_queue():
                nonlocal now
                if slow:
                    now += .4
                return q.copy()

            add('1', [0, 1], True)
            ctx.enter_context(patch.object(a.time, 'time', lambda: now))
            ctx.enter_context(patch.object(c, 'STATE', d / 'state.json'))
            ctx.enter_context(
                patch.multiple(
                    a,
                    NODE='gpud',
                    SECRET=d / 'secret',
                    mask=lambda p, *args: masks.get(p, set(range(8))),
                    topology=lambda cpus: ({i: 0 for i in cpus}, {i: {i} for i in cpus}),
                    counters=lambda cpus: {i: (ticks, ticks * (.1 if i < 2 else .95)) for i in cpus},
                    core_usage=lambda p, ids: [now*.99 for i in ids] if slow else None,
                    pressure=lambda: psi,
                    queue=slow_queue,
                    paths=lambda: dirs.copy(),
                    markers=lambda q, w, k: {j: (q[j]['method'], 'a' * 32) for j in w},
                    usage=lambda p: used[p],
                    change=apply,
                    snapshot=lambda p: dict(level='ok', ts=now),
                )
            )
            agent = a.Agent(True)

            def advance(n, load):
                nonlocal ticks, now
                for _ in range(n):
                    if slow:
                        now = 1000 + ticks / 100
                    ticks += 500
                    now += 5
                    for folder in used:
                        used[folder] += 5 * load if folder == dirs['1'] else 0.1
                    agent.tick()
                return masks[dirs['1']]

            self.assertEqual(advance(60, 1.9), {0, 1})
            self.assertEqual(advance(1, 1.9), {0, 1, 2})
            self.assertEqual(json.loads((d / 'state.json').read_bytes())['gate'],
                             'idle_only' if psi else 'open')
            if slow:
                return
            add('2', [2, 3], False)
            self.assertEqual(advance(1, 1.6), {0, 1, 4})
            add('3', [4, 5, 6, 7], False)
            self.assertEqual(advance(1, 1.6), {0, 1, 4})
            self.assertEqual(json.loads((d / 'state.json').read_bytes())['gate'], 'shared')
            self.assertEqual(advance(59, 0.1), {0, 1, 4})
            self.assertEqual(advance(1, 0.1), {0, 1})
            self.assertEqual(advance(60, 0.1), {0, 1})
            self.assertEqual(masks[dirs['2']], {2, 3})

    def test_registered_submit_fallback(self):
        m = c.tag(b'example', 'u_test', 'a' * 32, 'b' * 32, 2, True)
        tail = (
            f' --extra={m} --qos=q_test --comment=LAB_OWNER=test;LAB_TARGET=auto;LAB_KEY='
            + ('a' * 32)
            + ';'
        )
        self.assertEqual(a.trailing_marker('sbatch -J test' + tail), m)
        self.assertEqual(a.trailing_marker('sbatch -J test' + tail + ' --output=/dev/null'), '')
        self.assertEqual(a.trailing_marker('sbatch --extra=' + m), '')
        self.assertEqual(c.verify(m, b'wrong', 'u_test', 'a' * 32, 2), (False, ''))
