"""Exercise ACL transformations without using real cluster credentials."""

import importlib.util
from pathlib import Path
import ast
import os
import stat
import struct
import tempfile
import unittest
from unittest.mock import patch
import json
from types import SimpleNamespace

SRC = Path(__file__).resolve().parent / 'source'
scope = {}
exec((SRC / 'lab-mps-python.py').read_text().split('def allow(')[0], scope)
acl = SimpleNamespace(**scope)
code = ast.parse((SRC / 'lab_storage_acl.py').read_text())
exec(
    compile(
        ast.Module(
            body=[
                n
                for n in code.body
                if isinstance(n, ast.FunctionDef)
                and n.name in ('bound_acl', 'patch_acl', 'guarded_ids')
            ],
            type_ignores=[],
        ),
        'acl',
        'exec',
    ),
    globals(),
)


def blob(entries):
    return struct.pack('<I', 2) + b''.join(struct.pack('<HHI', k, x, i) for k, i, x in entries)


def effective(data):
    rows = {(k, i): v for k, v, i in struct.iter_unpack('<HHI', data[4:])}
    return {i: v & rows[acl.MASK, acl.NOID] for (k, i), v in rows.items() if k == acl.NAMED}


class Bound(unittest.TestCase):
    def test_same_owner_only(self):
        raw = blob(
            [
                (acl.U, acl.NOID, 7),
                (acl.NAMED, 2001, 0),
                (acl.NAMED, 2002, 7),
                (acl.G, acl.NOID, 0),
                (acl.MASK, acl.NOID, 0),
                (acl.OTHER, acl.NOID, 0),
            ]
        )
        fixed = bound_acl(raw, 0o700, 2000, (2000, 2001), 5)
        self.assertEqual(effective(fixed), {2001: 5, 2002: 0})
        self.assertEqual(bound_acl(fixed, 0o700, 2000, (2000, 2001), 5), fixed)
        self.assertEqual(bound_acl(raw, 0o700, 2000, (), 7), raw)

    def test_private_group_is_not_remote_membership(self):
        for mode, need in ((0o750, 1), (0o770, 5), (0o660, 4)):
            fixed = bound_acl(None, mode, 2000, (2000, 2001), need)
            self.assertEqual(effective(fixed), {2001: need})
            self.assertEqual(bound_acl(fixed, mode, 2000, (2001,), need), fixed)

    def test_mode_and_mask(self):
        raw = bound_acl(None, 0o400, 2000, (2000, 2001), 7)
        self.assertEqual(effective(raw), {2001: 4})
        raw = acl.add_access(raw, 0o400, 4)
        self.assertEqual(effective(raw), {2001: 4, acl.SERVICE: 4})
        self.assertIsNone(bound_acl(None, 0o700, 2000, (2000,), 7))

    def test_pinned_regular_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / 'test'
            p.write_bytes(b'unchanged')
            fd = os.open(p, os.O_PATH)
            try:
                t = '/proc/self/fd/%d' % fd
                raw = bound_acl(None, 0o600, os.getuid(), (40001,), 4)
                os.setxattr(t, 'system.posix_acl_access', raw)
                self.assertEqual(effective(os.getxattr(t, 'system.posix_acl_access')), {40001: 4})
                self.assertTrue(stat.S_ISREG(os.fstat(fd).st_mode))
                self.assertEqual(p.read_bytes(), b'unchanged')
            finally:
                os.close(fd)

    def test_other_owner_same_node_rejected_before_acl(self):
        row = dict(user='fixture', uid=2301, gid=2301)
        users = {
            'fixture': {'first': row, 'second': dict(row, uid=2302)},
            'different': {'first': dict(row, user='different')},
        }
        route = SimpleNamespace(
            name=lambda x: True,
            NODES={'first', 'second'},
            BINDINGS=SimpleNamespace(read_bytes=lambda: json.dumps({'users': users}).encode()),
        )
        with patch.dict(guarded_ids.__globals__, route=route):
            with self.assertRaisesRegex(ValueError, 'ambiguous'):
                guarded_ids('fixture', -1, {2301, 2302})
            with self.assertRaisesRegex(ValueError, 'invalid bound'):
                guarded_ids('fixture', -1, {2301, 2303})

    def test_mps_local_delegates_and_skips_shared_paths(self):
        spec = importlib.util.spec_from_file_location('lab_mps_local_test', SRC / 'lab-mps-local.py')
        local_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(local_mod)
        self.assertTrue(local_mod.shared('/shared/users/alice/envs/py/bin/python'))
        self.assertTrue(local_mod.shared('/data/slurm_shared_pool/users/alice'))
        self.assertFalse(local_mod.shared('/tmp/local_venv/bin/python'))
        local_mod.prepare('/bin/bash', False)
