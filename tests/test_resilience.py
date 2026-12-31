"""Offline recovery and admission regressions. No scheduler or GPU required."""
import importlib.util
import json
import os
from pathlib import Path
import signal
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

BASE = Path(__file__).resolve().parent
sys.path[:0] = [str(BASE / 'source'), str(BASE / 'render/head/usr/libexec/lab-fast-logs')]
import lab_drain as drain
import lab_storage_gate as gate
import lab_xid_drain as xid
import lab_log_cache as logs
import lab_output as out
import lab_launch_trace as trace

NODE = xid.NODE
NOW = 1900000000


def report():
    return dict(node=NODE, timestamp=NOW, disks={k: dict(level='ok') for k in drain.DISKS})


class Health(unittest.TestCase):
    def test_storage_expiration_and_binding(self):
        for invalid in (None, {}, dict(report(), timestamp=NOW-121),
                        dict(report(), timestamp=NOW+5), dict(report(), node='wrong'),
                        dict(report(), disks={'data': dict(level='ok')})):
            self.assertFalse(drain.disk_ready(invalid, NODE, NOW))
        for level in ['warn', 'critical', 'ok', 'block', 'unknown', None]:
            d = report()
            d['disks']['data']['level'] = level
            self.assertEqual(drain.disk_ready(d, NODE, NOW), level in ('warn', 'critical', 'ok'))
        snap = dict(node=NODE, storage=report(), guard=dict(node=NODE, timestamp=NOW, clear=True, gpu_ok=True))
        self.assertTrue(drain.placement_ready(snap, NODE, NOW))
        self.assertFalse(drain.placement_ready(snap, NODE, NOW+76))
        snap['guard']['clear'] = False
        self.assertFalse(drain.placement_ready(snap, NODE, NOW))
        with patch.object(drain, 'read_nodes', return_value={NODE:({'MIXED'},'')}), \
                patch.object(drain, 'node_ready',return_value=False):
            self.assertTrue(gate.unavailable({NODE}, probe=False))

    def test_combined_drains(self):
        disks = report()
        ram = dict(node=NODE, ts=NOW, level='ok', since=NOW-90)
        disk = 'lab_storage_low_data'

        def decide(reason, fault='', gpu=True):
            return xid.decision({'MIXED','DRAIN'}, reason, fault, gpu, disks, ram, NOW)

        for reason in [disk, xid.RAM_REASON]:
            self.assertEqual(decide(reason, xid.REASON), ('Reason='+xid.REASON,))
            self.assertFalse(decide(reason, gpu=False))
            self.assertEqual(decide(reason), ('State=UNDRAIN',))
        for reason in ['operator', 'lab_reboot', xid.REASON, xid.recorder.COUNT_REASON]:
            self.assertFalse(decide(reason))
            self.assertFalse(decide(reason, xid.REASON))
        for k in drain.DISKS:
            disks['disks'][k]['level']='critical'
            self.assertFalse(xid.decision({'IDLE'},'', '',True,disks,ram,NOW))
            self.assertEqual(decide(disk), ('State=UNDRAIN',))
            disks['disks'][k]['level']='block'
            self.assertEqual(xid.decision({'IDLE'},'', '',True,disks,ram,NOW),
                             ('State=DRAIN','Reason=lab_storage_low_'+k))
            disks['disks'][k]['level']='ok'
        disks['disks']['data']['level']='block'
        self.assertEqual(decide(xid.RAM_REASON), ('Reason='+disk,))
        ram['level']='critical'
        disks['disks']['data']['level']='ok'
        self.assertEqual(decide(disk), ('Reason='+xid.RAM_REASON,))
        ram.update(level='ok', since=NOW-59)
        self.assertFalse(decide(disk))
        ram.update(since=NOW-80, ts=NOW-16)
        self.assertFalse(decide(disk))
        ram.update(ts=NOW)
        disks['timestamp']=NOW-130
        self.assertFalse(decide(xid.RAM_REASON))

    def test_actual_routed_mount(self):
        with tempfile.TemporaryDirectory() as work:
            base = Path(work)
            pool = base / 'pool'
            pool.mkdir()
            (base / 'alias').symlink_to(pool)
            other = next(n for n in gate.IP if n != NODE)
            mounts = f'1 0 0:5 / {pool} rw - nfs4 {gate.IP[other]}:/data rw'
            with patch.object(gate,'ROOTS',{str(pool):other}), \
                    patch.object(Path,'read_text',return_value=mounts) as proc, \
                    patch.object(os,'geteuid',return_value=1001), \
                    patch.object(gate,'unavailable',return_value=True) as check:
                with self.assertRaises(gate.StorageUnavailable) as caught:
                    gate.verify_routes([base/'alias'/'next'],NODE)
                self.assertEqual(trace.failure(caught.exception), 'storage')
                check.assert_called_once_with({other}, cached=True)
                with self.assertRaises(gate.StorageUnavailable):
                    gate.verify_routes([base/'alias'/'next'],NODE,fresh=True)
                check.assert_called_with({other}, cached=False)
                proc.return_value = ''
                with self.assertRaises(gate.StorageUnavailable) as caught:
                    gate.resolved_hosts([pool/'out'], NODE)
                self.assertEqual(trace.failure(caught.exception), 'mount')
                proc.return_value = mounts.replace(gate.IP[other],gate.IP[NODE])
                with self.assertRaises(gate.StorageUnavailable) as caught:
                    gate.resolved_hosts([pool/'out'], NODE)
                self.assertEqual(trace.failure(caught.exception), 'endpoint')
                with patch.object(Path, 'lstat', side_effect=PermissionError(13, 'private')):
                    with self.assertRaises(gate.StorageUnavailable) as caught:
                        gate.resolved_hosts([pool/'out'], NODE)
                self.assertEqual(trace.failure(caught.exception), 'access')
                self.assertEqual(trace.failure(out.PoolUnavailable('private')), 'pool')
                self.assertEqual(trace.failure(gate.StorageUnavailable('private', 'resolve')), 'resolve')
                self.assertEqual(trace.failure(gate.StorageUnavailable('private', 'private')), 'error')

    def test_local_login_without_shared_home(self):
        cmd = [out.LAUNCH, '--local-first', '--', 'train']
        with patch.object(os, 'geteuid', return_value=1111), patch.dict(os.environ, {}), \
                patch.object(gate, 'verify_routes', side_effect=gate.StorageUnavailable('blocked')) as verify:
            args = ('local.log', 'local', NODE, '21', {}, str)
            routed = []
            result, notes = out.prepare(cmd,*args,routed=routed,shared_home=False)
            self.assertEqual(result,['train'])
            self.assertEqual(routed,[])
            verify.assert_not_called()
            self.assertIn('original log path',notes[0])
            with self.assertRaises(gate.StorageUnavailable):
                out.prepare(cmd,*args,routed=[],shared_home=True)
            explicit = cmd[:2]+['--out-dir','/shared/users/local/results/demo']+cmd[2:]
            with self.assertRaises(gate.StorageUnavailable):
                out.prepare(explicit,*args,routed=[],shared_home=False)

    def test_specific_route_audit_with_running_socket_collector(self):
        import lab_job_events as events
        record = dict(node=NODE,start=101,end=103,elapsed=2)
        for kind, text in trace.ROUTE_ERRORS.items():
            with patch.dict(os.environ, SLURM_JOB_ID='125'), patch.object(trace.socket, 'socket') as create:
                trace.mark('route', kind)
                create.return_value.__enter__.return_value.sendto.assert_called_once_with(
                    b'L 125 route reject', trace.SOCK)
            rows = [(NODE,103,'launch:route:reject'), (NODE,103,'launch:route:'+kind)]
            self.assertIn(text, events.launch_detail(record,rows)[2])
            self.assertIsNone(events.launch_detail(record, [('other',103,'launch:route:'+kind)]))
            self.assertIsNone(events.launch_detail(record, [(NODE,100,'launch:route:'+kind)]))
            self.assertIsNone(events.launch_detail(record, [(NODE,103,'launch:exec:'+kind)]))

    def test_recycled_job_and_requeue(self):
        with tempfile.TemporaryDirectory() as work, patch.dict(os.environ,{}), \
                patch.object(out,'SHARED',Path(work)/'users'), \
                patch.object(out,'POOLS',Path('/shared_pools')), \
                patch.object(os.path,'ismount',return_value=True), \
                patch.object(gate,'unavailable',return_value=False), \
                patch.object(out,'order',return_value=['p_5090']), \
                patch.object(os,'geteuid',return_value=1012):
            def launch(instance):
                out.prepare([out.LAUNCH,'--local-first','--','train'],str(Path(work)/'test.out'),
                            'owner',NODE,'42',{},str,instance=instance)
                return Path(os.environ['LAB_JOB_OUT_DIR'])
            old=launch('a'*24)
            (old/'metrics').write_text('old')
            self.assertEqual(launch('a'*24),old)
            new=launch('b'*24)
            self.assertNotEqual(new,old)
            self.assertFalse((new/'metrics').exists())
            self.assertEqual((old/'metrics').read_text(),'old')


