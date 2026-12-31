"""Temporary files and synthetic mount records only. No live mount, ACL or credential changes."""

import contextlib
import hashlib
import importlib.util
import importlib.machinery
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE / 'tools'), str(HERE / 'source')]
import lab
import nfs_plan


def load(name, path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


check = load('checkpoint', HERE / 'source/lab-checkpoint')
guard = load('disk_policy', HERE / 'render/head/usr/local/lib/lab-storage-guard/guard.py')


class Files(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        d = Path(root.name)
        self.src = d / 'local.bin'
        self.dst = d / 'shared.bin'
        self.src.write_bytes(b'payload' * 200000)
        self.dst.write_bytes(b'known good')

    def test_verified_rotation(self):
        expected = hashlib.sha256(self.src.read_bytes()).hexdigest()
        receipt = check.publish(self.src, self.dst, expected)
        self.assertEqual(receipt['sha256'], expected)
        self.assertEqual(self.dst.read_bytes(), self.src.read_bytes())
        self.assertEqual((self.dst.parent / receipt['previous']).read_bytes(), b'known good')
        self.assertEqual(self.dst.stat().st_nlink, 1)
        fresh = self.dst.parent / 'new'
        self.assertIsNone(check.publish(self.src, fresh)['previous'])
        self.assertEqual(fresh.read_bytes(), self.src.read_bytes())

    def test_preserve_original_on_error(self):
        for operation in ('fsync', 'replace', 'link'):
            with self.subTest(operation=operation), patch.object(
                check.os, operation, side_effect=OSError(5, 'test')
            ):
                self.assertRaises(OSError, check.publish, self.src, self.dst)
            self.assertEqual(self.dst.read_bytes(), b'known good')
            self.assertEqual(self.dst.stat().st_nlink, 1)
        with patch.object(check, 'readback', return_value='invalid'):
            self.assertRaises(ValueError, check.publish, self.src, self.dst)
        self.assertRaises(ValueError, check.publish, self.src, self.dst, 'a' * 64)
        self.assertEqual(self.dst.read_bytes(), b'known good')
        self.assertEqual(len(list(self.dst.parent.glob('.lab-checkpoint-*'))), 0)

    def test_same_or_foreign_destination(self):
        self.assertRaises(ValueError, check.publish, self.src, self.src)
        link = self.dst.with_name('alias')
        link.symlink_to(self.dst)
        self.assertRaises(ValueError, check.publish, self.src, link)
        self.assertRaises(OSError, check.publish, link, self.dst)
        os.link(self.dst, self.dst.with_name('link'))
        self.assertRaises(ValueError, check.publish, self.src, self.dst)
        self.assertEqual(self.dst.read_bytes(), b'known good')

    def test_post_rename_uncertainty_is_visible(self):
        with patch.object(check.os, 'fsync', side_effect=[None, None, OSError(5, 'test')]):
            self.assertRaises(OSError, check.publish, self.src, self.dst)
        (backup,) = self.dst.parent.glob('shared.bin.previous-*')
        self.assertEqual(backup.read_bytes(), b'known good')
        self.assertEqual(self.src.read_bytes(), self.dst.read_bytes())


class Mounts(unittest.TestCase):
    def test_targets_and_idempotence(self):
        ns, _ = lab.site_config(None)
        for node, count in zip(ns, [2, 3, 3, 4]):
            expected = nfs_plan.endpoints(ns, node.name)
            self.assertEqual(len(expected), count)
            other = 'other:/unknown /archive nfs4 rw,soft 0 0\n'
            text = other + ''.join(
                f'{src}\t{target} nfs4   rw,soft,timeo=50,retrans=2,noauto 0 0 # site\n'
                for target, src in expected.items()
            )
            after, changes = nfs_plan.candidate(text, expected)
            self.assertEqual(len(changes), len(expected))
            self.assertEqual(after, other + text[len(other) :].replace(',soft,', ',hard,'))
            self.assertEqual(nfs_plan.candidate(after, expected), (after, []))
            for bad in (
                other,
                text + text,
                text.replace('rw,soft', 'rw,hard,soft'),
                text.replace('rw,soft', 'ro,soft'),
                text.replace('192.0.2.', '192.0.2.9'),
            ):
                self.assertRaises(ValueError, nfs_plan.candidate, bad, expected)

    def test_mount_counters(self):
        targets = ['/shared', '/shared_pools/p_5090']
        mounts = '\n'.join(
            f'5 1 0:42 / {p} rw - nfs4 example:/pool rw,soft,timeo=50' for p in targets
        )
        body = '\n'.join(
            f'device example:/pool mounted on {p} with fstype nfs4 statvers=1.1\n age: 333\n'
            ' WRITE: 300 300 1 100 0 10 10 11 3\n COMMIT: 4 4 0 12 2 13 15 15 0'
            for p in targets
        )
        first = guard.nfs_counters(mounts, body, {})
        self.assertEqual(len(first), 1)
        self.assertTrue(first['0:42']['soft'])
        changes = guard.nfs_counters(mounts, body.replace('11 3', '11 8'), first)
        self.assertEqual(changes['0:42']['WRITE_delta'], [0, 0, 5])
        reset = guard.nfs_counters(mounts, body.replace('333', '1'), first)
        self.assertNotIn('WRITE_delta', reset['0:42'])
        replaced = guard.nfs_counters(mounts.replace('5 1 0:42','7 1 0:42'), body, first)
        self.assertNotIn('WRITE_delta', replaced['0:42'])

    def test_incidents_survive_clean_polls_missing_samples_and_reboot(self):
        import lab_metrics as metrics
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'events.json'
            def poll(ts, old, **deltas):
                client = dict(soft=True,age=ts,WRITE=[105,0,51],COMMIT=[60,63,0],**deltas)
                report = dict(node='gpua',timestamp=ts,nfs={'0:3':client})
                guard.nfs_history(report, old, path)
                return report
            first = poll(2000,{})
            self.assertFalse(path.exists())
            t = poll(2030, first, COMMIT_delta=[0,12,0])
            w = poll(2060, t, WRITE_delta=[0,0,2])
            same = poll(2060, w, WRITE_delta=[0,0,2])
            self.assertEqual(same['nfs_recent'],w['nfs_recent'])
            after = poll(2090, {}, WRITE_delta=[0,0,0])
            self.assertEqual(after['nfs_recent'],dict(WRITE=[0,2,2060], COMMIT=[12,0,2030]))
            self.assertEqual(len(json.loads(path.read_text())['events']), 2)
            with patch.object(metrics.time, 'time', return_value=2091):
                text = metrics.render_metrics(dict(nodes=dict(gpua=dict(storage=after)),queue_error=True))
            self.assertIn('slurm_lab_nfs_major_timeouts{node="gpua",operation="COMMIT"} 63', text)
            self.assertIn('slurm_lab_nfs_timeouts_24h{node="gpua",operation="COMMIT"} 12', text)
            self.assertIn('slurm_lab_nfs_errors_24h{node="gpua",operation="WRITE"} 2', text)
            expired = poll(2030+86400, after)
            self.assertEqual(expired['nfs_recent'], dict(WRITE=[0,2,2060],COMMIT=[0,0,0]))
            self.assertEqual(metrics.nfs_recent(expired,2060+86400).get('WRITE'),None)
            self.assertEqual(poll(2060+86400, expired)['nfs_recent']['WRITE'],[0,0,0])

    def test_automount_does_not_shadow_real_nfs_statistics(self):
        path = '/shared_pools/p_ada'
        mounts = (
            f'1 1 0:01 / {path} rw - autofs systemd-1 rw\n'
            f'3 1 0:03 / {path} rw - nfs4 storage:/export rw,soft\n'
            '4 1 0:04 / /shared_pools/p_5090 rw - nfs4 other:/pool rw,hard\n'
            '2 1 0:04 / /shared rw - nfs4 other:/pool rw,hard'
        )
        automount = f'device systemd-1 mounted on {path} with fstype autofs'
        body = (
            f'device storage:/export mounted on {path} with fstype nfs4 statvers=1.1\n'
            ' age: 72\n WRITE: 150 160 2 1 2 3 4 5 7\n COMMIT: 4 4 0 1 2 3 4 5 3'
        )
        first = (
            'device other:/pool mounted on /shared with fstype nfs4 statvers=1.1\n'
            ' age: 102\n WRITE: 140 140 0 0 1 2 3 4 0\n COMMIT: 1 1 0 0 1 2 3 4 0'
        )
        second = first.replace('/shared', '/shared_pools/p_5090')
        wrong = body.replace('storage:/export', 'storage:/wrong').replace('4 5 7', '4 5 9')
        rows = [automount, wrong, second, body, first]
        a = guard.nfs_counters(mounts, '\n'.join(rows), {})
        self.assertEqual(set(a), {'0:03', '0:04'})
        self.assertEqual(a['0:03']['WRITE'], [150, 2, 7])
        self.assertEqual(a['0:03']['COMMIT'], [4, 0, 3])
        self.assertEqual(a['0:04']['path'], '/shared')
        self.assertFalse(a['0:04']['soft'])
        self.assertEqual(a, guard.nfs_counters(mounts, '\n'.join(reversed(rows)), {}))
        b = guard.nfs_counters(mounts, '\n'.join(rows).replace('4 5 7', '4 5 8'), a)
        self.assertEqual(b['0:03']['WRITE_delta'], [0, 0, 1])

    def test_missing_exports_and_incomplete_metrics_never_advertise_zero(self):
        import lab_metrics as metrics

        path = '/shared_pools/p_ada'
        mounts = f'3 1 0:03 / {path} rw - nfs4 storage:/export rw,soft'
        body = f'device systemd-1 mounted on {path} with fstype autofs'
        incomplete = guard.nfs_counters(mounts, body, {})
        self.assertNotIn('WRITE', incomplete['0:03'])
        good = dict(soft=True, age=0, WRITE=[1, 0, 0], COMMIT=[1, 0, 3])
        bad = [
            None,
            {},
            incomplete,
            {'other': good, 'a': {}},
            {'a': dict(good, age=None)},
            {'a': dict(good, COMMIT=[1, 0, -1])},
            {'a': dict(good, WRITE=[True, 0, 3])},
            {'a': dict(good, WRITE=None)},
        ]

        def output(clients):
            nd = dict(storage=dict(timestamp=50, nfs=clients))
            with patch.object(metrics.time, 'time', return_value=60):
                return metrics.render_metrics(dict(nodes={'gpua': nd}, queue_error=True))

        for clients in bad:
            text = output(clients)
            self.assertIn('slurm_lab_nfs_sample_valid{node="gpua"} 0', text)
            self.assertNotIn('slurm_lab_nfs_io_errors{', text)
        text = output({'0:3': good, '0:4': dict(good, soft=False)})
        self.assertIn('slurm_lab_nfs_sample_valid{node="gpua"} 1', text)
        self.assertIn('slurm_lab_nfs_soft_mounts{node="gpua"} 1', text)
        self.assertIn('slurm_lab_nfs_io_errors{node="gpua",operation="WRITE"} 0', text)
        self.assertIn('slurm_lab_nfs_io_errors{node="gpua",operation="COMMIT"} 6', text)
        self.assertFalse(metrics.nfs_sample_valid(dict(timestamp=50, nfs={'x': good}), 171))

    def test_storage_sample_only_writes_current_status(self):
        with tempfile.TemporaryDirectory() as root:
            status = Path(root) / 'status.json'
            disk = dict(device=1, level='ok', available_bytes=55 * guard.GB, warn_gb=40)
            with patch.object(guard, 'REPORT', status), patch.object(guard, 'nfs_counters', return_value={}), \
                    patch.object(guard, 'read_status', wraps=guard.read_status) as read, \
                    patch.object(guard, 'store', wraps=guard.store) as store, contextlib.redirect_stdout(io.StringIO()):
                guard.apply(dict(node='example', timestamp=1200, disks=dict(system=disk)))
                self.assertEqual([c.args[0] for c in read.call_args_list], [status, status.parent/'nfs-history.json'])
                self.assertEqual(store.call_count, 1)
            self.assertEqual(json.loads(status.read_text())['disks']['system'], disk)

    def test_strict_disk_thresholds(self):
        for n in (1, 2, 4, 8):
            with patch.dict(guard.NODES, example=(n, '/mnt/store')):
                rules = guard.policy('example')
            for key, amount in (('system',20), ('data',50)):
                max_free = 1000 * guard.GB
                thresholds = guard.limits(rules[key][1],max_free)
                warning = n * amount * guard.GB
                self.assertEqual(thresholds,(warning,warning//2,warning//10))
                for t, exact, below in zip(thresholds,('ok','warn','critical'),
                                            ('warn','critical','block')):
                    self.assertEqual(guard.level(t,*thresholds),exact)
                    self.assertEqual(guard.level(t-1,*thresholds),below)
            self.assertIsNone(rules['shared'][1])
        for total in (1000000, 1000001, 19919929344000, 19919929344001):
            thresholds = guard.limits(None,total)
            for i,pct in enumerate((10,5,1)):
                t=thresholds[i]
                self.assertLess(100*(t-1),total*pct)
                self.assertGreaterEqual(100*t,total*pct)
                self.assertEqual(guard.level(t,*thresholds),('ok','warn','critical')[i])
                self.assertEqual(guard.level(t-1,*thresholds),('warn','critical','block')[i])
        with self.assertRaises(OSError):
            guard.limits(None,0)

    def test_live_measurement_uses_configured_devices_and_bavail(self):
        from types import SimpleNamespace as NS
        node=next(iter(guard.POOL_HOSTS))
        paths=['/','/data','/shared']
        mounts='\n'.join('1 1 0:3 / '+p+' rw - ext4 dev rw' for p in paths)
        available={'/':39,'/data':100,'/shared':50}
        def fs(path):
            return NS(f_blocks=1000, f_bavail=available[path], f_bfree=600, f_frsize=guard.GB)
        with patch.dict(guard.NODES,{node:(4,'/data')}),patch.object(
                guard.Path,'read_text',return_value=mounts),patch.object(
                guard.os,'statvfs',side_effect=fs),patch.object(guard.os,'stat',return_value=NS(st_dev=99)):
            sample=guard.measure(node)['disks']
            self.assertEqual(sample['system']['level'],'critical')
            self.assertEqual(sample['data']['level'],'warn')
            self.assertFalse(sample['data']['migration_due'])
            self.assertEqual(sample['shared']['level'],'warn')
            self.assertEqual(sample['shared']['stop_gb'],10)
            available.update({'/':8,'/data':99,'/shared':9})
            sample=guard.measure(node)['disks']
            self.assertEqual(sample['system']['level'],'critical')
            self.assertTrue(sample['data']['migration_due'])
            self.assertEqual(sample['shared']['level'],'block')



class Review(unittest.TestCase):
    def run_orphan(self, fail):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        var, tmp, cg, mps = [root / k for k in ('var', 'tmp', 'cg', 'mps')]
        for p in [var, tmp, cg, mps, mps / 'alice']:
            p.mkdir()
        old = mps / 'alice/home-37-abc'
        old.mkdir(mode=0o700)
        (old / 'keep').write_text('keep')
        os.utime(old, (10, 10))
        status = root / 'status.json'
        with patch.object(guard, 'MPS_UID', os.geteuid()), patch.object(
            guard, 'mps_binding', side_effect=fail
        ), patch.object(
            guard, '_run_as_owner', side_effect=AssertionError('must never assume ownership')
        ), patch(
            'syslog.syslog'
        ), contextlib.redirect_stdout(
            io.StringIO()
        ):
            if isinstance(fail, guard.NoBinding):
                for _ in range(2):
                    r = guard.cleanup_orphans(
                        'gpua', now=9000, cg_root=cg, roots=(var, tmp, mps), status_path=status
                    )
                    self.assertEqual(r['caches_review'], 1)
                self.assertEqual(json.loads(status.read_text())['added'], 0)
            else:
                with self.assertRaises(RuntimeError):
                    guard.cleanup_orphans(
                        'gpua', now=9000, cg_root=cg, roots=(var, tmp, mps), status_path=status
                    )
        self.assertEqual((old / 'keep').read_text(), 'keep')
        return json.loads(status.read_text())

    def test_review_is_not_io_success(self):
        entry = self.run_orphan(guard.NoBinding('no account'))
        self.assertEqual(entry['retained'], 1)
        self.assertEqual(entry['caches_failed'], 0)
        self.assertEqual(entry['reasons'], {'binding_absent': 1})

    def test_io_and_ambiguous_evidence_still_fail(self):
        for exc in (OSError(5, 'fault'), KeyError('unknown local group'), ValueError('ambiguous')):
            entry = self.run_orphan(exc)
            self.assertEqual(entry['caches_failed'], 1)
            self.assertEqual(entry['caches_review'], 0)
