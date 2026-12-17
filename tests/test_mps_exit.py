import json
from pathlib import Path
import runpy
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / 'source'))
import lab_failure_feed as feed
import lab_job_events as events

guard = runpy.run_path(str(ROOT / 'source/lab-mps-exit.py'))


class ExitTest(unittest.TestCase):
    def run_exit(self, scope='all', response='0', change=False, preview=False):
        calls = []
        rows = []
        clients = {10: ('8','batch',40), 11: ('8','1',41), 12: ('9','batch',42)}
        def ctl(uuid, msg, deadline):
            if msg == 'get_server_list':
                return ['7']
            if msg == 'get_client_list 7':
                old = list(map(str,clients))
                if change and calls:
                    clients[10] = ('8','batch',55)
                calls.append('list')
                return old
            calls.append(msg)
            if response is None:
                raise TimeoutError
            return [response]
        result = guard['clean']('8',scope,'timeout',1,['gpu'],control=ctl,
                lookup=lambda p,u,s=False: 123 if s else clients.get(p),
                emit=lambda *r:rows.append(r), preview=preview)
        return result,[x for x in calls if x!='list'],rows

    def test_scope(self):
        for scope,want in [('batch',[10]),('steps',[11]),('1',[11]),('all',[10,11]),('2',[])]:
            result,calls,rows = self.run_exit(scope)
            self.assertEqual(result,(len(want),False))
            self.assertEqual(calls,[f'terminate_client 7 {p}' for p in want])
            self.assertTrue(all(r[-1]==[[12,'9']] for r in rows))
            self.assertEqual([r[-2] for r in rows],['begin','ack']*len(want))

    def test_uncertain(self):
        for response in ('1',None):
            result,calls,rows = self.run_exit('batch',response)
            self.assertEqual(result,(1,True))
            self.assertEqual(len(calls),2)
            self.assertEqual(rows[-1][-2],'unconfirmed')
        self.assertEqual(self.run_exit('batch',change=True)[1],[])
        self.assertEqual(self.run_exit(preview=True)[1],[])
        with self.assertRaises(ValueError):
            guard['ids'](['7','bad'])

    def test_evidence(self):
        stamp = 1700000000
        ns = stamp*10**9
        date = time.strftime('%Y-%m-%d %H:%M:%S',time.localtime(stamp))
        lines = [f'[{date}.123 Server 7] Client {{PID: 12, Context: 1}} encountered a fatal GPU error.']
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            f = root / f'{ns}-10.json'
            r = dict(at=ns,uuid='gpu',server=7,pid=10,job='8',outcome='begin',peers=[[12,'9']])
            with patch.object(feed.stat,'S_ISREG',return_value=True), patch.object(Path,'lstat') as st:
                st.return_value.st_uid = 0
                st.return_value.st_size = 120
                for key,value,expected in [('server',8,set()),('uuid','other',set()),('job','9',set()),
                                             ('server',7,{(12,'9')})]:
                    f.write_text(json.dumps(dict(r,**{key:value})))
                    self.assertEqual(feed.exit_peers('gpu',stamp*10**6,12,lines,root),expected)
                self.assertFalse(feed.exit_peers('gpu',(stamp+3)*10**6,12,lines,root))

    def test_credit(self):
        node = next(iter(events.NODES))
        x = dict(j='9',node=node,st='FAILED',start=1,end=150,failed='',reason='')
        with patch.object(events,'read_events',return_value={'9':[(node,100,'mps_exit:31')]}):
            proof = events.confirmed()
        self.assertTrue(events.machine(x,proof))
        for changes in [dict(j='8'),dict(st='TIMEOUT'),dict(st='CANCELLED'),dict(end=161),dict(start=101)]:
            self.assertFalse(events.machine(dict(x,**changes),proof))

    def test_hook_order(self):
        src = (ROOT/'slurm/mps-exit.patch').read_text()
        self.assertIn('waitpid(child',src)
        for signature in ['stepd_terminate(fd','if (IS_JOB_NODE_FAILED(req))','if (_kill_all_active_steps']:
            self.assertIn('_lab_mps_exit',src.split(signature)[0][-300:])
