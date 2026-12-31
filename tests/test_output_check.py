"""Output authorization and classification regressions. No live broker, scheduler or GPU."""

import json
import runpy
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent / 'source'))
import lab_candidate as c
import lab_failure as fail
import lab_output_check as out
import lab_job_events as events


class OutputTests(unittest.TestCase):
    def test_cache_identity_through_wrappers(self):
        launcher = Path(__file__).resolve().parent / 'source/lab-dispatch-exec.py'
        check = runpy.run_path(str(launcher))['launches_mps']
        mps = '/opt/lab-slurm/bin/lab-shared-mps'
        pool = '/opt/lab-slurm/bin/lab-pool-exec'
        for prefix in ([], [pool, '--local-first', '--'], [pool, '--out-dir', 'logs', '--']):
            for env in ([], ['env'], ['/usr/bin/env', 'X=a=b'], ['env', 'A=', 'LAB_ACL_LAYOUT=2']):
                self.assertTrue(check(prefix + env + [mps, 'python']))
                self.assertFalse(check(prefix + env + ['python', mps]))
        self.assertFalse(check(['env', 'A=1']))

    def test_stdin_sbatch_forwarded_once(self):
        import io
        wrapper = runpy.run_path(str(Path(__file__).parent / 'source/sbatch'))
        with tempfile.TemporaryDirectory() as work:
            script = Path(work) / 'job.sh'
            script.write_text('#!/bin/sh\n#SBATCH -p gpu-all\ntrue\n')
            for args, rewritten in (([], False), (['--time=00:10:00'], False),
                    (['--wrap', 'true'], True), (['-p', 'gpu-all'], True),
                    ([str(script)], True)):
                stdin = io.StringIO(script.read_text())
                with patch.object(os, 'execv') as forward, patch.dict(os.environ, {}, clear=True), \
                        patch.object(sys, 'argv', ['sbatch', *args]), patch.object(sys, 'stdin', stdin):
                    wrapper['main']()
                    forward.assert_called_once()
                    self.assertEqual(stdin.tell(), 0)
                    actual = forward.call_args.args[1][1:]
                    if rewritten:
                        self.assertEqual(actual[:2], ['-p',wrapper['ALL_EXACT_PARTS']])
                    else:
                        self.assertEqual(actual, args)

    def test_colon_output_acl_scope_and_route(self):
        import lab_output as route
        import lab_storage_gate as gate
        client = runpy.run_path(str(Path(__file__).parent / 'source/lab-storage-client.py'))
        with tempfile.TemporaryDirectory() as tmp, patch.object(route,'SHARED',Path(tmp)), \
                patch.object(os,'geteuid',return_value=1103), patch.object(os.path,'ismount',return_value=True), \
                patch.object(route,'order',return_value=['p_5090']), patch.object(gate,'verify_routes'):
            client['targets'].__globals__.update(ROOTS={tmp:'p_5090'}, cache_scopes=lambda _:None)
            paths = [str(Path(tmp)/'alice/runs'/leaf) for leaf in ('run','08:10:00')]
            for i, dirs in enumerate((paths, paths[::-1])):
                for mode in ('--explicit-only', '--local-first'):
                    cmd = [route.LAUNCH,mode,'--out-dir',dirs[0],'--out-dir',dirs[1],'--']
                    inner = ['env','LAB_OUTPUT_PARENTS_V1='+json.dumps(dirs)]
                    if i:
                        inner.append('LAB_MPS_OUT_DIR='+tmp)
                    routed=[]
                    with patch.dict(os.environ,{},clear=True):
                        result,_ = route.prepare(cmd+inner+[route.MPS,'python'],tmp+'/log','alice',
                            'gpua','42',{},str,routed=routed,shared_home=False)
                        env = dict(x.split('=',1) for x in result[1:result.index(route.MPS)])
                        self.assertEqual(json.loads(env['LAB_MPS_OUTPUTS_JSON']),[paths[1]])
                        self.assertEqual(env['LAB_MPS_EXTRA_DIRS'],paths[0])
                        self.assertEqual(json.loads(env['LAB_OUTPUT_PARENTS_V1']),dirs)
                        self.assertEqual(routed[-2:],dirs)
                        os.environ.update(env)
                        scopes = client['targets']([])['p_5090','alice']
                        for leaf in ('run','08:10:00'):
                            self.assertIn(('dest','runs/'+leaf),scopes)
                        ordinary,_ = route.prepare(cmd+['python'],tmp+'/log','alice','gpua',
                            '42',{},str,shared_home=False)
                        self.assertEqual(ordinary,['python'])

    def test_readonly_and_cleanup(self):
        with tempfile.TemporaryDirectory() as td:
            with patch.object(out, 'check_directory', side_effect=AssertionError('read-only')):
                status, identity = out.output_status(td)
                self.assertEqual(status, 'ok')
                self.assertEqual(out.output_status(td + '/new')[0], 'defer')
                self.assertEqual(out.output_status(td, True, [-1, -1])[0], 'output')
            self.assertEqual(out.output_status(td, True, identity)[0], 'ok')
            self.assertEqual(os.listdir(td), [])

    def test_no_cleanup_after_collision(self):
        with tempfile.TemporaryDirectory() as td, patch.object(os, 'urandom', return_value=bytes(16)):
            name = Path(td) / ('.lab-check-' + '00' * 16)
            name.mkdir()
            self.assertEqual(out.output_status(td, True)[0], 'io')
            self.assertTrue(name.is_dir())

    def test_hint_only(self):
        with tempfile.TemporaryDirectory() as td:
            script = Path(td) / 'job.sh'
            script.write_text('mkdir -p "$ROOT/jobs/$SLURM_JOB_ID"\nexit 1')
            self.assertIn('jobs', out.hints(['bash', str(script)], str(script), []))
            self.assertNotIn('jobs', out.hints(['bash', str(script)], str(script), [td + '/jobs']))
            self.assertIn('--save-dir', out.hints(['train', '--save-dir=abc'], '', []))
            self.assertFalse((Path(td) / 'jobs').exists())

    def test_classification(self):
        line = b'mkdir: cannot create directory jobs/1: Permission denied'
        mps = b'[lab-shared-mps] Attached to live MPS control (test)\n'
        self.assertEqual(fail.classify(mps + line), 'mps_output')
        self.assertEqual(fail.classify(line), 'access')
        self.assertEqual(
            fail.classify(mps + b'PermissionError: [Errno 13] Permission denied: file'), 'access'
        )
        self.assertEqual(
            fail.classify(mps + b'os.makedirs(path)\nPermissionError: [Errno 13] Permission denied'),
            'mps_output',
        )
        self.assertEqual(
            fail.classify(mps + b'[lab-mps] mps_output_denied: cannot create under --out-dir'),
            'mps_output',
        )
        self.assertEqual(
            fail.classify(mps + b'PermissionError: [Errno 13] Permission denied: /a/.cache/lock'),
            'cache',
        )
        self.assertEqual(fail.classify(mps + b'CUDA out of memory'), 'gpu_oom')
        with tempfile.TemporaryFile() as fd:
            fd.write(mps + b'\n' * 70000 + line)
            fd.flush()
            self.assertEqual(fail.tag(fd.fileno(), 0), 'mps_output')
            self.assertEqual(fail.tag(fd.fileno(), len(mps)), 'access')

    @patch.dict(events.HISTORY, {('51214', 'gpua', 1702620332, 1702620333): 'mps_output'}, clear=True)
    def test_precise_history(self):
        x = dict(
            j='51214',
            node='gpua',
            st='FAILED',
            start=1702620332,
            end=1702620333,
            exit='1:0',
            sub=1702620332,
            elapsed=1,
            reason='None',
            machine=False,
        )
        item = [('gpua', 1702620333, 'diag:1702620332:access')]
        self.assertEqual(events.classification(x, item)[0], 'MPS 输出目录权限不足')
        self.assertEqual(events.classification(dict(x, j='51215'), item)[0], '访问权限不足')

    def test_non_mps_and_preview(self):
        args = SimpleNamespace(dry_run=True, output='', extra_dirs='')
        nodes = ['gpua', 'gpuc']
        mps = nodes[:1]

        def result(reason):
            return SimpleNamespace(stdout=json.dumps(dict(zip(nodes, [reason, 'ok']))))

        with patch.object(
            c.subprocess,
            'run',
            side_effect=[result('preview_output'), result('mps_output'), result('ok')],
        ):
            self.assertEqual(c.eligible('bin', nodes, args, [], ['train'], mps), nodes)
            args.dry_run = False
            self.assertEqual(c.eligible('bin', nodes, args, [], ['train'], mps), nodes[1:])
            self.assertEqual(c.eligible('bin', nodes, args, [], ['train'], mps), nodes[1:])

    def test_relay_schema(self):
        nodes = ['gpua', 'gpub']
        targets = {n: dict(user='fixture', uid=12001) for n in nodes}
        data = dict(
            nodes=nodes,
            mps_nodes=nodes[:1],
            probe='preview',
            exe='/bin/true',
            script='',
            cwd='/tmp',
            dirs=[],
            inputs=[],
            output='/dev/null',
            environment={'PATH': '/usr/bin'},
        )

        def relay(n, request):
            return json.loads(json.dumps(request))['fields']['probe']

        with patch.object(c.route, 'resolve', return_value=('fixture', targets)), patch.object(
            c, 'relay', side_effect=relay
        ):
            self.assertEqual(
                c.inspect_nodes(nodes[0], 'fixture', 12001, json.dumps(data)),
                dict(zip(nodes, ['preview', 'off'])),
            )

    def test_retry_only_before_probe(self):
        import subprocess

        response = SimpleNamespace(stdout='{}')
        refused = subprocess.CalledProcessError(
            1, 'broker', stderr='当前没有可接单的主控制器，未提交新作业。'
        )
        other = subprocess.CalledProcessError(1, 'broker', stderr='invalid binding')
        with patch.object(c.time, 'sleep'), patch.object(
            c.subprocess, 'run', side_effect=[refused, response, other]
        ) as run:
            self.assertIs(c.request_check('broker', {}), response)
            self.assertRaises(subprocess.CalledProcessError, c.request_check, 'broker', {})
            self.assertEqual(run.call_count, 3)
            self.assertTrue(all(a.args[0] == ['broker', '--check-nodes'] for a in run.call_args_list))


