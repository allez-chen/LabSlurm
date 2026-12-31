"""Local SQLite only: check interval coverage independently of fees and live Slurm."""

import itertools
import json
from contextlib import closing
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent / 'source'))
import lab_billing as b


class Coverage(unittest.TestCase):
    def test_cpu_only_cluster_still_bills_cpu_and_memory(self):
        import lab_cpu, lab_hold, lab_vram_loan
        tag = ('LAB_OWNER=demo;LAB_TARGET=auto;LAB_MODE=auto;LAB_CPU_ONLY=1;'
               'LAB_MPS=0;LAB_AUTO=1;LAB_KEY='+'a'*32+';LAB_RAM=E2;')
        n = 'gpua'
        begin = '2026-12-30T12:00:00'
        uid = lab_hold.DISPATCH
        q = f'70|R|u_demo|q_demo|{n}|{b.PART[n]}|N/A|4|6G|{begin}|{uid}|{tag}|eval'
        record = (f'70|{begin}|Unknown|RUNNING|cpu=4,mem=6G,billing=12|u_demo|q_demo|{n}|'
                  f'60|{b.PART[n]}||{uid}|eval|sbatch --comment={tag}')
        def calls(cmd, *args):
            if cmd == 'sacct':
                return record
            if cmd == 'squeue':
                return '' if 'PD' in args else q
            return 'q_demo|1.0'
        ctx = dict(_load_json_dict=lambda *_:{}, COLOC_LEDGER_RUN='',COLOC_LEDGER_SHARED='',
                   _load_partition_billing_weights=lambda:{b.PART[n]:dict(cpu=3,mem=1,gpu=100,shard=12)},
                   read_state_file=lambda *_:{})
        with patch.object(b,'call',side_effect=calls), patch.object(b,'snapshot',side_effect=lambda:{
                n:dict(total=4,active=True,spg=8,cpu=8,mem=25)}), \
                patch.object(lab_vram_loan,'tokens',return_value={}), \
                patch.object(lab_cpu,'read',return_value={}), patch.object(b.Path,'read_text',side_effect=OSError):
            def sample():
                return b.collect(ctx,b.epoch(begin)+60,{},{})[0]
            data = sample()
            self.assertFalse(data['missing'])
            row = data['jobs']['70']
            self.assertEqual((row['base'],row['pts'],row['share'],row['uuid']),(12,[0,12,6],1,''))
            for q2 in (q.replace('N/A','gres/shard:1'),q.replace(tag,'')):
                q = q2
                with self.assertRaisesRegex(ValueError,'missing allocation map'):
                    sample()

    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.path = Path(d.name)
        self.start = int(time.time()) - 86400

    def sample(
        self, at, state='RUNNING', end=0, *, start=None, account='u_demo', missing=False, seen=True
    ):
        t = self.start + at
        job = '9'
        stamp = self.start if start is None else start
        prices = dict(mem=1, cpu=3, gpu=100, shard=12)
        rec = dict(j=job, start=stamp, account=account, qos='q_demo', node='gpua', hold=False)
        active = state == 'RUNNING' and seen
        current = dict(rec, base=50, share=0.75, idle=1, st='R', uuid='a', before=1.0, mps=True)
        row = dict(
            ts=t,
            pools={'gpua': dict(factor=1, prices=prices)},
            pending=0,
            jobs={job: current} if active and not missing else {},
            missing=[job] if active and missing else [],
            missing_instances=[rec] if active and missing else [],
        )
        h = (
            {}
            if missing
            else {
                (job, stamp): (
                    stamp,
                    self.start + end if end else 0,
                    state,
                    dict(billing=50, cpu=2, mem='4G'),
                    account,
                    'q_demo',
                    'gpua',
                    'rtx5090',
                )
            }
        )
        return b.update(row, h, {'q_demo': 1.0}, self.path, apply=False)

    def rows(self):
        with closing(sqlite3.connect(self.path / 'usage.db')) as db:
            return db.execute(
                'select start,t,dt,quality,base,factor from spans order by start,t'
            ).fetchall()

    def test_end_during_two_consecutive_missing_samples(self):
        self.sample(0)
        for t in (30, 60):
            self.assertTrue(self.sample(t, missing=True)['unresolved'])
        for _ in range(2):
            state = self.sample(90, 'COMPLETED', 90)
            self.assertFalse(state['unresolved'])
        self.sample(120, 'COMPLETED', 90)
        rows = self.rows()
        self.assertEqual(sum(r[2] for r in rows), 90)
        self.assertTrue(all(r[3:] == ('unpriced', None, None) for r in rows))
        with patch.object(b, 'BASE', self.path):
            self.assertEqual(b.history('u_demo', coverage=True)['9', self.start], (90, 0, 0, 0, 90))

    def test_clipped_end_and_coverage(self):
        self.sample(0)
        self.sample(30)
        self.sample(60, missing=True)
        self.sample(90, missing=True)
        self.sample(120, 'FAILED', 72)
        rows = self.rows()
        self.assertEqual(
            [(r[1] - self.start, r[2], r[3]) for r in rows],
            [(30, 30, 'observed'), (72, 42, 'unpriced')],
        )
        self.assertEqual(rows[0][5], 0.95)
        self.assertIsNone(rows[1][5])

    def test_new_attempt_cannot_inherit_gap(self):
        self.sample(0)
        self.sample(30, missing=True)
        new = self.start + 50
        s = self.sample(60, start=new)
        self.assertEqual(s['unresolved'][0]['start'], self.start)
        self.assertEqual(self.rows()[0][:3], (new, self.start + 60, 10))
        self.assertTrue(self.sample(90, 'COMPLETED', 70, account='u_other')['unresolved'])
        self.assertFalse(any(x[0] == self.start for x in self.rows()))

    def test_coverage_across_transfer_and_replay(self):
        self.sample(0)
        self.sample(30, missing=True)
        self.sample(60, missing=True, seen=False)
        clone = self.path / 'copy'
        clone.mkdir()
        with closing(sqlite3.connect(self.path / 'usage.db')) as db, closing(
            sqlite3.connect(clone / 'usage.db')
        ) as dst:
            db.backup(dst)
        self.path = clone
        self.sample(90)
        self.sample(120)
        self.sample(150, 'COMPLETED', 132)
        rows = self.rows()
        self.assertEqual(sum(x[2] for x in rows), 132)
        self.assertEqual(
            [(r[2], r[3]) for r in rows], [(90, 'unpriced'), (30, 'observed'), (12, 'observed')]
        )
        self.assertEqual(json.loads((self.path / 'latest.json').read_text())['unresolved'], [])

    def test_interval_subtraction(self):
        with closing(b.connect(self.path)) as db:
            item = dict(j='9', start=30, left=30, account='u_demo', node='gpua', qos='q_demo')
            for t in [50, 80]:
                db.execute("insert into spans(t,j,start,dt) values(?,'9',30,10)", (t,))
            self.assertEqual(b.uncovered(db, '9', 30, 30, 90), [(30, 40), (50, 70), (80, 90)])
            self.assertEqual(b.record_unpriced(db, item, 90), 40)
            self.assertEqual(b.record_unpriced(db, item, 90), 0)

    def test_exhaustive_gaps_up_to_three(self):
        for i, mask in enumerate(itertools.product((False, True), repeat=3)):
            with self.subTest(mask=mask):
                orig = self.path
                self.path = self.path / str(i)
                self.sample(0)
                for n, miss in enumerate(mask):
                    self.sample((n + 1) * 30, missing=miss)
                self.sample(120, 'COMPLETED', 114)
                rows = self.rows()
                self.assertEqual(sum(x[2] for x in rows), 114)
                self.assertEqual(rows[0][1] - rows[0][2], self.start)
                self.assertTrue(all(r[1] == s[1] - s[2] for r, s in zip(rows, rows[1:])))
                if not any(mask):
                    self.assertTrue(all(x[3] == 'observed' for x in rows))
                self.path = orig
