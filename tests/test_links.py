"""Ephemeral account directory, synthetic SSH and no actual user operations."""

import sys, json, os, contextlib, tempfile, collections, subprocess, unittest, copy
from pathlib import Path as P
from unittest.mock import patch, Mock

root = P(__file__).resolve().parent
sys.path.insert(0, str(root / 'source'))
if sys.version_info >= (3, 13):
    sys.modules.setdefault('crypt',Mock(crypt=lambda *a:'test-hash'))
import lab_account_links as links, lab_accounts as accounts

A, B, C, D = links.NODES


def member(user='alice', uid=1017, gid=1020):
    return dict(user=user, uid=uid, gid=gid)


class Links(unittest.TestCase):
    def setUp(self):
        self.s = dict(
            primary_user='alice', login_user='alice', uid=1017, gid=1020, is_personal=True, login_node=A
        )
        self.sites = {n: {} for n in links.NODES}
        self.sites[A]['alice'] = member()
        self.sites[B]['alias'] = member('alias', 1018, 1022)
        self.maps = {n: {} for n in links.NODES}
        self.history = []
        self.fail = None
        self.form = dict(
            action='bind_one',
            target_node=B,
            target_user='alias',
            target_password='not-a-real-credential',
        )
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(patch.object(links, 'proofs', return_value={}))
        self.stack.enter_context(patch.object(accounts, 'exclusive', contextlib.nullcontext))
        self.stack.enter_context(
            patch.object(
                accounts,
                'config',
                side_effect=lambda: dict(users=copy.deepcopy(self.maps[A])),
            )
        )
        self.ensure = Mock()

    def call(self, n, q):
        self.history.append((n, q['action']))
        self.assertNotIn('not-a-real-credential', str(q))
        op = q['action']
        users = self.maps[n]
        site = self.sites[n]
        if self.fail == (n, op):
            self.fail = None
            return dict(ok=False)
        if op == 'link_status':
            e = q.get('member')
            return dict(
                ok=True,
                node=n,
                valid=e is None or site.get(e['user']) == e,
                revision=links.digest(users),
            )
        if op == 'check_new_user':
            u = q['username']
            return dict(
                ok=True,
                registry=1,
                local=site.get(u),
                exists=u in site,
                home_exists=u in site,
                used_ids=[e['uid'] for e in site.values()],
                storage_exists=False,
            )
        if op == 'create_user':
            self.assertNotIn(q['username'], site)
            site[q['username']] = member(q['username'], q['uid'], q['uid'])
            return dict(ok=True, uid=q['uid'], username=q['username'])
        if op == 'sync_bindings':
            self.assertEqual(q['expected'], links.digest(users))
            self.maps[n] = copy.deepcopy(q['data']['users'])
            return dict(ok=True)
        if op == 'link_pool':
            self.assertEqual(q['revision'], links.digest(users))
            return dict(ok=True)
        self.assertEqual(op, 'link_refresh')
        return dict(ok=True)

    def link(self, form=None, login=None):
        return accounts.bind_existing(
            self.s,
            form or self.form,
            self.call,
            login or (lambda n, k, p: (True, self.sites[n][k])),
            self.ensure,
        )

    def create(self, name, targets, admin=True):
        return accounts.provision(
            dict(is_root=admin),
            targets,
            'fake-test',
            'fake-test',
            self.call,
            None,
            self.ensure,
            new_name=name,
        )

    def test_heterogeneous(self):
        old = copy.deepcopy(self.sites)
        self.link()
        for b in self.maps.values():
            self.assertEqual(b, dict(alice={A: member(), B: member('alias', 1018, 1022)}))
        self.assertEqual(old, self.sites)
        self.assertEqual(len([n for n, k in self.history if k == 'link_pool']), 3)

    def test_reject_auth(self):
        self.assertRaises(accounts.Denied, self.link, None, lambda *a: (False, None))
        self.assertFalse(self.history)

    def test_without_5090(self):
        self.s.update(login_node=C)
        self.sites[C]['alice'] = self.sites[A].pop('alice')

        self.link()
        self.assertEqual(set(self.maps[C]['alice']), {B, C})

    def test_duplicate(self):
        self.link()
        self.assertRaises(accounts.Denied, self.link)

    def test_reject_other_owner(self):
        for n in self.maps:
            self.maps[n]['bob'] = {B: self.sites[B]['alias']}
        self.assertRaises(accounts.Denied, self.link)
        self.assertFalse(self.ensure.called)

    def test_root_and_gid(self):
        for fake in (member('root', 0, 0), member('alias', 1018, 1999)):
            self.assertRaises(accounts.Denied, self.link, None, lambda *a: (True, fake))
        self.assertFalse(self.ensure.called)

    def test_sync_failure(self):
        for stage in [(D, 'sync_bindings'), (C, 'link_pool'), (A, 'link_refresh')]:
            self.fail = stage
            self.assertRaises(accounts.Denied, self.link)
            self.assertFalse(any(self.maps.values()))

    def test_unbind(self):
        self.link()
        form = dict(action='unbind_one', target_node=B)
        self.assertRaises(accounts.Denied, self.link, form)
        with patch.object(
            accounts.subprocess,
            'check_output',
            return_value='_labdispatch|LAB_OWNER=alice;LAB_TARGET=alias;',
        ):
            self.assertRaises(accounts.Denied, self.link, dict(form, confirm='yes'))
        with patch.object(accounts.subprocess, 'check_output', return_value=''):
            self.link(dict(form, confirm='yes'))
        self.assertTrue(all(x['alice'] == {A: member()} for x in self.maps.values()))
        self.assertIn('alias', self.sites[B])

    def test_registration(self):
        uid, result = self.create('newperson', [A, C])
        self.assertEqual(uid, 10000)
        for b in self.maps.values():
            self.assertEqual(set(b['newperson']), {A, C})
        self.assertNotIn('newperson', self.sites[B])

    def test_no_overwrite_no_auto_link(self):
        self.assertRaises(accounts.Denied, self.create, 'alice', [A, B])
        self.assertFalse(any(op == 'create_user' for _, op in self.history))
        self.create('alice', [C])
        self.assertIn('alice', self.sites[C])
        self.assertTrue(all(not m for m in self.maps.values()))
        self.assertEqual(self.sites[A]['alice'], member())
        self.link(dict(self.form, target_node=C, target_user='alice'))
        self.assertEqual(self.maps[C]['alice'][C]['uid'], 10000)

    def test_used_ids(self):
        self.sites[B]['someone'] = member('someone',10000,10002)
        self.maps[A]['existing']={D:member('existing',11001,10001)}
        for node in (B,C,D):
            self.maps[node]=copy.deepcopy(self.maps[A])
            if node==D:self.sites[D]['existing']=member('existing',11001,10001)
        self.sites[B]['someone_else'] = member('someone_else',10002,10002)
        self.create('another', [C])
        self.assertEqual(self.sites[C]['another']['uid'],10003)

    def test_no_legacy_claim(self):
        before={links.digest(['owner','alice']):dict(logins=[links.digest(['login',A,member()])],names=[])}
        with patch.object(links,'proofs',return_value=before):
            self.assertTrue(links.original_login('alice',A,member()))
            self.assertFalse(links.original_login('alice',D,member()))
            self.assertFalse(links.original_login('alice',A,member(uid=12000)))

    def test_no_admin(self):
        self.assertRaises(accounts.Denied, self.create, 'newperson', [A], False)
        self.assertFalse(self.history)

    def test_stale_session(self):
        self.s['gid'] = 1029
        self.assertRaises(accounts.Denied, self.link)

    def test_cas(self):
        with tempfile.TemporaryDirectory() as td:
            f = P(td) / 'b'
            f.write_text('{"users":{}}')
            self.assertFalse(
                links.verify_update(dict(owner='bob', expected='bad', data={'users': {}}), f, C)
            )

    @unittest.skipUnless(os.getuid() == 0, 'temporary root-owned ACL test')
    def test_real_acl_on_temporary_directory_only(self):
        for defaults in (False, True):
            with tempfile.TemporaryDirectory() as td:
                base = P(td)
                raw = base / 'pool/raw'
                raw.mkdir(parents=True)
                if defaults:
                    subprocess.run(
                        ['setfacl', '-m', 'd:u::rwx,d:g::rwx,d:m::rwx,d:o::rwx', raw], check=True
                    )
                file = base / 'b'
                pools = {A: ('pool', '')}
                prior = P.read_text

                def test_read(path, *args, **kw):
                    if str(path) == '/proc/self/mountinfo':
                        return f'1 2 3 4 {raw} rw - ext4 0'
                    return prior(path, *args, **kw)

                def path_of(value):
                    return base if value == '/run/lab-share-guard' else P(value)

                with patch.object(links, 'Path', path_of), patch.object(P, 'read_text', test_read):
                    for data, old in [
                        ({A: member()}, []),
                        ({A: member(), B: member('alias', 1018, 1022)}, [1017]),
                        ({A: member()}, [1017, 1018]),
                    ]:
                        file.write_text(json.dumps(dict(users=dict(alice=data))))
                        req = dict(owner='alice', revision=links.digest(dict(alice=data)), previous=old)
                        self.assertTrue(links.pool_update(req, file, A, pools)['ok'])
                        subprocess.run(['setfacl', '-m', 'u:50100:r-x', raw / 'alice'], check=True)
                    acl = subprocess.check_output(['getfacl', '-ncp', raw / 'alice'], text=True)
                    self.assertIn('user:50100:r-x', acl)
                    self.assertNotIn('user:1018:', acl)


if __name__ == '__main__':
    unittest.main()
