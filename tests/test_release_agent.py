import base64
import io
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

root = Path(__file__).resolve().parent
sys.path.insert(0, str((root.parent if root.name == 'tests' else root) / 'tools'))
import release_agent as agent


class Release(unittest.TestCase):
    def test_policy(self):
        release = dict(tag_name='v0.4.1', author={'id':1}, published_at='today')
        self.assertEqual(agent.select_release(release, 1, 'v0.4'), 'v0.4.1')
        self.assertIsNone(agent.select_release(release, 1, 'v0.4.1'))
        for key in ('draft','prerelease'):
            self.assertIsNone(agent.select_release(dict(release, **{key:True}), 1, 'v0.4'))
        self.assertRaises(ValueError, agent.select_release, release, 2, 'v0.4')
        self.assertRaises(ValueError, agent.version, '../main')

    def test_signed_lan_packet(self):
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
        from cryptography.exceptions import InvalidSignature
        private = bytes(range(32))
        public = Ed25519PrivateKey.from_private_bytes(private).public_key().public_bytes(
            Encoding.Raw, PublicFormat.Raw)
        packet = dict(repo='demo/lab', tag='v1.0')
        raw = agent.sign(packet, private)
        self.assertEqual(agent.verify(raw, public, packet['repo']), packet)
        self.assertRaises(InvalidSignature, agent.verify, raw.replace(b'v1.0', b'v2.0'), public, packet['repo'])
        self.assertRaises(ValueError, agent.verify, raw, public, 'another/project')

    def test_no_extraction(self):
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf,mode='w:gz') as tar:
            tar.addfile(tarfile.TarInfo('lab-hash/../other'))
        packet = dict(repo='demo/lab',commit='hash',archive=base64.b64encode(buf.getvalue()))
        self.assertRaises(ValueError, agent.files, packet)

    def test_failed_health_reverts(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / 'file.py'
            target.write_bytes(b'old')
            policy = dict(tag='v1.0.0', web=0, targets={str(target):dict(parent=[0,0], sha256=agent.digest(b'old'))})
            def write(p, before, data, mode, parent):
                self.assertEqual(agent.digest(p.read_bytes()), before)
                agent.atomic(p,data,mode)
            with patch.object(agent, 'VERSION_FILE', root/'version'), patch.object(agent, 'ROOT', root), patch.object(agent,'replace_target',write), \
                    patch.object(agent,'healthy',side_effect=[None,ValueError('unhealthy')]):
                self.assertRaises(ValueError, agent.deploy, policy, dict(tag='v1.0.1',commit='next'),
                                  {str(target):(b'old',b'new',0o600)})
            self.assertEqual(target.read_bytes(), b'old')
            self.assertFalse((root/'pending').exists())
            self.assertEqual((root/'version').read_text().strip(), 'V1.0.0')

    def test_offline_peer_does_not_repeat_rollback(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            tx = root / 'rollback'
            tx.mkdir()
            (tx/'changes').write_text('{"files":{},"web":8766}')
            (tx/'policy').write_text('{"tag":"v1.0"}')
            (root/'pending').write_text('rollback')
            with patch.object(agent,'ROOT',root), patch.object(agent,'VERSION_FILE',root/'v'), \
                    patch.object(agent,'reload_web',side_effect=TimeoutError) as reload:
                self.assertRaises(TimeoutError,agent.rollback,tx)
                reload.assert_called_once_with(8766, local_only=True)
            self.assertFalse((root/'pending').exists())
            self.assertEqual((root/'v').read_text(),'V1.0.0\n')

    def test_success_rollback_and_noop(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            marker = root / 'version'
            policy = dict(web=0, tag='v1.0', targets={})
            with patch.object(agent, 'ROOT', root), patch.object(agent, 'VERSION_FILE', marker):
                agent.publish_version(policy)
                self.assertEqual(marker.read_text(), 'V1.0.0\n')
                ino = marker.stat().st_ino
                agent.publish_version(policy)
                self.assertEqual(ino, marker.stat().st_ino)
                agent.deploy(policy, dict(tag='v1.0.1', commit='new'), {})
                self.assertEqual(marker.read_text(), 'V1.0.1\n')
                tx, = root.glob('rollback-*')
                (root / 'pending').write_text(tx.name)
                agent.rollback(tx)
                self.assertEqual(marker.read_text(), 'V1.0.0\n')
                self.assertRaises(ValueError, agent.publish_version, dict(tag='bad'))
                self.assertEqual(marker.read_text(), 'V1.0.0\n')

    def test_release_template_rendering(self):
        import lab
        with tempfile.TemporaryDirectory() as work:
            stage = Path(work)/'render'
            manifest = lab.render(stage, release='v9.7.32')
            for role, rows in manifest.items():
                for path, record in rows.items():
                    if Path(path).name in ('AGENTS.md', 'README_SLURM.md', 'AGENT_SLURM_GUIDE.md',
                                           'nvidia-smi','install-ai-rule.sh') and 'source' in record:
                        self.assertIn('VERSION: V9.7.32', (stage/role/path[1:]).read_text())

    def test_exact_release_reconciliation(self):
        old = agent.digest(b'installed')
        agent.approved_bytes(b'installed', old, b'new', '/target')
        agent.approved_bytes(b'new', old, b'new', '/target')
        with self.assertRaisesRegex(ValueError, 'local changes'):
            agent.approved_bytes(b'unknown', old, b'new', '/target')
        with self.assertRaisesRegex(ValueError, 'maintenance needed'):
            agent.plan(dict(values={}, tag='v1.0', manual={'manual':old}, targets={}),
                       {'manual':b'changed'})

    def test_protect_local_fixes(self):
        import json
        info = dict(tag_name='v1.1', author={'id':1}, published_at='today')
        policy = dict(owner=1, repo='demo/test', local_revision='a'*40)
        answers = [info, {'sha':'b'*40}, {'status':'ahead'}, {'status':'behind'}]
        with patch.object(agent, 'get', side_effect=[json.dumps(x) for x in answers]):
            with self.assertRaisesRegex(ValueError, 'predates'):
                agent.fetch(policy,'v1.0')

    def test_wrong_role_or_tag_never_rebaselines(self):
        import release_maintain as maintain
        policy = dict(repo='demo/test', values=dict(LOCAL_NODE='a'),tag='v1.0',commit='b'*40)
        evidence = dict(repo='demo/test',node='b',tag='v1.1',installed='v1.0')
        with self.assertRaisesRegex(ValueError,'wrong repository or node'):
            maintain.inspect(policy, evidence, vars(agent))
        with self.assertRaisesRegex(ValueError,'retagged'):
            maintain.inspect(policy, dict(evidence,node='a',tag='v1.0',commit='d'*40),vars(agent))

    def test_variant_consolidation_rebaseline(self):
        import release_maintain as maintain
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / 'lab_profile.py'
            body = b'print("unified")\n'
            target.write_bytes(body)
            target.chmod(0o644)
            st = root.stat()
            sha = agent.digest(body)
            policy = dict(
                repo='demo/test',
                values=dict(LOCAL_NODE='gpuc'),
                tag='v1.0',
                commit='a' * 40,
                manual={'variants/edge/src/guards/lab-storage-guard/guard.py.in': '1' * 64},
                targets={
                    str(target): dict(
                        source='variants/worker-edge/src/policy/lab_profile.py.in',
                        mode=0o644,
                        sha256=sha,
                        parent=[st.st_dev, st.st_ino],
                    )
                },
            )
            evidence = dict(
                repo='demo/test',
                node='gpuc',
                installed='v1.0',
                tag='v1.1',
                commit='b' * 40,
                revision='c' * 40,
                fixed={},
                manual={'src/guards/lab-storage-guard/guard.py.in': '2' * 64},
                targets={
                    str(target): dict(
                        source='src/policy/lab_profile.py.in',
                        mode=0o644,
                        sha256=sha,
                        previous_render=sha,
                    )
                },
            )
            api = dict(vars(agent), check_installed=lambda *a, **k: None)
            updated, changes = maintain.inspect(policy, evidence, api)
            self.assertEqual(updated['targets'][str(target)]['source'], 'src/policy/lab_profile.py.in')
            self.assertEqual(changes, {})
            bad_evidence = dict(
                evidence,
                targets={
                    str(target): dict(
                        source='src/policy/unrelated.py.in',
                        mode=0o644,
                        sha256=sha,
                        previous_render=sha,
                    )
                },
            )
            with self.assertRaisesRegex(ValueError, 'changed target identity'):
                maintain.inspect(policy, bad_evidence, api)

    def test_variant_to_fixed_requires_exact_pin(self):
        import release_maintain as maintain
        from unittest.mock import patch
        from types import SimpleNamespace
        name = '/test/probe.py'
        sha = agent.digest(b'probe')
        policy = dict(repo='demo/test', values=dict(LOCAL_NODE='gpuc'), tag='v1.0',
                      manual={}, targets={name:dict(source='variants/worker/src/probe.py',mode=0o644)})
        evidence = dict(repo='demo/test',node='gpuc',installed='v1.0',tag='v1.1',commit='b'*40,
                        revision='c'*40,targets={},manual={'src/probe.py':sha},fixed={})
        api = dict(vars(agent),check_installed=lambda *a,**k: None)
        for fixed in ({}, {name:[sha,0o755]}, {name:['a'*64,0o644]}):
            with self.assertRaisesRegex(ValueError, 'removed targets'):
                maintain.inspect(policy,dict(evidence,fixed=fixed),api)
        evidence['fixed'][name] = [sha,0o644]
        meta = SimpleNamespace(st_mode=0o100644,st_uid=0,st_gid=0)
        with patch.object(Path,'lstat',return_value=meta), patch.object(Path,'read_bytes',return_value=b'probe'):
            updated, changes = maintain.inspect(policy,evidence,api)
            self.assertFalse(updated['targets'])
            self.assertIn(name,policy['targets'])
            self.assertEqual(updated['manual']['src/probe.py'],sha)
            self.assertFalse(changes)
            meta.st_uid = 1000
            with self.assertRaisesRegex(ValueError,'unverified maintenance'):
                maintain.inspect(policy,evidence,api)

    def test_prepublished_template_only_accepts_exact_previous_render(self):
        source = b'@@RELEASE_VERSION@@ @@LOCAL_NODE@@'
        values = dict(RELEASE_VERSION='V1.0.0', LOCAL_NODE='test')
        agent.approved_template(b'V1.0.0 test', source, values, '/target')
        for bad in (b'V1.0.0 other', b'V0.9.9 test', b'V1.0.0 test!'):
            with self.assertRaisesRegex(ValueError, 'local changes'):
                agent.approved_template(bad, source, values, '/target')
