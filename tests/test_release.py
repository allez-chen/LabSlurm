import concurrent.futures
import json
import os
from pathlib import Path
import sys
import subprocess
import time
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

here = Path(__file__).resolve().parent
sys.path[:0] = [str(here / "source")]
import lab_candidate as c
import lab_dashboard as d
import lab_route


class Access(unittest.TestCase):
    def setUp(self):
        self.addCleanup(os.chdir, os.getcwd())
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.base = Path(t.name)
        self.fields = dict(
            cwd=t.name,
            path="/bin",
            exe="/bin/true",
            script="",
            output="slurm-%j.out",
            dirs=[],
            inputs=[],
        )

    def run_probe(self, **kw):
        return c.paths(dict(self.fields, **kw), "original", str(self.base), "gpua", "test")

    def test_file_modes_and_noncreation(self):
        self.assertEqual(self.run_probe(dirs=["new/output"]), "ok")
        self.assertEqual(self.run_probe(cwd="/home/original"), "ok")
        for key, val, code in (
            ("cwd", "/not-here", "cwd"),
            ("exe", "/missing", "executable"),
            ("script", "missing.py", "script"),
            ("inputs", ["missing"], "input"),
            ("output", "/dev/null/bad", "log"),
            ("dirs", ["/bin/true"], "output"),
        ):
            self.assertEqual(self.run_probe(**{key: val}), code)
        self.assertEqual(list(self.base.iterdir()), [])
        os.symlink("dangling", "alias")
        self.assertEqual(self.run_probe(output="alias"), "log")
        self.assertEqual(self.run_probe(output="/dev/null"), "ok")

    def test_no_shell(self):
        self.assertEqual(c.entry(["bash", "-c", "touch a"]), "")
        self.assertEqual(c.entry(["python", "-m", "app"]), "")
        self.assertEqual(c.entry(["python3.11", "-u", "app.py"]), "app.py")

    def test_binding(self):
        with patch.object(c.route, "local", return_value="gpua"), patch.object(c, "paths") as paths:
            data = c.receive(dict(node="gpua", target=dict(user="wrong", uid=os.getuid())))
            self.assertEqual(data["check"], "binding")
            paths.assert_not_called()
        db = self.base / "db"
        db.write_text(json.dumps(dict(users={"alice": {"gpua": {"user": "alice", "uid": 1234}}})))
        self.assertRaises(ValueError, lab_route.resolve, "gpua", "other", 1234, db)

    def test_allowlist(self):
        with patch.object(
            c.route, "resolve", return_value=("a", {"gpua": dict(user="a", uid=1201)})
        ), patch.object(c, "relay") as relay:
            for nodes in ([], ["gpua"] * 2, ["gpuc"], ["proxy"]):
                self.assertRaises(
                    ValueError, c.inspect_nodes, "gpua", "a", 1201, json.dumps(dict(nodes=nodes))
                )
            relay.assert_not_called()

    def test_timeout(self):
        with patch.object(c.route, "local", return_value="gpua"), patch.object(
            c.subprocess, "run", side_effect=c.subprocess.TimeoutExpired("check", 6)
        ):
            self.assertEqual(c.relay("gpua", {}), "timeout")


