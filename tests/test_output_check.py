"""Output authorization and classification regressions. No live broker, scheduler or GPU."""

import json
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
