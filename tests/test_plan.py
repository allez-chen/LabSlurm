"""Offline broker shims. No user files, service mutation, or real sbatch."""

from pathlib import Path as P
from unittest.mock import patch, Mock
from types import SimpleNamespace as NS
import sys, json, io, contextlib, subprocess, tempfile, unittest

base = P(__file__).resolve().parent
sys.path[:0] = [str(base / 'source')]
import lab_billing_identity as billing
import lab_plan as plan, lab_auto, lab_drain, lab_observations as obs, lab_pending as watcher
import lab_job_events

A = 'gpua'
B = 'gpub'
C = 'gpuc'
D = 'gpud'
units = {'source': 4}
members = {n: dict(user='test', uid=10012) for n in plan.PART}
stub = NS(
    resolve=lambda *args: ('test', members),
    environment=lambda arg: {},
    caller_login=lambda uid: 'test',
    seal=lambda *args: 'authenticated',
)
modules = dict(
    lab_route=stub,
    lab_billing_identity=billing,
    lab_auto=lab_auto,
    lab_drain=lab_drain,
    lab_plan=plan,
    lab_observations=obs,
)
now = 1702590687


def load(branch, filename):
    p = base / branch / filename
    obj = {'__name__': 'testmodule', '__file__': str(p)}
    t = p.read_text().replace('/etc/slurm/slurm.conf', str(base / branch / 'slurm.conf'))
    with patch.dict(sys.modules, modules), patch.object(sys, 'path', sys.path[:]):
        exec(compile(t, str(p), 'exec'), obj)
    return obj


def dry(branch, *options, accepted=None):
    args = ['lab-submit', '--dry-run', *options, '--', 'python', 'example.py']
    prog = load(branch, 'lab-submit')
    import time
    ts = time.time()
    states = {n: dict(node=n, guard=dict(node=n, timestamp=ts, clear=True, gpu_ok=True),
                      storage=dict(node=n, timestamp=ts, disks={
                          k: dict(level='ok') for k in lab_drain.DISKS}))
              for n in plan.PART}
    prog.update(local_node_name=lambda: A, load_states=lambda: states)
    buf = io.StringIO()
    with patch.object(sys, 'argv', args), patch.object(
        lab_auto, 'load_index', return_value={}
    ), patch.object(lab_auto, 'fingerprint', return_value='f' * 32), contextlib.redirect_stdout(
        buf
    ), contextlib.redirect_stderr(
        buf
    ):
        with patch.dict(
            sys.modules,
            lab_candidate=NS(
                entry=lambda args: "",
                eligible=lambda broker, nodes, *a: [
                    n for n in nodes if accepted is None or n in accepted
                ],
            ),
        ):
            prog['main']()
    return json.loads(buf.getvalue().split('DRY-RUN (broker): ')[1])


def broker(branch, req):
    call = Mock(return_value=NS(returncode=0, stdout='Submitted batch job 1234\n', stderr=''))
    prog = load(branch, 'lab-broker-submit.py')
    prog.update(
        KEY_PATH=NS(read_text=lambda **kw: 'test-key'), ensure_per_user_account=lambda _: 'u_test'
    )
    with patch.dict(sys.modules, dict(modules, lab_recovery=NS(submit=call))), patch.object(
        lab_drain, 'require_submit'
    ), patch.object(lab_job_events, 'gpu_retries', return_value={}), patch.object(
        subprocess, 'run', side_effect=AssertionError('no system call')
    ), contextlib.redirect_stdout(
        io.StringIO()
    ), contextlib.redirect_stderr(
        io.StringIO()
    ):
        rc = prog['_execute_request'](A, 'test', 10012, [], json.dumps(req))
    return rc, call


