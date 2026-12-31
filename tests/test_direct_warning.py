"""Synthetic owners and the production GPU splitter. No service calls, mail or real sessions."""

from pathlib import Path
import sys, unittest
from unittest.mock import patch

root = Path(__file__).resolve().parent
sys.path[:0] = [str(root / 'source')]
import lab_direct_warning as direct
import lab_notices as notices
import lab_notice_ui as ui

from lab_metrics import split_gpu_procs, nfs_recent
A, B = 'gpua', 'gpub'
NOW = 1702625150


def client(user, mb=8000, pid=1):
    return dict(user=user, mem_mib=mb, pid=pid, type='C', proc='python', job_id='')


def gpu(index, *procs):
    return dict(index=index, util_gpu=78, legacy_pids=procs, slurm_pids=[])


def nd(node, users, cards):
    return dict(
        node=node,
        data_timestamp=NOW,
        probe_ok=True,
        apps_query_ok=True,
        telemetry_healthy=True,
        user_uids=users,
        gpus=cards,
    )


def member(name, uid):
    return dict(user=name, uid=uid, gid=uid)


class WarningTests(unittest.TestCase):
    def setUp(self):
        self.users = {
            'alice': {A: member('alice', 1011), B: member('remote', 1020)},
            'bob': {B: member('bob', 1011)},
        }
        self.session = dict(
            primary_user='alice',
            uid=1011,
            gid=1011,
            login_user='alice',
            login_node=A,
            is_personal=True,
            csrf='only-alice',
        )
        self.nodes = {
            A: nd(
                A,
                dict(alice=1011),
                [gpu(2, client('alice'), client('alice', pid=2)), gpu(1, client('alice'))],
            ),
            B: nd(B, dict(bob=1011, remote=1020), [gpu(0, client('remote'))]),
        }
        self.states = {n: dict(state='mix', reason='none') for n in (A, B)}
        self.status = dict(queue_error=False, nodes=self.nodes, slurm_nodes=self.states)
        self.api = dict(
            NODES=[A, B],
            load_bindings=lambda: dict(users=self.users),
            read_node_state_json=self.nodes.get,
            collect_status=lambda: self.status,
            split_gpu_procs=split_gpu_procs,
        )

    def check(self):
        return list(direct.cards(self.session, self.api, NOW))

    def test_one_per_card(self):
        self.assertEqual(self.check(), [(A, [1, 2]), (B, [0])])
        html = ui.render(self.session, '/', [], direct=self.check())
        self.assertEqual(html.count('role="alert" class="direct-alert"'), 1)
        self.assertIn('GPU 1、2', html)
        self.assertNotIn('仅本人可见', html)
        self.assertNotIn('当前不在允许', html)
        self.assertNotIn('发现未通过', ui.render(None, '/', [], direct=self.check()))

    def test_privacy(self):
        other = dict(self.session, primary_user='bob', login_node=B, login_user='bob', is_root=True)
        with patch.object(notices.state, 'snapshot', return_value={}), patch.object(
            notices.jobs, 'build', return_value=[]
        ), patch.object(notices.settings, 'build', return_value=[]), patch.object(
            notices.disk, 'schedule'
        ), patch.object(
            direct.time, 'time', return_value=NOW
        ):
            for sess in (
                None,
                other,
                dict(self.session, is_personal=False),
                dict(self.session, uid=1010),
            ):
                self.assertNotIn('发现未通过', notices.render(sess, '/jobs?user=alice', self.api))
            self.assertIn('发现未通过', notices.render(self.session, '/jobs?user=bob', self.api))
        self.nodes[B]['user_uids']['remote'] = 1011
        self.assertEqual(self.check(), [(A, [1, 2])])

    def test_exemptions(self):
        for reason in (
            'waiting_4gb_shard_upgrade',
            'applying_4gb_shards',
            'partition_upgrade [root@now]',
        ):
            self.states[A] = dict(state='drng', reason=reason)
            self.assertEqual(self.check(), [(B, [0])])
        for reason in (
            'driver upgrade',
            'reboot',
            'reboot: partition_upgrade',
            'disk',
            'low_memory',
            'maintenance',
        ):
            self.states[A] = dict(state='drain', reason=reason)
            self.assertEqual(len(self.check()), 2)
        self.states[A] = dict(state='mix', reason='waiting_4gb_shard_upgrade')
        self.assertEqual(len(self.check()), 2)

    def test_no_ambiguous_context(self):
        card = gpu(1, client('alice', 500))
        card['slurm_pids'] = [dict(job_id='1', pid=22)]
        idle = gpu(0, client('alice', 500))
        idle['util_gpu'] = 0
        mixed = gpu(2, client('alice', 500), client('bob', 9000))
        managed = gpu(3, dict(client('alice'), job_id='55'))
        self.nodes[A]['gpus'] = [card, idle, mixed, managed]
        self.nodes[B]['gpus'] = []
        self.assertEqual(self.check(), [])
        self.nodes[A]['gpus'] = [gpu(1, client('alice'))]
        self.assertEqual(self.check(), [(A, [1])])
        self.nodes[A]['gpus'] = []
        self.assertEqual(self.check(), [])

    def test_missing_evidence(self):
        for key, val in [
            ('probe_ok', False),
            ('apps_query_ok', False),
            ('data_timestamp', NOW - 61),
            ('telemetry_healthy', False),
        ]:
            with patch.dict(self.nodes[A], {key: val}):
                self.assertEqual(self.check(), [(B, [0])])
        self.status['queue_error'] = True
        self.assertFalse(self.check())



