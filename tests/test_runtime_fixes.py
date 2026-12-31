"""Boundary cases for load sampling, service launch, job lifecycle and diagnostics."""

import contextlib
import datetime
import io
import json
from pathlib import Path
import sys
import tempfile
import time
import unittest
from types import SimpleNamespace as NS
from unittest.mock import patch, Mock

from test_storage_integrity import load

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE / 'source'))
import lab_cpu_agent as cpu
import lab_dram as dram
import lab_queue_wait as wait
import lab_update as edit
import lab_vram_loan as loan
from test_wait_reasons import event
import test_update

learn = load('incident_learner', HERE / 'source/lab-auto-learn.py')
barrier = load('barrier', HERE / 'source/lab-mps-exit.py')
progress = load('progress_client', HERE / 'source/lab-progress')


class Sampling(unittest.TestCase):
    def test_round_is_atomic(self):
        rows = []
        sweep = dram.Sweep(['0', '1', '2', '3'], rows.append)
        for tick, base in enumerate((10, 30)):
            for i in range(4):
                self.assertEqual(len(rows), tick)
                sweep.feed(f'{i} - - - - - - {base+i}', tick + 100, tick + 0.001 * i)
        self.assertEqual(len(rows), 2)
        self.assertEqual([rows[-1][str(i)]['last'] for i in range(4)], [30, 31, 32, 33])
        self.assertEqual({rows[-1][str(i)]['ts'] for i in range(4)}, {101})
        sweep.feed('0 - - - - - - 88', 102, 2.0)
        sweep.flush(102.8)
        self.assertEqual(rows[-1]['missing'], ['1', '2', '3'])
        self.assertNotIn('1', rows[-1])

    def test_repeat_opens_new_round(self):
        all_rows = []
        sweep = dram.Sweep(['0', '1'], all_rows.append)
        for i in (3, 5):
            sweep.feed(f'0 a b c d e f {i}', 100 + i, 1.0)
        self.assertEqual(all_rows[0]['0']['last'], 3)
        self.assertEqual(all_rows[0]['missing'], ['1'])
        sweep.feed('1 a b c d e f 10', 105, 1.1)
        self.assertEqual(all_rows[-1]['0']['last'], 5)

    def test_rollback_delay_resets_for_new_threads_and_returns(self):
        row = {}
        for now, sec in zip([10, 70, 190, 430, 910, 1810], [60, 120, 240, 480, 900, 900]):
            row = cpu.retry_delay(row, 'affinity', 7, now, 'borrow')
            self.assertEqual(row['after'], now + sec)
        for kind, gen, reason in [
            ('return', 7, 'affinity'),
            ('borrow', 8, 'affinity'),
            ('borrow', 7, 'different'),
        ]:
            self.assertEqual(cpu.retry_delay(row, reason, gen, 1900, kind)['after'], 1960)

    def test_affinity_backoff_survives_thread_churn(self):
        row = {}
        now = 2000
        for generation, delay in enumerate((60, 120, 240, 480, 900, 900)):
            row = cpu.retry_delay(row, 'affinity did not follow', generation, now,
                                  'shared' if generation % 2 else 'borrow')
            self.assertEqual(row['after'], now + delay)
            now += delay
        for op, t in [('return', now), ('borrow', now+1801), ('shared', 1)]:
            other = cpu.retry_delay(row, 'affinity did not follow', 10, t, op)
            self.assertEqual(other['after'], t + 60)

    def test_resize_counts_and_fresh_generation(self):
        a = cpu.Agent.__new__(cpu.Agent)
        a.apply = True
        a.q = {'12': {}}
        a.cool = {}
        a.generation = {'12': 102}
        a.online = set(range(8))
        r = dict(ids=[0, 1], base_ids=[0, 1], key='x', mode='auto', start=1, inode=102)
        group = {'12': NS(stat=lambda: NS(st_ino=102))}

        def resize(t):
            return a.resize('12', {'12': r}, group, {0, 1, 2}, 'borrow', t)

        with patch.object(cpu, 'queue', return_value=a.q), patch.object(
            cpu, 'paths', return_value=group
        ), patch.object(cpu, 'mask', return_value={0, 1}), patch.object(
            cpu, 'thread_generation', return_value=3
        ) as gen, patch.object(
            cpu, 'change', side_effect=cpu.RolledBack('affinity did not follow')
        ) as write, contextlib.redirect_stdout(
            io.StringIO()
        ):
            for t in (10, 15, 20, 70, 105, 130, 131):
                self.assertFalse(resize(t))
            self.assertEqual(write.call_count, 2)
            self.assertEqual(r['resizes']['rollbacks'], 2)
            self.assertEqual(r['ids'], [0, 1])
            gen.return_value = 5
            write.side_effect = None
            self.assertFalse(resize(165))
            self.assertTrue(resize(190))
            self.assertEqual(r['resizes'], dict(attempts=3, rollbacks=2, expand=1))

    def test_real_slot_layout(self):
        s = '0 0 1 -1 81000 55 300 88 140 170 0 0 9 42 97887 3 3 1 2 0 0 0 1 -1 2'
        first = 'v1 111 108 1'
        self.assertEqual(
            learn.slot_inventory([first, s], 118, {0: 4}), ('24', 'hold', 108, '4', '0')
        )
        self.assertRaises(ValueError, learn.slot_inventory, [first, s], 180)
        self.assertRaises(ValueError, learn.slot_inventory, [first, s[:20]], 118)
        book = learn.reservation_counts(
            'gpub',
            111,
            dict(ts=100, nodes={}),
            dict(ts=110, jobs={'4': dict(node='gpub', index=2, width=3)}),
            [dict(node='gpub', index=1, shards=2)],
        )
        self.assertEqual(book, {1: 2, 2: 3})
        self.assertIsNone(learn.reservation_counts('gpub', 199, {}, {}, []))

    def test_multisite_logs(self):
        with tempfile.TemporaryDirectory() as d, patch.object(learn, 'ROOT', Path(d)), patch.object(
            learn, 'slot_inventory', return_value=('0/5', 'hold/check', 77, '0/1', '0/4')
        ), patch.object(Path, 'read_text', return_value='{}'), patch(
            'lab_job_events.gpu_retries', return_value={}
        ):
            line = {'37': ('Resources', 'rtx5090,pro6000', 'gres/shard:1')}
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                learn.queue_audit(line)
            msg = output.getvalue()
            self.assertIn('rtx5090:raw=0/5', msg)
            self.assertIn('pro6000:raw=0/5', msg)
            self.assertIn('unclaimed=0/4', msg)

    def test_diagnostic_codes(self):
        t = int(time.time())
        row = event('candidate=-1 sample=1 slots= 0/1:vram_loan 1/2:future_code 2/0:load_gpu', t)
        self.assertEqual(
            wait.parse(row, t)[0][-1], [(1, 'vram_loan'), (2, 'unclassified'), (0, 'load_gpu')]
        )