class Submission(unittest.TestCase):
    def setUp(self):
        c = contextlib.ExitStack()
        self.addCleanup(c.close)
        p = P(c.enter_context(tempfile.TemporaryDirectory()))
        c.enter_context(patch.object(plan, 'STATE', p))
        c.enter_context(patch.object(plan, 'HOME', p))

    def test_cpu_only_submission_and_accounting_metadata(self):
        import lab_hold, lab_slurm_gres, lab_elastic, lab_recovery
        for opts in ([], ['--strict', A], ['-w', B, '--mem', '9G', '--cpus', '5'], ['--strict-mem']):
            req = dry('source','--cpu-only',*opts)
            self.assertEqual((req['gres'],req['gpus'],req['vram_gib']),('none',0,0))
            self.assertFalse(req['use_mps'])
            self.assertNotIn('placement',req)
            self.assertEqual(req['cpu_auto'], '--cpus' not in opts)
            with patch.object(stub, 'seal', return_value='authenticated') as seal:
                code, submit = broker('source',req)
                self.assertEqual(code,0)
                payload = json.loads(seal.call_args.args[-1])
            self.assertTrue(payload['cpu_only'])
            self.assertEqual(payload['gpu_count'],0)
            self.assertFalse(payload['exclusive_gpu'])
            sb, script, *rest = submit.call_args.args
            self.assertFalse(any(x.startswith('--gres') for x in sb))
            self.assertNotIn('lab-placement',script)
            self.assertTrue(any(x.startswith('--extra=cpu1-') for x in sb))
            self.assertEqual(billing.dispatch_owner(' '.join(sb)),'test')
            tag = sb[-1][len('--comment='):]
            uid = lab_hold.DISPATCH
            self.assertTrue(lab_slurm_gres.cpu_only(uid,'N/A',tag))
            for invalid in (('12345','N/A',tag),(uid,'gres/shard:1',tag),(uid,'N/A',tag+'x')):
                self.assertFalse(lab_slurm_gres.cpu_only(*invalid))
            line = f'345|{uid}|gpua|4096M|2|u_test|2026-12-30T02:00:00|2026-12-30T01:00:00|N/A|R|{tag}'
            with patch.object(lab_elastic,'cmd',return_value=line), patch.object(lab_elastic,'CUTOVER',1):
                self.assertEqual('345' in lab_elastic.joblist(A), '--strict-mem' not in opts)
            with patch.object(lab_recovery,'primary',side_effect=AssertionError), \
                    patch.object(lab_recovery.subprocess,'run') as run:
                lab_recovery.submit(sb,script,*rest)
                run.assert_called_once_with(sb,input=script,text=True,capture_output=True)

    def test_cpu_only_invalid_combinations(self):
        for flag in (['--vram','12'],['--gpus','1'],['--compute','auto'],['--exclusive-gpu'],
                     ['--type','C'],['--check-nccl'],['--prefer',B]):
            with self.assertRaises(SystemExit):
                dry('source','--cpu-only',*flag)
        req = dry('source','--cpu-only')
        for change in (dict(gres='gpu:1'),dict(gpus=1),dict(gpus=False),dict(cpu_only=1),
                       dict(placement={}),dict(vram_gib=1),dict(use_mps=True),dict(check_nccl=True),
                       dict(cmd=['env','/opt/lab-slurm/bin/lab-shared-mps','run']),
                       dict(cpu_only=False),dict(cpus=256)):
            code, submit = broker('source',dict(req,**change))
            self.assertEqual(code,1,change)
            submit.assert_not_called()

    def test_cpu_only_requires_real_device_denial(self):
        cli = load('source','lab-dispatch-exec.py')
        import os
        with tempfile.TemporaryDirectory() as tmp, patch.object(os,'geteuid',return_value=1111):
            directory = P(tmp)
            (directory/'nvidia0').touch()
            env = dict(CUDA_VISIBLE_DEVICES='3', CUDA_MPS_PIPE_DIRECTORY='stale')
            self.assertFalse(cli['cpu_isolated'](env,directory))
            with patch.object(os,'open',side_effect=PermissionError):
                self.assertFalse(cli['cpu_isolated'](dict(SLURM_JOB_GPUS='0'),directory))
                self.assertTrue(cli['cpu_isolated'](env,directory))
            self.assertEqual(env,dict(CUDA_VISIBLE_DEVICES='', NVIDIA_VISIBLE_DEVICES='void'))

    def test_modes(self):
        for b in units:
            for mode in (
                [],
                ['--strict', A],
                ['-w', A],
                ['--prefer', B],
                ['--prefer', B, '--prefer-wait', '20s'],
            ):
                req = dry(b, '--vram', '10', *mode)
                code, submit = broker(b, req)
                self.assertEqual(code, 0)
                submit.assert_called_once()
                sb, script, *_ = submit.call_args.args
                if mode and mode[0] != '--prefer':
                    self.assertEqual(req['nodes'], [A])
                    self.assertIn('-w', sb)
                elif mode:
                    self.assertEqual(sb[sb.index('-p') + 1], 'pro6000')
                    self.assertNotIn('-w', sb)
                    parsed = plan.decode(script.splitlines()[1].encode(), sb[-1][10:], b'test-key')
                    wait = parsed['wait']
                    self.assertEqual(wait, 20 if len(mode) > 2 else 300)
                    row = dict(nodes=[B], start=now, width=parsed['widths'][B], priority=2)
                    self.assertIsNone(watcher.next_spec(row, parsed, now + wait - 1, {}, set(), {}))
                    self.assertEqual(
                        set(
                            watcher.next_spec(row, parsed, now + wait, {}, set(), {})[0]
                            .split('=')[1]
                            .split(',')
                        ),
                        set(plan.NODE),
                    )
                else:
                    self.assertEqual(set(req['nodes']), set(plan.PART))
                self.assertIn('--time=7-00:00:00', sb)

    def test_filtered(self):
        req = dry('source', '--vram', '10', '--prefer', B, accepted=[A, C])
        self.assertEqual(set(req['nodes']), {A, C})
        self.assertEqual(req['placement']['prefer'], '')
        self.assertEqual(set(req['placement']['widths']), {A, C})
        self.assertEqual(broker('source', req)[0], 0)
        self.assertRaises(SystemExit, dry, 'source', '--vram', '10', '--strict', B, accepted=[A, C])
        self.assertRaises(SystemExit, dry, 'source', '--vram', '10', accepted=[])

    def test_bad(self):
        for options in [
            ('--prefer', B, '-w', A),
            ('--prefer-wait', '2'),
            ('--prefer', A, '--prefer-wait', '-1'),
        ]:
            self.assertRaises(SystemExit, dry, 'source', '--vram', '10', *options)

    def test_heavy(self):
        for b, u in units.items():
            req = dry(b, '--vram', '10', '--compute', 'heavy')
            self.assertEqual(
                req['placement']['widths'],
                {A: 5, B: 20, C: 12, D: 4} if u == 4 else {A: 9, B: 40, C: 24, D: 8},
            )
            rc, sub = broker(b, req)
            self.assertEqual(rc, 0)
            sub.assert_called_once()
            sb, script, *_ = sub.call_args.args
            parsed = plan.decode(script.splitlines()[1].encode(), sb[-1][10:], b'test-key')
            self.assertEqual(set(parsed['widths']), set(plan.PART))
            for n in members:

                def fits(site, *args):
                    return 3 if site == n else 0

                sites, count = plan.select(parsed, now, 400, current=parsed['widths'][B], fit=fits)
                self.assertEqual(sites, [n])
                self.assertEqual(count, parsed['widths'][n])
            self.assertIsNone(plan.decode(script.splitlines()[1].encode(), sb[-1][10:], b'wrong-key'))
            req['placement']['widths'][A] = 1
            self.assertEqual(broker(b, req)[0], 1)

    def test_boundaries(self):
        for branch, unit in units.items():
            for v in [1, 4, 10, 29, 30, 31, 32, 47, 48, 49, 92, 95, 96]:
                for flag in [
                    [],
                    ['--compute', 'heavy'],
                    ['--type', 'CG'],
                    ['--exclusive-gpu'],
                    ['--no-mps'],
                ]:
                    with self.subTest(branch=branch, v=v, flag=flag):
                        req = dry(branch, '--vram', str(v), *flag)
                        rc, call = broker(branch, req)
                        self.assertEqual(rc, 0)
                        call.assert_called_once()
                        for n, w in req['placement']['widths'].items():
                            size = plan.HARDWARE[n][0]
                            self.assertTrue(v <= unit * w <= size)
                            if unit == 2:
                                self.assertNotEqual(unit * w, size - 2)

    def test_multi_default_and_opt_out(self):
        req = dry('source', '--vram', '7', '--gpus', '2')
        self.assertEqual(req['gres'], 'shard:4')
        self.assertFalse(req['use_mps'])
        self.assertFalse(req['placement']['exclusive'])
        self.assertEqual(set(req['placement']['widths'].values()), {2})
        rc, call = broker('source', req)
        self.assertEqual(rc,0)
        args=call.call_args.args[0]
        self.assertIn('--gres=shard:4',args)
        self.assertIn('LAB_MPS=0;LAB_VRAM=7;LAB_GPUS=2;',args[-1])
        for bad in [dict(req,gres='shard:3'), dict(req,gpus=3)]:
            rc,call=broker('source',bad)
            self.assertNotEqual(rc,0)
            call.assert_not_called()
        full=dry('source','--vram','7','--gpus','2','--exclusive-gpu')
        self.assertEqual(full['gres'],'gpu:2')
        self.assertEqual(broker('source',full)[0],0)

    def test_validate_share_shape_before_execution(self):
        import lab_launch_trace as trace
        def slots(row):
            return trace.shard_slots('   Nodes=test CPU_IDs=1 Mem=12 GRES=shard:4('+row+')','test',2,2)
        self.assertEqual(slots('2/8,0/8,2/8,0/8'),['0','2'])
        for wrong in ['3/8,1/8','4/8,0/8','2/8','2/8,2/1','2/8,x/8']:
            self.assertIsNone(slots(wrong))

    def test_exclusive_budget_is_not_card_size(self):
        req = dry('source', '--vram', '12', '--exclusive-gpu')
        self.assertEqual(req['vram_gib'], 12)
        self.assertEqual(req['gres'], 'gpu:1')
        self.assertFalse(req['use_mps'])
        for node, width in req['placement']['widths'].items():
            self.assertEqual(width * req['placement']['unit'], plan.HARDWARE[node][0])
        rc, call = broker('source', req)
        self.assertEqual(rc, 0)
        self.assertIn('LAB_VRAM=12;', call.call_args.args[0][-1])

    def test_guaranteed_gap(self):
        p = dict(prefer='', whole=False, widths={A: 2, B: 2}, mps=True, unit=4)
        q = {B: dict(width=21, expected=now + 800)}
        for duration, expected in [('00:10:00', [B]), ('00:15:00', []), ('7-00:00:00', [])]:
            self.assertEqual(plan.initial_hint(p, now, duration, q, {}, lambda *a: 3), expected)
        self.assertFalse(plan.initial_hint(p, now, '5', q, {}, lambda *a: 1))

    def test_start_race(self):
        job = dict(id='789')
        with patch.object(watcher.lab_edit, 'lock', return_value=contextlib.nullcontext()), patch.object(watcher, 'query', return_value=[]), patch.object(
            subprocess, 'run', side_effect=AssertionError('no mutation')
        ):
            self.assertEqual(watcher.amend(job, [], b'k', {}), 'changed')

    def test_time_auto(self):
        self.assertEqual(dry('source', '--time', 'auto')['time_limit'], '7-00:00:00')
        self.assertEqual(dry('source', '--time', '00:15:00')['time_limit'], '00:15:00')

    def test_count(self):
        self.assertEqual(obs.occupancy([dict(job_id=51)] * 4, [{'id': 51}]), 1)
        self.assertEqual(
            obs.occupancy([dict(job_id=51), dict(job_id=52), dict(job_id=None)], [{'id': 51}]), 3
        )
        self.assertEqual(obs.occupancy([], [{'id': 100}]), 1)

    def test_windows(self):
        current = {}
        rows = []
        for delta in range(0, 3601, 15):
            x = dict(
                ts=now + delta,
                card='x',
                keys=['k'],
                group='q',
                size=1,
                mps=1,
                starts=[now],
                metrics=dict(vram_mib=delta, gpu_pct=60),
            )
            rows.extend(obs.advance(current, {'x': x}, now + delta))
        self.assertEqual(set(r['period'] for r in rows), set(obs.WINDOWS))
        self.assertEqual(rows[-1]['metrics']['vram_mib']['peak'], 3600)
        self.assertEqual(obs.advance(current, {'x': x}, now + 3600), [])
        y = dict(x, group='r', ts=now + 3615)
        self.assertEqual(obs.advance(current, {'x': y}, now + 3615)[0]['period'], 'segment')

    def test_forecasts(self):
        self.assertEqual(obs.prediction([(j, j + 1, 120) for j in range(10)])['seconds'], 420)
        f = lambda owner, name: obs.families(owner, name, 2, 16, 1, A)
        self.assertEqual(f('a', 'go2-train-25k-seed1'), f('a', 'go2-train-25k-seed2'))
        self.assertFalse(set(f('a', 'go2-train-25k-seed1')) & set(f('b', 'go2-train-25k-seed1')))
        self.assertFalse(set(f('a', 'go2-train-25k')) & set(f('a', 'go2-train-5k')))


if __name__ == '__main__':
    unittest.main()
