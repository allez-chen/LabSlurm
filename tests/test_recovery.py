"""Offline recovery tests. No scheduler, GPU, database or network required."""
import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent
SRC = ROOT / 'source'


def read(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class Recovery(unittest.TestCase):
    def setUp(self):
        paths = sys.path[:]
        self.addCleanup(lambda: sys.path.__setitem__(slice(None),paths))
        sys.path.insert(0,str(SRC))
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_xid(self):
        import lab_xid_drain as x
        msg = 'NVRM: Xid (PCI:0000:41:00): 154, GPU recovery action changed from 0x0 (None) to 0x2 (Node Reboot Required)'
        evt = dict(_BOOT_ID='abc',_TRANSPORT='kernel',MESSAGE=msg)
        self.assertTrue(x.required([evt],'abc'))
        for wrong in [dict(_BOOT_ID='def'),dict(_TRANSPORT='syslog'),
                      dict(MESSAGE=msg.replace('154','79')),
                      dict(MESSAGE=msg.replace('0x2 (Node Reboot Required)','0x3 (GPU reset)')),
                      dict(MESSAGE=msg.replace('None','Node Reboot Required').replace('to 0x2 (Node Reboot Required)','to 0x0 (None)'))]:
            self.assertFalse(x.required([{**evt,**wrong}],'abc'))

    def test_no_resume_or_interruption(self):
        import lab_xid_drain as x
        with patch.object(x,'publish'), patch.object(x.recorder,'preserve'), patch.object(x,'detect',return_value=True), patch.object(x.drain,'read_nodes') as state, patch.object(x.subprocess,'run') as call:
            for flags in ['DRAIN','FAIL','DOWN','REBOOT_REQUESTED']:
                state.return_value={x.NODE:({flags},'storage')}
                x.enforce()
            call.assert_not_called()
            state.return_value={x.NODE:({'MIXED'},'')}
            x.enforce()
            self.assertEqual(call.call_args.args[0],[x.drain.SCONTROL,'update','NodeName='+x.NODE,
                                                   'State=DRAIN','Reason='+x.REASON])

    def test_cache(self):
        import lab_recent_cache as c
        import lab_job_events as j
        now=int(time.time())
        row=dict(j='91',owner='tester',sub=now-90,start=now-75,end=now-1,elapsed=74,
                 st='COMPLETED',node=next(iter(j.NODES)),prior=0,cmd='SECRET')
        c.store([row],now,self.root)
        c.store([],now+1,self.root)
        self.assertNotIn('SECRET',(self.root/'recent.json').read_text())
        self.assertIsNone(c.load(now+86401,j.TERMINAL,self.root))
        data=c.load(now,j.TERMINAL,self.root)
        with patch.object(c,'load',return_value=data):
            def page(active=(),filters=None):
                return j.recent(dict(error=True),active,lambda u,n:u,filters,now,limit=10)
            alerts = []
            body = j.recent(dict(error=True), [], lambda u,n:u, None, now, limit=10, alerts=alerts)
            self.assertIn('记账服务暂不可用', alerts[0])
            self.assertNotIn('记账服务暂不可用', body)
            self.assertIn('只读快照', body)
            self.assertIn('只读快照',page())
            self.assertIn('#91',page())
            self.assertNotIn('#91',page([dict(id=91)]))
            self.assertNotIn('#91',page(filters=['other']))
        (self.root/'recent.json').write_text('{')
        self.assertIsNone(c.load(now,j.TERMINAL,self.root))

    def test_archive(self):
        import lab_acct_archive as a
        from cryptography.fernet import InvalidToken
        key=a.Fernet.generate_key()
        cipher=a.Fernet(key)
        sql=b'CREATE TABLE test_job_table (i INT);'
        blob=cipher.encrypt(a.MAGIC+a.gzip.compress(sql))
        with patch.object(a,'ROOT',self.root),patch.object(a,'box',return_value=cipher):
            saved=a.accept(dict(archive=blob.decode()))
            self.assertEqual(a.unpack(cipher,next(self.root.glob('*.enc')).read_bytes()),sql)
            self.assertEqual(saved['sha256'],a.hashlib.sha256(blob).hexdigest())
            with self.assertRaises(InvalidToken):
                a.unpack(a.Fernet(a.Fernet.generate_key()),blob)
            with self.assertRaises(InvalidToken):
                a.accept(dict(archive=blob[:-8].decode()+'invalid!'))
            with self.assertRaises(ValueError):
                a.unpack(cipher,cipher.encrypt(sql))

    def test_replication(self):
        m=read('t_standby',ROOT/'tools/accounting_standby.py')
        source=dict(server_id=1,binlog=1,strict=1,relay=1,read_only=1,format='ROW',position='0-1-45')
        dest=dict(source,server_id=2)
        state=dict(Master_Server_Id='1',Slave_IO_Running='Yes',Slave_SQL_Running='Yes',
                   Last_IO_Errno='0',Last_SQL_Errno='0',Seconds_Behind_Master='0',Using_Gtid='Slave_Pos',
                   Master_SSL_Allowed='Yes',Master_SSL_Verify_Server_Cert='Yes')
        m.ready(source,dest,state)
        for change in [dict(Seconds_Behind_Master='NULL'),dict(Slave_SQL_Running='No'),
                       dict(Last_IO_Errno='1'),dict(Master_SSL_Allowed='No')]:
            with self.assertRaises(RuntimeError):
                m.ready(source,dest,{**state,**change})
        for change in [dict(position='0-1-46'),dict(read_only=0),dict(server_id=1)]:
            with self.assertRaises(RuntimeError):
                m.ready(source,{**dest,**change},state)

    def test_acl(self):
        m=read('t_client',SRC/'lab-storage-client.py')
        def reply(**kw):
            return SimpleNamespace(returncode=0,stdout=json.dumps(kw))
        with patch.object(m.subprocess,'run') as call,patch.object(m.time,'sleep'):
            call.side_effect=[reply(ok=False,transient='acl_service'),reply(ok=True,pending=True),reply(ok=True)]
            self.assertTrue(m.submit('pool','owner',[])['ok'])
            self.assertEqual(len({r.kwargs['input'] for r in call.call_args_list}),1)
            call.reset_mock()
            call.side_effect=[reply(ok=False,error='acl_denied')]
            with self.assertRaises(RuntimeError):
                m.submit('pool','owner',[])
            self.assertEqual(call.call_count,1)
            call.side_effect=None
            call.return_value=reply(ok=False,infra='acl_mount')
            with patch.object(m.time,'monotonic',side_effect=[0,0,91]),self.assertRaises(TimeoutError):
                m.submit('pool','owner',[])

    def test_no_controller(self):
        import lab_drain
        with patch('builtins.print') as emit:
            self.assertEqual(lab_drain.dispatch([],None,None,('a','b',1234,['--storage-acl'],'{}')),0)
            self.assertEqual(json.loads(emit.call_args.args[0])['transient'],'acl_service')
            self.assertEqual(lab_drain.dispatch([],None,None,('a','b',1234,[],'{}')),1)
            self.assertEqual(emit.call_count,1)

    def test_storage(self):
        import lab_candidate as m
        import lab_drain
        f=dict(cwd='/tmp',exe='train',script='',output='log',files=['/shared/users/a/checkpoint'],dirs=[],inputs=[])
        node=next(iter(m.storage_hosts(f)))
        with patch.object(lab_drain,'node_ready',return_value=True), patch.object(lab_drain,'read_nodes') as nodes:
            nodes.return_value={node:({'DRAIN'},'lab_reboot')}
            self.assertTrue(m.unavailable_storage(f))
            nodes.return_value={node:({'DRAIN'},'storage')}
            self.assertFalse(m.unavailable_storage(f))
            f.update(files=['/shared_old/f'])
            self.assertFalse(m.unavailable_storage(f))

    def test_warning(self):
        import lab_drain_status as d
        out=dict(queue='ok',running_here=[],remote_refs=[dict(id='3',node='n',roles=['读写'])],
                 unknown_storage={'2':'partial','4':'pending'},legacy_holds=[])
        self.assertIn('#3 n',d.warning(out))
        self.assertIn('采样待核实 1',d.warning(out))
        self.assertIn('排队未采样 1',d.warning(out))
        self.assertIn('无法核实',d.warning(dict(queue='unavailable')))
