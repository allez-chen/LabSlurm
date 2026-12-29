"""Offline controller lifetime, HA receipt, audit window and launch stage checks."""

import ast
import base64
import contextlib
import hashlib
import io
import random
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from test_storage_integrity import load

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE / 'source'), str(HERE / 'tools')]
import lab_ha_role as ha
import lab_web_policy as web
import lab_ram as ram
import lab_job_events as events
import lab_launch_trace as trace
import lab_metrics as metrics
import release_agent

audit = load('audit', HERE / 'render/head/usr/local/lib/lab-job-audit/audit.py')
sync = load('sync', HERE / 'source/lab-ha-sync.py')
NOW = 1798010100


class Transfers(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.job = self.root / 'job_state'
        for name in ha.REQUIRED:
            (self.root / name).write_bytes(b'data')
        self.job.write_bytes(
            bytes.fromhex('0000001150524f544f434f4c5f56455253494f4e002c00')
            + int(time.time() - 20).to_bytes(8, 'big')
            + (24).to_bytes(4, 'big')
        )
        self.data = dict(
            snapshot_ts=NOW, generation=NOW * 10**9, file_count=7, ctld_sha256='7' * 64
        )

    def test_ordinary_wire_limit_and_small_endpoints(self):
        (self.root / 'test.bin').write_bytes(random.Random(1).randbytes(6 * 1024**2))
        archive, _, _ = ha.pack(self.root)
        raw = ha.wire_bytes(dict(self.data, ctld_tar_gz=archive))
        self.assertGreater(len(raw), web.INTERNAL_LIMIT)
        self.assertEqual(ha.MAX_WIRE, web.HA_LIMIT)
        headers = {'Content-Length': str(len(raw))}
        self.assertEqual(web.read_body(headers, io.BytesIO(raw), web.HA_LIMIT), raw)
        for size in (web.FORM_LIMIT, web.BROKER_LIMIT, web.INTERNAL_LIMIT):
            self.assertRaises(ValueError, web.read_body, headers, io.BytesIO(raw), size)
        with patch.object(ha, 'MAX_WIRE', len(raw) - 1):
            self.assertRaises(ValueError, ha.wire_bytes, dict(self.data, ctld_tar_gz=archive))

    def test_equal_version_conflict_distinguishes_identical_file(self):
        archive, digest, _ = ha.pack(self.root)
        raw = base64.b64decode(archive)
        self.assertEqual(ha.validate(raw, digest, self.job)[1], 24)
        self.job.write_bytes(self.job.read_bytes() + b'newer-job')
        with self.assertRaisesRegex(ValueError, 'conflicting job_state'):
            ha.validate(raw, digest, self.job)
        self.assertTrue(self.job.read_bytes().endswith(b'newer-job'))

    def test_replay_and_out_of_order(self):
        msg = ha.wire_bytes(self.data)
        receipt, duplicate = ha.incoming_receipt(self.data, msg, {}, NOW)
        self.assertFalse(duplicate)
        self.assertTrue(ha.incoming_receipt(self.data, msg, receipt, NOW)[1])
        self.assertRaises(ValueError, ha.incoming_receipt, self.data, msg + b' ', receipt, NOW)
        self.assertRaises(
            ValueError,
            ha.incoming_receipt,
            dict(self.data, generation=NOW * 10**9 - 1),
            msg,
            receipt,
            NOW,
        )
        self.assertRaises(ValueError, ha.incoming_receipt, self.data, msg, {}, NOW + 76)
        self.assertRaises(
            ValueError, ha.incoming_receipt, dict(self.data, snapshot_ts=float('nan')), msg, {}, NOW
        )

    def test_failed_upload_preserves_last_confirmation(self):
        seen = []

        def record(row, *args):
            seen.append(row.copy())

        with patch.object(sync, '_write_last_sync', side_effect=record), patch.object(
            sync, '_post_hmac'
        ) as send:
            send.return_value = dict(ok=True, ack_promotion='', generation=1, wire_digest='bad')
            with self.assertRaises(SystemExit):
                sync.send_push(self.data, '')
            self.assertEqual(len(seen), 1)
            self.assertFalse(seen[0]['ok'])
            seen.clear()
            with patch.object(ha, 'MAX_WIRE', 8), self.assertRaises(SystemExit):
                sync.send_push(self.data, '')
            self.assertEqual(send.call_count, 1)
            self.assertEqual(seen[0]['error'], 'wire_budget')
            send.return_value = dict(
                ok=True,
                ack_promotion='',
                generation=self.data['generation'],
                wire_digest=hashlib.sha256(ha.wire_bytes(self.data)).hexdigest(),
                received_at=time.time(),
            )
            sync.send_push(self.data, '')
            self.assertEqual(seen[-2]['mode'], 'primary_push')
            self.assertEqual(seen[-2]['wire_digest'], send.return_value['wire_digest'])
            self.assertTrue(seen[-1]['ok'])


class Audit(unittest.TestCase):
    def test_progress_and_cursor_overlap(self):
        with contextlib.closing(sqlite3.connect(':memory:')) as db:
            row = ('a', NOW - 1, '55', None, '{}')
            with patch.object(audit, 'first_available', return_value=NOW - 901), patch.object(
                audit, 'journal_batch', return_value=[row]
            ) as read:
                audit.collect_batches(db, NOW)
                self.assertGreaterEqual(read.call_count, 3)
                self.assertTrue(all(y - x <= 300 for x, y in [c.args for c in read.call_args_list]))
                self.assertEqual(db.execute('select count(*) from event').fetchone()[0], 1)
                self.assertEqual(db.execute('select ts from progress').fetchone()[0], NOW)
                self.assertEqual(db.execute('select count(*) from coverage_gap').fetchone()[0], 0)
            with patch.object(audit, 'first_available', return_value=NOW + 100), patch.object(
                audit, 'journal_batch', return_value=[]
            ):
                audit.collect_batches(db, NOW + 1000)
                self.assertEqual(
                    db.execute('select * from coverage_gap').fetchall(), [(NOW, NOW + 100)]
                )

    def test_failure_does_not_skip_unread_batches(self):
        with contextlib.closing(sqlite3.connect(':memory:')) as db, patch.object(
            audit, 'first_available', return_value=NOW - 1200
        ), patch.object(audit, 'journal_batch', side_effect=[None, [], TimeoutError()]):
            self.assertRaises(TimeoutError, audit.collect_batches, db, NOW)
            self.assertEqual(db.execute('select ts from progress').fetchone()[0], NOW - 755)

    def test_mixed_stage_and_real_job_number(self):
        message = '[2026-12-29T20:11:47.002] [4536.batch] oom-kill'
        row = dict(
            MESSAGE=message, _COMM='slurmstepd', _UID='0', __REALTIME_TIMESTAMP=str(NOW * 1000000)
        )
        result = list(audit.parse([row]))
        self.assertEqual(result[0][2]['job'], '4536')

    def test_controller_patch_with_read_and_write_messages(self):
        patchfile = (HERE / 'slurm/audit-rpc.patch').read_text()
        source = '\n'.join(
            x[1:] for x in patchfile.splitlines() if x.startswith('+') and not x.startswith('+++')
        )
        function = source[source.index('static bool _lab_query_log') :].split('\n}')[0] + '\n}'
        code = (
            r'''
#include <pthread.h>
#include <stdbool.h>
#include <string.h>
#include <stdint.h>
#include <time.h>
#include <sys/socket.h>
#include <unistd.h>
#include <assert.h>
enum {REQUEST_JOB_INFO=2, REQUEST_NODE_INFO, REQUEST_PARTITION_INFO, REQUEST_CONTROL_STATUS,
      REQUEST_KILL_JOB, REQUEST_UPDATE_NODE, REQUEST_SUBMIT_BATCH_JOB, REQUEST_UPDATE_JOB};
typedef struct {uint16_t msg_type,protocol_version;uid_t auth_uid;struct sockaddr_storage address;} slurm_msg_t;
static struct {uid_t slurm_user_id;} slurm_conf={990};
static time_t stamp=1234;
#define slurm_mutex_lock pthread_mutex_lock
#define slurm_mutex_unlock pthread_mutex_unlock
#define slurm_get_ip_str(addr,str,len) strcpy(str,"192.0.2.1")
#define time(ptr) stamp
'''
            + function
            + r'''
int main(void) {
    unsigned prior;
    slurm_msg_t m={.address.ss_family=AF_INET,.msg_type=REQUEST_JOB_INFO};
    assert(_lab_query_log(&m,&prior));
    for(int i=0;i<1000;i++)assert(!_lab_query_log(&m,&prior));
    stamp+=60;
    assert(_lab_query_log(&m,&prior)&&prior==1000);
    m.auth_uid=1011;
    for(int i=0;i<50;i++)assert(_lab_query_log(&m,&prior));
    m.auth_uid=0;
    for(int i=REQUEST_KILL_JOB;i<=REQUEST_UPDATE_JOB;i++) {
        m.msg_type=i;
        for(int j=0;j<10;j++)assert(_lab_query_log(&m,&prior));
    }
}'''
        )
        with tempfile.TemporaryDirectory() as d:
            exe = Path(d) / 'aggregate'
            subprocess.run(
                ['cc', '-pthread', '-Wall', '-Werror', '-x', 'c', '-', '-o', exe],
                input=code,
                text=True,
                check=True,
            )
            subprocess.run([exe], check=True, timeout=6)

    def test_event_database_contention(self):
        with patch.object(
            events,
            '_evidence',
            side_effect=[sqlite3.OperationalError('database is locked'), ['ok']],
        ) as read:
            self.assertEqual(events.evidence(), ['ok'])
            self.assertEqual(read.call_count, 2)
        with tempfile.TemporaryDirectory() as folder:
            receipt = Path(folder) / 'result'
            out = {}
            ram.event_sample(out, 10, lambda: [], receipt)

            def busy():
                raise sqlite3.OperationalError('private backend')

            ram.event_sample(out, 13, busy, receipt)
            self.assertEqual(out['_event_health']['last_success'], 10)
            self.assertNotIn('private', receipt.read_text())
            ram.event_sample(out, 20, lambda: [], receipt)
            self.assertTrue(out['_event_health']['ok'])
            self.assertEqual(out['_event_health']['failures'], 0)

    def test_stage_routing(self):
        p = HERE / 'source/lab-dispatch-exec.py'
        src = p.read_text()
        loc = [
            (n.lineno, n.value.value)
            for n in ast.walk(ast.parse(src))
            if isinstance(n, ast.Assign)
            and isinstance(n.targets[0], ast.Name)
            and n.targets[0].id == 'phase'
            and isinstance(n.value, ast.Constant)
        ]
        for label, reason in [
            ('expired', 'token expired'),
            ('node', 'not in allowed targets'),
            ('storage', 'shared storage unavailable at launch'),
            ('health', 'local health unavailable'),
            ('input', 'lab_input_check.check_launch'),
            ('output', 'fd = os.open(path,'),
        ]:
            line = next(i for i, s in enumerate(src.splitlines(), 1) if reason in s)
            self.assertEqual(max(r for r in loc if r[0] < line)[1], label)
            self.assertIn(label, trace.STAGES)


class Monitor(unittest.TestCase):
    def test_unknown_and_starting_are_distinct(self):
        node = dict(
            timestamp=time.time(),
            probe_ok=True,
            apps_query_ok=True,
            gpus=[dict(index=0, util_gpu=97, power_w=100, slurm_pids=[dict(pid=0)])],
        )
        data = dict(nodes=dict(gpua=node), jobs=[], queue_error=True)
        out = metrics.render_metrics(data)
        self.assertNotIn('slurm_lab_jobs_count{', out)
        self.assertIn('slurm_lab_queue_valid 0', out)
        self.assertIn('slurm_lab_gpu_slurm_busy{node="gpua"} 0', out)
        data['queue_error'] = False
        node['data_timestamp'] = 1
        out = metrics.render_metrics(data)
        self.assertIn('slurm_lab_jobs_count{state="pending"} 0', out)
        self.assertIn('slurm_lab_gpu_sample_valid{node="gpua"} 0', out)
        self.assertNotIn('slurm_lab_gpu_util_percent{', out)

    def test_running_receipt(self):
        meta = dict(
            endpoint='/run/lab-failure-collector.sock',
            pid=222,
            ts=100,
            pending=1,
            since=66,
            classified=0,
            loaded_sha256=release_agent.digest(b'new'),
        )
        self.assertEqual(release_agent.collector_receipt(222, 111, meta, b'new')['pending'], 1)
        for pid, t, code in [(222, 131, b'new'), (100, 110, b'new'), (222, 110, b'old')]:
            self.assertRaises(ValueError, release_agent.collector_receipt, pid, t, meta, code)
        for fields in (dict(pending=129), dict(since=101), dict(classified=-1), dict(ts=None)):
            self.assertRaises(
                ValueError, release_agent.collector_receipt, 222, 111, dict(meta, **fields), b'new'
            )
        self.assertIn(
            'lab-failure-collector',
            release_agent.resident_changes(['/opt/lab-slurm/bin/lab_failure.py']),
        )
        self.assertRaisesRegex(
            ValueError,
            'maintenance needed',
            release_agent.deploy,
            {},
            {},
            {'/opt/lab-slurm/bin/lab_cpu.py': ()},
        )