class Recovery(unittest.TestCase):
    @staticmethod
    def guard():
        path = BASE/'render/head/usr/local/lib/lab-storage-guard/guard.py'
        spec = importlib.util.spec_from_file_location('isolated_guard', path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def test_identity_and_age(self):
        g=self.guard()
        self.assertEqual(g.ORPHAN_GRACE_SECONDS,7200)
        with patch.object(os,'geteuid',return_value=990):
            self.assertFalse(g._run_as_owner(g.MPS_UID, g.MPS_UID, self.fail))
        unit=(BASE/'render/head/etc/systemd/system/lab-orphan-recovery.service').read_text()
        self.assertIn('User=root', unit)
        self.assertIn(' --cleanup', unit)
        self.assertIn('NoNewPrivileges=yes',unit)
        self.assertNotIn(' --cleanup',(BASE/'render/head/etc/systemd/system/lab-storage-guard.service').read_text())

    def test_mps_attempt_and_local_group(self):
        from types import SimpleNamespace as NS
        g = self.guard()
        billing = NS(dispatch_owner=lambda line: 'alice', canonical=lambda a: a)
        stamp = int(time.mktime(time.strptime('2026-12-20T13:00:30','%Y-%m-%dT%H:%M:%S')))
        row = (f'22|931|{NODE}|COMPLETED|2026-12-20T13:00:00|2026-12-20T13:01:00|'
               'u_alice|sbatch --comment=LAB_OWNER=alice;LAB_TARGET=auto;LAB_MPS=1;')
        users = {'alice': {NODE: {'user':'local','uid':1001}}}
        u = NS(pw_name='local',pw_uid=1001,pw_gid=1024)
        def check(rows,gid=1024):
            return g.recovery_binding(NODE,'22',stamp,gid,rows,users,billing)
        with patch.object(g.pwd,'getpwnam',return_value=u), \
                patch.object(g.pwd,'getpwall',return_value=[u]), \
                patch.object(g.grp,'getgrgid',return_value=NS(gr_mem=[])) as lookup:
            self.assertEqual(check([row]),('alice',1024))
            for records in ([], [row,row], [row.replace('MPS=1','MPS=0')],
                            [row.replace('13:01:00','13:00:01')], [row.replace('u_alice','u_other')],
                            [row.replace('COMPLETED','RUNNING')], [row.replace('|931|','|1001|')]):
                self.assertRaises(ValueError,check,records)
            self.assertRaises(ValueError,check,[row],999)
            lookup.return_value=NS(gr_mem=['other'])
            self.assertRaises(ValueError,check,[row])

    def test_separate_orphan_review_and_cache_failures(self):
        import io, contextlib
        g=self.guard()
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            cg, var, tmp = [root/k for k in ('cg','var','tmp')]
            for directory in (cg,var,tmp):
                directory.mkdir()
            for item in [var/'lab-log-23-old',tmp/'lab-cache-51-old']:
                item.mkdir(mode=0o700)
                os.utime(item,(1,1))
            with patch.object(g,'_valid_cache_owner',return_value=True), \
                    patch.object(g,'_run_as_owner',side_effect=[None,False]), \
                    contextlib.redirect_stdout(io.StringIO()) as output:
                with self.assertRaisesRegex(RuntimeError,'incomplete orphan recovery'):
                    g.cleanup_orphans(NODE,now=NOW,cg_root=cg,roots=(var,tmp))
            summary = json.loads(output.getvalue().splitlines()[-1])
            self.assertEqual(summary,dict(logs_review=1,caches_review=0,logs_failed=0,caches_failed=1,
                                          logs_recovered=0,caches_removed=0,retained=2))
            self.assertTrue((var/'lab-log-23-old').exists())
            self.assertTrue((tmp/'lab-cache-51-old').exists())
            self.assertEqual(g.error_label(PermissionError(13, 'private')), 'EACCES')

    def test_wrong_spool_owner_keeps_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            dest=root/'run-foo.wandb'
            stream=root/'stream-test'
            stream.mkdir()
            with patch.object(logs,'SHARED',(root,)):
                logs.reserve(stream,dest)
                source=stream/dest.name
                source.write_bytes(b'pending')
                with self.assertRaises(ValueError):
                    logs.copy_tail(stream,final=True,owner='someone')
                self.assertEqual(source.read_bytes(),b'pending')
                self.assertEqual(dest.stat().st_size,0)

    def test_signal_tail(self):
        if not os.geteuid():
            self.skipTest('spool recovery only runs as owner')
        with tempfile.TemporaryDirectory() as work, patch.dict(os.environ, SLURM_JOB_ID='29'), \
                patch.multiple(logs, BASE=Path(work),SHARED=(Path(work),),_session=None,
                               _signals_installed=False),patch.object(logs,'local_ready',return_value=True):
            target=Path(work)/'run-local.wandb'
            source=Path(logs.stage(target,'wandb'))
            spool=logs._session
            try:
                with source.open('wb', buffering=0) as writer:
                    writer.write(b'begin')
                    def previous(*_):
                        writer.write(b'tail')
                    with patch.object(signal,'getsignal',return_value=previous), \
                            patch.object(signal,'signal') as register:
                        logs._install_signal_flush()
                    register.call_args_list[0].args[1](signal.SIGTERM,None)
                    self.assertTrue(spool.flushed.wait(2))
                    self.assertEqual(target.read_bytes(),b'begintail')
                    logs.finish()
                    writer.write(b'late')
                    self.assertTrue(source.exists())
                logs.recover(spool.root)
                self.assertEqual(target.read_bytes(),b'begintaillate')
            finally:
                logs.finish()


if __name__ == '__main__':
    unittest.main()
