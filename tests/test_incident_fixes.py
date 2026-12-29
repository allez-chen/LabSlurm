"""Incident regression tests with synthetic host, owner and GRES metadata."""

import datetime
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE / 'source'))
import lab_hold as holds
import lab_request as request
import lab_update as update
import lab_queue_view
import lab_slurm_gres as gres
import lab_vram_loan as loan
import test_plan as submit


class Requests(unittest.TestCase):
    def test_units_and_limits(self):
        for n in ('12g', '12288', '12288M', '12582912K'):
            self.assertEqual(request.normalize(n), '12G')
            self.assertEqual(update.ram_mb(n), 12288)
        self.assertEqual(request.normalize('65537K'), '65M')
        self.assertEqual(request.normalize('128M'), '128M')
        self.assertEqual(request.normalize('57344M', ['gpud']), '56G')
        for bad in [
            '12',
            '12M',
            '0',
            '1.5G',
            '12GiB',
            '0M',
            '12Gfoo',
            '-5',
            '1K',
            '',
            None,
            '2G,other',
        ]:
            with self.subTest(bad=bad):
                self.assertRaises(ValueError, request.normalize, bad)
                self.assertRaises(update.Refused, update.ram_mb, bad)
        self.assertRaises(ValueError, request.normalize, '57345M', ['gpud'])
        self.assertRaises(ValueError, request.normalize, '4G', ['missing'])
        self.assertEqual(update.ram_mb('12M', launch=False), 12)

    def test_preview_and_broker(self):
        with tempfile.TemporaryDirectory() as folder, patch.multiple(
            submit.plan, STATE=Path(folder), HOME=Path(folder)
        ):
            good = submit.dry('source', '--vram', '12', '--mem', '12288')
            self.assertEqual(good['mem'], '12G')
            for change in [
                dict(mem='12'),
                dict(mem='0'),
                dict(mem='12Gbad'),
                dict(mem='240G'),
                dict(job_name=' ' + holds.PREFIX + 'gpua'),
            ]:
                code, call = submit.broker('source', dict(good, **change))
                self.assertNotEqual(code, 0)
                call.assert_not_called()
            for flags in (['--mem', '12'], ['--mem', '12GiB'], ['-J', holds.PREFIX + 'gpua']):
                self.assertRaises(SystemExit, submit.dry, 'source', '--vram', '12', *flags)
            self.assertEqual(submit.dry('source', '--vram', '12', '--strict-mem')['mem'], '12G')