class Web(unittest.TestCase):
    def test_isolated(self):
        cache = d.StatusSnapshot()
        calls = []

        def sample():
            calls.append(1)
            time.sleep(0.02)
            return dict(slurm_nodes={"a": {}}, nodes={"a": {"user_uids": [1]}})

        with concurrent.futures.ThreadPoolExecutor(24) as pool:
            rows = list(pool.map(lambda i: cache.read(sample), range(24)))
        self.assertEqual(len(calls), 1)
        rows[0]["nodes"]["a"].clear()
        self.assertIn("user_uids", cache.read(sample)["nodes"]["a"])
        cache._deadline = 0
        cache.read(sample)
        self.assertEqual(len(calls), 2)

    def test_no_errors_cached(self):
        s = d.StatusSnapshot()
        self.assertTrue(s.read(lambda: dict(queue_error=True, slurm_nodes={"a": {}}))["queue_error"])
        self.assertFalse(s.read(lambda: dict(queue_error=False, slurm_nodes={"a": {}}))["queue_error"])

    def test_storage_reading(self):
        import lab_metrics as metrics

        disk = dict(path='/data', used=800, available=200)
        reading = dict(path='/data', level='warn', available_bytes=190)
        guard = dict(timestamp=time.time(), disks=dict(data=reading))
        node = dict(storage=guard)
        self.assertEqual(metrics._disk_usage(node, 'data', disk), (810, 190))
        self.assertEqual(metrics.fmt_bytes(155420000000), '144.75 GiB')
        reading['path'] = '/other'
        self.assertEqual(metrics._disk_usage(node, 'data', disk), (800, 200))
        reading['path'] = '/data'
        guard['timestamp'] -= 180
        self.assertEqual(metrics._disk_usage(node, 'data', disk), (800, 200))

    def test_capacity_tone_tracks_guard_not_percentage(self):
        import lab_metrics as m
        now=time.time()
        disk=dict(path='/',used=95,available=5,total=100)
        live=dict(path='/',level='ok',available_bytes=5,device=71)
        nd=dict(host_metrics=dict(sampled_at=now,disks=dict(system=disk)),
                storage=dict(timestamp=now,disks=dict(system=live)))
        for lv,cls in [('ok','ok'),('warn','warn'),('critical','err'),('block','err')]:
            live['level']=lv
            self.assertIn('host-pct mono '+cls+'">95.0%',m.render_host_metrics(nd))
        nd['storage']['timestamp']=now-200
        self.assertIn('host-pct mono unknown">95.0%',m.render_host_metrics(nd))
        guard=dict(timestamp=now,disks=dict(data=dict(level='warn',device=1),
                                          shared=dict(level='block',device=1)))
        self.assertEqual(m.disk_signal(guard,'data')['level'],'block')
        guard['disks']['shared']['device']=2
        self.assertEqual(m.disk_signal(guard,'data')['level'],'warn')

    def test_no_native_sources_on_nodes(self):
        for role in ('head', 'standby', 'worker', 'edge'):
            self.assertFalse(list((here / 'render' / role / 'opt/lab-slurm').glob('*.c')))

    def test_version_refresh_and_rollback(self):
        with tempfile.TemporaryDirectory() as work:
            marker = Path(work) / 'version'
            with patch.object(d, 'VERSION_FILE', marker):
                self.assertEqual(d.installed_version(), 'dev')
                for value in ('V1.2.3', 'V10.22.333', 'V1.2.3'):
                    marker.write_text(value + '\n')
                    self.assertEqual(d.installed_version(), value)
                for invalid in ('V1.2', 'V1.2.3<script>', 'V1.2.3\nV2.3.4', '无效'):
                    marker.write_text(invalid)
                    self.assertEqual(d.installed_version(), 'dev')

    def test_placement_and_performance_guidance(self):
        source = here / 'source'
        brief = (source / 'AGENTS.md').read_text()
        guide = (source / 'AGENT_SLURM_GUIDE.md').read_text()
        manual = (source / 'README_SLURM.md').read_text()
        for text in (brief, guide, manual):
            for token in ('2027-01-01', '--cpu-only', '/llms.txt', '/api/status', '--prefer-wait 5m',
                          '--strict', '-w ', 'GPU-Util'):
                self.assertIn(token, text)
        for text in (brief, guide):
            for token in ('Default to Auto', 'submit once after preflight', 'shared and solo',
                          'Before each cluster task', 'Never infer progress' if text == brief
                          else 'Do not read training logs'):
                self.assertIn(token, text)
        for threshold in ('90%', '98%'):
            self.assertNotIn(threshold, brief)
            self.assertIn(threshold, guide)
        self.assertIn('lab-update JOB_ID --dry-run --auto', guide)
        self.assertIn('lab-update 1234 --dry-run --auto', manual)

    def test_personal_prompt_upgrade(self):
        source = here / 'source'
        brief = (source / 'AGENTS.md').read_text().strip()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            files = [root / rel for rel in ('.claude/CLAUDE.md', '.codex/AGENTS.md',
                     '.gemini/config/rules/lab-gpu-slurm.md', '.cursor/rules/lab-gpu-slurm.mdc')]
            (root / '.cursor').mkdir()
            for path in files[:2]:
                path.parent.mkdir()
            pre, post = b'personal rules\r\n', b'\n\nkeep this too\n'
            files[0].write_bytes(pre + b'<!-- LAB-GPU-SLURM-RULE-BEGIN -->\nold\n'
                                 b'<!-- LAB-GPU-SLURM-RULE-END -->' + post)
            files[1].write_bytes(pre)
            def install():
                return subprocess.run(['bash', str(source / 'install-ai-rule.sh')],
                                      env=dict(os.environ, HOME=tmp), capture_output=True)
            self.assertEqual(install().returncode, 0)
            first = [f.read_bytes() for f in files]
            self.assertTrue(first[0].startswith(pre) and first[0].endswith(post))
            self.assertTrue(first[1].startswith(pre))
            self.assertNotIn(b'\nold\n', first[0])
            self.assertEqual(install().returncode, 0)
            self.assertEqual(first, [f.read_bytes() for f in files])
            for f in files:
                self.assertEqual(f.read_text().count(brief), 1)
            broken = pre + b'<!-- LAB-GPU-SLURM-RULE-BEGIN -->'
            files[0].write_bytes(broken)
            self.assertNotEqual(install().returncode, 0)
            self.assertEqual(files[0].read_bytes(), broken)

    def test_queue_guidance(self):
        source = here / "source"
        for name in ('AGENTS.md', 'AGENT_SLURM_GUIDE.md', 'install-ai-rule.sh'):
            self.assertIn('NOT FIFO', (source / name).read_text())
        for name in ('AGENT_SLURM_GUIDE.md','README_SLURM.md'):
            text = (source / name).read_text()
            self.assertIn('sprio -j 1234',text)
            self.assertIn('%i|%P|%Q|%t|%r|%S',text)
            self.assertIn('Resources',text)

    def test_content(self):
        source = here / "source"
        self.assertIn(
            (source / "AGENTS.md").read_text().strip(), (source / "install-ai-rule.sh").read_text()
        )
        for name in (
            "AGENTS.md",
            "AGENT_SLURM_GUIDE.md",
            "README_SLURM.md",
            "nvidia-smi",
            "lab_cuda_hook.c",
        ):
            directory = here / 'render/build-input/src/native' if name.endswith('.c') else source
            body = (directory / name).read_text()
            if name.endswith('.c'):
                self.assertIn('/etc/slurm/lab-release-version', body)
            else:
                self.assertIn('VERSION: dev', body)
            self.assertNotIn("V0.1", body)
            if name.startswith("AGENT"):
                self.assertTrue(body.isascii())
        self.assertNotIn("<script", d.sections("## <script>\nText", {}))