class RuntimeSafetyTests(unittest.TestCase):
    def test_xid_teardown(self):
        import time
        import lab_failure_feed as feed

        ts = 1700000000
        prefix = time.strftime('[%Y-%m-%d %H:%M:%S', time.localtime(ts))
        lines = [
            prefix + '.001 Server 8] Client {PID: 1, Context: 2} encountered a fatal GPU error.',
            prefix + '.001 Server 9] Client {PID: 3, Context ID: 2} on device 0 to be torn down',
            prefix + '.001 Server 8] Client {PID: 2, Context ID: 2} on device 0 to be torn down',
        ]
        self.assertEqual(feed.teardown(lines, ts, 1), {1: 'fatal', 2: 'impact'})
        self.assertFalse(feed.teardown(lines, ts + 5, 1))
        self.assertFalse(feed.teardown(lines, ts, 2))
        snap = dict(hist=[[ts-1, {'g': [[i, str(i), True] for i in (1, 2, 3)]}]])
        journal = [dict(MESSAGE='NVRM: Xid (PCI:0000:ab:00): 31, pid=1, name=python',
                        __REALTIME_TIMESTAMP=ts * 1000000)]
        with patch.object(feed, 'mps_tail', return_value=lines):
            out = feed.update(snap, {}, journal, {'0000:ab:00': 'g'}, ts)
        self.assertEqual(set(out['events']), {('1', ts, 'xid_fatal:31'),
                         ('2', ts, 'xid_impact:31'), ('3', ts, 'xid_peer:31')})
        row = dict(st='FAILED', exit='1:0', machine=False, node='a', j='2',
                   start=ts-100, end=ts+4, reason='', elapsed=104)
        self.assertEqual(events.classification(row, [('a', ts, 'xid_impact:31')])[0], 'MPS 同卡连带退出')
        row['end'] += 40
        self.assertNotEqual(events.classification(row, [('a', ts, 'xid_impact:31')])[0], 'MPS 同卡连带退出')

    def test_quarantine(self):
        import lab_failure_feed as feed

        d = dict(probe_ok=True, apps_query_ok=True, gpus=[
            dict(uuid='g', mem_total_mib=5000, mem_free_mib=4000, compute_default=True)])
        journal = [dict(MESSAGE='NVRM: Xid (PCI:ab:00): 31', __REALTIME_TIMESTAMP=100000000)]
        state = {}

        def sample(now, ts, ok=True):
            nonlocal state
            d['data_timestamp'] = ts
            state = feed.health(state, d, journal, {'ab:00': 'g'}, now, ok)
            return state['g']['count']

        with patch.object(feed, 'recovered', return_value={'g'}), patch.object(feed, 'mps_ready', return_value=True):
            self.assertEqual(sample(100, 100), 0)
            self.assertEqual(sample(115, 115), 1)
            self.assertEqual(sample(120, 115), 1)
            self.assertEqual(sample(130, 130), 2)
            self.assertEqual(sample(145, 145), 2)
            self.assertEqual(sample(160, 160, False), 0)
            self.assertEqual(sample(175, 175), 1)
            self.assertEqual(sample(190, 190), 2)
            self.assertEqual(sample(205, 205), 3)
            self.assertEqual(sample(220, 220), 3)
            journal[0]['__REALTIME_TIMESTAMP'] = 221000000
            self.assertEqual(sample(221, 221), 0)

    def test_startup_shared_gpu(self):
        import lab_idle as idle

        prev = {}
        for ts in (100, 115, 130):
            prev = idle.transition(prev, ts, ['a', 90], [1, ts, 0, True, 0], [(93, [1200])])
        self.assertEqual(idle.alerts({'1': prev}, 131)['1']['reason'], 'startup_nfs')
        self.assertFalse(idle.alerts({'1': prev}, 180))
        self.assertNotIn('reason', idle.transition(prev, 145, ['a', 90], [1, 1, 0, False], [(93, [1200])]))

    def test_cgroup_io_only(self):
        import lab_idle as idle

        prev = {}
        for ts in (100, 115, 130, 145):
            prev = idle.transition(prev, ts, ['a', 90], [1, ts, 0, False, ts*250000], [(90, [])])
        self.assertEqual(prev['reason'], 'startup_io')
        self.assertNotEqual(idle.transition(prev, 210, ['a', 90], [1, 5, 0, False], [(90, [])])['reason'], 'startup_io')

    def test_stall_is_per_client_and_requires_a_receipt(self):
        import lab_idle as idle
        import lab_notice_jobs as notices
        key = ['gpua', 100, 121, '1093', 'u_alice', [1]]
        points = [[110, 1, 30000]]
        def sample(prev, ts, busy=90, progress=points, *, identity=key, mem=7986,
                   client=444, main=1.0, writes=1, nfs=False):
            metrics = [121, ts*1.06, ts*500, nfs, 0, [client, 5, ts*main], ts*writes, ts]
            return idle.transition(prev, ts, identity, metrics, [(busy, [mem])], progress)

        for busy in (0, 93):
            row = {}
            for t in range(500, 1400, 15):
                row = sample(row, t, busy)
                self.assertNotIn('1', idle.alerts({'1':row}, t))
            row = sample(row, 1400, busy)
            self.assertEqual(idle.alerts({'1':row}, 1401)['1']['reason'],'stall')
            self.assertFalse(idle.badge(dict(id='1',state='R'),{'1':row}))
            self.assertFalse(idle.alerts({'1':row}, 1446))
            job = dict(j='1',uid='1093',acct='u_alice',node='gpua',start=100,sub=90,restart=0)
            self.assertEqual(notices._activity(job,{'1':row})['group'], 'activity-stall')
            for change in (dict(uid='1094'),dict(node='gpub'),dict(start=101),dict(acct='u_bob')):
                self.assertIsNone(notices._activity(dict(job, **change),{'1':row}))
            for change in (dict(mem=8051),dict(client=555),dict(main=0.4),dict(writes=3000),
                           dict(nfs=True),dict(progress=None),dict(identity=['gpua', 201]),
                           dict(progress=points+[[1410,2,30000]])):
                self.assertNotIn('reason',sample(row,1415,**change))
            self.assertNotIn('reason', sample(row, 1446))
        row = {}
        for t in range(500, 2500, 15):
            row = sample(row,t,progress=[])
        self.assertFalse(idle.alerts({'1':row},t))

    def test_cpu_phase_and_identity_bound_progress(self):
        import lab_idle as idle
        from datetime import datetime
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            node = idle.NODES[0]
            queue = {'12':(node,100,'1093','u_alice','')}
            alloc = {(node,1):dict(user_jobs=[dict(id='12')])}
            def read(ts, old, start=100):
                sample = dict(ts=ts,valid=True,gpu={'1':[0,[]]},jobs={'12':[2,ts*2,0,False,0]})
                (path/(node+'.json')).write_text(json.dumps(dict(items={'_idle_v1':sample})))
                tracks = {'12':dict(node=node,start=start,points=[[130,1,30],[ts-1,4,30]])}
                return idle.calculate(queue,alloc,old,ts,path,tracks)
            row = read(1500, {})
            row = read(1515,row)
            self.assertTrue(row['12']['cpu_phase'])
            self.assertNotIn('reason',row['12'])
            self.assertEqual(read(1530,row,110)['12']['reason'],'start')
            job = dict(id='12',state='R',node=node,started=datetime.fromtimestamp(100).isoformat())
            with patch.object(idle,'read',return_value=row):
                self.assertEqual(idle.missing_clients([job],1516),{'12':'cpu_phase'})
                self.assertEqual(idle.missing_clients([job],1600),{'12':'no_client'})

    def test_local_cache_no_override(self):
        import lab_route as route

        with tempfile.TemporaryDirectory() as d:
            env = dict(WARP_CACHE_PATH='custom', WANDB_DIR='keep')
            root = Path(d)
            home = root / 'home'
            home.mkdir()
            route.local_caches(env, root, mps_home=home)
            self.assertEqual(env['WARP_CACHE_PATH'], 'custom')
            self.assertEqual(env['WANDB_DIR'], 'keep')
            self.assertEqual(Path(env['TMPDIR']).parent, home)
            self.assertEqual(Path(env['PYTHONPYCACHEPREFIX']).stat().st_mode & 0o777, 0o700)

    def test_hold_follows_uuid_not_slot(self):
        import runpy

        feed = runpy.run_path(str(Path(__file__).parent / 'source' / 'lab-dispatch-feed.py'))
        gpu = dict(slurm_idx=2, slurm_pids=[], legacy_pids=[], uuid='g', mem_free_mib=500,
                   mem_total_mib=600, power_w=5, power_limit_w=100, util_gpu=0)
        self.assertEqual(feed['card'](gpu, {}, False, {'g'})[3], -1)
        self.assertEqual(feed['card'](gpu, {}, False, {'other'})[3], 0)
