"""Exercise release boundaries against a temporary synthetic checkout."""

import contextlib
import io
import json
import os
from pathlib import Path
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
sys.path.insert(0, str(Path(__file__).resolve().parent / 'tools'))
import lab
import package as release


class Packaging(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.repo = self.base / 'checkout'
        self.repo.mkdir()
        for module in (lab, lab.topo, release):
            redirect = patch.object(module, 'ROOT', self.repo)
            redirect.start()
            self.addCleanup(redirect.stop)
        self.minimal = [release.INDEX, '.gitignore', 'README.md']
        self.write_manifest()
        (self.repo / 'README.md').write_text('Example\n', encoding='utf-8')

    def write_manifest(self, *more):
        names = self.minimal + list(more)
        (self.repo / release.INDEX).write_text('\n'.join(names) + '\n')
        (self.repo / '.gitignore').write_text(release.ignore_text(names))

    def test_paths_are_literal_and_unique(self):
        for name in (
            '',
            '..',
            '/file',
            'file/',
            'src//file',
            'src/./file',
            'a/../b',
            'src\\file',
            'C:/stuff',
            '.GIT/config',
            'src/*.py',
            'data[0]',
            'README.MD',
            'README.md',
            'trailing.',
        ):
            with self.subTest(name=name):
                self.write_manifest(name)
                with self.assertRaises(ValueError):
                    release.manifest((self.repo / release.INDEX).read_bytes())

    def test_private_material_is_rejected_even_if_allowlisted(self):
        for name in (
            'site.json',
            'tools/site.json',
            '.env.prod',
            'deploy/.env',
            'secrets/id_ed25519',
            'user.sqlite3-wal',
            'lib.so.1',
            'job.log',
        ):
            with self.subTest(name=name):
                self.write_manifest(name)
                self.assertRaises(
                    ValueError, release.manifest, (self.repo / release.INDEX).read_bytes()
                )
        (self.repo / 'config').mkdir()
        boundary = 'config/external.json'
        (self.repo / boundary).write_text(json.dumps({'mutable_state': ['/etc/demo/state.json']}))
        (self.repo / 'state.json').write_text('{}')
        self.write_manifest(boundary, 'state.json')
        with self.assertRaisesRegex(ValueError, 'runtime state'):
            release.approved()

    def test_manifest_and_ignore_must_agree(self):
        for extra in ('!/additional.py', '!/src/*', 'README.md'):
            with self.subTest(extra=extra):
                self.write_manifest()
                with (self.repo / '.gitignore').open('a') as f:
                    f.write(extra + '\n')
                with self.assertRaisesRegex(ValueError, 'Allowlist drift'):
                    release.approved()

    def test_missing_layout_source(self):
        (self.repo / 'config').mkdir()
        layout = 'config/layout.json'
        (self.repo / layout).write_text(json.dumps([{'source': 'unlisted.py'}]))
        self.write_manifest(layout)
        with self.assertRaisesRegex(ValueError, 'deployment source'):
            release.approved()

    def test_reject_unreviewed_tracked_paths(self):
        (self.repo / '.git').mkdir()
        with patch.object(release.subprocess, 'check_output', return_value=b'local.json\x00'):
            with self.assertRaisesRegex(ValueError, 'Unreviewed tracked paths'):
                release.approved()

    def test_reject_nonregular_and_linked_files(self):
        outside = self.base / 'data'
        outside.write_text('example')
        self.write_manifest('entry')
        item = self.repo / 'entry'
        item.symlink_to(outside)
        self.assertRaises(ValueError, release.approved)
        item.unlink()
        item.hardlink_to(outside)
        self.assertRaises(ValueError, release.approved)
        item.unlink()
        os.mkfifo(item)
        self.assertRaises(ValueError, release.approved)
        self.write_manifest('child/data')
        (self.repo / 'child').symlink_to(self.base, target_is_directory=True)
        self.assertRaises(ValueError, release.approved)

    def test_credential_diagnostics_are_redacted(self):
        marker = 'example-only'
        for content in (json.dumps(dict(api_key=marker)), 'StoragePass=' + marker):
            with self.assertRaises(ValueError) as error:
                release.examine('example', content.encode())
            self.assertNotIn(marker, str(error.exception))

    def test_only_manifest_entries_and_deterministic_output(self):
        (self.repo / 'local.tmp').write_text('private')
        first = self.base / 'a.tar.gz'
        second = self.base / 'b.tar.gz'
        with contextlib.redirect_stdout(io.StringIO()):
            for dest in (first, second):
                release.pack(dest)
                self.assertEqual(dest.stat().st_mode & 0o077, 0)
        self.assertEqual(first.read_bytes(), second.read_bytes())
        with tarfile.open(first) as tf:
            self.assertEqual(tf.getnames(), ['LabSlurm/' + n for n in sorted(self.minimal)])
            self.assertTrue(all(m.isreg() and m.uid == m.gid == m.mtime == 0 for m in tf))

    def test_no_partial_overwritten_or_in_checkout_archive(self):
        output = self.base / 'out'
        with patch.object(release, 'write_archive', side_effect=OSError):
            self.assertRaises(OSError, release.pack, output)
        self.assertFalse(output.exists())
        output.write_text('untouched')
        self.assertRaises(ValueError, release.pack, output)
        self.assertEqual(output.read_text(), 'untouched')
        self.assertRaises(ValueError, release.pack, self.repo / 'bundle')
        link = self.base / 'link'
        link.symlink_to(self.base / 'absent')
        self.assertRaises(ValueError, release.pack, link)
        self.assertFalse(link.exists())


if __name__ == '__main__':
    unittest.main()