class Queue(unittest.TestCase):
    def test_single_query(self):
        ctx = {"__file__": str(here / "source/lab-auto-learn.py"), "__name__": "test"}
        with patch.dict(
            sys.modules,
            lab_slurm_gres=NS(query_slurm_gres_allocations=None),
            lab_gpu_admit=NS(blocked=None),
        ):
            exec(Path(ctx["__file__"]).read_text(), ctx)
        tag = "LAB_OWNER=alice;LAB_TARGET=auto;LAB_AUTO=1;LAB_KEY=" + "a" * 32 + ";LAB_MPS=1;"
        line = (
            "112|PD||N/A|4096M|u_alice|2|gres/shard:3|Resources|rtx5090|931|2023-12-14T12:00:00|25|7-00:00:00|"
            + tag
            + "|name"
        )
        with patch.dict(ctx, call=lambda *args: [line, line.replace("112|PD", "113|R")]):
            rows, audit, pending = ctx["queue_snapshot"]()
            description = "Nodes required for job are DOWN, DRAINED or reserved for jobs in higher priority partitions"
            ctx['call'] = lambda *args: [line.replace("Resources", description)]
            _, canonical, canonical_rows = ctx['queue_snapshot']()
            self.assertEqual(canonical['112'][0], 'NodeResources')
            self.assertIn('|NodeResources|', canonical_rows)
        self.assertEqual(set(rows), {"112", "113"})
        self.assertEqual(set(audit), {"112"})
        self.assertEqual(
            pending,
            "112|931|PD|u_alice|2023-12-14T12:00:00|rtx5090|gres/shard:3|25|7-00:00:00|N/A|Resources|"
            + tag,
        )


if __name__ == "__main__":
    unittest.main()