class Termination(unittest.TestCase):
    def test_attempt_changed_before_teardown(self):
        calls = []
        check = Mock(return_value=(200, 'a', 1))
        result = barrier.clean(
            '41',
            'all',
            'terminate',
            1,
            ['gpu'],
            started=150,
            generation=check,
            control=self.fail,
            report=lambda *a: calls.append(a),
        )
        self.assertEqual(result, (0, True))
        self.assertEqual(calls[0][1], 'different_attempt')

    def test_same_second_reused_job_id_requires_matching_sluid(self):
        calls = []
        result = barrier.clean(
            '48',
            'all',
            'terminate',
            1,
            ['gpu'],
            started=100,
            sluid='s1234567890123',
            generation=lambda j: (100, 's1234567890124', 13),
            control=self.fail,
            report=lambda *a: calls.append(a),
        )
        self.assertEqual(result, (0, True))
        self.assertEqual(calls, [('all', 'different_attempt', 0)])
        self.assertIn('print_sluid(id->sluid', (HERE / 'slurm/mps-exit.patch').read_text())

    def test_partial_card_failure_keeps_per_device_diagnosis(self):
        calls = []

        def control(card, msg, deadline):
            if card == 'other':
                raise TimeoutError
            return []

        res = barrier.clean(
            '41',
            'all',
            'terminate',
            1,
            ['first', 'other'],
            generation=lambda j: None,
            control=control,
            report=lambda *a: calls.append(a),
        )
        self.assertEqual(res, (0, True))
        self.assertEqual(calls, [('first', 'no_match', 0), ('other', 'control_error', 0)])

    def test_instance_recheck(self):
        calls = []

        def control(card, msg, deadline):
            calls.append(msg)
            return ['77'] if msg.startswith('get_server') else ['99']

        def lookup(pid, uid, server=False):
            return 20 if server else ('41', 'batch', 102)

        generations = iter([(200, 'a', 1), (200, 'a', 1), (201, 'b', 2)])
        res = barrier.clean(
            '41',
            'all',
            'terminate',
            1,
            ['first'],
            started=200,
            lookup=lookup,
            emit=lambda *a: None,
            generation=lambda j: next(generations),
            control=control,
        )
        self.assertTrue(res[1])
        self.assertFalse(any(m.startswith('terminate_client') for m in calls))


