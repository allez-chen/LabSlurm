import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if ROOT.name == "tests":
    ROOT = ROOT.parent
sys.path.insert(0, str(ROOT / 'tools'))
import lab

sys.path.insert(0, str(ROOT / 'src/dispatch'))
import lab_slurm as sdk
import release_agent


class Consistency(unittest.TestCase):
    def test_reject_split(self):
        rows = json.loads((ROOT / 'config/layout.json').read_text())
        lab.check_sources(rows)
        row = next(
            r for r in rows if r.get('source') == 'src/policy/lab_billing_identity.py'
        )
        row['nodes'].remove('edge')
        with self.assertRaises(ValueError):
            lab.check_sources(rows)
        with self.assertRaises(ValueError):
            lab.check_sources(
                rows + [dict(row, nodes=['edge'], source='variants/edge/old.py')]
            )

    def test_reject_old_policy(self):
        with self.assertRaisesRegex(ValueError, 'noncanonical'):
            release_agent.check_installed(
                {
                    'targets': {
                        '/opt/lab-slurm/bin/lab_billing_identity.py': {
                            'source': 'old.py'
                        }
                    }
                }
            )


class Reporting(unittest.TestCase):
    def setUp(self):
        import os
        from unittest.mock import patch

        env = patch.dict(os.environ, {'SLURM_JOB_ID': '42'}, clear=True)
        env.start()
        self.addCleanup(env.stop)
        sdk._next = 0

    def test_throttle_and_counters(self):
        from unittest.mock import patch

        with patch.object(sdk.threading, 'Thread') as thread, patch.object(
            sdk.time, 'monotonic'
        ) as clock:
            clock.return_value = 100
            self.assertTrue(sdk.progress(0, 100))
            self.assertEqual(thread.call_args.kwargs['args'], (b'42 0 100',))
            self.assertTrue(thread.call_args.kwargs['daemon'])
            clock.return_value = 144
            self.assertFalse(sdk.progress(5, 100))
            clock.return_value = 145
            self.assertTrue(sdk.progress(6, 100))
            self.assertEqual(thread.call_count, 2)

    def test_ineligible(self):
        from unittest.mock import patch

        for args in [(True, 1), (0, 0), (4, 3), (-1, 20), (1.0, 5), (1, 10**16)]:
            self.assertFalse(sdk.progress(*args))
        for key in ['RANK', 'SLURM_PROCID', 'OMPI_COMM_WORLD_RANK', 'SLURM_JOB_ID']:
            with patch.dict(
                sdk.os.environ, {key: '0' if key == 'SLURM_JOB_ID' else '1'}
            ):
                self.assertFalse(sdk.progress(1, 100))
        with patch.dict(sdk.os.environ, {}, clear=True):
            self.assertFalse(sdk.progress(1, 2))

    def test_unavailable(self):
        from unittest.mock import patch

        with patch.object(sdk.threading.Thread, 'start', side_effect=RuntimeError):
            self.assertFalse(sdk.progress(1, 2))
        with patch.object(sdk, '_SOCKET', '/nonexistent/lab-progress.sock'):
            sdk._send(b'42 1 2')

    def test_real_socket(self):
        from unittest.mock import patch
        import socket

        with tempfile.TemporaryDirectory() as root, socket.socket(
            socket.AF_UNIX, socket.SOCK_SEQPACKET
        ) as server:
            path = str(Path(root) / 'report')
            server.bind(path)
            server.listen()
            server.settimeout(2)
            with patch.object(sdk, '_SOCKET', path):
                self.assertTrue(sdk.progress(5, 20))
                with server.accept()[0] as peer:
                    self.assertEqual(peer.recv(80), b'42 5 20')
                    peer.sendall(b'1')


class Receipt(unittest.TestCase):
    def test_receipt(self):
        from unittest.mock import patch
        sys.path.insert(0, str(Path(__file__).resolve().parent / 'source'))
        import lab_update as u
        import re
        uid = re.search(r"uid != '([0-9]+)'", Path(u.__file__).read_text())[1]
        node = next(iter(u.plan.PART))
        raw = f'17|{uid}|u_alice|R|{node}|date|submitted|LAB_OWNER=alice;LAB_TARGET=auto;'
        points = [[800,1,99]]
        sample = dict(ts=999,items={'_progress':{'17':points}})
        with patch.object(u,'run',return_value=raw), patch.object(u.time,'time',return_value=1000), \
             patch.object(u.pending,'epoch',return_value=850), patch.object(Path,'read_text') as read:
            with self.assertRaises(u.Refused):
                u.progress_status('17','bob')
            read.assert_not_called()
            for row,status in [(None,'no_samples'),([890,2,99],'received'),([950,3,99],'advancing')]:
                if row:
                    points.append(row)
                read.return_value = json.dumps(sample)
                self.assertEqual(u.progress_status('17','alice')['status'],status)
            points[:] = [[870, 2, 99]]
            read.return_value = json.dumps(sample)
            stale = u.progress_status('17','alice')
            self.assertEqual(stale['status'], 'stale')
            self.assertIsNone(stale['eta_s'])
            sample['ts']=400
            read.return_value=json.dumps(sample)
            self.assertEqual(u.progress_status('17','alice')['status'],'unavailable')