class JobIdReuse(unittest.TestCase):
    def test_prices_are_separate(self):
        import lab_billing as billing
        with tempfile.TemporaryDirectory() as tmp, patch.object(billing, 'BASE', Path(tmp)):
            db = billing.connect(Path(tmp))
            now = int(time.time())
            for start, seconds in [(100, 10), (200, 20)]:
                db.execute("INSERT INTO spans(t,j,start,dt,account,base,factor,actual) VALUES(?,?,?,?,?,?,?,?)",
                           (now, '1', start, seconds, 'u_test', 100, 1, 1))
            db.commit()
            db.close()
            rows = billing._single_history('u_test')
            self.assertEqual({k:v[0] for k,v in rows.items()}, {('1',100):10, ('1',200):20})

    def test_recovery_crosses_rollover(self):
        import lab_recovery as recovery
        now = int(time.time())
        old = dict(job=9999, end=now-800, owner='test', account='u_test')
        ledger = dict(events={'old':old, 'earlier':dict(new=1,submit=now-5000,owner='test',target_acct='u_test')})
        x = dict(j=1, sub=now-5, uid='1009', acct='u_test', owner='test',
                 end=0, start=0, restarts=0, st='PENDING')
        q = dict(sub=x['sub'],uid=x['uid'],acct=x['acct'],st='PD',nice=0,priority=12)
        actions = recovery.reconcile(ledger,[x],{1:q},now,now-900,{})
        self.assertEqual(actions, [(old,recovery.BOOST)])
        self.assertEqual(old['submit'], x['sub'])

    def test_history_disambiguates_reused_number(self):
        import lab_job_events as je
        now = int(time.time())
        import datetime
        def fmt(t):
            return datetime.datetime.fromtimestamp(t, je.TZ).replace(tzinfo=None).isoformat()
        raw = '\n'.join(f'1|test|1009|u_test|COMPLETED|0:0|{fmt(t)}|{fmt(t+5)}|{fmt(t+55)}|50|gpu|p|None||0|test'
                        for t in [now-100,now-5000])
        history = {}
        rows = je.parse(raw, now, {}, history)
        self.assertEqual(rows['1']['sub'], now-100)
        self.assertEqual(history['1',now-5000]['end'],now-4945)
        self.assertEqual(len(history),2)


class RunningFee(unittest.TestCase):
    def test_fee_once_after_discounts(self):
        import lab_billing as b
        row = dict(st='R', hold=False, account='u_demo', qos='q_demo', base=40, share=.75, idle=.5)
        for _ in range(2):
            b.price_run(row)
            self.assertAlmostEqual(row['base']*row['factor'], 25)
        other = dict(row, base=20, share=1, idle=1)
        b.price_run(other)
        self.assertEqual(b.qos_targets({'1':row,'2':other}, {'q_demo':1})['q_demo'], round(55/60,2))
        for change in [dict(st='ST'),dict(st='PD'),dict(hold=True),dict(account='root')]:
            copy = dict(row, **change)
            b.price_run(copy)
            self.assertEqual(copy['fee_points'], 0)

    def test_rollout_cutoff_and_replay(self):
        import lab_billing as b
        with tempfile.TemporaryDirectory() as root:
            db = b.connect(Path(root))
            row = dict(st='R', start=50, hold=False, account='u_demo', qos='q_demo',
                       node='gpu', base=40, share=.75, idle=1, actual=.75, before=.75)
            b.price_run(row)
            prev = dict(ts=100, since=50, jobs={})
            state = dict(ts=160, jobs={'1':row}, fee_since=130)
            for _ in range(2):
                b.settle(db, prev, state, {})
            self.assertEqual(db.execute('SELECT count(*),sum(dt*base*factor) FROM spans').fetchone(),
                             (1,60*30+30*10))
            db.close()

    def test_short_job_crosses_activation_and_exempts_hold(self):
        import lab_billing as b
        with tempfile.TemporaryDirectory() as root:
            db = b.connect(Path(root))
            prev = dict(ts=100, since=50, jobs={}, pools={'n': {'factor': .5}})
            state = dict(ts=160, jobs={}, fee_since=130, repriced=200, holds=['2'],
                         pools={'n': {'prices': {}}})
            item = (120, 150, 'COMPLETED', {'billing':40}, 'u_demo', 'q_demo', 'n', 'gpu')
            b.settle(db, prev, state, {'1': item, '2': item})
            self.assertEqual(db.execute('SELECT j,round(dt*base*factor,8) FROM spans ORDER BY j').fetchall(),
                             [('1',800), ('2',600)])
            db.close()