class Receipts(unittest.TestCase):
    def test_fresh_progress_while_restarting(self):
        with tempfile.TemporaryDirectory() as d:
            state = Path(d) / 'points.json'
            self.assertEqual(progress.restore(state, 3000), {})
            state.write_text(
                json.dumps(
                    {
                        '17': [[2900, 1, 4], [2950, 2, 4]],
                        '2': [[1, 2, 3]],
                        '3': [[2991, 2, 10], [2999, 1, 10]],
                        '4': [[3001, 1, 2]],
                        '5': [[2990, True, 9]],
                        '6': [[2800, 2, 3], [2900, 3, 7]],
                    }
                )
            )
            self.assertEqual(progress.restore(state, 3000), {'17': [[2900, 1, 4], [2950, 2, 4]]})
            state.write_text('corrupt')
            self.assertEqual(progress.restore(state, 3000), {})

    def test_watch_stops_on_end_or_refusal(self):
        def answer(st, rc=0):
            return NS(
                returncode=rc, stdout=json.dumps(dict(job='17', submitted=1700000000, status=st))
            )

        for last, expected in [(answer('terminal'), 0), (answer('refused', 1), 1)]:
            with patch.object(
                progress.subprocess,
                'run',
                side_effect=[answer('advancing'), answer('temporarily_unavailable', 75), last],
            ) as call, patch.object(progress.time, 'sleep') as sleep, contextlib.redirect_stdout(
                io.StringIO()
            ):
                self.assertEqual(progress.status('17', watch=True), expected)
                self.assertEqual(call.call_count, 3)
                self.assertEqual(sleep.call_count, 2)
                self.assertIn('1700000000', call.call_args.kwargs['input'])

    def test_terminal_and_recycled_instance(self):
        fmt = lambda v: datetime.datetime.fromtimestamp(v).isoformat()
        now = 1700000000
        tag = 'LAB_OWNER=alice;LAB_TARGET=auto;'
        past = f'17|931|u_alice|{fmt(now)}|{fmt(now+22)}|FAILED|sbatch --comment={tag}'
        live = f'17|931|u_alice|R|gpua|{fmt(now+60)}|{fmt(now+59)}|{tag}'
        with patch.object(edit, 'run', side_effect=[live, past]):
            result = edit.progress_status('17', 'alice', now)
            self.assertEqual(result['status'], 'terminal')
            self.assertFalse(result['poll'])
        for text in (past + '\n' + past, past.replace('alice', 'bob'), past.replace('931', '999')):
            with patch.object(edit, 'run', side_effect=['', text]):
                self.assertRaises(edit.Refused, edit.progress_status, '17', 'alice')

    def test_update_expired_marker_is_rechecked(self):
        test = test_update.Edit()
        test.setUp()
        self.addCleanup(test.doCleanups)
        row = test.row
        timestamp = edit.pending.epoch(row['submitted'])
        marker = f"lv-expired:55:{timestamp}:{timestamp+60}"
        detail = f"Extra={row['extra']}\n Restarts=0 NumNodes=1"
        with patch.object(edit.time, 'time', return_value=timestamp + 100), patch.object(
            edit, 'run', side_effect=['|'.join(row[k] for k in edit.FIELDS), detail, '0']
        ), patch.object(edit.edit, 'admin', return_value=marker):
            self.assertEqual(edit.snapshot('55', 'alice')['admin'], marker)
        self.assertFalse(loan.loan_ready('55', timestamp, marker, timestamp + 5))
