"""Node enrollment tests. All OS account lookups and administrative commands are simulated."""

import base64
import contextlib
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent / 'source'))
import lab_enrollment as node
import lab_account_links as links


class Enrollment(unittest.TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        self.base = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.bind = self.base / 'bindings'
        self.bind.write_text('{"users":{}}')
        self.name = 'demo'
        self.site = links.NODES[0]
        self.uid = links.FIRST_UID
        self.account = dict(user=self.name, uid=self.uid, gid=self.uid + 1)
        self.request = dict(
            username=self.name,
            uid=self.uid,
            purpose='new',
            grant_sudo=False,
            pw_hash='$6$sample$' + 'a' * 86,
            ssh_key='',
        )
        for obj, attr, val in (
            (node, 'HOME', self.base),
            (node, 'LOCAL', self.base / 'local'),
            (node, 'LOCK', self.base / 'lock'),
            (links, 'ORIGINS', self.base / 'origins'),
            (links, 'WINDOW', self.base / 'maintenance'),
        ):
            stack.enter_context(patch.object(obj, attr, val))
        for lookup in (node.pwd, node.grp):
            for fn in ('getpwnam', 'getpwuid', 'getgrnam', 'getgrgid'):
                if hasattr(lookup, fn):
                    stack.enter_context(patch.object(lookup, fn, side_effect=KeyError))
        stack.enter_context(patch.object(node.pwd, 'getpwall', return_value=[]))
        stack.enter_context(patch.object(node.grp, 'getgrall', return_value=[]))
        self.commands = stack.enter_context(patch.object(node.subprocess, 'run'))

    def test_pending_registration(self):
        account = SimpleNamespace(pw_uid=self.uid, pw_gid=self.uid, pw_dir=str(self.base / self.name))
        node.pwd.getpwnam.side_effect = [KeyError, account]
        with patch.object(node, '_prepare_home'), patch.object(node, '_mark_local'):
            got = node.create(self.request, self.site, self.bind)
        self.assertEqual(got, dict(ok=True, username=self.name, uid=self.uid))
        calls = self.commands.call_args_list
        self.assertEqual(
            [Path(c.args[0][0]).name for c in calls], ['groupadd', 'useradd', 'chpasswd', 'systemctl']
        )
        self.assertNotIn(self.request['pw_hash'], str([c.args for c in calls]))
        self.assertIn(self.request['pw_hash'], calls[2].kwargs['input'])

    def test_bad_fields(self):
        for bad in (
            dict(ssh_key='bad'),
            dict(grant_sudo='false'),
            dict(uid=links.UID_LIMIT),
            dict(uid=self.uid - 1),
            dict(username=''),
            dict(pw_hash=''),
            dict(purpose='unknown'),
        ):
            with self.subTest(fields=list(bad)):
                self.assertRaises(
                    ValueError, node.create, dict(self.request, **bad), self.site, self.bind
                )
        self.commands.assert_not_called()

    def test_lookup_primary_group(self):
        node.pwd.getpwall.return_value = [SimpleNamespace(pw_uid=1010, pw_gid=self.uid)]
        self.assertIn(self.uid, node.check_name(self.request, self.site, {})['used_ids'])
        self.assertRaises(ValueError, node.create, self.request, self.site, self.bind)
        self.commands.assert_not_called()

    def test_key_format(self):
        name = b'ssh-ed25519'
        example = len(name).to_bytes(4, 'big') + name + b'\0\0\0 ' + b'\1' * 32
        line = name.decode() + ' ' + base64.b64encode(example).decode() + ' sample'
        self.assertEqual(links.authorized_keys(line + '\n'), line)
        self.assertRaises(ValueError, links.authorized_keys, line.replace('ssh-ed25519', 'ssh-rsa'))
        self.assertRaises(ValueError, links.authorized_keys, line + '\ninvalid')

    def test_revision_check(self):
        req = dict(
            owner=self.name,
            action='sync_bindings',
            expected=links.digest({}),
            data=dict(users={self.name: {self.site: self.account}}),
        )
        with patch.object(links, 'local_member', return_value=True):
            self.assertTrue(node._sync(req, self.bind, self.site)['ok'])
            self.assertEqual(json.loads(self.bind.read_bytes()), req['data'])
            self.assertFalse(node._sync(req, self.bind, self.site)['ok'])
            self.assertFalse(node._sync(dict(req, expected=None), self.bind, self.site)['ok'])

    def test_invalid_or_nonlocal_binding(self):
        req = dict(owner=self.name, action='sync_bindings', expected=links.digest({}))
        for uid, gid in [(0, 12000), (12000, 0), (12000, True), (12000, '12000')]:
            identity = dict(self.account, uid=uid, gid=gid)
            data = dict(users={self.name: {links.NODES[1]: identity}})
            self.assertFalse(node._sync(dict(req, data=data), self.bind, self.site)['ok'])
        req['data'] = dict(users={self.name: {self.site: self.account}})
        self.assertFalse(node._sync(req, self.bind, self.site)['ok'])
        self.assertEqual(json.loads(self.bind.read_bytes()), dict(users={}))

    def test_independent_node_metadata_preserved(self):
        self.bind.write_text(json.dumps(dict(users={}, local_marker='keep')))
        req = dict(
            owner=self.name,
            action='sync_bindings',
            expected=links.digest({}),
            data=dict(users={self.name: {self.site: self.account}}, local_marker='external'),
        )
        with patch.object(links, 'local_member', return_value=True):
            self.assertTrue(node._sync(req, self.bind, self.site)['ok'])
        self.assertEqual(json.loads(self.bind.read_text())['local_marker'], 'keep')

    def test_session_requires_bound_node_and_ids(self):
        session = dict(
            is_personal=True,
            login_node=self.site,
            primary_user=self.name,
            login_user=self.name,
            uid=self.uid,
            gid=self.uid + 1,
        )
        bindings = {self.name: {self.site: self.account}}
        self.assertTrue(links.current_login(session, bindings))
        self.assertFalse(links.current_login(dict(session, gid=self.uid), bindings))
        self.assertFalse(links.current_login(dict(session, login_node='unknown'), {}))
        self.assertFalse(links.current_login({'is_personal': True, 'login_node': self.site}, bindings))

    def test_maintenance(self):
        links.WINDOW.touch()
        with patch.object(node.os, 'getuid', return_value=0), patch.object(
            node.os, 'geteuid', return_value=0
        ):
            reply = node.receive(dict(self.request, action='create_user'), self.bind, self.site, {})
        self.assertFalse(reply['ok'])
        self.commands.assert_not_called()


if __name__ == '__main__':
    unittest.main()
