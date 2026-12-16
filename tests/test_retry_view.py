import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent / 'source'))
import lab_job_events as je
import lab_retry_view as rv

N = 'gpua'
D = 1702625206
R = dict(node='gpub',job='51224', end=1702623994, shards=3, until=1702624594, deadline=D)


class RetryTests(unittest.TestCase):
    def setUp(self):
        self.events = {
            '51221': {(N, D - 1800, 'grant:' + str(D - 1200))},
            '51223': {(N, 1702623649, 'retry:51221:' + str(D))},
            '51224': {('gpub', 1702623975, 'retry:51223:' + str(D))},
        }

    def test_counts(self):
        for job, t, n in [('51221', D - 1800, 0), ('51223', 1702623675, 1), ('51224', R['end'], 2)]:
            self.assertEqual(rv.count(job, t, D, self.events), n)
        self.assertEqual(
            je.gpu_note(R, self.events),
            '#51224 · 3 片保留至 15:16:34 · 已重试 2 次 · 连续重试截止 15:26:46',
        )

    def test_ambiguous(self):
        self.events['51224'].add((N, 1702623975, 'retry:51221:' + str(D)))
        self.assertIsNone(rv.count('51224', R['end'], D, self.events))
        self.assertIn('待核实', je.gpu_note(R, {}))

    def test_unrelated(self):
        self.assertNotIn('重试', je.gpu_note(dict(R, deadline=0), {}))
        self.assertIsNone(rv.count('51224', R['end'], D + 1, self.events))
        self.assertIsNone(rv.previous(dict(j='51224', start=1702623875, end=R['end']), self.events))

    def test_cycle(self):
        self.events['51223'] = {(N, 1702623975, 'retry:51224:' + str(D))}
        self.assertIsNone(rv.count('51224', R['end'], D, self.events))

    def test_ended(self):
        x = dict(j='51224', start=1702623974, end=R['end'], node='gpub', machine=False, exit='1:0')
        with patch.object(je, 'classification', return_value=('失败', 'err', '报错')), patch.object(
            je, 'gpu_retries', return_value={'51224': R}
        ):
            for now in (R['end'] + 1, D + 1):
                detail = je.status(x, dict(events=self.events), now)[1]
                self.assertEqual(detail.count('已重试 2 次'), 1)
                self.assertEqual('保留至' in detail, now < D)

    def test_evidence(self):
        line = (
            '[2023-12-15T15:06:15.000] select/cons_tres: lab_retry_job: lab retry: JobId=51223 redeemed by JobId=51224 deadline='
            + str(D)
        )
        row = json.dumps(dict(MESSAGE=line, __REALTIME_TIMESTAMP='1702623975000000'))
        self.assertEqual(
            rv.parse(
                '\n'.join([row, row, 'invalid', row.replace('51224', '51223'), row.replace(str(D), '0')])
            ),
            {('51224', 1702623975, 'retry:51223:' + str(D))},
        )