class StorageWarnings(unittest.TestCase):
    def setUp(self):
        import ast, html, hashlib
        from types import SimpleNamespace
        tree = ast.parse((root / 'source/server.py').read_text())
        body = [n for n in tree.body if
                (isinstance(n, ast.FunctionDef) and n.name in ('storage_banners', 'storage_header', 'storage_action', 'render_nav', 'cluster_alerts', 'format_drain_reason'))
                or (isinstance(n, ast.Assign) and getattr(n.targets[0], 'id', '') == 'STORAGE_UI')]
        self.data = {}
        api = dict(html=html, hashlib=hashlib, time=SimpleNamespace(time=lambda:NOW), nfs_recent=nfs_recent,
                   NODES=(A,B), read_node_state_json=self.data.get, fmt_bytes=lambda x: str(x)+' GB',
                   disk_notice_usage=lambda *_:'您的占用为 1 GB')
        exec(compile(ast.Module(body=body,type_ignores=[]),'storage','exec'),api)
        self.render = api['storage_header']
        api.update(sanitize_next_url=lambda path, default: path,
                   dashboard=SimpleNamespace(installed_version=lambda: 'test'),
                   lab_notices=SimpleNamespace(render=lambda *_: '<div id="lab-notices"></div>'))
        import re
        from urllib.parse import quote
        self.status = {}
        api.update(re=re, quote=quote, collect_status=lambda: self.status,
                   lab_drain=SimpleNamespace(is_reboot=lambda *_: False))
        self.nav = api['render_nav']

    def put(self, node, key, level, ts=NOW):
        self.data[node] = dict(storage=dict(timestamp=ts,disks={key:dict(level=level,available_bytes=2)}))

    def test_guest_and_member(self):
        self.put(A,'system','warn')
        guest = self.render(None,assets=False)
        self.assertIn('系统盘',guest)
        self.assertIn('暂时忽略',guest)
        self.assertIn('/login?',guest)
        self.assertNotIn('您的占用',guest)
        member = self.render(dict(is_personal=True),assets=False)
        self.assertIn('您的占用为 1 GB',member)
        self.assertIn('/account/disk#disk-'+A,member)

    def test_shared_block_precedes_warning_and_cannot_hide(self):
        self.put(A,'shared','warn')
        self.put(B,'shared','block')
        html = self.render(None,assets=False)
        self.assertEqual(html.count('共享存储'),1)
        self.assertIn('已暂停派发新任务',html)
        self.assertNotIn('暂时忽略',html)

    def test_critical_visible_but_not_a_stop(self):
        self.put(A,'data','critical')
        html = self.render(None,assets=False)
        self.assertIn('严重警告',html)
        self.assertIn('role="alert"',html)
        self.assertNotIn('暂时忽略',html)
        self.assertNotIn('已暂停派发',html)

    def test_alias_deduplication_and_local_device_scope(self):
        self.put(A,'data','warn')
        self.put(B,'data','warn')
        for k in (A,B):self.data[k]['storage']['disks']['data']['device']=50
        self.data[A]['storage']['disks']['shared']=dict(device=50,level='critical',available_bytes=1)
        self.data[B]['storage']['disks']['shared']=dict(device=70,level='warn',available_bytes=2)
        html=self.render(None,assets=False)
        self.assertEqual(html.count('data-storage-key='),2)
        self.assertIn('data-storage-key="shared"',html)
        self.assertIn('data-storage-key="'+B+'-data"',html)
        self.assertIn('严重警告',html)
        self.assertIn('<details class="storage-group" open>',html)
        self.assertEqual(html.count('data-storage-ignore'),1)
        self.assertIn('低于总容量的 5%',html)
        self.data[A]['storage']['disks']['data']['level']='block'
        html=self.render(None,assets=False)
        self.assertEqual(html.count('data-storage-key='),2)
        self.assertIn('已暂停派发',html)

    def test_navigation_groups_storage_personal_and_page_alerts(self):
        self.put(A, 'data', 'warn')
        header = self.nav(page_alerts='<div class="notice">queue issue</div>')
        tags = ['</header>', 'class="lab-alerts"', 'id="lab-storage"', '容量预警',
                'id="lab-notices"', 'id="lab-page-alerts"', 'queue issue']
        offsets = [header.index(tag) for tag in tags]
        self.assertEqual(offsets, sorted(offsets))
        self.assertEqual(header.count('queue issue'), 1)

    def test_cluster_incidents_on_all_pages_and_recovery(self):
        self.status.update(queue_error=True, slurm_nodes={A:dict(state='drng',reason='disk <check>'),
                                                        B:dict(state='down',reason='repair')})
        for route in ('/', '/jobs', '/docs', '/account/disk', '/login', '/admin'):
            body = self.nav(current_path=route)
            self.assertEqual(body.count('暂时无法读取实时队列'), 1)
            self.assertEqual(body.count('排空维护中'), 1)
            self.assertIn('disk &lt;check&gt;', body)
            self.assertIn('节点离线', body)
        self.status.clear()
        self.assertNotIn('排空维护中', self.nav())

    def test_disk_block_and_drain_not_duplicated(self):
        self.put(A, 'system', 'block')
        self.status.update(nodes=self.data, slurm_nodes={A:dict(state='drain',reason='lab_storage_low_system')})
        body = self.nav()
        self.assertEqual(body.count('暂停派发新任务'), 1)
        self.assertNotIn('排空维护中', body)

    def test_nfs_history_below_navigation_without_private_information(self):
        recent = dict(WRITE=[0,2,NOW-7200],COMMIT=[12,0,NOW-100])
        report = dict(timestamp=NOW,nfs_recent=recent,nfs={'secret': dict(path='/private')})
        self.status.update(nodes={A:dict(storage=report)})
        for route in ('/', '/jobs', '/account', '/login', '/docs'):
            body = self.nav(current_path=route)
            self.assertEqual(body.count('近 24 小时有 NFS 写入异常'),1)
            self.assertLess(body.index('</header>'),body.index('WRITE 超时 0 次、错误 2 次'))
            self.assertIn('COMMIT 超时 12 次',body)
            self.assertNotIn('/private',body)
            self.assertNotIn('暂停派发',body)
        recent.update(WRITE=[0,2,NOW-86400], COMMIT=[1,0,NOW+12])
        self.assertNotIn('NFS 写入异常',self.nav())

    def test_healthy_legacy_samples_are_silent(self):
        for node, key, hours in [(A, 'system', 60.0), (B, 'shared', 60.8)]:
            self.put(node, key, 'ok')
            self.data[node]['storage']['disks'][key]['hours_to_warn'] = hours
        for sess in (None, dict(is_personal=True)):
            body = self.render(sess, assets=False)
            self.assertNotIn('data-storage-key', body)
            self.assertNotIn('存储提醒', body)

    def test_healthy_peer_does_not_hide_a_warning(self):
        self.put(A,'shared','ok')
        self.data[A]['storage']['disks']['shared']['hours_to_warn']=5
        self.put(B,'shared','warn')
        html=self.render(None,assets=False)
        self.assertIn('容量预警',html)
        self.assertNotIn('预计',html)

    def test_recovery_and_staleness(self):
        self.put(A,'data','block',NOW-121)
        html = self.render(None,assets=False)
        self.assertIn('数据已过期',html)
        self.assertNotIn('剩余',html)
        self.put(A,'data','ok')
        self.assertNotIn('data-storage-key',self.render(None,assets=False))


if __name__ == '__main__':
    unittest.main()
