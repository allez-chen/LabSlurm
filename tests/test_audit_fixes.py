"""Regression tests covering P0-P2 audit fixes and capability extensions."""

import copy
import ctypes
import importlib.machinery
import importlib.util
import json
import os
import secrets
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent
SRC = ROOT / 'source'
RENDER = ROOT / 'render'


def load_module(name, path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class AuditFixesTests(unittest.TestCase):
    def setUp(self):
        self._saved_path = list(sys.path)
        self._saved_modules = dict(sys.modules)
        sys.path.insert(0, str(SRC))
        sys.path.insert(0, str(ROOT / 'tools'))

    def tearDown(self):
        sys.path[:] = self._saved_path
        for k in list(sys.modules):
            if k not in self._saved_modules and (
                k.startswith(('t_', 'lab_')) or k == 'topology'
            ):
                sys.modules.pop(k, None)
        for k, v in self._saved_modules.items():
            if k.startswith(('t_', 'lab_')) or k == 'topology':
                sys.modules[k] = v

    def test_inherited_memory_limit_and_intermediate_step(self):
        e = load_module('t_limits', SRC/'lab_elastic.py')
        with tempfile.TemporaryDirectory() as tmp:
            e.CG = Path(tmp)
            row = dict(req=4*e.G,pressure='ok')
            root, leaf, _ = e.locate('13',row,False)
            leaf.mkdir(parents=True)
            for d in (root, leaf.parent, leaf):
                (d/'memory.max').write_text('max' if d == leaf else str(row['req']))
                (d/'memory.high').write_text(str(3*e.G))
            e.install_cap('13',row,4*e.G,5*e.G,True,False)
            self.assertEqual(e.read_cap(leaf.parent,False),5*e.G)
            self.assertEqual((leaf/'memory.max').read_text(),'max')
            for d in (root, leaf.parent, leaf):
                self.assertEqual((d/'memory.high').read_text(),'max')
            with self.assertRaises(ValueError):
                e.install_cap('13',row,4*e.G,6*e.G,True,False)

    def test_consistent_heterogeneous_bindings(self):
        m = load_module('t_bindings', SRC/'lab_identity.py')
        a,b = list(m.NODES)[:2]
        users = {'alpha': {a:dict(user='alpha',uid=1201,gid=1203),
                           b:dict(user='other',uid=3201,gid=3203)}}
        self.assertIsNotNone(m.index({}))
        self.assertEqual(m.resolve(users,b,'other',3201,3203),'alpha')
        self.assertIsNone(m.resolve(users,b,'other',1201,1203))
        users['beta'] = {a:dict(user='beta',uid=1201,gid=1207)}
        self.assertIsNone(m.index(users))

    def test_ecc_physical_limit_is_not_slot_count(self):
        m = load_module('t_loan', SRC/'lab_vram_loan.py')
        for size,n in ((46068,12),(91800,24)):
            row = dict(reserved=4096*(n-2),request=3*4096,capacity=size,slots=n)
            self.assertEqual(m.required_shards(row),1)

    def test_array_and_multinode_inventory(self):
        m = load_module('t_inv', SRC/'lab_cpu_agent.py')
        data = '4101|12|%s|2|2|R|a|1|1|x\n4102|12|gpu[1-2]|4|2|R|a|1|1|x'%m.NODE
        with patch.object(m,'call',return_value=data) as call:
            q=m.queue()
            self.assertIn('-r',call.call_args[0])
            self.assertTrue(call.call_args[0][-1].startswith('%A|'))
            self.assertEqual(q['4101']['total'],2)
            self.assertEqual(q['4102']['state'],'foreign')

    def test_query_only_audit_fast_path_keeps_actions_and_diagnostics(self):
        audit = load_module('t_audit', RENDER / 'head/usr/local/lib/lab-job-audit/audit.py')
        def row(message, **other):
            return dict(MESSAGE=message, __REALTIME_TIMESTAMP='1700000000000000',
                        _SYSTEMD_UNIT='slurmctld.service', **other)

        def rpc(kind):
            return ('[2026-12-26T05:50:01.593] AUDIT_RPCS: [head:6817(fd:16)] '
                    f'msg_type=REQUEST_{kind} uid=17 client=[127.0.0.1:1234] protocol=11264')

        queries = [row(rpc(k)) for k in ('PARTITION_INFO', 'JOB_INFO', 'NODE_INFO')]
        with patch.object(audit, 'iso', side_effect=AssertionError('unexpected event')):
            self.assertEqual(list(audit.parse(queries)), [])
        action = row(rpc('KILL_JOB'))
        diagnostic = row(rpc('JOB_INFO') + ' REQUEST_KILL_JOB JobId=34 uid 17')
        compound = row(rpc('NODE_INFO') + ' ' + rpc('UPDATE_NODE'))
        error = row('[34.batch] oom-kill', _COMM='slurmstepd', _UID='0')
        rows = [action, *queries, diagnostic, compound, error]
        with patch.object(audit, '_QUERY') as slow:
            slow.fullmatch.return_value = False
            reference = list(audit.parse(rows))
        actual = list(audit.parse(rows))
        self.assertEqual(actual, reference)
        self.assertEqual([ev['operation'] for _, _, ev in actual],
                         ['REQUEST_KILL_JOB', 'cancel_or_signal', 'REQUEST_UPDATE_NODE', 'launch'])
        self.assertEqual(actual[1][-1]['candidate_port'], 1234)

    def test_dispatch_input_error_requires_matching_job(self):
        audit = load_module('t_audit_input', RENDER / 'head/usr/local/lib/lab-job-audit/audit.py')
        row = dict(SYSLOG_IDENTIFIER='lab-dispatch-status', __REALTIME_TIMESTAMP='1700000000000000',
                   MESSAGE='job=34 stage=input class=access',
                   _SYSTEMD_CGROUP='/system.slice/slurmstepd.scope/job_34/step_batch')
        events = list(audit.parse([row, dict(row, _SYSTEMD_CGROUP='/job_345/step_batch')]))
        self.assertEqual(len(events), 1)
        item = events[0][-1]
        self.assertEqual((item['operation'], item['stage'], item['launch_class'], item['job']),
                         ('launch', 'input', 'access', '34'))
        events = list(audit.parse([dict(row, MESSAGE=f'job=34 stage=route class={k}')
                                   for k in ('endpoint','pool','private')]))
        self.assertEqual([r[2]['launch_class'] for r in events], ['endpoint','pool'])

    def test_pool_discovery_shares_queue_only_before_migration(self):
        m = load_module('t_pool_queue', SRC / 'lab-pool-balancer.py')
        queue = 'ALICE|u_bob|(null)\n_labdispatch|lab|LAB_OWNER=Carol;LAB_TARGET=auto;\n'
        pools = {k: dict(ok=True, avail=0) for k in m.POOLS}
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(m.worker, 'BASE', Path(tmp)),
            patch.object(m.worker, 'LOCAL', m.PRIMARY),
            patch.object(m.worker, 'validate'),
            patch.object(m.worker, 'directory', side_effect=lambda r: os.open(tmp, m.worker.DIR)),
            patch.object(m, 'get_pool_stats', return_value=pools),
            patch.object(m, 'rpc', return_value=dict(mtime=1, bytes=2, ino=3)),
            patch.object(m, 'is_dir_busy_cluster', return_value=False) as files,
            patch.object(m, 'log_msg'),
            patch.object(m.subprocess, 'check_output', return_value=queue) as read,
        ):
            base = Path(tmp) / m.PRIMARY / 'raw'
            for user in ('alice', 'Bob', 'Carol', 'dave', 'eve'):
                (base / user / 'cold').mkdir(parents=True)
            found = m.discover_candidates()
            self.assertEqual([x['user'] for x in found], ['dave', 'eve'])
            self.assertEqual(read.call_count, 1)
            read.side_effect = [queue, 'dave|u_dave|', queue]
            self.assertTrue(m.safe_to_switch(found[0], 'p_ada'))
            self.assertFalse(m.safe_to_switch(found[0], 'p_ada'))
            self.assertTrue(m.safe_to_switch(found[0], 'p_ada'))
            self.assertEqual(read.call_count, 4)
            self.assertEqual(files.call_count, 2)
            for bad in ('missing fields', 'u|a|LAB_OWNER=broken', OSError('offline')):
                read.side_effect = [bad, bad]
                self.assertEqual(m.discover_candidates(), [])
                self.assertFalse(m.safe_to_switch(found[0], 'p_ada'))

    def test_failed_relay_drops_only_unpublished_copies(self):
        m = load_module('t_pool', SRC/'lab-pool-balancer.py')
        m.LOCAL_NODE = m.POOLS[m.PRIMARY]['node']
        src=dict(user='test',rel='dataset',pool='p_ada',ino=42)
        calls=[]
        def rpc(r):
            calls.append(r)
            return dict(ino=100+len(calls))
        with patch.object(m,'rpc',side_effect=rpc), patch.object(m,'transfer',side_effect=OSError), \
                patch.object(m,'get_pool_stats',return_value={m.PRIMARY:dict(avail=10**15)}):
            with self.assertRaises(OSError):
                m.run_copy(src,'p_pro6000',dict(bytes=1))
        self.assertEqual([r['op'] for r in calls],['prepare','prepare','drop','drop'])
        self.assertEqual([r['ino'] for r in calls[2:]],[102,101])
        self.assertEqual(calls[0]['token'],calls[-1]['token'])

    def test_p0_1_cuda_hook_exact_cgroup_and_atomic_sync(self):
        c_src = (RENDER / 'build-input/src/native/lab_cuda_hook.c').read_text()
        self.assertIn('__atomic_compare_exchange_n', c_src)
        self.assertIn('O_NOFOLLOW | O_CLOEXEC', c_src)
        start = c_src.index('static int has_job_id_suffix(')
        end = c_src.index('static void run_policy_check(')
        snippet = (
            '#include <string.h>\n'
            + c_src[start:end]
            + '\nint check_cg(const char *s) {\n'
            '    char buf[4096];\n'
            '    strncpy(buf, s, sizeof(buf) - 1);\n'
            '    buf[sizeof(buf) - 1] = 0;\n'
            '    return is_slurm_job_cgroup(buf);\n'
            '}\n'
        )
        with tempfile.TemporaryDirectory() as tmp:
            c_file = Path(tmp) / 'cg_probe.c'
            so_file = Path(tmp) / 'cg_probe.so'
            c_file.write_text(snippet)
            subprocess.run(
                [
                    'cc',
                    '-std=c11',
                    '-Wall',
                    '-Wextra',
                    '-Werror',
                    '-shared',
                    '-fPIC',
                    str(c_file),
                    '-o',
                    str(so_file),
                ],
                check=True,
            )
            lib = ctypes.CDLL(str(so_file))
            lib.check_cg.argtypes = [ctypes.c_char_p]
            lib.check_cg.restype = ctypes.c_int

            self.assertEqual(
                lib.check_cg(b'0::/user.slice/user-1000.slice/my-slurm-dev.scope\n'),
                0,
            )
            self.assertEqual(
                lib.check_cg(b'0::/user.slice/slurm-fake/job_abc\n'),
                0,
            )
            self.assertEqual(
                lib.check_cg(b'0::/system.slice/slurmstepd.scope/job_4218/step_batch/user/task_0\n'),
                1,
            )
            self.assertEqual(
                lib.check_cg(b'9:devices:/slurm/uid_2001/job_99/step_0\n'),
                1,
            )

    def test_p0_2_mps_ml_credentials_and_owned_auth_files(self):
        route = load_module('t_lab_route', SRC / 'lab_route.py')
        k_hf = 'HF_' + 'TOKEN'
        k_wb = 'WANDB_' + 'API_KEY'
        k_hub = 'HUGGING_FACE_HUB_' + 'TOKEN'
        k_aws = 'AWS_SECRET_' + 'ACCESS_KEY'
        k_gh = 'GITHUB_' + 'TOKEN'
        k_db = 'DB_' + 'PASSWORD'
        env_in = {
            k_hf: 'h' * 24,
            k_wb: 'w' * 32,
            k_hub: 'f' * 20,
            k_aws: 'a' * 24,
            k_gh: 'g' * 24,
            k_db: 'p' * 16,
            'LD_PRELOAD': '/tmp/evil.so',
            'WANDB_MODE': 'online',
        }
        cleaned = route.environment(env_in)
        self.assertEqual(cleaned.get(k_hf), 'h' * 24)
        self.assertEqual(cleaned.get(k_wb), 'w' * 32)
        self.assertEqual(cleaned.get(k_hub), 'f' * 20)
        self.assertNotIn(k_aws, cleaned)
        self.assertNotIn(k_gh, cleaned)
        self.assertNotIn(k_db, cleaned)
        self.assertNotIn('LD_PRELOAD', cleaned)
        bad = route.environment({k_hf: 'bad\ninjected', k_wb: 'x' * 600})
        self.assertNotIn(k_hf, bad)
        self.assertNotIn(k_wb, bad)

        with tempfile.TemporaryDirectory() as tmp:
            real_home = Path(tmp) / 'real_user'
            mps_home = Path(tmp) / 'mps_home'
            cache_dir = Path(tmp) / 'cache'
            real_home.mkdir()
            mps_home.mkdir()
            cache_dir.mkdir()
            env_cache = {'HOME': str(real_home)}
            route.local_caches(env_cache, cache_dir, mps_home)
            self.assertEqual(env_cache.get('XDG_CACHE_HOME'), str(mps_home / 'xdg'))

            git_mod = load_module('t_lab_mps_git', SRC / 'lab-mps-git.py')
            self.assertIn('LAB_REAL_HOME=str(real_home)', (SRC / 'lab-mps-git.py').read_text())
            # Never copy personal credentials into a shared service identity.
            for key in (k_hf, k_wb, k_hub):
                self.assertNotIn(key, route.submission_environment(env_in))
                self.assertNotIn(key, route.submission_environment(env_in, forward_ml_auth=True, shared=True))
                self.assertEqual(route.submission_environment(env_in, forward_ml_auth=True)[key], env_in[key])
            self.assertFalse(hasattr(git_mod, 'copy_owned_auth_file'))
            self.assertNotIn('.netrc', (SRC / 'lab-mps-git.py').read_text())
            self.assertNotIn('huggingface/token', (SRC / 'lab-mps-git.py').read_text())
            self.assertNotIn(k_hf, route.environment({k_hf: '密' * 200}))

    def test_p0_3_mps_suid_extensions_and_dynamic_large_dirs(self):
        c_src = (RENDER / 'build-input/src/native/lab-mps-suid.c').read_text()
        self.assertNotIn('visited[64]', c_src)
        self.assertIn('#define MAX_VISITED_DIRS 512', c_src)
        self.assertIn('grant_large_dir_children', c_src)

        s_end = c_src.index('static int ends_with(')
        e_end = c_src.index('static int path_depth(')
        s_look = c_src.index('static int looks_like_path_arg(')
        e_look = c_src.index('struct lab_machine {')
        snippet = (
            '#include <string.h>\n'
            + c_src[s_end:e_end]
            + '\n'
            + c_src[s_look:e_look]
            + '\nint check_arg(const char *s) { return looks_like_path_arg(s); }\n'
        )
        with tempfile.TemporaryDirectory() as tmp:
            c_file = Path(tmp) / 'arg_probe.c'
            so_file = Path(tmp) / 'arg_probe.so'
            c_file.write_text(snippet)
            subprocess.run(
                [
                    'cc',
                    '-std=c11',
                    '-Wall',
                    '-Wextra',
                    '-Werror',
                    '-shared',
                    '-fPIC',
                    str(c_file),
                    '-o',
                    str(so_file),
                ],
                check=True,
            )
            lib = ctypes.CDLL(str(so_file))
            lib.check_arg.argtypes = [ctypes.c_char_p]
            lib.check_arg.restype = ctypes.c_int

            for sample in (
                b'model.safetensors',
                b'encoder.onnx',
                b'train.parquet',
                b'shard.arrow',
                b'corpus.jsonl',
                b'dataset.h5',
                b'pack.tar.zst',
            ):
                self.assertEqual(lib.check_arg(sample), 1, sample)
            self.assertEqual(lib.check_arg(b'1e-4'), 0)

    def test_p0_4_log_cache_sigterm_flush_and_orphan_cleanup(self):
        fast_logs_dir = RENDER / 'head/usr/libexec/lab-fast-logs'
        with tempfile.TemporaryDirectory() as tmp:
            ssd = Path(tmp) / 'ssd'
            shared_dir = Path(tmp) / 'shared'
            ssd.mkdir()
            shared_dir.mkdir()
            target = shared_dir / 'train.out'
            ready = Path(tmp) / 'ready'
            child_code = f"""
import os, time, sys
sys.path.insert(0, {str(fast_logs_dir)!r})
import lab_log_cache as lc
lc.LOCAL_ROOT = {str(ssd)!r}
lc.SHARED_PREFIXES = ({str(shared_dir)!r},)
lc.FLUSH_INTERVAL = 300.0
lc.local_ready = lambda: True
lc.runtime_space_ok = lambda: True
os.environ['SLURM_JOB_ID'] = '884'
lc.install()
f = open({str(target)!r}, 'wb', buffering=0)
f.write(b'flushed-on-sigterm\\n')
open({str(ready)!r}, 'w').write('ok')
while True:
    time.sleep(0.2)
"""
            proc = subprocess.Popen([sys.executable, '-c', child_code])
            try:
                deadline = time.monotonic() + 5.0
                while not ready.exists() and time.monotonic() < deadline:
                    if proc.poll() is not None:
                        break
                    time.sleep(0.05)
                self.assertTrue(ready.exists())
                proc.send_signal(signal.SIGTERM)
                proc.wait(timeout=5)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()
            self.assertEqual(target.read_bytes(), b'flushed-on-sigterm\n')

            guard = load_module(
                't_storage_guard',
                RENDER / 'worker/usr/local/lib/lab-storage-guard/guard.py',
            )
            cg = Path(tmp) / 'cgroup'
            (cg / 'system.slice/slurmstepd.scope/job_101').mkdir(parents=True)
            var_tmp = Path(tmp) / 'var_tmp'
            tmp_dir = Path(tmp) / 'tmp_dir'
            mps_base = Path(tmp) / 'mps_cache'
            for d in (var_tmp, tmp_dir, mps_base):
                d.mkdir()
            stale_log = var_tmp / 'lab-log-202-abcd1234'
            stale_cache = tmp_dir / 'lab-cache-202-efgh5678'
            live_cache = tmp_dir / 'lab-cache-101-live0000'
            user_mps = mps_base / 'u_2001'
            stale_home = user_mps / 'home-202-ijkl9012'
            for d in (stale_log, stale_cache, live_cache, stale_home):
                d.mkdir(parents=True, mode=0o700)
                os.chmod(d, 0o700)
            old_ts = time.time() - 9000
            for d in (stale_log, stale_cache, stale_home, live_cache):
                os.utime(d, (old_ts, old_ts))

            recovered_paths = []
            with (
                patch.object(guard, '_valid_cache_owner', return_value=True),
                patch.object(guard, '_run_as_owner', side_effect=lambda u, g, fn: (fn(), True)[1]),
            ):
                stats = guard.cleanup_orphans(
                    next(iter(guard.NODES)),
                    now=time.time(),
                    cg_root=cg,
                    roots=(var_tmp, tmp_dir, mps_base),
                    recover_fn=lambda p: (recovered_paths.append(p), p.rmdir()),
                )
            self.assertEqual(stats['logs_recovered'], 1)
            self.assertEqual(stats['caches_removed'], 2)
            self.assertEqual(recovered_paths, [stale_log])
            self.assertFalse(stale_cache.exists())
            self.assertFalse(stale_home.exists())
            self.assertTrue(live_cache.exists())

    def test_p0_5_slurmdbd_offline_fallback_and_owner_compat(self):
        with patch.dict(sys.modules, lab_billing_identity=SimpleNamespace()):
            broker = load_module('t_broker_submit', SRC / 'lab-broker-submit.py')
        fail_res = SimpleNamespace(returncode=1, stdout='', stderr='dbd offline')
        with (
            patch.object(broker, '_assoc_cached', side_effect=lambda a: a == 'lab'),
            patch.object(broker.subprocess, 'run', return_value=fail_res),
        ):
            self.assertEqual(broker.ensure_per_user_account('alice'), 'lab')

        with tempfile.TemporaryDirectory() as tmp:
            aliases_file = Path(tmp) / 'billing_aliases.json'
            aliases_file.write_text(json.dumps({'billing_aliases': {}}))
            spool = Path(tmp) / 'spool'
            script_dir = spool / 'hash.5' / 'job.55'
            script_dir.mkdir(parents=True)

            orig_read_text = Path.read_text

            def fake_read_text(self_path, *a, **kw):
                if str(self_path) == '/etc/slurm/billing_aliases.json':
                    return aliases_file.read_text(*a, **kw)
                return orig_read_text(self_path, *a, **kw)

            with patch.object(Path, 'read_text', fake_read_text):
                sys.modules.pop('lab_billing_identity', None)
                sys.modules.pop('lab_plan', None)
                sys.modules.pop('lab_edit', None)
                pending_mod = load_module('t_lab_pending_5', SRC / 'lab_pending.py')
                plan_mod = pending_mod.plan

            first_part, first_node = next(iter(plan_mod.NODE.items()))
            secret = secrets.token_urlsafe(32).encode('ascii')
            key_hex = 'a' * 32
            tag = (
                f'LAB_OWNER=alice;LAB_TARGET={first_node};LAB_MODE=auto;LAB_MPS=1;'
                f'LAB_VRAM=8;LAB_AUTO=1;LAB_KEY={key_hex};'
            )
            plan_obj = {
                'v': 1,
                'unit': 4,
                'vram': 8,
                'cpus': 4,
                'ram': 16384,
                'mode': 'auto',
                'exclusive': False,
                'gpus': 1,
                'prefer': '',
                'wait': 0,
                'widths': {first_node: 2},
                'whole': False,
                'mps': True,
            }
            encoded = plan_mod.encode(plan_obj, tag, secret)
            (script_dir / 'script').write_bytes(
                b'#!/usr/bin/env bash\n' + encoded.encode('ascii') + b'\necho ok\n'
            )

            squeue_line = (
                f'55|931|PD|lab|2026-01-01T00:00:00|{first_part}|gres/shard:2|'
                f'100|01:00:00|N/A|Resources|{tag}'
            )
            rows = list(pending_mod.pending(squeue_line))
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]['billing_owner'], 'u_alice')

            row_with_marker = dict(rows[0], edit_marker='')
            with patch.object(pending_mod, 'SPOOL', spool):
                decoded = pending_mod.read_plan(row_with_marker, secret)
            self.assertIsNotNone(decoded)
            self.assertEqual(decoded['vram'], 8)


    def test_memory_alerts_separate_pressure_and_oom(self):
        ram = load_module('t_ram', SRC/'lab_ram.py')
        notices = load_module('t_notice', SRC/'lab_notice_jobs.py')
        x = dict(j='2576',start=50,sub=40,restart=0,node='gpu',acct='u_demo')
        row = dict(start=50,account='u_demo',waiting=False,seen=200,hard=12*ram.G)
        e = dict(ts=200,node='gpu',level='ok',jobs={'2576':row})
        items = {'2576':[9.7*ram.G,9.9*ram.G,3426],'_elastic':e}
        def check(mode='auto'):
            return notices._memory(x, ('','', '4G','',False,mode), dict(items=items,ts=200),
                                   200,dict(lab_ram=ram))
        self.assertIsNone(check())
        row.update(waiting=True,wait_since=141)
        e['level']='critical'
        self.assertIsNone(check())
        row['wait_since']=140
        self.assertEqual(check()['group'],'ram-wait')
        e['level']='ok'
        self.assertIsNone(check())
        row.update(waiting=False)
        self.assertIsNone(check())
        items['_ram_oom']={'2576':dict(oom_kill=1)}
        self.assertEqual(check()['kind'],'error')
        del items['_ram_oom']
        items['2576']=[4*ram.G,4*ram.G,500]
        self.assertIsNone(check('manual'))
        self.assertEqual(check('')['group'],'ram-high')
        items['2576'][0]=4.4*ram.G
        self.assertEqual(check('manual')['group'],'ram-high')

    def test_cgroup_oom_evidence(self):
        ram = load_module('t_ram', SRC/'lab_ram.py')
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            for k in ('memory.current','memory.peak','memory.usage_in_bytes',
                      'memory.max_usage_in_bytes','memory.failcnt'):
                (root/k).write_text('3426')
            for legacy, file, indicator in [(True,'memory.oom_control','under_oom'),
                                            (False,'memory.events','oom')]:
                for val in (0,1):
                    (root/file).write_text(f'max 3426\n{indicator} {val}\noom_kill 0\n')
                    evidence={}
                    self.assertGreater(ram.stats(root,legacy,evidence)[2],0)
                    self.assertEqual(bool(evidence),bool(val))

    def test_burst_growth_and_continuous_wait(self):
        e=load_module('t_elastic',SRC/'lab_elastic.py')
        G=e.G
        x=dict(start=10,submit=5,account='u_demo',stage=True,req=4*G,state='R',uid='988')
        prev=dict(x,seen=99,used=G,hard=4*G)
        with patch.object(e,'locate',return_value=(None,None,False)), \
                patch.object(e,'read_cap',return_value=4*G),patch.object(e,'values',return_value=3*G) as use, \
                patch.object(e,'install_cap') as apply:
            def run(now,prior,level='ok'):
                return e.account(now,128*G,64*G,level,{'7':('988',4*G)},{'7':x},{'7':prior},False)['jobs']['7']
            result=run(100,prev)
            self.assertEqual(result['hard'],7*G)
            self.assertEqual([c.args[3] for c in apply.call_args_list],[5*G,6*G,7*G])
            self.assertEqual(run(100,prev,'warn')['hard'],5*G)
            self.assertEqual(run(100,dict(prev,seen=85))['hard'],4*G)
            use.return_value=4*G
            w=run(100,prev,'critical')
            self.assertEqual(w['wait_since'],100)
            self.assertEqual(run(101,w,'critical')['wait_since'],100)
            self.assertEqual(run(109,w,'critical')['wait_since'],109)
            self.assertNotIn('wait_since',run(101,w))
            x['stage']=False
            self.assertEqual(run(100,prev)['hard'],e.manual_limit(4*G))

    def test_p1_6_elastic_cold_start_protection_ranking(self):
        elastic = load_module('t_lab_elastic', SRC / 'lab_elastic.py')
        g = 1024 ** 3
        jobs = {
            '10': {
                'state': 'R',
                'req': 4 * g,
                'used': 14 * g,
                'hard': 64 * g,
                'stage': 2,
            },
            '20': {
                'state': 'R',
                'req': 16 * g,
                'used': 22 * g,
                'hard': 64 * g,
                'stage': 0,
            },
        }
        self.assertEqual(elastic.victim(jobs), '20')
        self.assertEqual(elastic.victim({'10': jobs['10']}), '10')

    def test_host_pressure_rechecks_identity_after_mps_cleanup(self):
        e = load_module('t_oom_order', SRC / 'lab_elastic.py')
        row = dict(state='R', uid='1001', submit=1, start=2, account='u_test', req=1, used=3, hard=4)
        inv = (time.time(), None, {'77':row}, {'77':(8,9)})
        order = []
        def signal_job(j, x, anchor, verify, **kwargs):
            if verify():
                order.append('cpu')
            return False
        e.inventory = inv
        with patch.object(e,'candidates',return_value=inv[2]), patch.object(e,'log'), \
                patch.object(e,'pressure',return_value=(10,0,0,0)), \
                patch.object(e,'classify',return_value='critical'), \
                patch.object(e,'terminate_user',side_effect=signal_job), \
                patch.object(e,'locate',return_value=(None,None,False)), \
                patch.object(e,'identity',side_effect=[(8,9),(8,10)]), \
                patch.object(e.subprocess,'run',side_effect=lambda cmd,**kw: order.append(cmd[-4:])):
            e.emergency(inv)
            e.emergency(inv)
        self.assertEqual(order, [['77','batch','2','host_oom'], 'cpu', ['77','batch','2','host_oom']])

    def test_p1_7_vram_loan_slot_attribution_and_mps_first_reclaim(self):
        loan = load_module('t_lab_vram_loan', SRC / 'lab_vram_loan.py')
        node = 'gpua'
        snap = {
            '301': ('R', 0, f'lv2:301:1700000000:{node}:1:4:11111:1700003600'),
            '302': ('R', 0, f'lv1:302:1700000100:{node}:0:3:22222:1700003600'),
            '303': ('R', 0, f'lv2:303:1700000500:{node}:0:4:33333:1700003600'),
        }
        pid_to_job = {9001: '301', 9002: '302', 9003: '303'}
        terminated = []
        rpc_calls = []

        def fake_ctl(_uuid, cmd):
            if cmd == 'get_server_list':
                return ['700']
            if cmd.startswith('get_client_list'):
                return ['9001', '9002', '9003']
            if cmd.startswith('terminate_client'):
                self.assertFalse(rpc_calls)
                terminated.append(cmd)
                return ['0']
            return []

        def fake_rpc(*args):
            rpc_calls.append(args)
            return ''

        free_state = [40 * 1024 * 1024]
        loan.protect(
            node,
            'UUID-SLOT0',
            lambda: free_state[0],
            lambda pid: pid_to_job.get(pid),
            snapshot=lambda: snap,
            ctl=fake_ctl,
            rpc=fake_rpc,
            measure=lambda: {'302': [1700000200, 1700000300, 4096], '303': [1700000600, 1700000700, 24576]},
            slot=0,
        )
        self.assertEqual(terminated, ['terminate_client 700 9003'])
        self.assertTrue(any('303' in c for c in rpc_calls))

    def test_p1_8_standby_pool_balancer_unification(self):
        self.assertFalse(
            (ROOT / 'variants/standby/src/commands/lab-pool-balancer.py.in').exists()
        )
        head_bal = (RENDER / 'head/opt/lab-slurm/bin/lab-pool-balancer.py').read_text()
        stby_bal = (RENDER / 'standby/opt/lab-slurm/bin/lab-pool-balancer.py').read_text()
        self.assertEqual(head_bal, stby_bal)
        self.assertTrue((RENDER / 'standby/etc/systemd/system/lab-pool-balancer.timer').exists())
        self.assertTrue((RENDER / 'standby/etc/systemd/system/lab-pool-pressure.timer').exists())

    def test_p1_9_long_queue_token_ttl_and_multistep_cpu_cgroup(self):
        with patch.dict(sys.modules, lab_billing_identity=SimpleNamespace()):
            broker = load_module('t_broker_ttl', SRC / 'lab-broker-submit.py')
        self.assertEqual(broker.QUEUE_TOKEN_TTL, 30 * 86400)

        cpu_agent = load_module('t_cpu_agent', SRC / 'lab_cpu_agent.py')
        with tempfile.TemporaryDirectory() as tmp:
            job_cg = Path(tmp) / 'job_500'
            t0 = job_cg / 'step_batch/user/task_0'
            t1 = job_cg / 'step_batch/user/task_1'
            ts = job_cg / 'step_0/user/task_0'
            tx = job_cg / 'step_extern/user/task_0'
            for d in (t0, t1, ts, tx):
                d.mkdir(parents=True)
            found = cpu_agent.task_paths(job_cg, v1=False)
            self.assertTrue({t0, t1, ts, tx}.issubset(set(found)))

    def test_p2_11_12_multi_gpu_and_heterogeneous_hardware_profiles(self):
        import topology

        hw_map = json.loads((ROOT / 'config/hardware.json').read_text())
        base_hw = copy.deepcopy(next(iter(hw_map.values())))
        hw_80g = dict(
            base_hw,
            gpus=8,
            vram_gib=80,
            sockets=2,
            cores_per_socket=32,
            threads_per_core=2,
            memory_mib=1048576,
            request_limit_gib=900,
        )
        topology.verify_profile(hw_80g)

        hw_192g = dict(
            base_hw,
            gpus=16,
            vram_gib=192,
            sockets=2,
            cores_per_socket=64,
            threads_per_core=2,
            memory_mib=2097152,
            request_limit_gib=1800,
        )
        topology.verify_profile(hw_192g)

        with self.assertRaises(ValueError):
            topology.verify_profile(dict(hw_80g, vram_gib=25))

        with tempfile.TemporaryDirectory() as tmp:
            aliases_file = Path(tmp) / 'billing_aliases.json'
            aliases_file.write_text(json.dumps({'billing_aliases': {}}))
            orig_read_text = Path.read_text

            def fake_read_text(self_path, *a, **kw):
                if str(self_path) == '/etc/slurm/billing_aliases.json':
                    return aliases_file.read_text(*a, **kw)
                return orig_read_text(self_path, *a, **kw)

            with patch.object(Path, 'read_text', fake_read_text):
                billing_id = load_module('t_billing_id', SRC / 'lab_billing_identity.py')

        comment = '--comment=LAB_OWNER=alice;LAB_TARGET=gpua;LAB_MODE=pin;LAB_MPS=0;LAB_VRAM=192;LAB_GPUS=4;LAB_TIER=2;'
        self.assertEqual(billing_id.dispatch_owner(comment), 'alice')

        plan_mod = load_module('t_lab_plan_11', SRC / 'lab_plan.py')
        multi_nodes = [n for n in plan_mod.HARDWARE if plan_mod.NODE_GPUS.get(n, 1) >= 2]
        self.assertTrue(multi_nodes)
        target = multi_nodes[0]
        card_vram = plan_mod.HARDWARE[target][0]
        req = {
            'sched_mode': 'pin',
            'vram_gib': card_vram,
            'cpus': 4,
            'ram_mb': 16384,
            'owner': 'u_alice',
            'gres': 'gpu:2',
            'profile_key': 'train',
            'placement': {
                'unit': 4,
                'prefer': '',
                'wait': 0,
                'exclusive': True,
                'gpus': 2,
                'widths': {target: card_vram // 4},
            },
        }
        validated = plan_mod.validate(req, [target], 4, shared=False, tier=2)
        self.assertEqual(validated['gpus'], 2)
        self.assertTrue(validated['whole'])
        self.assertFalse(validated['mps'])

        with self.assertRaisesRegex(ValueError, 'exclusive whole-card'):
            bad_req = dict(req, placement=dict(req['placement'], exclusive=False))
            plan_mod.validate(bad_req, [target], 4, shared=True, tier=2)

    def test_p2_14_lab_shell_walltime_argv_and_encrypted_pty_framing(self):
        shell = load_module('t_lab_shell', SRC / 'lab-shell')
        self.assertEqual(shell.parse_walltime('01:30:00'), 5400)
        self.assertEqual(shell.parse_walltime('45'), 2700)
        with self.assertRaises(ValueError):
            shell.parse_walltime('02:30:00')

        parser = shell.build_parser()
        args = parser.parse_args(
            ['--vram', '16', '--gpus', '2', '--time', '01:00:00', '--', 'python3', '-i']
        )
        argv = shell.build_submit_argv(args, '127.0.0.1', 45123)
        self.assertIn('--gpus', argv)
        self.assertEqual(argv[argv.index('--gpus') + 1], '2')
        self.assertIn('--internal-pty-worker', argv)
        self.assertEqual(argv[-2:], ['python3', '-i'])

        key_good = secrets.token_urlsafe(32).encode('ascii')
        key_bad = secrets.token_urlsafe(32).encode('ascii')
        s1, s2 = socket.socketpair()
        try:
            payload = {'t': 'hello', 'job': '777', 'node': 'gpua'}
            shell.send_frame(s1, key_good, payload)
            self.assertEqual(shell.recv_frame(s2, key_good), payload)

            shell.send_frame(s1, key_good, payload)
            with self.assertRaises(Exception):
                shell.recv_frame(s2, key_bad)
        finally:
            s1.close()
            s2.close()

        salloc_text = (RENDER / 'worker/opt/lab-slurm/wrappers/salloc').read_text()
        self.assertIn('lab-shell', salloc_text)


    def test_hidden_admin_portal_rendering_auth_and_actions(self):
        admin_mod = load_module('t_lab_admin', SRC / 'lab_admin.py')
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            audit_file = tmp_p / 'admin_audit.jsonl'
            loan_since = tmp_p / 'loans.since'
            loan_max = tmp_p / 'loans.max'
            hook_file = tmp_p / 'cuda_hook_mode'
            rel_paused = tmp_p / 'paused'
            holds_dir = tmp_p / 'holds'
            holds_dir.mkdir()
            (holds_dir / 'gpua.json').write_text('{"xid": 79}')

            fake_status = {
                'platform_version': 'V0.6.5',
                'timestamp': time.time(),
                'queue_error': False,
                'nodes': {
                    'gpua': {
                        'timestamp': time.time(),
                        'telemetry_healthy': True,
                        'gpus': [{'index': 0, 'slurm_alloc': {'used_shards': 2}}],
                    }
                },
                'slurm_nodes': {
                    'gpua': {
                        'state': 'MIXED',
                        'cpus': '4/28/0/32',
                        'real_mem_mib': 131072,
                        'alloc_mem_mib': 32768,
                        'reason': '',
                    }
                },
                'jobs': [
                    {
                        'id': '42',
                        'name': 'train-llm',
                        'user': 'alice',
                        'state': 'PD',
                        'reason': 'Resources',
                        'priority': 120,
                        'node': '',
                        'req_node': 'gpua',
                        'partition': 'rtx5090',
                        'time': '0:00',
                        'tres': 'cpu=4,mem=16G,gres/shard=4',
                    },
                    {
                        'id': '99',
                        'name': 'legacy-gpu-hold-gpua-0', 'system_hold': True,
                        'user': '_labdispatch',
                        'state': 'R',
                        'reason': 'None',
                        'priority': 1,
                        'node': 'gpua',
                        'req_node': 'gpua',
                        'partition': 'rtx5090',
                        'time': '10:00',
                        'tres': 'gres/gpu=1',
                    },
                ],
            }
            ctx = {
                'SLURM_BIN': '/opt/lab-slurm/25.11.9/bin',
                'NODE_NAMES': ['gpua'],
                'NODE_IPS': {'gpua': '192.0.2.11'},
                'NODE_HARDWARE': {'gpua': '2x RTX 5090 32G'},
                'COMMON_CSS': 'body{}',
                'COMMON_JS': '',
                '_local_slurm_node': lambda: 'gpua',
                'collect_status': lambda: fake_status,
                'get_cluster_fs_snapshot': lambda: {'nodes': {}, 'shared': {'avail_bytes': 500 * 1024**3}},
                'load_bindings': lambda: {'users': {'alice': {'gpua': {'user': 'alice', 'uid': 2001}}}},
                'fmt_bytes': lambda b: f'{b}B',
                'get_ha_controller_status': lambda: {
                    'ok': True,
                    'slurmctld_active': True,
                    'primary_up': True,
                    'backup_up': True,
                    'backup_in_control': False,
                },
                'get_shards_per_gpu_map': lambda: {'gpua': 8},
                'ensure_slurm_user': lambda u: True,
                'render_nav': lambda active, sess=None, current_path='/', page_alerts='': '<nav class="app-nav"><a href="/">集群总览</a></nav>' + page_alerts,
            }
            sess = {
                'login_user': 'operatora',
                'login_node': 'gpua',
                'primary_user': 'operatora',
                'is_root': True,
                'csrf': 'csrf_tok_123',
            }

            cmds = []

            def fake_run(cmd, **_kw):
                cmds.append(cmd)
                if 'sacctmgr' in cmd[0] and 'show' in cmd:
                    return SimpleNamespace(returncode=0, stdout='u_alice||2|4|-1\n', stderr='')
                return SimpleNamespace(returncode=0, stdout='active\n' * 7, stderr='')

            with (
                patch.object(admin_mod, 'AUDIT_PATH', audit_file),
                patch.object(admin_mod, 'VRAM_LOAN_SINCE', loan_since),
                patch.object(admin_mod, 'VRAM_LOAN_MAX', loan_max),
                patch.object(admin_mod, 'CUDA_HOOK_MODE', hook_file),
                patch.object(admin_mod, 'RELEASE_PAUSED', rel_paused),
                patch.object(admin_mod, 'GPU_HOLDS_DIR', holds_dir),
                patch.object(admin_mod.subprocess, 'run', side_effect=fake_run),
            ):
                # Render all 5 tabs and confirm hidden nav
                for tab in admin_mod.TABS:
                    html_doc = admin_mod.render_admin_page(ctx, sess, qs={'tab': [tab]})
                    self.assertIn('集群运维控制台', html_doc)
                    self.assertIn('noindex,nofollow', html_doc)
                    nav_part = html_doc.split('<main')[0]
                    self.assertNotIn('href="/admin"', nav_part)

                # Test switches, node drain, job hold, legacy placeholder protection, and account freeze
                tab, ok_m, err_m = admin_mod.handle_post(
                    ctx, sess, {'action': 'set_vram_loan', 'loan_tier': 'lv2'}, '127.0.0.1'
                )
                self.assertEqual(err_m, '')
                self.assertEqual(loan_max.read_text().strip(), '2')

                tab, ok_m, err_m = admin_mod.handle_post(
                    ctx,
                    sess,
                    {'action': 'node_state', 'node': 'gpua', 'state_mode': 'upgrade', 'reason': 'driver check'},
                    '127.0.0.1',
                )
                self.assertEqual(err_m, '')
                self.assertTrue(any('State=DRAIN' in ' '.join(c) and 'upgrade' in ' '.join(c) for c in cmds))

                # Legacy hold job #99 must be protected from accidental cancel
                _, _, err_hold = admin_mod.handle_post(
                    ctx, sess, {'action': 'job_cancel', 'job_id': '99'}, '127.0.0.1'
                )
                self.assertIn('legacy-gpu-hold', err_hold)

                # Freeze account u_alice
                _, ok_f, err_f = admin_mod.handle_post(
                    ctx, sess, {'action': 'acct_freeze', 'primary_user': 'alice'}, '127.0.0.1'
                )
                self.assertEqual(err_f, '')
                self.assertTrue(any('MaxSubmitJobs=0' in c for c in cmds))

                # Audit log persisted
                entries = admin_mod.read_audit_entries()
                self.assertGreaterEqual(len(entries), 4)



    def test_reboot_uses_coordinator_both_ways(self):
        import lab_admin as admin
        import lab_drain
        ctx = dict(SLURM_BIN='/test', NODE_NAMES=['gpua'])
        def change(mode):
            return admin.handle_post(ctx, {}, dict(action='node_state', node='gpua',
                                                   state_mode=mode), 'local')[2]
        with patch.object(admin,'record_audit'), patch.object(admin.subprocess,'run') as call, \
                patch.object(lab_drain,'node_ready',return_value=True) as healthy, \
                patch.object(lab_drain,'read_nodes') as nodes:
            call.return_value.returncode = 0
            self.assertFalse(change('reboot'))
            self.assertEqual(call.call_args.args[0], [admin.REBOOT_DRAIN,'start','gpua'])
            nodes.return_value = {'gpua':({'DRAIN'},'lab_reboot')}
            self.assertFalse(change('resume'))
            self.assertEqual(call.call_args.args[0], [admin.REBOOT_DRAIN,'cancel','gpua'])
            nodes.return_value = {'gpua':({'REBOOT_REQUESTED'},'')}
            call.reset_mock()
            self.assertTrue(change('resume'))
            call.assert_not_called()
            nodes.return_value = {'gpua':({'DRAIN'},'disk maintenance')}
            self.assertFalse(change('resume'))
            self.assertIn('State=RESUME',call.call_args.args[0])
            healthy.return_value=False
            call.reset_mock()
            self.assertTrue(change('resume'))
            call.assert_not_called()

    def test_fresh_snapshot_required_for_admin_mutations(self):
        import lab_admin as admin
        j = dict(id='24',submitted='2026-01-01T01:02:03',state='PD',name='run',user='alice')
        ctx = dict(SLURM_BIN='/test',NODE_NAMES=[],collect_status=lambda:dict(jobs=[j]))
        form = dict(job_id='24',job_stamp=admin._job_stamp(j),priority='10')
        good = '24|2026-01-01T01:02:03|PD|N/A|_labdispatch|run|LAB_OWNER=alice;LAB_TARGET=auto;'
        with patch.object(admin,'record_audit'), patch.object(admin.subprocess,'run') as call:
            call.return_value.returncode = 0
            for action in ('job_cancel','job_update','job_hold','job_release'):
                form['action'] = action
                call.reset_mock()
                admin.handle_post(dict(ctx,collect_status=lambda:{}),{},form,'local')
                call.assert_not_called()
                for row in ['',good+'\n'+good,good.replace('02:03','02:04'),good.replace('PD','R'),
                            good.replace('alice','bob'),good+'LEGACY_HOLD=1;',good.replace('run','legacy-gpu-hold-x')]:
                    call.reset_mock()
                    call.return_value.stdout = row
                    self.assertTrue(admin.handle_post(ctx,{},form,'local')[2])
                    self.assertEqual(call.call_count,1)
                    self.assertEqual(call.call_args.args[0][0],'/test/squeue')
                call.return_value.stdout = good
                self.assertFalse(admin.handle_post(ctx,{},dict(form,action='job_cancel'),'local')[2])
                self.assertEqual(call.call_args.args[0],['/test/scancel','24'])

    def test_four_gpu_plan_and_full_price(self):
        import lab_plan as plan
        node = next(iter(plan.HARDWARE))
        with patch.dict(plan.NODE_GPUS,{node:4}):
            for count in (2,3,4,5):
                req = dict(sched_mode='pin',vram_gib=16,cpus=8,profile_key='0'*32,
                           gres=f'gpu:{count}',placement=dict(unit=4,wait=0,prefer='',exclusive=True,
                           gpus=count,widths={node:plan.HARDWARE[node][0]//4}))
                if count > 4:
                    with self.assertRaises(ValueError):
                        plan.validate(req,[node],4,False,2)
                else:
                    self.assertEqual(plan.validate(req,[node],4,False,2)['gpus'],count)
                with self.assertRaises(ValueError):
                    plan.validate(req,[node],4,True,2)
        with patch.dict(sys.modules,lab_billing_identity=SimpleNamespace()):
            bill = load_module('t_bill_cards',SRC / 'lab_billing.py')
            for count in (1,2,3,4,16):
                pts, _ = bill.current_price({'gres/gpu':count,'cpu':2,'mem':'4G'},
                                             dict(gpu=100,shard=12.5,cpu=12.5,mem=3.33))
                self.assertEqual(pts,count*100)

    def test_native_allocation_gates(self):
        code = r"""
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <time.h>
#include <string.h>
#include "rank.h"
int main(void) {
    struct lab_card cards[128] = {0};
    unsigned used=0;
    for (unsigned i=0;i<4;++i) {
        assert((lab_retained(cards,used,0,false,4,0)!=0)==(i<3));
        struct lab_card c={0,i,1,4,true,"model"};
        assert(lab_record(cards,&used,c));
        c.job_id++;
        assert(lab_record(cards,&used,c) && used==i+1);
    }
    /* Three local cards stay capped even with two eligible idle cards. */
    assert(lab_retained(cards,3,2,false,1,~0U)==7);
    assert(lab_retained(cards,3,2,false,2,5)==5);
    assert(!lab_retained(cards,3,2,false,3,5));
    assert(!lab_retained(cards,used,2,false,1,0));
    /* Four physical cards, two per node, one free GPU cluster-wide. */
    cards[1].here=cards[3].here=false;
    assert(lab_retained(cards,4,1,false,1,~0U)==5);
    assert(lab_retained(cards,4,1,false,1,4)==4);
    assert(!lab_retained(cards,4,1,false,2,4));
    assert(!lab_retained(cards,4,1,false,1,2));
    assert(!lab_retained(cards,4,1,false,1,0));
    assert(lab_retained(cards,4,2,false,1,0)==~0U);
    cards[0].gpu=31;
    assert(lab_retained(cards,4,1,false,2,~0U)==((1U<<31)|4));
    cards[0].gpu=32;
    assert(!lab_retained(cards,4,1,false,1,~0U));
    for (unsigned i=0;i<4;++i) cards[i].here=false;
    assert(!lab_retained(cards,4,1,false,1,~0U));
    assert(lab_retained(cards,4,2,false,1,0)==~0U);
    assert(lab_retained(cards,3,0,false,16,0)==~0U);
    assert(!lab_retained(cards,2,4,true,1,~0U));
    assert(!lab_retained(cards,0,4,false,17,~0U));
    return 0;
}
"""
        with tempfile.TemporaryDirectory() as d:
            binary = Path(d)/'gate'
            subprocess.run(['cc','-I',str(ROOT/'slurm/cons_tres'),'-x','c','-','-o',binary],
                           input=code,text=True,check=True)
            subprocess.run([binary],check=True)



    def test_lifecycle_zero_gpu_samples_and_delayed_accounting(self):
        import runpy, datetime
        learn=runpy.run_path(str(SRC/'lab-auto-learn.py'))
        start=1700000000
        iso=lambda t:datetime.datetime.fromtimestamp(t).isoformat()
        row=dict(start=start,acct='u_alfa',first=start,last=0,key='key',peak=4,req=4,
                 ram_n=100,ram_ts=start+1499,solo=[],groups={},samples=0)
        state={'active':{'17':row}}
        calls=[]
        def call(*args):
            calls.append(args)
            return [] if len(calls)==1 else [
                f'17|COMPLETED|{iso(start-500)}|20|u_alfa|{iso(start-480)}',
                f'17|COMPLETED|{iso(start)}|1500|u_alfa|{iso(start+1500)}']
        learn['update'].__globals__['call']=call
        done={}
        learn['update'](state,{},start+1500,{},{},{},done)
        self.assertEqual(len(state['retiring']),1)
        learn['update'](state,{},start+1512,{},{},{},done)
        self.assertEqual(done['17.1700000000']['finished_at'],start+1500)
        self.assertTrue(state['past']['17_1700000000']['ram_ok'])
        self.assertFalse(state['retiring'])
        self.assertFalse(learn['memory_pressure'](dict(ram_auto=True,start=start), '17',{'17':[0,12,3426]},start))
        self.assertTrue(learn['memory_pressure'](dict(ram_auto=True), '17',{'_ram_oom':{'17':{'oom':1}}},start))

    def test_reconcile_exact_and_calibration_holdout(self):
        import sqlite3
        import lab_forecast as f
        now=1700000000
        with tempfile.TemporaryDirectory() as tmp:
            p=Path(tmp)/'e.db'
            f.record_accuracy(p,{}, {},{},now)
            with closing(sqlite3.connect(p)) as db, db:
                for i in range(20):
                    t=now-(90000 if i<15 else 3000)
                    db.execute("insert into samples values(?,?,?,?,?,?,?,?,?,?,?)",
                               (str(i),t,0,'gpua','p',t+10,'node',1,t+210,None,None))
            self.assertEqual(f.reconcile(p,[('0',now-90000,'wrong',now-89900)]),0)
            matches=[(str(i),now-(90000 if i<15 else 3000),'gpua',now-(90000 if i<15 else 3000)+110) for i in range(20)]
            self.assertEqual(f.reconcile(p,matches),20)
            self.assertEqual(f.reconcile(p,matches),0)
            self.assertEqual(f.calibrate(p,now)['factors']['node:early'],.67)
            with closing(sqlite3.connect(p)) as db, db:
                db.execute('UPDATE samples SET finish=start+210 WHERE start>?',(now-5000,))
            self.assertFalse(f.calibrate(p,now)['factors'])
            row=dict(method='progress',eta=now+100,low_confidence=True,capped=False)
            f.adjust_history(row,now,now+600,{'progress:early':1.5},0)
            self.assertEqual(row['eta'],now+100)

    def test_cuda_mapping_and_diagnosis(self):
        import uuid
        trace=load_module('t_launch',SRC/'lab_launch_trace.py')
        fail=load_module('t_labels',SRC/'lab_failure.py')
        def get(dst,n):
            dst._obj.value=n
            return 0
        def ident(dst,n):
            dst.raw=uuid.UUID(int=n.value+1).bytes
            return 0
        lib=SimpleNamespace(cuInit=lambda n:0,cuDeviceGetCount=lambda p:get(p,2),
                            cuDeviceGet=get,cuDeviceGetUuid=ident)
        env={'SLURM_JOB_GPUS':'1,3','CUDA_VISIBLE_DEVICES':'0,1'}
        mapping={'GPU-'+str(uuid.UUID(int=i+1)):dict(slurm_idx=idx) for i,idx in enumerate([1,3])}
        self.assertIsNone(trace.device_check(2,env,lib,mapping))
        self.assertEqual(trace.device_check(2,dict(env,CUDA_VISIBLE_DEVICES='0,0'),lib),'mapping')
        self.assertEqual(trace.device_check(3,{},lib),'mapping')
        for message,code in [(b'Invalid device ordinal','gpu_mapping'),(b'DistBackendError: NCCL error','nccl'),
                             (b'EADDRINUSE','rendezvous'),(b'error: unrecognized arguments: --x','arguments'),
                             (b'ConfigKeyError: key','config'),(b'RuntimeError: unknown','runtime'),
                             (b'ChildFailedError: worker','worker_exit')]:
            self.assertEqual(fail.classify(message),code)
            self.assertIn(code,fail.LABELS)

    def test_qos_reservation_units(self):
        # The same 7-day job changes rates before completion. Only usage changes.
        reserved=7*86400
        elapsed=9661
        self.assertLess(int(reserved*.75)-int(elapsed*.8)-int((reserved-elapsed)*.98),0)
        self.assertEqual(reserved-elapsed-(reserved-elapsed),0)
        src=(ROOT/'slurm/qos-runtime.patch').read_text()
        self.assertEqual(src.count('mutable personal factors'),4)
        self.assertNotIn('-\t\treal_decay',src)
        self.assertNotIn('-\t\trun_decay',src)

if __name__ == '__main__':
    unittest.main()
