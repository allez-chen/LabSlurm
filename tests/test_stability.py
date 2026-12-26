"""Isolated safety checks. Do not spawn nvidia-smi, a database or Slurm."""

import importlib.util
from pathlib import Path
import struct
import sys
import tempfile
import unittest
from unittest.mock import patch
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "source"))
import lab_gpu_recorder as gpu
import lab_gpu_boot as boot
import lab_xid_drain as xid
import lab_storage_gate as gate


class Stability(unittest.TestCase):
    def test_short_inventory(self):
        cards = [{"uuid": str(i), "pci.bus_id": str(i)} for i in range(gpu.EXPECTED)]
        good = cards[:]
        self.assertTrue(gpu.full(cards))
        self.assertFalse(gpu.full(cards[:-1]))
        self.assertFalse(gpu.full(cards[:-1] + [cards[0]]))
        self.assertEqual(gpu.failed_count(2, good, 0), 0)
        self.assertEqual(gpu.failed_count(2, good, 1), 3)
        with tempfile.TemporaryDirectory() as root, patch.object(gpu, "LIVE", Path(root)):
            for bad in (1, 2, 3):
                gpu.save_status(dict(boot=gpu.boot(), mono=gpu.time.monotonic(), failures=bad))
                self.assertEqual(gpu.fault(), bad >= 3)
            with patch.object(gpu.time, "monotonic", return_value=999999999):
                self.assertTrue(gpu.fault())

    def test_first_start_grace(self):
        with tempfile.TemporaryDirectory() as root, patch.object(gpu, "LIVE", Path(root)):
            missing = Path(root) / "first_missing"
            with patch.object(gpu.time, "monotonic", return_value=1000):
                self.assertFalse(gpu.fault(missing))
            with patch.object(gpu.time, "monotonic", return_value=1032):
                self.assertTrue(gpu.fault(missing))
                gpu.save_status(dict(boot=gpu.boot(), mono=1032, failures=0))
                self.assertFalse(gpu.fault(missing))
                self.assertFalse(missing.exists())

    def test_sample_fields(self):
        raw = "GPU-" + "a" * 36 + ",00000000:ff:00.0,32,212.3,400,99,123,32000,5,16,1800,1234,N/A"
        items = gpu.inventory(raw + "\nGPU lookup failed")
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["pcie.link.width.current"], "16")

    def test_evidence(self):
        with tempfile.TemporaryDirectory() as root, patch.object(gpu, "ROOT", Path(root)):
            db = gpu.connect()
            try:
                with patch.object(gpu.time, "time", return_value=1500):
                    gpu.preserve("test")
                    gpu.preserve("test")
                for t in range(0, 4100, 5):
                    gpu.record(db, dict(boot=gpu.boot(), ts=t))
                ids = {r[0] for r in db.execute("SELECT ts FROM samples")}
                self.assertIn(600, ids)
                self.assertIn(1620, ids)
                self.assertIn(4095, ids)
                self.assertNotIn(595, ids)
                self.assertNotIn(1800, ids)
                self.assertEqual(db.execute("SELECT COUNT(*) FROM incidents").fetchone()[0], 1)
            finally:
                db.close()

    def test_latched_retry(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(
            xid, "MARK", Path(tmp) / "required"
        ), patch.object(xid, "detect", return_value=False), patch.object(
            gpu, "fault", return_value=True
        ) as bad, patch.object(
            gpu, "preserve"
        ), patch.object(
            xid.drain, "read_nodes", return_value={xid.NODE: ({"MIXED"}, "")}
        ), patch.object(
            xid.subprocess, "run"
        ) as run:
            run.side_effect = TimeoutError()
            with self.assertRaises(TimeoutError):
                xid.enforce()
            run.side_effect = None
            bad.return_value = False
            xid.enforce()
            self.assertIn("State=DRAIN", run.call_args.args[0])
            self.assertIn("Reason=" + gpu.COUNT_REASON, run.call_args.args[0])

    def test_reboot(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(
            boot, "PASS", Path(tmp) / "passed"
        ), patch.object(boot.time, "monotonic", return_value=10), patch.object(
            boot, "idle"
        ), patch.object(
            boot, "healthy", return_value={"0000:01:00.0": "test"}
        ), patch.object(
            gpu, "EXPECTED", 1
        ), patch.object(
            boot.subprocess, "check_output"
        ) as run, patch.object(
            boot.subprocess, "run"
        ) as errors:
            run.return_value = "PASS 0000:02:00.0 rounds=99\n"
            with self.assertRaises(RuntimeError):
                boot.check()
            run.return_value = "PASS 0000:01:00.0 rounds=99\n"
            errors.return_value = SimpleNamespace(returncode=0, stdout="Xid", stderr="")
            with self.assertRaises(RuntimeError):
                boot.check()
            self.assertFalse(boot.PASS.exists())
            errors.return_value = SimpleNamespace(returncode=1, stdout="", stderr="")
            boot.check()
            boot.check()
            self.assertEqual(run.call_count, 3)

    def test_busy(self):
        with patch.object(boot.subprocess, "run", return_value=SimpleNamespace(returncode=0)):
            with self.assertRaises(RuntimeError):
                boot.idle()

    def test_storage(self):
        node = gate.ROOTS["/shared"]
        req = dict(
            cwd="/tmp",
            cmd=["python", "--out=/shared/result"],
            storage_paths=["/shared_pools/p_ada/read"],
        )
        self.assertEqual(gate.dependencies(req), {node, gate.ROOTS["/shared_pools/p_ada"]})
        self.assertFalse(gate.hosts("/tmp", ["/shared_alt/a", "/shared/../tmp/x"]))
        with patch.object(gate.drain,"node_ready",return_value=True), patch.object(gate.drain, "read_nodes") as states, patch.object(
            gate, "nfs_ready"
        ) as rpc:
            for reason in (xid.REASON, gpu.COUNT_REASON, "lab_reboot"):
                states.return_value = {node: ({"DRAIN"}, reason)}
                self.assertTrue(gate.unavailable([node]))
            rpc.assert_not_called()
            states.return_value = {node: ({"MIXED"}, "")}
            rpc.return_value = True
            self.assertFalse(gate.unavailable([node]))
            rpc.side_effect = TimeoutError()
            self.assertTrue(gate.unavailable([node]))
            self.assertFalse(gate.unavailable([]))

    def test_rpc(self):
        with patch.object(gate.socket, "create_connection") as sock, patch.object(
            gate.secrets, "randbits", return_value=3
        ):
            channel = sock.return_value.__enter__.return_value
            for ident in (3, 9):
                channel.recv.side_effect = [
                    struct.pack("!I", 0x80000018),
                    struct.pack("!6I", ident, 1, 0, 0, 0, 0),
                ]
                self.assertEqual(gate.nfs_ready("example.invalid"), ident == 3)

    def test_quorum(self):
        spec = importlib.util.spec_from_file_location("probe", ROOT / "tools/galera_check.py")
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        row = dict(
            wsrep_cluster_name="lab-accounting",
            wsrep_cluster_status="Primary",
            wsrep_cluster_size="2",
            wsrep_local_state="4",
            wsrep_cluster_state_uuid="1a",
            wsrep_local_state_uuid="1a",
            wsrep_reject_queries="NONE",
            wsrep_connected="ON",
            wsrep_ready="ON",
            wsrep_on="ON",
            wsrep_desync="OFF",
            read_only="OFF",
        )

        def ready(**changes):
            return m.ready(
                "".join(k + "\t" + v + "\n" for k, v in {**row, **changes}.items()) + "1"
            )

        self.assertTrue(ready())
        for k, v in dict(
            wsrep_cluster_size="1",
            wsrep_ready="OFF",
            wsrep_desync="ON",
            wsrep_cluster_status="Non-Primary",
            wsrep_local_state="2",
            read_only="ON",
            wsrep_local_state_uuid="2b",
        ).items():
            self.assertFalse(ready(**{k: v}))


class BillingHandoff(unittest.TestCase):
    """Use the real billing writer against private temporary SQLite files."""

    def setUp(self):
        import lab_handoff_accounts
        import lab_controller_runtime

        with patch.dict(sys.modules, lab_billing_identity=SimpleNamespace()):
            import lab_billing
        self.billing = lab_billing
        self.ledger = lab_handoff_accounts
        self.runtime = lab_controller_runtime
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.a, self.b = Path(tmp.name) / "a", Path(tmp.name) / "b"
        swap = patch.object(self.ledger, 'BASE', self.a)
        swap.start()
        self.addCleanup(swap.stop)
        self.tick(self.a, 100)
        self.tick(self.b, 90)

    def tick(self, root, ts):
        data = dict(ts=ts, jobs={}, pools={}, pending=0, missing=[])
        self.billing.update(data, {}, {"normal": 1.0}, root, apply=False)

    def test_preflight_and_round_trip(self):
        db = self.a / "usage.db"
        self.assertEqual(db.read_bytes()[18:20], b"\x02\x02")
        self.assertFalse((self.a / "usage.db-wal").exists())
        self.assertEqual(self.runtime.ready_accounting(), 100)
        payload = self.ledger.pack()
        self.assertEqual(db.read_bytes()[18:20], b"\x02\x02")
        self.ledger.BASE = self.b
        receipt = self.ledger.install(payload)
        self.assertTrue(receipt["changed"])
        self.assertEqual(self.ledger._inspect(self.b / receipt['backup'])[0]['ts'], 90)
        self.assertEqual(self.ledger.pack(), payload)
        self.assertFalse(self.ledger.install(payload)["changed"])
        self.tick(self.b, 130)
        self.assertEqual((self.b / "usage.db").read_bytes()[18:20], b"\x02\x02")
        with self.assertRaisesRegex(ValueError, "older"):
            self.ledger.install(payload)
        incoming = self.ledger.pack()
        self.ledger.BASE = self.a
        self.assertTrue(self.ledger.install(incoming)["changed"])
        self.assertEqual(self.ledger.pack(), incoming)
        self.tick(self.a, 160)
        self.assertEqual(self.runtime.ready_accounting(), 160)

    def test_committed_wal_and_busy_receiver(self):
        import sqlite3
        from contextlib import closing

        with closing(self.billing.connect(self.a)) as reader:
            reader.execute('BEGIN')
            reader.execute('SELECT * FROM state').fetchall()
            self.tick(self.a, 120)
            self.assertGreater((self.a / "usage.db-wal").stat().st_size, 0)
            self.assertEqual(self.runtime.ready_accounting(), 120)
            payload = self.ledger.pack()
            self.assertEqual(payload['billing_ts'], 120)
        self.ledger.BASE = self.b
        with closing(self.billing.connect(self.b)) as reader:
            reader.execute('BEGIN')
            reader.execute('SELECT * FROM state').fetchall()
            self.tick(self.b, 110)
            with self.assertRaises(sqlite3.OperationalError):
                self.ledger.install(payload)
            self.assertEqual(self.runtime.ready_accounting(), 110)
        receipt = self.ledger.install(payload)
        self.assertEqual(self.ledger._inspect(self.b / receipt['backup'])[0]['ts'], 110)
        self.assertEqual(self.ledger.pack(), payload)

    def test_interrupted_publication_and_preflight_guards(self):
        import os

        payload = self.ledger.pack()
        self.ledger.BASE = self.b
        replace = os.replace

        def interrupt(src, dst):
            if dst == self.b / 'latest.json':
                raise OSError("simulated interruption")
            replace(src, dst)

        with patch.object(self.ledger.os, 'replace', side_effect=interrupt):
            with self.assertRaisesRegex(OSError, 'interruption'):
                self.ledger.install(payload)
        with self.assertRaisesRegex(RuntimeError, 'ledger changing'):
            self.runtime.ready_accounting()
        self.assertTrue(self.ledger.install(payload)['changed'])
        self.assertEqual(self.ledger.pack(), payload)
        (self.b / "usage.db-wal").symlink_to(self.b / 'missing')
        with self.assertRaisesRegex(ValueError, "sidecar"):
            self.runtime.ready_accounting()

    def test_chunked_ledger_transfer_bounds(self):
        import base64
        import random
        import zlib

        src = self.a / 'fixture'
        dst = self.b / 'transfer'
        payload = random.Random(17).randbytes(3 * self.ledger._BLOCK + 137)
        src.write_bytes(payload)
        with patch.object(self.ledger, '_LIMIT', len(payload)):
            encoded, digest = self.ledger._compress(src)
            self.assertEqual(self.ledger._expand(encoded, dst), digest)
            self.assertEqual(dst.read_bytes(), payload)
            for bad in [encoded[:-4], base64.b64encode(zlib.compress(payload)+b'x').decode(),
                        base64.b64encode(zlib.compress(payload+b'x')).decode(),
                        encoded + encoded]:
                dst.unlink(missing_ok=True)
                with self.assertRaises(ValueError):
                    self.ledger._expand(bad, dst)
        with patch.object(self.ledger, '_COMPRESSED_LIMIT', 2048):
            with self.assertRaisesRegex(ValueError, 'compressed ledger too large'):
                self.ledger._compress(src)
            with self.assertRaisesRegex(ValueError, 'compressed ledger length'):
                self.ledger._expand(encoded, self.b/'oversize')
        src.write_bytes(b'x'*self.ledger._BLOCK*3)
        encoded, digest = self.ledger._compress(src)
        self.assertEqual(self.ledger._expand(encoded, self.b/'repeating'), digest)

    def test_outbound_budget_before_handoff(self):
        rt = self.runtime
        with patch.object(rt, 'SESSIONS', self.a/'empty'), \
                patch.object(rt.lab_queue_view, 'snapshot', return_value={}), \
                patch.object(rt.lab_notice_state, 'safe_snapshot', return_value={}):
            self.assertEqual(rt.outbound_budget(),100)
            with patch.object(rt,'MAX_BODY', 4096):
                with self.assertRaisesRegex(RuntimeError, 'SSH budget'):
                    rt.outbound_budget()
        with patch.object(self.ledger, '_LIMIT', 100):
            with self.assertRaisesRegex(ValueError, 'usage.db exceeds ledger size'):
                rt.ready_accounting()
