"""Exercise release boundaries against a temporary synthetic checkout."""

import contextlib
import io
import json
import os
from pathlib import Path
import struct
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

    def test_doc_images_allowlist_stays_out_of_source_archive(self):
        png_bytes = b'\x89PNG\r\n\x1a\n' + struct.pack('>I', 13) + b'IHDR' + b'\x00' * 17
        img_dir = self.repo / 'docs/images'
        img_dir.mkdir(parents=True)
        demo = img_dir / 'demo.png'
        demo.write_bytes(png_bytes)

        manifest_rel = release.DOC_IMAGES_INDEX
        names = sorted(self.minimal + [manifest_rel])
        images = ['docs/images/demo.png']
        (self.repo / manifest_rel).write_text('# Doc screenshots\n' + images[0] + '\n', encoding='utf-8')
        (self.repo / release.INDEX).write_text('\n'.join(names) + '\n', encoding='utf-8')
        (self.repo / '.gitignore').write_text(release.ignore_text(names, images), encoding='utf-8')

        files = release.approved()
        self.assertIn(manifest_rel, files)
        self.assertNotIn('docs/images/demo.png', files)

        (self.repo / '.git').mkdir()
        with patch.object(
            release.subprocess,
            'check_output',
            return_value=b'\x00'.join(p.encode() for p in names + images) + b'\x00',
        ):
            self.assertNotIn('docs/images/demo.png', release.approved())
        with patch.object(
            release.subprocess,
            'check_output',
            return_value=b'\x00'.join(p.encode() for p in names + images + ['docs/images/extra.png']) + b'\x00',
        ):
            with self.assertRaisesRegex(ValueError, 'Unreviewed tracked paths'):
                release.approved()
        (self.repo / '.git').rmdir()

        archive = self.base / 'source-only.tar.gz'
        with contextlib.redirect_stdout(io.StringIO()):
            release.pack(archive)
        with tarfile.open(archive) as tf:
            members = tf.getnames()
            self.assertIn('LabSlurm/' + manifest_rel, members)
            self.assertFalse(any(m.lower().endswith('.png') for m in members))

        # Listing a .png directly in release-files.txt must remain rejected.
        self.write_manifest('docs/images/demo.png')
        with self.assertRaisesRegex(ValueError, 'Excluded file type'):
            release.manifest((self.repo / release.INDEX).read_bytes())

        # Invalid doc image manifest paths must be rejected.
        for bad_img in (
            'docs/images/sub/a.png',
            'docs/other.png',
            'docs/images/Demo.png',
            'docs/images/a.jpg',
            'docs/images/../a.png',
        ):
            with self.subTest(bad_img=bad_img):
                with self.assertRaises(ValueError):
                    release.doc_images((bad_img + '\n').encode('utf-8'))

        # Restore valid manifests, then verify invalid PNG content, symlink, and oversized PNG rejections.
        (self.repo / release.INDEX).write_text('\n'.join(names) + '\n', encoding='utf-8')
        (self.repo / '.gitignore').write_text(release.ignore_text(names, images), encoding='utf-8')
        demo.write_bytes(b'not a valid png')
        with self.assertRaisesRegex(ValueError, 'Invalid PNG doc image'):
            release.approved()

        outside = self.base / 'outside.png'
        outside.write_bytes(png_bytes)
        demo.unlink()
        demo.symlink_to(outside)
        with self.assertRaises(ValueError):
            release.approved()
        demo.unlink()

        demo.write_bytes(png_bytes + b'\x00' * release.MAX_DOC_IMAGE_BYTES)
        with self.assertRaises(ValueError):
            release.approved()


if __name__ == '__main__':
    unittest.main()
