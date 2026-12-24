"""No GPU, network or live Slurm state. Only test-owned PIDs and files."""

import copy
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

SRC = Path(__file__).resolve().parent / 'source'
sys.path.insert(0, str(SRC))
import lab_gpu_activity as activity
import lab_gpu_admit as policy

spec = importlib.util.spec_from_file_location('test_feed76', SRC / 'lab-dispatch-feed.py')
feed = importlib.util.module_from_spec(spec)
spec.loader.exec_module(feed)


class IdleContext(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name)
        self.lease = self.path / 'lease'
        self.pid = os.getpid()
        self.cfg = dict(
            user='owner',
            pid=self.pid,
            uid=os.getuid(),
            boot=Path('/proc/sys/kernel/random/boot_id').read_text().strip(),
            start=int(Path('/proc/self/stat').read_text().rsplit(')', 1)[1].split()[19]),
            mem={'u': 600},
        )
        self.lease.write_text(json.dumps(self.cfg))
        self.g = dict(
            uuid='u',
            index=0,
            slurm_idx=0,
            util_gpu=0,
            mem_used_mib=2048,
            mem_free_mib=30000,
            mem_total_mib=32768,
            power_w=24,
            power_limit_w=300,
            legacy_pids=[dict(pid=self.pid, mem_mib=560, user='owner', type='C+G')],
            slurm_pids=[dict(job_id='51', pid=21, type='M+C')],
        )
        self.now = int(time.time())
        self.empty = activity.update({}, [], self.now, 6)
        for obj, name, value in [(policy, 'LEASE', self.lease), (feed, 'BASE', self.path)]:
            cm = patch.object(obj, name, value)
            cm.start()
            self.addCleanup(cm.stop)

    def check(self, window, g=None):
        g = copy.deepcopy(self.g if g is None else g)
        with patch.object(policy, 'snapshot', return_value={'u': window}), patch.object(
            policy.time, 'time', return_value=self.now
        ):
            policy.annotate([g], {}, {(0, self.pid): 'C+G'}, {'u': [99]})
        return g

    def test_no_slurm_activity(self):
        for code in (0, 6):
            g = self.check(activity.update({}, [], self.now, code))
            self.assertTrue(g['verified_idle_context'])
            self.assertFalse(policy.blocked(g, self.now))
            self.assertTrue(policy.blocked(g, self.now + 31))
            self.assertEqual(
                feed.card(g, dict(user_jobs=[dict(id='51')], used_shards=2), False)[3], 1
            )
            self.assertEqual(feed.card(g, {}, False)[3], -1)
            self.assertEqual(feed.card(g, {}, True)[3], -1)

    def test_stale_and_unavailable(self):
        for w in (
            {},
            dict(self.empty, poll=self.now - 4),
            activity.update({}, [], self.now, 999),
            activity.update(
                {}, [activity.Sample(99, (self.now - 10) * 10**6, 1, 0, 0, 0)], self.now
            ),
        ):
            g = self.check(w)
            self.assertTrue(policy.blocked(g, self.now))
            self.assertNotIn('verified_idle_context', g)
            self.assertTrue(self.lease.exists())

    def test_unknown_activity(self):
        self.g['util_gpu'] = 5
        self.assertTrue(policy.blocked(self.check(self.empty)))
        self.assertTrue(
            policy.blocked(
                self.check(
                    activity.update(
                        {}, [activity.Sample(77, self.now * 10**6, 30, 0, 0, 0)], self.now
                    )
                )
            )
        )
        self.lease.unlink()
        self.g['util_gpu'] = 0
        self.assertTrue(policy.blocked(self.check(self.empty)))

    def test_real_activity_revokes_even_after_empty_poll(self):
        active = activity.update(
            {}, [activity.Sample(self.pid, self.now * 10**6 - 3000000, 1, 0, 0, 0)], self.now - 3
        )
        gap = activity.update(active, [], self.now - 1, 999)
        g = self.check(activity.update(gap, [], self.now, 6))
        self.assertFalse(self.lease.exists())
        self.assertTrue(policy.blocked(g))
        self.assertEqual(g['legacy_status'], 'active')

    def test_identity_and_memory(self):
        for edit in [
            dict(start=-1),
            dict(boot='changed'),
            dict(uid=-1),
            dict(user='other'),
            dict(mem={'u': 500}),
            dict(mem={'v': 800}),
        ]:
            self.lease.write_text(json.dumps({**self.cfg, **edit}))
            self.assertTrue(policy.blocked(self.check(self.empty)))
            self.assertFalse(self.lease.exists())

    def test_second_context(self):
        self.g['legacy_pids'].append(dict(self.g['legacy_pids'][0], pid=987654))
        self.assertTrue(policy.blocked(self.check(self.empty)))

    def test_copied_flag_is_not_authorization(self):
        g = self.check(self.empty)
        for change in [
            dict(uuid='v'),
            dict(legacy_proof={}),
            dict(legacy_pids=[dict(g['legacy_pids'][0], mem_mib=570)]),
            dict(legacy_pids=[dict(g['legacy_pids'][0], user='wrong')]),
        ]:
            self.assertTrue(policy.blocked(dict(g, **change), self.now))

    def test_load_survives_brief_poll_gap_without_allowing_dispatch(self):
        alloc = {('node', 0): dict(user_jobs=[dict(id='51')], used_shards=2)}

        def sample(t, ok, committed=(4096, 8, {})):
            self.now = t
            g = self.check(activity.update({}, [], t, 6 if ok else 999))
            d = dict(
                gpus=[g],
                host_metrics=dict(sampled_at=t, interval_s=15, cpu_pct=20),
                mem_total_gib=120,
                mem_avail_gib=95,
            )
            with patch.object(policy.time, 'time', return_value=t):
                row = feed.card(g, alloc['node', 0], False)
                rows, states = feed.low_window(
                    'node', d, [(*row, 24, 0)], t, t, committed, alloc, False, set()
                )
            return rows[0][3], states.get('u', (0,))[0]

        start = self.now
        for t in range(start, start + 121, 15):
            mode, state = sample(t, True)
        self.assertEqual((mode, state), (1, 1))
        self.assertEqual(sample(start + 135, False), (-1, 0))
        self.assertEqual(sample(start + 150, True), (1, 1))
        self.assertEqual(sample(start + 165, False, None), (-1, 0))
        self.assertEqual(sample(start + 180, True), (1, 2))
        for t in range(start + 195, start + 241, 15):
            self.assertEqual(sample(t, False), (-1, 0))
        self.assertEqual(sample(start + 255, True), (1, 2))

    def test_busy_card_requires_attributed_samples(self):
        self.g['util_gpu'] = 71
        packet = activity.update({}, [activity.Sample(99, self.now * 10**6, 70, 0, 0, 0)], self.now)
        with patch.object(policy.time, 'clock_gettime', return_value=10**9):
            g = self.check(packet)
        self.assertFalse(policy.blocked(g, self.now))
        self.assertEqual(g['legacy_status'], 'verified')
        self.assertFalse(g['legacy_proof']['quiet'])

    def test_cannot_bypass_full_or_exclusive_reservations(self):
        g = self.check(self.empty)
        slot = dict(user_jobs=[dict(id='51')], used_shards=4)
        self.assertEqual(feed.card(g, dict(slot, exclusive=True), False)[3], -1)
        self.assertEqual(feed.card(g, dict(slot, hold_jids=['52']), False)[3], -1)
        self.assertEqual(feed.card(g, slot, False, {'u'})[3], -1)
        self.assertEqual(feed.card(dict(g, mem_free_mib=None), slot, False)[3], -1)

    def test_queue_reports_fresh_context(self):
        import lab_queue_wait as q

        part, node = next(iter(q.PART.items()))
        job = dict(id='51', submitted='2020-01-01T00:00:00', partition=part, reason='Resources')
        for status, text in [
            ('verified', '已核验闲置'),
            ('unavailable', '待确认'),
            ('active', '近期活跃'),
        ]:
            dev = {
                node: dict(
                    telemetry_healthy=True,
                    data_timestamp=self.now,
                    gpus=[dict(index=0, legacy_status=status)],
                )
            }
            _, details = q.explanation(
                job,
                {('51', node): (self.now - 3, [(0, 'legacy')])},
                {node: dict(state='mix')},
                dev,
                self.now,
            )
            self.assertIn(text, str(details))
