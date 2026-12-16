"""Regression tests for isolated rendering and release boundaries."""

import json, sys, tempfile, unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / 'tools'))
import lab
from package import examine


class Distribution(unittest.TestCase):
    def setUp(self):
        self.fixture = json.loads((lab.EXAMPLE.parent/'site.legacy.example.json').read_text())
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)

    def save(self, data):
        p = self.base / 'site.json'
        p.write_text(json.dumps(data))
        p.chmod(0o600)
        return p

    def test_private_outside(self):
        self.assertRaises(ValueError, lab.external, lab.ROOT / 'generated')
        self.assertRaises(ValueError, lab.settings, lab.EXAMPLE)
        p = self.save(self.fixture)
        p.chmod(0o644)
        self.assertRaises(ValueError, lab.settings, p)

    def test_profiles_fail_closed(self):
        for args in (
            dict(HEAD_IP=self.fixture['VIP']),
            dict(OTHER='unrecognised'),
            dict(MPS_UID=0),
            dict(HEAD='a;b'),
            dict(FIRST_UID=40000),
            dict(POOL_ALIASES={'/home': 'person'}),
            dict(WORKER_MOUNT='/a/../b'),
        ):
            with self.subTest(field=list(args)):
                self.assertRaises(ValueError, lab.settings, self.save(dict(self.fixture, **args)))

    def test_dependencies(self):
        entries = lab.render(self.base / 'run')
        for role in lab.NODES:
            files = entries[role]
            self.assertIn('/usr/libexec/lab-node-userctl', files)
            self.assertIn('/opt/lab-slurm/bin/lab-submit', files)
            self.assertNotIn('/etc/slurm/dispatch_hmac.key', files)
            self.assertNotIn('/etc/slurm/slurmdbd.conf', files)
            self.assertNotIn('/etc/slurm/user_bindings.json', files)
            if role in ('head', 'standby'):
                for f in (
                    'lab_slurm_gres',
                    'lab_notice_settings',
                    'lab_profile',
                    'lab_accounts',
                    'lab_billing_identity',
                ):
                    self.assertIn('/opt/lab-slurm/bin/' + f + '.py', files)
                self.assertIn('/opt/lab-slurm/web/server.py', files)
            for p, row in files.items():
                target = self.base / 'run' / role / p.lstrip('/')
                if 'source' in row:
                    self.assertTrue(target.is_file())
                    self.assertFalse(target.stat().st_mode & 0o6000)
                else:
                    self.assertFalse(target.exists() or target.is_symlink())

    def test_private_exceptions(self):
        sample = dict(
            self.fixture,
            HEAD='testhead',
            STANDBY_HOST='testpeer',
            DISPLAY_DEFAULTS={'demo1': 'demo2'},
            FIRST_UID=12345,
        )
        out = self.base / 'new'
        lab.render(out, self.save(sample))
        tree = out / 'head'
        self.assertIn('testhead', (tree / 'etc/slurm/slurm.conf').read_text())
        self.assertIn('testpeer', (tree / 'opt/lab-slurm/bin/lab_ha_role.py').read_text())
        self.assertIn('demo1', (tree / 'opt/lab-slurm/bin/lab_profile.py').read_text())
        self.assertIn('12345', (tree / 'opt/lab-slurm/bin/lab_identity.py').read_text())

    def test_secret_filters(self):
        for b in [
            b'-----BEGIN ' + b'OPENSSH PRIVATE KEY-----',
            b'A' + b'KIA' + b'A' * 16,
            b'db://db' + b':dummy@example.invalid',
            b'\0ELF',
        ]:
            self.assertRaises(ValueError, examine, 'temporary', b)
