"""Exercise the log spool without a GPU, user data or network mounts."""
import contextlib
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

HOOKS = Path(__file__).resolve().parent / 'render/head/usr/libexec/lab-fast-logs'
sys.path[:0] = [str(HOOKS), str(Path(__file__).resolve().parent / 'source')]
import lab_log_cache as logs


class LogSpool(unittest.TestCase):
    def setUp(self):
        cleanup = contextlib.ExitStack()
        self.addCleanup(cleanup.close)
        self.work = Path(cleanup.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.ssd, self.share = self.work / 'ssd', self.work / 'share'
        self.ssd.mkdir()
        self.share.mkdir()
        self.dest = self.share / 'events.out.tfevents.host.123'
        cleanup.enter_context(patch.multiple(logs, BASE=self.ssd, SHARED=(self.share,), _session=None))
        cleanup.enter_context(patch.object(logs, 'local_ready', return_value=True))
        cleanup.enter_context(patch.dict(os.environ, SLURM_JOB_ID='17'))
        self.addCleanup(self.stop_spool)

    def stop_spool(self):
        if logs._session and logs._session.thread.is_alive():
            logs.finish()

    def stage(self):
        p = Path(logs.stage(str(self.dest), 'tensorboard'))
        self.assertIn(self.ssd, p.parents)
        return p

    def test_recover_remounted_export(self):
        import json
        folder = self.ssd / 'stream-x'
        folder.mkdir()
        with patch.object(logs,'nfs_identity',return_value=['nfs4','server:/data','/',str(self.dest)]) as endpoint:
            logs.reserve(folder,self.dest)
            src = folder / self.dest.name
            src.write_bytes(b'head tail')
            self.dest.write_bytes(b'head')
            meta = folder / 'target.json'
            record = json.loads(meta.read_text())
            record[1] += 1
            meta.write_text(json.dumps(record))
            with patch.object(logs,'nfs_identity',return_value=['nfs4','another:/data','/',str(self.dest)]):
                self.assertRaises(ValueError,logs.copy_tail,folder,None,True)
            self.assertTrue(endpoint.called)
            logs.copy_tail(folder,None,True)
        self.assertEqual(self.dest.read_bytes(),b'head tail')

    @unittest.skipIf(os.geteuid() == 0, 'recovery deliberately disabled for root')
    def test_old_missing_targets_held_and_reported_without_private_paths(self):
        import io, json
        root=self.ssd/'lab-log-1909-abcd'
        root.mkdir(mode=0o700)
        (root/'lock').touch()
        targets = [self.share/'private'/self.dest.name, self.share/'run-private.wandb']
        targets[0].parent.mkdir()
        for k,target in enumerate(targets):
            stream = root / ('stream-' + str(k))
            stream.mkdir()
            logs.reserve(stream,target)
            (stream / target.name).write_bytes(b'tail')
            target.unlink()
        targets[0].parent.rmdir()
        for _ in range(2):
            report = io.StringIO()
            with contextlib.redirect_stdout(report):
                self.assertEqual(logs.recovery_cli(root),78)
            self.assertNotIn('private',report.getvalue())
            self.assertEqual(json.loads(report.getvalue())['retained_reasons'],
                             dict(review_target_parent_missing=1,review_target_missing=1))
            self.assertFalse(targets[0].parent.exists())
            for k,target in enumerate(targets):
                self.assertFalse(target.exists())
                stream = root / ('stream-' + str(k))
                self.assertEqual((stream/target.name).read_bytes(),b'tail')
                self.assertTrue((stream/'target.json').exists())
        (root/'stream-2').mkdir()
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(logs.recovery_cli(root),1)
        self.assertTrue(root.exists())

    def test_legacy_remount_keeps_data_even_for_same_inode(self):
        import json
        stream = self.ssd/'stream-old'
        stream.mkdir()
        logs.reserve(stream,self.dest)
        record = json.loads((stream/'target.json').read_text())[:3]
        record[1] += 1
        (stream/'target.json').write_text(json.dumps(record))
        (stream/self.dest.name).write_bytes(b'local')
        with self.assertRaisesRegex(logs.ReviewRequired,'target_device_changed'):
            logs.copy_tail(stream,final=True)
        self.assertEqual((stream/self.dest.name).read_bytes(),b'local')
        self.assertEqual(self.dest.read_bytes(),b'')

    def test_empty_unstarted_stream(self):
        folder = self.ssd / 'stream-w'
        folder.mkdir()
        logs.reserve(folder,self.dest)
        self.assertEqual(logs.copy_tail(folder,None,True),0)
        self.assertEqual(self.dest.read_bytes(),b'')
        self.assertFalse(folder.exists())

    def test_interval_and_final(self):
        with patch.object(logs, 'INTERVAL', .05):
            p = self.stage()
            p.write_bytes(b'first')
            deadline = time.monotonic() + 3
            while self.dest.stat().st_size != 5 and time.monotonic() < deadline:
                time.sleep(.01)
            self.assertEqual(self.dest.read_bytes(), b'first')
            with p.open('ab') as stream:
                stream.write(b'second')
            logs.finish()
            self.assertEqual(self.dest.read_bytes(), b'firstsecond')
            self.assertEqual(list(self.ssd.iterdir()), [])

    def test_no_checkpoint_or_existing_path(self):
        self.dest.write_bytes(b'old')
        for path in (self.dest, self.share / 'weights.pt', self.share / 'config.json',
                     self.share / 'wandb' / 'last.ckpt', self.work / self.dest.name,
                     'gs://bucket/' + self.dest.name):
            self.assertEqual(logs.stage(path, 'tensorboard'), path)
        self.assertIsNone(logs._session)
        self.assertEqual(self.dest.read_bytes(), b'old')

    def test_low_space_and_missing_disk(self):
        for outcome in (False, OSError('disk missing')):
            with patch.object(logs, 'local_ready', side_effect=[outcome]):
                self.assertEqual(logs.stage(self.dest, 'tensorboard'), self.dest)
        self.assertIsNone(logs._session)

    def test_replaced_target_and_symlink(self):
        p = self.stage()
        p.write_bytes(b'private')
        self.dest.rename(self.share / 'original')
        other = self.share / 'model.pt'
        other.write_bytes(b'keep')
        self.dest.symlink_to(other)
        self.assertRaises(OSError, logs.copy_tail, p.parent)
        self.dest.unlink()
        self.dest.write_bytes(b'old')
        self.assertRaises(ValueError, logs.copy_tail, p.parent)
        self.assertEqual(other.read_bytes(), b'keep')
        self.assertEqual(p.read_bytes(), b'private')
        self.dest.unlink()
        (self.share / 'original').rename(self.dest)

    def test_conflict_keeps_source(self):
        p = self.stage()
        p.write_bytes(b'abcd')
        self.dest.write_bytes(b'AB')
        self.assertRaises(ValueError, logs.copy_tail, p.parent, None, True)
        self.assertEqual(self.dest.read_bytes(), b'AB')
        self.assertEqual(p.read_bytes(), b'abcd')
        self.dest.write_bytes(b'ab')

    def test_short_write_replay(self):
        p = self.stage()
        content = bytes(range(256)) * 5000
        p.write_bytes(content)
        real = os.write

        def short(fd, chunk):
            return real(fd, chunk[:4096])

        with patch.object(logs.os, 'write', short):
            self.assertEqual(logs.copy_tail(p.parent), len(content))
        self.assertEqual(self.dest.read_bytes(), content)
        self.assertEqual(logs.copy_tail(p.parent), len(content))
        self.assertEqual(self.dest.read_bytes(), content)

    def test_offline_then_recovery(self):
        p = self.stage()
        p.write_bytes(b'event tail')
        root = logs._session.root
        offline = self.work / 'offline'
        self.share.rename(offline)
        logs.finish()
        self.assertTrue(p.is_file())
        offline.rename(self.share)
        if os.geteuid():
            logs.recover(root)
            self.assertFalse(root.exists())
        else:
            self.assertRaises(ValueError, logs.recover, root)
            self.assertTrue(logs.sync(root, {}, True))
        self.assertEqual(self.dest.read_bytes(), b'event tail')

    def test_wandb_resume_and_files_directory(self):
        dest = self.share / 'run-example.wandb'

        class Settings:
            def to_proto(self):
                return SimpleNamespace(sync_file=SimpleNamespace(value=str(dest)),
                                       files_dir=str(self_share))

        self_share = self.share
        logs.wandb(SimpleNamespace(Settings=Settings))
        s = Settings()
        s.resume = 'allow'
        self.assertEqual(s.to_proto().sync_file.value, str(dest))
        s.resume = None
        local = Path(s.to_proto().sync_file.value)
        self.assertIn(self.ssd, local.parents)
        self.assertEqual(s.to_proto().sync_file.value, str(local))
        self.assertEqual(s.to_proto().files_dir, str(self.share))
        local.write_bytes(b'wb')
        logs.finish()
        self.assertEqual(dest.read_bytes(), b'wb')

    @unittest.skipIf(os.geteuid() == 0, 'job hooks deliberately disabled for root')
    def test_child_clean_path_and_site_chain(self):
        site = self.work / 'site'
        site.mkdir()
        (site / 'sitecustomize.py').write_text("import os; os.environ['PREVIOUS_SITE']='yes'")
        env = dict(os.environ, PYTHONPATH=str(HOOKS)+os.pathsep+str(site), LAB_FAST_LOGS='1')
        code = """
import os, sys, subprocess
assert os.environ['PREVIOUS_SITE']=='yes'
os.environ.pop('PYTHONPATH')
result = subprocess.check_output([sys.executable, '-c',
    'import os,sys; print(os.environ["PYTHONPATH"], "lab_log_cache" in sys.modules)'])
print(result.decode().strip())
"""
        output = subprocess.check_output([sys.executable, '-c', code], env=env, text=True)
        self.assertEqual(output.strip(), str(HOOKS) + ' True')
        env['LAB_FAST_LOGS'] = '0'
        subprocess.check_call([sys.executable, '-c',
                               'import sys; assert "lab_log_cache" not in sys.modules'], env=env)

    def test_launcher_preserves_checkpoint_paths(self):
        import lab_output as output
        for application in (['python', 'train.py', '--save-dir', str(self.work)],
                            ['env', 'MODE=test', output.MPS, 'python', 'train.py']):
            cmd = [output.LAUNCH, '--local-first', '--', *application]
            env = {'PYTHONPATH':'/custom'}
            with patch.object(output.os,'geteuid',return_value=1001), \
                    patch.object(output, 'route_dir',return_value=None), \
                    patch.object(Path,'is_file',return_value=True):
                actual, _ = output.prepare(cmd, '/tmp/example.out','guest','gpua','17',env,str)
                self.assertEqual(application, actual)
                self.assertEqual(env['LAB_FAST_LOGS'], '1')
                self.assertEqual(env['PYTHONPATH'], '/usr/libexec/lab-fast-logs:/custom')
                disabled = dict(LAB_FAST_LOGS='0')
                output.prepare(cmd, '/tmp/example.out','guest','gpua','17',disabled,str)
                self.assertNotIn('PYTHONPATH', disabled)
                untouched = {}
                output.prepare(application, '/tmp/example.out','guest','gpua','17',untouched,str)
                self.assertFalse(untouched)

    @unittest.skipIf(os.geteuid() == 0, 'recovery deliberately disabled for root')
    def test_abrupt_exit(self):
        code = """
import sys,os
from pathlib import Path
import lab_log_cache as cache
cache.BASE = Path(sys.argv[1])
target = Path(sys.argv[2])
cache.SHARED = (target.parent,)
cache.local_ready = lambda:True
Path(cache.stage(target,'tensorboard')).write_bytes(b'last-event')
os._exit(0)
"""
        env = dict(os.environ, PYTHONPATH=str(HOOKS), LAB_FAST_LOGS='1')
        subprocess.check_call([sys.executable,'-B','-c',code,str(self.ssd),str(self.dest)],env=env)
        root, = self.ssd.iterdir()
        self.assertEqual(self.dest.read_bytes(), b'')
        logs.recover(root)
        self.assertEqual(self.dest.read_bytes(), b'last-event')
        self.assertFalse(root.exists())
