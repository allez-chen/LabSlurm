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

    def test_wrapped_sequence_needs_newer_checkpoint(self):
        state = self.state / 'job_state'
        local = self.state.parent / (self.state.name + '-current')
        self.addCleanup(local.unlink, missing_ok=True)
        header = state.read_bytes()[:23]

        def record(t, n):
            return header + t.to_bytes(8, 'big') + n.to_bytes(4, 'big')

        local.write_bytes(record(self.stamp, 9999))
        for delay, sequence, valid in [(1, 2, True), (0, 2, False), (-1, 2, False),
                                       (1, 9998, False), (1, 10000, True)]:
            state.write_bytes(record(self.stamp + delay, sequence))
            encoded, digest, _ = role.pack(self.state)
            raw = base64.b64decode(encoded)
            if valid:
                self.assertEqual(role.validate(raw, digest, local)[1], sequence)
            else:
                self.assertRaises(ValueError, role.validate, raw, digest, local)
