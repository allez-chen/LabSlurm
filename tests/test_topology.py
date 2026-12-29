"""Synthetic layouts. No services, machine credentials, CUDA or Slurm processes."""

import ast
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent / 'tools'))
import lab
import topology
import test_plan as harness


class Inventory(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.site = self.base / 'site.json'
        self.out = self.base / 'out'
        self.cfg = topology.read_json(lab.EXAMPLE)
        self.cfg['nodes'].append(
            dict(
                slot='compute5',
                name='gpue',
                hostname='hoste',
                ip='192.0.2.15',
                operator='operator5',
                partition='extra_gpu',
                profile='pro6000',
                data_mount='/srv/training',
            )
        )

    def save(self, profile=None):
        self.site.write_text(json.dumps(profile or self.cfg))
        self.site.chmod(0o600)
        return self.site

    def test_legacy_defaults(self):
        self.assertEqual(
            lab.settings(None),
            lab.settings(self.save(topology.read_json(lab.ROOT / 'config/site.legacy.example.json'))),
        )
        self.assertEqual(lab.settings(None)['PER_USER_NODES'], "('gpud',)")
        # Original nodes keep the original wire order on an ordinary four-host site.
        self.assertEqual(harness.plan.marker({'gpua': 2, 'gpuc': 1}), 'LAB_MPS_PLAN=0,2,1,0')

    def test_derived_maps(self):
        nodes, x = lab.site_config(self.save())
        self.assertEqual(len(nodes), 5)
        for key in (
            'NODE_NAMES',
            'NODE_META',
            'NODE_IPS',
            'NODE_CPUS',
            'NODE_SHARDS',
            'DISKS',
            'NODE_PART',
            'GPU_WEIGHTS',
            'NODE_LABELS',
            'NO_POOL_NODES',
        ):
            self.assertIn('gpue', ast.literal_eval(x[key]), key)
        self.assertNotIn('gpue', ast.literal_eval(x['LOCAL_POOLS']))
        self.assertNotIn('gpue', ast.literal_eval(x['PER_USER_NODES']))
        self.assertEqual(ast.literal_eval(x['HOST_ALIASES'])['hoste'], 'gpue')
        self.assertEqual(ast.literal_eval(x['DISKS'])['gpue'], (4, '/srv/training'))
        self.assertEqual(ast.literal_eval(x['NODE_META'])['gpue']['shards_per_gpu'], 24)
        self.assertEqual(x['GPU_COUNT'], '15')
        self.assertIn('NodeName=gpue Name=shard Count=96', x['GRES_LINES'])
        self.assertIn('PartitionName=extra_gpu Nodes=gpue ', x['SLURM_PARTITIONS'])
        self.assertIn('extra_gpu', x['BILLING_ROWS'])
        self.cfg['nodes'].reverse()
        self.assertEqual(x, lab.settings(self.save()))

    def test_explicit_cpu_reservations(self):
        cpu = dict(sockets=20, cores_per_socket=1, threads_per_core=1,
                   reserved_tail=2, allow_ecores=True)
        self.cfg['nodes'][3]['cpu_topology'] = cpu
        nodes, x = lab.site_config(self.save())
        self.assertEqual((nodes[3].hardware_cpus, nodes[3].cpus), (20, 18))
        self.assertIn('CPUs=20 Boards=1 SocketsPerBoard=20', x['SLURM_NODES'])
        self.assertIn('Parameters=allow_ecores CpuSpecList=18-19', x['SLURM_NODES'])
        for k in ('NODE_META', 'LEGACY_HW'):
            self.assertEqual(ast.literal_eval(x[k])['gpud']['max_cpus'], 18)
        self.assertEqual(ast.literal_eval(x['HARDWARE'])['gpud'][3], 18)
        self.assertEqual(ast.literal_eval(x['NODE_CPUS'])['gpud'], 18)
        self.assertEqual(ast.literal_eval(lab.settings(None)['NODE_CPUS'])['gpud'], 8)
        for patch in [dict(reserved_tail=v) for v in (-1, True, 20, 21)] + [
            dict(threads_per_core=2), dict(allow_ecores=1), dict(sockets=257),
            dict(hardware_override='x')]:
            self.cfg['nodes'][3]['cpu_topology'] = dict(cpu, **patch)
            with self.assertRaises(ValueError):
                lab.settings(self.save())

    def test_role_boundaries(self):
        m = lab.render(self.out, self.save())
        self.assertEqual(set(m), set(lab.NODES) | {'compute5'})
        self.assertEqual(set(m['compute5']), set(m['edge']))
        for key in (
            '/opt/lab-slurm/web/server.py',
            '/etc/systemd/system/slurmctld.service',
            '/opt/lab-slurm/bin/lab_handoff.py',
        ):
            self.assertNotIn(key, m['compute5'])
        for role in m:
            self.assertEqual(
                m[role]['/etc/slurm/slurm.conf']['sha256'], m['head']['/etc/slurm/slurm.conf']['sha256']
            )

        def content(f):
            return (self.out / 'compute5' / f).read_text()

        for unit in ('lab-gpu-probe', 'lab-storage-guard'):
            s = content(f'etc/systemd/system/{unit}.service')
            self.assertIn(' gpue', s)
            self.assertNotIn(' gpud', s)
        self.assertIn('/srv/training/.labmps_cache', content('opt/lab-slurm/bin/lab-shared-mps-inner'))
        self.assertIn('/srv/training', content('usr/libexec/lab-mps-local.py'))
        self.assertNotIn('next((p for p in devices', content('opt/lab-slurm/bin/lab-gpu-probe.py'))
        self.assertIn('gpue', content('usr/libexec/lab-node-userctl'))
        self.assertIn('gpue', (self.out / 'build-input/slurm/cons_tres/lab_dispatch.h').read_text())

    def test_submit_and_broker(self):
        lab.render(self.out, self.save())
        branch = self.base / 'fixture'
        branch.mkdir()
        for f in (
            'opt/lab-slurm/bin/lab-submit',
            'usr/libexec/lab-broker-submit.py',
            'etc/slurm/slurm.conf',
        ):
            shutil.copy2(self.out / 'head' / f, branch / Path(f).name)
        geo = ast.literal_eval(lab.settings(self.site)['HARDWARE'])
        part = {n: values[2] for n, values in geo.items()}
        reverse = {v: k for k, v in part.items()}
        with (
            patch.dict(harness.members, gpue=dict(user='test', uid=10012)),
            patch.multiple(
                harness.plan, HARDWARE=geo, PART=part, NODE=reverse, STATE=branch, HOME=branch
            ),
        ):
            for mode in ([], ['--prefer', 'gpue'], ['--strict', 'gpue']):
                req = harness.dry(branch, '--vram', '10', *mode)
                self.assertIn('gpue', req['nodes'])
                self.assertIn('extra_gpu', req['partition'])
                if '--strict' in mode:
                    self.assertEqual(req['nodes'], ['gpue'])
                rc, submit = harness.broker(branch, req)
                self.assertEqual(rc, 0)
                submit.assert_called_once()
            heavy = harness.dry(branch, '--compute', 'heavy', '--vram', '10')
            self.assertIn('gpue=20', harness.plan.marker(heavy['placement']['widths']))
            self.assertEqual(harness.broker(branch, heavy)[0], 0)

    def test_mps_host_plan(self):
        lab.render(self.out, self.save())
        template = (self.out / 'compute5/opt/lab-slurm/bin/lab-shared-mps').read_text()
        # Exercise only plan decoding. Never call the launcher or a driver.
        leaf = self.base / 'parse.sh'
        leaf.write_text(
            template.split('# A partition change')[0]
            + template[template.index('if [[ -n "${LAB_MPS_PLAN:-}"') :].split('if [[ "$(id -u)"')[0]
            + 'echo "$LAB_MPS_MEM_LIMIT"\n'
        )

        def run(name, plan, width):
            env = dict(PATH='/usr/bin:/bin', LAB_MPS_PLAN=plan, SLURM_SHARDS_ON_NODE=width, NODE=name)
            return subprocess.run(
                [
                    '/bin/bash',
                    '-c',
                    'hostname(){ echo "$NODE"; }; source "$1" /bin/true',
                    'test',
                    str(leaf),
                ],
                env=env,
                capture_output=True,
                text=True,
            )

        for order in ('v2:gpua=2,gpue=7', 'v2:gpue=7,gpua=2'):
            self.assertEqual(run('hoste', order, '7').stdout.strip(), '28G')
        self.assertEqual(run('gpua', '0,2,1,0', '2').stdout.strip(), '8G')
        for plan in ('0,1,0,0', 'v2:gpue=25', 'v2:gpue=2,gpue=2', 'v2:gpua=2', 'v2:gpue=1'):
            self.assertNotEqual(run('gpue', plan, '2').returncode, 0)

    def test_invalid_inventory(self):
        row = self.cfg['nodes'][-1]
        for bad in (
            dict(slot='edge'),
            dict(name='gpua'),
            dict(ip='192.0.2.11'),
            dict(ip='192.0.2.255'),
            dict(partition='pro6000'),
            dict(hostname='gpua'),
            dict(profile='unlisted'),
            dict(data_mount='/tmp/../wrong'),
            dict(user_root='/elsewhere'),
        ):
            with self.subTest(bad=bad):
                self.cfg['nodes'][-1] = dict(row, **bad)
                self.assertRaises(ValueError, lab.settings, self.save())
        self.site.write_text('{"nodes":[], "nodes":[]}')
        self.assertRaises(ValueError, lab.settings, self.site)
        self.assertFalse(self.out.exists())
