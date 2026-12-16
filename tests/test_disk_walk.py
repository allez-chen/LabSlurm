"""Disk probes using synthetic mount metadata and a private, unprivileged fixture."""

from pathlib import Path
import os
import shutil
import subprocess
import tempfile
import unittest
from types import SimpleNamespace as NS
from unittest.mock import patch


BASE = Path(__file__).resolve().parent
NODE = BASE / 'source/lab-node-userctl'
CXX = BASE / 'src/native/lab-disk-walk.cc'


def receiver():
    env = {'__name__': 'fixture'}
    exec(compile(NODE.read_bytes(), str(NODE), 'exec'), env)
    return env


class DiskMetadata(unittest.TestCase):
    def test_mount_independent_of_home(self):
        m = receiver()
        node = 'fixture'
        m.update(DATA_MOUNTS={node: '/mnt/fixture'}, USER_ROOTS={node: '/data'})
        m['_statvfs_info'] = lambda path, label: dict(mount=label, source=path)
        with patch.object(os, 'stat', return_value=NS(st_dev=17)):
            fs = m['_filesystems'](node, 1, False)
        self.assertEqual(fs['data']['source'], '/mnt/fixture')
        self.assertEqual(fs['data']['mount'], '/data/<用户>')
        self.assertTrue(fs['data']['is_submount'])
        with patch.object(os, 'stat', return_value=NS(st_dev=1)):
            self.assertNotIn('data', m['_filesystems'](node, 1, False))
        with patch.object(os, 'stat', side_effect=FileNotFoundError):
            self.assertNotIn('data', m['_filesystems'](node, 1, False))

    def test_paired_aliases(self):
        m = receiver()
        node = next(iter(m['LOCAL_POOL_INFO']))
        m['_statvfs_info'] = lambda path, label: dict(mount=label)
        with patch.object(os, 'stat', return_value=NS(st_dev=17)):
            fs = m['_filesystems'](node, 1, True)
        self.assertTrue(fs['data']['same_as_shared'])
        self.assertEqual(fs['shared']['mount'], '/shared')

    def test_identity_must_match(self):
        m = receiver()
        node = next(iter(m['DATA_MOUNTS']))
        m.update(_local_node_name=lambda: node, _filesystems=lambda *args: {})
        with patch.object(m['pwd'], 'getpwuid', return_value=NS(pw_name='bob')), patch.object(
            Path, 'read_bytes', return_value=b'{"users":{}}'
        ):
            reply = m['_handle_query_user_disk'](dict(user='alice', uid=12000))
            self.assertFalse(reply['ok'])
            self.assertEqual(reply['error'], 'local identity changed')

    def test_pool_scope(self):
        m = receiver()
        node = next(iter(m['LOCAL_POOL_INFO']))
        m.update(
            _local_node_name=lambda: node,
            _filesystems=lambda *args: {},
            POOL_ALIASES={'demo_cache': 'demo'},
        )
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / 'users').mkdir()
            m['LOCAL_POOL_INFO'] = {node: ('p_5090', td)}
            with patch.object(Path, 'read_bytes', return_value=b'{"users":{}}'), patch.dict(
                m, {'_du_dir': lambda path, **kwargs: dict(path=path)}
            ):
                reply = m['_handle_query_user_disk'](
                    dict(scan_local=False, user='demo', bound_uids=[12000])
                )
                self.assertEqual(
                    [Path(x['path']).name for x in reply['pool_shared']['dirs']], ['demo', 'demo_cache']
                )

    def test_read_failure(self):
        m = receiver()
        for response in [NS(returncode=1, stdout=b''), NS(returncode=0, stdout=b'unexpected')]:
            with patch.object(subprocess, 'run', return_value=response):
                self.assertTrue(m['_du_dir'](BASE)['scan_failed'])


@unittest.skipUnless(shutil.which('g++') and Path('/usr/bin/ionice').exists(), 'Linux build tools')
class NativeWalk(unittest.TestCase):
    def test_allocated_bytes_and_links(self):
        with tempfile.TemporaryDirectory() as td:
            walker = Path(td) / 'walk'
            subprocess.run(
                ['g++', '-std=c++17', '-Wall', '-Wextra', '-Werror', str(CXX), '-o', str(walker)],
                check=True,
            )
            root = Path(td) / 'sample'
            root.mkdir()
            child = root / 'folder\twith\nspaces'
            child.mkdir()
            data = child / 'data'
            data.write_bytes(b'X' * 8192)
            os.link(data, root / 'link')
            sparse = root / 'sparse'
            with sparse.open('wb') as f:
                f.truncate(4 * 1024 * 1024)
            symlink = root / 'symlink'
            symlink.symlink_to(walker)
            total = sum(p.lstat().st_blocks for p in (root, child, data, sparse, symlink)) * 512
            m = receiver()
            m['WALKER'] = str(walker)
            got = m['_du_dir'](root, max_depth=2)
            self.assertFalse(got['scan_failed'])
            self.assertEqual(got['bytes'], total)
            self.assertEqual(len(got['children']), 1)
            self.assertEqual(got['children'][0]['name'], child.name)
            self.assertEqual(got['children'][0]['mtime'], int(child.stat().st_mtime))
            old = subprocess.check_output([str(walker), '1', str(root)])
            self.assertTrue(old.endswith(f'{total}\t{root}\0'.encode()))