class SystemHolds(unittest.TestCase):
    def setUp(self):
        self.name = holds.PREFIX + 'gpua'
        self.tag = 'LAB_OWNER=alice;LEGACY_HOLD=1;'
        self.row = (
            '17|R|931|u_alice|rtx5090|gpua|gpua|gres/gpu:1|2026-01-01T00:00:00|2026-01-01T00:00:05|'
            + self.tag
            + '|'
            + self.name
        )
        self.rec = holds.parse(self.row)

    def test_scheduler_identity(self):
        self.assertIsNotNone(self.rec)
        for bad in [
            self.row.replace('931', '1017'),
            self.row.replace('u_alice', 'u_foo'),
            self.row.replace('gpua|gpua', 'gpub|gpua'),
            self.row.replace('gpu:1', 'shard:2'),
            self.row.replace(self.tag, 'LAB_OWNER=alice;LAB_TARGET=auto;'),
            self.row + 'extra',
            self.row.replace('|R|', '|CG|'),
            self.row + '|extra',
        ]:
            self.assertIsNone(holds.parse(bad))
        self.assertFalse(holds.verified(self.name, 0, 'gpua', ''))
        self.assertTrue(
            holds.verified(self.name, 0, 'gpua', 'LAB_OWNER=root;LEGACY_HOLD=1;', 'root')
        )
        self.assertTrue(
            holds.historical(self.name, 931, 'gpua', 'sbatch --comment=' + self.tag, 'u_alice')
        )
        self.assertFalse(
            holds.historical(
                self.name, 931, 'gpua', 'sbatch --comment=' + self.tag + ' x', 'u_alice'
            )
        )

    def test_guard_rechecks_before_action(self):
        for raw in (
            '',
            self.row.replace('00:00:00', '00:00:02'),
            self.row + '\n' + self.row,
            self.row.replace('alice', 'bob'),
            self.row.replace('|R|', '|PD|'),
        ):
            with patch.object(holds.subprocess, 'check_output', return_value=raw), patch.object(
                holds.subprocess, 'run'
            ) as rpc:
                self.assertFalse(holds.change(self.rec, cancel=True))
                rpc.assert_not_called()
        with patch.object(holds.subprocess, 'check_output', return_value=self.row), patch.object(
            holds.subprocess, 'run', return_value=NS(returncode=0)
        ) as rpc:
            self.assertTrue(holds.change(self.rec, cancel=True))
            self.assertIn('--state=RUNNING', rpc.call_args.args[0])
            self.assertFalse(holds.change(self.rec))
            rpc.assert_called_once()

    def test_gres_and_dashboard_collision(self):
        for tag, held in [(self.tag, True), ('LAB_OWNER=alice;LAB_TARGET=auto;', False)]:
            lines = (
                f'JobId=17 JobName={self.name}\n   UserId=_labdispatch(931) Account=u_alice\n'
                f'   JobState=RUNNING\n   Nodes=gpua CPU_IDs=0 GRES=gpu:1(IDX:0)\n   Comment={tag}\n'
            )
            with patch.object(gres.subprocess, 'check_output', return_value=lines):
                alloc = gres.query_slurm_gres_allocations()['gpua', 0]
            self.assertEqual(alloc['hold_jids'], ['17'] if held else [])
            self.assertEqual(len(alloc['user_jobs']), int(not held))
            row = dict(id='17', name=self.name, state='R', user='alice', system_hold=held)
            self.assertEqual(lab_queue_view.queue([row], set())[0], [] if held else [row])


class ExpiredLoan(unittest.TestCase):
    def setUp(self):
        t = 1700000000
        self.now = t + 180
        self.row = dict(
            id='55',
            submitted=datetime.datetime.fromtimestamp(t).isoformat(),
            tag='LAB_OWNER=alice;LAB_MPS=1;LAB_VRAM=12;LAB_AUTO=1;',
            admin='lv-expired:55:1700000000:1700000180',
            gres='gres/shard:3',
            parts='rtx5090',
            reqnodes='gpua',
        )

    def test_expiry_never_authorizes_another_instance(self):
        self.assertTrue(update.expired_offer(self.row, self.now))
        self.assertFalse(update.expired_offer(self.row, self.now - 1))
        for changes in [
            dict(id='56'),
            dict(submitted='bad'),
            dict(gres='gres/shard:2'),
            dict(admin='lv-expired'),
            dict(admin='lv-retry:55'),
            dict(admin='(null)'),
        ]:
            self.assertFalse(update.expired_offer(dict(self.row, **changes), self.now))
        self.assertTrue(update.restored_targets(self.row, dict(targets={'gpua': {}}), None))
        self.assertFalse(
            update.restored_targets(self.row, dict(targets={'gpua': {}, 'gpub': {}}), None)
        )
        self.assertFalse(
            update.restored_targets(
                self.row,
                dict(targets={'gpua': {}}),
                dict(widths={'gpua': 2}, whole=False, mps=True),
            )
        )

    def test_backoff_is_bounded_and_specific(self):
        book = {}
        for i, delay in enumerate([60, 120, 240, 300, 300]):
            now = self.now + 400 * i
            tag = f'lv1:55:1700000000:gpua:0:3:123:{now-1}'
            for _ in range(2):
                loan.defer_repeat(book, '55', loan.parse('55', tag), tag, now)
            k = loan.offer_key('55', 1700000000, 'gpua', 0, 3, 123)
            self.assertEqual(book[k]['after'], now + delay)
            self.assertNotIn(loan.offer_key('55', 1700000000, 'gpua', 0, 3, 124), book)
            self.assertNotIn(loan.offer_key('55', 1700000001, 'gpua', 0, 3, 123), book)
