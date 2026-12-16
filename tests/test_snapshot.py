"""Exercise the periodic and return-path snapshot format in a temporary directory."""

import base64
from pathlib import Path
import sys, tempfile, time, unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent / 'source'))
import lab_ha_role as role


class Snapshots(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.state = Path(t.name)
        for name in role.REQUIRED:
            (self.state / name).write_bytes(b'state')
        self.stamp = int(time.time()) - 30
        header = bytes.fromhex('0000001150524f544f434f4c5f56455253494f4e002c00')
        (self.state / 'job_state').write_bytes(
            header + self.stamp.to_bytes(8, 'big') + (23).to_bytes(4, 'big')
        )

    def test_shared_roundtrip(self):
        (self.state / 'job.new').write_bytes(b'pending')
        (self.state / 'nested').mkdir()
        (self.state / 'nested' / 'x').write_bytes(b'file')
        encoded, digest, n = role.pack(self.state)
        self.assertEqual(n, 5)
        raw = base64.b64decode(encoded)
        self.assertEqual(role.validate(raw, digest, self.state / 'job_state'), (self.stamp, 23))
        self.assertRaises(ValueError, role.validate, raw, 'invalid', self.state / 'job_state')
        with patch.object(role, 'MAX_ENTRIES', 3):
            self.assertRaises(ValueError, role.validate, raw, digest, self.state / 'job_state')

    def test_no_partial(self):
        (self.state / 'part_state').unlink()
        self.assertRaises(RuntimeError, role.pack, self.state)

    def test_sender_limit(self):
        with patch.object(role, 'MAX_UNPACKED', 6):
            self.assertRaises(ValueError, role.pack, self.state)
