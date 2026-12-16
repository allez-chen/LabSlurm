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
import progress_audit as audit
import release_agent


class Progress(unittest.TestCase):
    def test_separate_configuration(self):
        cfg = {'config': {'motion_updates': 500, 'warmup_updates': 50}}
        rows = [
            {
                'train': {'update': i},
                'time': {'elapsed_seconds': i * 2},
                'pipeline_timing': {'motion_updates': i},
            }
            for i in range(10, 13)
        ]
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / 'run_manifest.json').write_text(json.dumps(cfg))
            log = root / 'motion.metrics.jsonl'
            log.write_text('\n'.join(map(json.dumps, rows)) + '\n{"partial"')
            values = audit.analyze_run(audit.read_run(root))
            self.assertEqual(
                values,
                [
                    dict(
                        unit='update',
                        current=12,
                        total=500,
                        can_estimate=True,
                        direct=False,
                    )
                ],
            )
            log.unlink()
            log.symlink_to(root / 'run_manifest.json')
            self.assertFalse(audit.analyze_run(audit.read_run(root)))

    def test_conflicting_and_unrelated_runs(self):
        cfg = (Path('a/config.json'), b'{"max_steps":20,"run_id":"one"}')
        metrics = (Path('a/metrics.json'), b'[{"step":1},{"step":2}]')
        self.assertFalse(audit.analyze_run([cfg, (Path('b/metrics.json'), metrics[1])]))
        self.assertFalse(
            audit.analyze_run(
                [cfg, metrics, (Path('a/plan.json'), b'{"total_steps":10}')]
            )
        )
        self.assertFalse(
            audit.analyze_run(
                [cfg, (metrics[0], b'[{"step":1},{"step":2,"run_id":"two"}]')]
            )
        )
        self.assertFalse(audit.analyze_run([cfg, metrics])[0]['can_estimate'])
        self.assertTrue(
            audit.analyze_run(
                [cfg, (metrics[0], b'[{"step":1},{"step":2,"perf/eta_hours":1}]')]
            )[0]['direct']
        )

    def test_clock_reset(self):
        self.assertFalse(
            audit.analyze_run(
                [
                    (Path('config.json'), b'{"max_steps":30}'),
                    (
                        Path('metrics.jsonl'),
                        b'{"step":1,"elapsed_seconds":10}\n{"step":2,"elapsed_seconds":2}',
                    ),
                ]
            )
        )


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
